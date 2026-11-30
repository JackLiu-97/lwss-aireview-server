"""DeepSeek 评审模型的配置与调用（移植自原项目 src/models.mjs，并扩展原生多模态读图支持）。

- 使用 DeepSeek 的 /chat/completions 接口；评审调用默认要求输出 JSON，读图描述可关闭 json_mode；
- 支持通过 OpenAI 标准 `image_url`（Data URL / 外链 URL）向 `deepseek-flash` 传入本地图片、字节流或 PDF 渲染页；
- 检查 finish_reason，输出被截断时报错，防止残缺结果入库；
- DeepSeek Flash / Pro 都是推理模型，思考 token 也计入 max_tokens，因此输出预算需要留足；
- 只依赖 httpx（PDF 页面渲染复用已安装的 pypdfium2），不依赖厂商 SDK。
"""
import base64
import io
import mimetypes
import re
import threading
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Union

import httpx

from .config import settings

# pypdfium2 底层 PDFium C 库不支持多线程并发打开/渲染同一进程内的文档，统一用进程内锁串行保护（单页仅十余毫秒）。
PDFIUM_LOCK = threading.Lock()

# 可选模型目录：对外的模型 id → 配置中对应的实际模型名字段与视觉能力标记。
CATALOG = [
    {'id': 'deepseek-flash', 'label': 'DeepSeek Flash', 'model_attr': 'deepseek_flash_model', 'supports_vision': True},
    {'id': 'deepseek-v4-pro', 'label': 'DeepSeek Pro', 'model_attr': 'deepseek_pro_model', 'supports_vision': False},
]

# 单张图片预估的保守上下文上界（DeepSeek Flash 单图预处理后上限约 1024 tokens）。
IMAGE_TOKEN_UPPER_BOUND = 1024

ImageInput = Union[Path, str, bytes, Dict[str, Any]]


class ModelError(RuntimeError):
    """模型调用失败。

    status：HTTP 状态码（参数错误时为 400）；validation：输出不完整，可让模型重试纠正；transient：临时故障，可自动重试。
    """

    def __init__(self, message: str, *, status: Optional[int] = None, validation: bool = False, transient: bool = False):
        super().__init__(message)
        self.status, self.validation, self.transient = status, validation, transient


class ContextTooLarge(ModelError):
    """论文太长，超出模型上下文预算。重试没有意义，任务直接失败。"""


def model_options() -> List[Dict[str, Any]]:
    """列出可选模型及其实际模型名、是否支持视觉、是否已配置 Key、是否为默认模型。"""
    configured = bool(settings.deepseek_api_key)
    return [{
        'id': e['id'],
        'label': e['label'],
        'model': getattr(settings, e['model_attr']),
        'supports_vision': e['supports_vision'],
        'context_tokens': settings.deepseek_context_tokens,
        'configured': configured,
        'is_default': e['id'] == settings.review_model,
    } for e in CATALOG]


def model_config(selection: Optional[str]) -> Dict[str, Any]:
    """把请求里的 model（模型 id）解析成调用配置；留空使用 REVIEW_MODEL。

    这份配置会随任务一起保存，之后改了环境变量也不影响已提交的任务。
    """
    selection = selection or settings.review_model
    option = next((o for o in model_options() if o['id'] == selection), None)
    if not option:
        raise ModelError(f"不支持的评审模型：{selection}；可选值：{'、'.join(e['id'] for e in CATALOG)}", status=400)
    if not option['configured']:
        raise ModelError('DEEPSEEK_API_KEY 尚未配置', status=400)
    return {
        'selection_id': option['id'],
        'model': option['model'],
        'supports_vision': option['supports_vision'],
        'base_url': settings.deepseek_base_url,
        'context_tokens': settings.deepseek_context_tokens,
        'output_tokens': settings.deepseek_output_tokens,
    }


def _detect_image_mime(data: bytes, hint_path: Optional[Path] = None) -> str:
    """根据文件头魔数（优先）或扩展名判断图片 MIME 类型（支持 PNG/JPEG/GIF/WebP）。"""
    if data.startswith(b'\x89PNG\r\n\x1a\n'):
        return 'image/png'
    if data.startswith(b'\xff\xd8\xff'):
        return 'image/jpeg'
    if data.startswith((b'GIF87a', b'GIF89a')):
        return 'image/gif'
    if len(data) >= 12 and data[:4] == b'RIFF' and data[8:12] == b'WEBP':
        return 'image/webp'
    if hint_path is not None:
        guessed, _ = mimetypes.guess_type(str(hint_path))
        if guessed and guessed.startswith('image/'):
            return guessed
    return 'image/jpeg'


def encode_image_data_url(image: Union[Path, str, bytes], mime_type: Optional[str] = None) -> str:
    """把本地图片路径、图片字节流或图片 URL 转成 OpenAI `image_url.url` 可接受的字符串。"""
    if isinstance(image, str):
        if image.startswith(('http://', 'https://', 'data:image/')):
            return image
        image = Path(image)
    if isinstance(image, Path):
        if not image.is_file():
            raise ModelError(f'图片文件不存在：{image}', status=400)
        raw = image.read_bytes()
        mime = mime_type or _detect_image_mime(raw, image)
        return f"data:{mime};base64,{base64.b64encode(raw).decode('ascii')}"
    if isinstance(image, (bytes, bytearray)):
        raw = bytes(image)
        if not raw:
            raise ModelError('图片内容为空', status=400)
        mime = mime_type or _detect_image_mime(raw)
        return f"data:{mime};base64,{base64.b64encode(raw).decode('ascii')}"
    raise ModelError(f'不支持的图片输入类型：{type(image).__name__}', status=400)


def render_pdf_page_png(pdf_path: Union[Path, str], page: int, dpi: int = 150) -> bytes:
    """使用 pypdfium2 将 PDF 指定页（1-based）渲染为 PNG 字节流，便于模型直接看原页截图。"""
    import pypdfium2 as pdfium

    path = Path(pdf_path)
    if not path.is_file():
        raise ModelError(f'PDF 文件不存在：{path}', status=400)
    if page < 1:
        raise ModelError(f'PDF 页码必须从 1 开始，收到：{page}', status=400)
    doc = None
    with PDFIUM_LOCK:
        try:
            doc = pdfium.PdfDocument(str(path))
            if page > len(doc):
                raise ModelError(f'PDF 页码越界：请求第 {page} 页，共 {len(doc)} 页', status=400)
            p = doc[page - 1]
            bitmap = None
            try:
                bitmap = p.render(scale=dpi / 72.0)
                pil_img = bitmap.to_pil()
                buf = io.BytesIO()
                pil_img.save(buf, format='PNG')
                return buf.getvalue()
            finally:
                if bitmap is not None:
                    bitmap.close()
                p.close()
        finally:
            if doc is not None:
                doc.close()


def build_user_content(
    prompt: str,
    images: Optional[Sequence[ImageInput]] = None,
    *,
    image_detail: Optional[str] = None,
) -> Union[str, List[Dict[str, Any]]]:
    """构造 user 消息 content：无图片时保持纯字符串，有图片时组装标准多模态 content 数组。

    images 每项支持：
    - Path / 本地路径字符串 / http(s) URL / data:image URL / bytes；
    - dict：{'image': <上述任意类型>, 'caption': '可选说明', 'detail': 'low|high|auto', 'mime_type': 'image/png'}。
    """
    if not images:
        return prompt
    parts: List[Dict[str, Any]] = [{'type': 'text', 'text': prompt}]
    for item in images:
        caption = None
        detail = image_detail
        mime_type = None
        src = item
        if isinstance(item, dict):
            src = item.get('image') if 'image' in item else item.get('url')
            caption = item.get('caption')
            detail = item.get('detail', image_detail)
            mime_type = item.get('mime_type')
        if caption:
            parts.append({'type': 'text', 'text': str(caption)})
        image_url_obj: Dict[str, Any] = {'url': encode_image_data_url(src, mime_type=mime_type)}
        if detail:
            image_url_obj['detail'] = detail
        parts.append({'type': 'image_url', 'image_url': image_url_obj})
    return parts


def _strip_internal_fields(parts: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """发送给模型前剥离内部审计字段（如 _audit_label），保持严格标准 OpenAI 协议。"""
    cleaned: List[Dict[str, Any]] = []
    for p in parts:
        cleaned.append({k: v for k, v in p.items() if not k.startswith('_')})
    return cleaned


def check_context(prompt: Union[str, List[Dict[str, Any]]], config: Dict[str, Any], image_count: int = 0) -> int:
    """检查提示词（含图片预算）是否超出上下文预算。

    用 UTF-8 字节数作为 token 数的保守上界（一个 token 至少对应一个字节），
    加上图片预估与输出预留后超过窗口就直接报错，绝不截断论文原文。
    """
    if isinstance(prompt, list):
        text_bytes = sum(len((p.get('text') or '').encode('utf-8')) for p in prompt if p.get('type') == 'text')
        inline_imgs = sum(1 for p in prompt if p.get('type') == 'image_url')
        total_imgs = inline_imgs + image_count
    else:
        text_bytes = len(prompt.encode('utf-8'))
        total_imgs = image_count
    upper = text_bytes + total_imgs * IMAGE_TOKEN_UPPER_BOUND + 1024
    if upper + config['output_tokens'] > config['context_tokens']:
        raise ContextTooLarge(f"完整论文输入超出配置的上下文预算（保守上界 {upper}，输出预留 {config['output_tokens']}，窗口 {config['context_tokens']}）。"
                              f"未截断原文；请调整 DEEPSEEK_CONTEXT_TOKENS / DEEPSEEK_OUTPUT_TOKENS。")
    return upper


def safe_error(error: Any) -> str:
    """把异常转成可以对外展示的错误信息：去掉密钥、Bearer token，并截断到 1200 字。"""
    message = str(error) or error.__class__.__name__
    for secret in (settings.deepseek_api_key, settings.vlm_api_key, settings.mineru_token, settings.api_key):
        if secret:
            message = message.replace(secret, '[redacted]')
    return re.sub(r'Bearer\s+\S+', 'Bearer [redacted]', message, flags=re.I)[:1200]


# 这些 HTTP 状态码视为临时故障（超时、限流、服务端错误），可以自动重试。
TRANSIENT_STATUS = {408, 409, 425, 429, 500, 502, 503, 504}


def is_transient(error: BaseException) -> bool:
    """判断一个异常是否为临时故障（值得重试）。"""
    if getattr(error, 'transient', False):
        return True
    if isinstance(error, httpx.HTTPStatusError):
        return error.response.status_code in TRANSIENT_STATUS
    if isinstance(error, ModelError):
        return error.status in TRANSIENT_STATUS
    # 网络层错误（连接失败、读超时等）也可以重试。
    return isinstance(error, (httpx.TransportError, TimeoutError))


async def call_model(
    prompt: Union[str, List[Dict[str, Any]]],
    config: Dict[str, Any],
    on_usage: Optional[Callable[[Dict[str, Any]], None]] = None,
    *,
    images: Optional[Sequence[ImageInput]] = None,
    json_mode: bool = True,
    max_tokens: Optional[int] = None,
    image_detail: Optional[str] = None,
) -> str:
    """调用 DeepSeek，支持纯文本、附加图片列表以及图文混排 content 数组。

    - prompt：纯字符串，或已按阅读顺序穿插好的 OpenAI multimodal content 数组；
    - images：可选额外图片列表；传入图片时要求所选模型支持视觉（如 deepseek-flash）；
    - json_mode：默认 True（评审流程强制 JSON 输出），看图描述等自由文本场景可设为 False；
    - on_usage：回调函数，用来记录本次调用的 token 用量（即使输出被截断也会计费，所以先记再检查）。
    """
    img_list = list(images) if images else []
    inline_imgs = sum(1 for p in prompt if p.get('type') == 'image_url') if isinstance(prompt, list) else 0
    if (img_list or inline_imgs) and config.get('supports_vision') is False:
        raise ModelError(f"当前模型 {config.get('model') or config.get('selection_id')} 不支持图片输入，请改用支持视觉的模型（如 deepseek-flash）", status=400)

    effective_max_tokens = config['output_tokens'] if max_tokens is None else max_tokens
    check_cfg = config if max_tokens is None else {**config, 'output_tokens': effective_max_tokens}
    check_context(prompt, check_cfg, image_count=len(img_list))
    if not settings.deepseek_api_key:
        raise ModelError('DEEPSEEK_API_KEY 未配置')

    if isinstance(prompt, list):
        content_parts = _strip_internal_fields(prompt)
        if img_list:
            extra = build_user_content('', img_list, image_detail=image_detail)
            if isinstance(extra, list):
                content_parts.extend(extra[1:])
        content: Union[str, List[Dict[str, Any]]] = content_parts
    else:
        content = build_user_content(prompt, img_list, image_detail=image_detail)
    body: Dict[str, Any] = {
        'model': config['model'],
        'messages': [{'role': 'user', 'content': content}],
        'max_tokens': effective_max_tokens,
        'stream': False,
    }
    if json_mode:
        body['response_format'] = {'type': 'json_object'}

    try:
        # 读取超时设得很长（默认 30 分钟）：长论文评审可能需要模型思考较长时间。
        async with httpx.AsyncClient(timeout=httpx.Timeout(settings.model_timeout_seconds, connect=30)) as client:
            r = await client.post(config['base_url'].rstrip('/') + '/chat/completions', json=body,
                                  headers={'Authorization': f'Bearer {settings.deepseek_api_key}'})
    except httpx.TransportError as e:
        raise ModelError(f'DeepSeek 连接失败：{e.__class__.__name__}', transient=True) from e
    if r.status_code >= 400:
        raise ModelError(f'DeepSeek 请求失败：HTTP {r.status_code} {r.text[:300]}', status=r.status_code)
    data = r.json()
    if data.get('usage') and on_usage:
        on_usage(data['usage'])
    choice = (data.get('choices') or [{}])[0]
    # finish_reason 不是 stop（例如 length）说明输出被截断，结果不完整。
    if choice.get('finish_reason') != 'stop':
        raise ModelError(f"DeepSeek 输出不完整（finish_reason={choice.get('finish_reason') or '无'}，"
                         f"输出 {(data.get('usage') or {}).get('completion_tokens', '未知')} tokens，上限 {effective_max_tokens}），"
                         f"请检查 DEEPSEEK_OUTPUT_TOKENS", validation=True)
    return (choice.get('message') or {}).get('content') or ''


async def describe_images(
    prompt: str,
    images: Sequence[ImageInput],
    *,
    config: Optional[Dict[str, Any]] = None,
    json_mode: bool = False,
    max_tokens: Optional[int] = None,
    image_detail: Optional[str] = None,
    on_usage: Optional[Callable[[Dict[str, Any]], None]] = None,
) -> str:
    """便捷读图入口：默认调用支持原生视觉的 deepseek-flash 对一张或多张图片进行理解与描述。

    注意：deepseek-flash 是推理模型，思考 token 计入 max_tokens；max_tokens 留空时默认沿用 config['output_tokens'] 避免思考被截断。
    """
    if not images:
        raise ModelError('describe_images 至少需要提供一张图片', status=400)
    cfg = config or model_config('deepseek-flash')
    return await call_model(
        prompt,
        cfg,
        on_usage=on_usage,
        images=images,
        json_mode=json_mode,
        max_tokens=max_tokens,
        image_detail=image_detail,
    )
