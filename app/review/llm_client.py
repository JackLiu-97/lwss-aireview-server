"""DeepSeek 大模型目录、上下文窗口预算守卫、多模态消息编码与 HTTP 调用客户端。

职责边界：
- 本模块只负责与兼容 OpenAI `/chat/completions` 协议的评审模型通信（纯文本与原生 `image_url` 多模态），
  不包含任何 PDF 解析或页面渲染逻辑（PDF 渲染统一位于 `app/common/pdf_engine.py`）；
- 上下文安全策略：调用前用 UTF-8 字节数与图片数量估算保守 Token 上界，超限直接抛 `ContextTooLarge`，绝不静默截断原文；
- 输出完整性保护：严格检查 `finish_reason == 'stop'`，因 `max_tokens` 不足被截断的残缺 JSON 立即报错拦截。
"""
import base64
import mimetypes
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Union

import httpx

from ..config import settings

# 对外可选的模型目录：模型标识 → 配置字段名及是否具备原生视觉读图能力
CATALOG = [
    {'id': 'deepseek-flash', 'label': 'DeepSeek Flash', 'model_attr': 'deepseek_flash_model', 'supports_vision': True},
    {'id': 'deepseek-v4-pro', 'label': 'DeepSeek Pro', 'model_attr': 'deepseek_pro_model', 'supports_vision': False},
]

# 单张内联图片预估的保守上下文 Token 上界（用于调用前窗口预算校验）。
IMAGE_TOKEN_UPPER_BOUND = 1024

ImageInput = Union[Path, str, bytes, Dict[str, Any]]


class ModelError(RuntimeError):
    """大模型配置错误或调用异常。

    属性说明：
    - `status`: HTTP 状态码（参数不合法时为 400）；
    - `validation`: 输出因超长等原因未正常结束，允许进入单次纠错/重试分支；
    - `transient`: 网络连接失败等临时性故障，允许自动退避重试。
    """

    def __init__(
        self,
        message: str,
        *,
        status: Optional[int] = None,
        validation: bool = False,
        transient: bool = False,
    ):
        super().__init__(message)
        self.status = status
        self.validation = validation
        self.transient = transient


class ContextTooLarge(ModelError):
    """整篇论文（含附带图表）超出模型上下文窗口上限异常（不可重试，直接终止任务）。"""


def model_options() -> List[Dict[str, Any]]:
    """返回当前服务支持的模型列表及其实时配置状态。"""
    configured = bool(settings.deepseek_api_key)
    return [
        {
            'id': entry['id'],
            'label': entry['label'],
            'model': getattr(settings, entry['model_attr']),
            'supports_vision': entry['supports_vision'],
            'context_tokens': settings.deepseek_context_tokens,
            'configured': configured,
            'is_default': entry['id'] == settings.review_model,
        }
        for entry in CATALOG
    ]


def model_config(selection: Optional[str]) -> Dict[str, Any]:
    """将接口请求中的 `model` 参数解析为任务级静态模型配置快照（留空时采用 `REVIEW_MODEL`）。"""
    chosen_id = selection or settings.review_model
    option = next((o for o in model_options() if o['id'] == chosen_id), None)
    if not option:
        allowed = '、'.join(e['id'] for e in CATALOG)
        raise ModelError(f'不支持的评审模型：{chosen_id}；可选值：{allowed}', status=400)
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
    """优先根据文件魔数（PNG/JPEG/GIF/WebP），其次根据文件扩展名识别图片 MIME 类型。"""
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
    """将本地图片路径、原始字节流或已有 URL 统一编码为标准 `image_url.url` 字符串。"""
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


def build_user_content(
    prompt: str,
    images: Optional[Sequence[ImageInput]] = None,
    *,
    image_detail: Optional[str] = None,
) -> Union[str, List[Dict[str, Any]]]:
    """组装聊天接口 `user.content`：无图片时保持纯字符串，有图片时生成标准多模态消息块列表。"""
    if not images:
        return prompt
    parts: List[Dict[str, Any]] = [{'type': 'text', 'text': prompt}]
    for item in images:
        caption = None
        detail = image_detail
        mime_type = None
        src: Any = item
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
    """发往远端 API 前剔除内部审计辅助字段（如 `_audit_label`），确保严格符合 OpenAI 协议结构。"""
    return [{k: v for k, v in part.items() if not k.startswith('_')} for part in parts]


def check_context(prompt: Union[str, List[Dict[str, Any]]], config: Dict[str, Any], image_count: int = 0) -> int:
    """校验输入提示词（含内联图片预算）加输出预留是否超出模型总上下文窗口。"""
    if isinstance(prompt, list):
        text_bytes = sum(len((p.get('text') or '').encode('utf-8')) for p in prompt if p.get('type') == 'text')
        inline_imgs = sum(1 for p in prompt if p.get('type') == 'image_url')
        total_imgs = inline_imgs + image_count
    else:
        text_bytes = len(prompt.encode('utf-8'))
        total_imgs = image_count

    upper = text_bytes + total_imgs * IMAGE_TOKEN_UPPER_BOUND + 1024
    if upper + config['output_tokens'] > config['context_tokens']:
        raise ContextTooLarge(
            f"完整论文输入超出配置的上下文预算（保守上界 {upper}，输出预留 {config['output_tokens']}，窗口 {config['context_tokens']}）。"
            f"未截断原文；请调整 DEEPSEEK_CONTEXT_TOKENS / DEEPSEEK_OUTPUT_TOKENS。"
        )
    return upper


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
    """调用大模型 `/chat/completions` 接口并返回助手文本内容。

    支持三种输入形态：
    1. 纯文本字符串 `prompt`；
    2. 纯文本字符串 `prompt` + 附加 `images` 列表；
    3. 已按原文位置穿插好图片节点的 `content` 数组（用于六维度图文初审与事实核验）。
    """
    img_list = list(images) if images else []
    inline_imgs = sum(1 for p in prompt if p.get('type') == 'image_url') if isinstance(prompt, list) else 0
    if (img_list or inline_imgs) and config.get('supports_vision') is False:
        model_name = config.get('model') or config.get('selection_id')
        raise ModelError(f'当前模型 {model_name} 不支持图片输入，请改用支持视觉的模型（如 deepseek-flash）', status=400)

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
        async with httpx.AsyncClient(timeout=httpx.Timeout(settings.model_timeout_seconds, connect=30)) as client:
            resp = await client.post(
                config['base_url'].rstrip('/') + '/chat/completions',
                json=body,
                headers={'Authorization': f'Bearer {settings.deepseek_api_key}'},
            )
    except httpx.TransportError as exc:
        raise ModelError(f'DeepSeek 连接失败：{exc.__class__.__name__}', transient=True) from exc

    if resp.status_code >= 400:
        raise ModelError(f'DeepSeek 请求失败：HTTP {resp.status_code} {resp.text[:300]}', status=resp.status_code)

    data = resp.json()
    if data.get('usage') and on_usage:
        on_usage(data['usage'])

    choice = (data.get('choices') or [{}])[0]
    if choice.get('finish_reason') != 'stop':
        comp_tokens = (data.get('usage') or {}).get('completion_tokens', '未知')
        raise ModelError(
            f"DeepSeek 输出不完整（finish_reason={choice.get('finish_reason') or '无'}，"
            f"输出 {comp_tokens} tokens，上限 {effective_max_tokens}），请检查 DEEPSEEK_OUTPUT_TOKENS",
            validation=True,
        )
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
    """通用看图辅助入口：默认调用支持原生视觉的 `deepseek-flash` 对一组图像进行识别或描述。"""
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
