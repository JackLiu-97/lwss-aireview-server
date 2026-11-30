"""DeepSeek 评审模型的配置与调用（移植自原项目 src/models.mjs 的 DeepSeek 部分）。

- 使用 DeepSeek 的 /chat/completions 接口，要求模型输出 JSON；
- 检查 finish_reason，输出被截断时报错，防止残缺结果入库；
- DeepSeek Flash / Pro 都是推理模型，思考 token 也计入 max_tokens，因此输出预算需要留足；
- 只依赖 httpx，不依赖厂商 SDK。
"""
import re
from typing import Any, Callable, Dict, List, Optional

import httpx

from .config import settings

# 可选模型目录：对外的模型 id → 配置中对应的实际模型名字段。
CATALOG = [
    {'id': 'deepseek-flash', 'label': 'DeepSeek Flash', 'model_attr': 'deepseek_flash_model'},
    {'id': 'deepseek-v4-pro', 'label': 'DeepSeek Pro', 'model_attr': 'deepseek_pro_model'},
]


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
    """列出可选模型及其实际模型名、是否已配置 Key、是否为默认模型。"""
    configured = bool(settings.deepseek_api_key)
    return [{'id': e['id'], 'label': e['label'], 'model': getattr(settings, e['model_attr']), 'context_tokens': settings.deepseek_context_tokens,
             'configured': configured, 'is_default': e['id'] == settings.review_model} for e in CATALOG]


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
    return {'selection_id': option['id'], 'model': option['model'], 'base_url': settings.deepseek_base_url,
            'context_tokens': settings.deepseek_context_tokens, 'output_tokens': settings.deepseek_output_tokens}


def check_context(prompt: str, config: Dict[str, Any]) -> int:
    """检查提示词是否超出上下文预算。

    用 UTF-8 字节数作为 token 数的保守上界（一个 token 至少对应一个字节），
    加上输出预留后超过窗口就直接报错，绝不截断论文原文。
    """
    upper = len(prompt.encode('utf-8')) + 1024
    if upper + config['output_tokens'] > config['context_tokens']:
        raise ContextTooLarge(f"完整论文输入超出配置的上下文预算（保守上界 {upper}，输出预留 {config['output_tokens']}，窗口 {config['context_tokens']}）。"
                              f"未截断原文；请调整 DEEPSEEK_CONTEXT_TOKENS / DEEPSEEK_OUTPUT_TOKENS。")
    return upper


def safe_error(error: Any) -> str:
    """把异常转成可以对外展示的错误信息：去掉密钥、Bearer token，并截断到 1200 字。"""
    message = str(error) or error.__class__.__name__
    for secret in (settings.deepseek_api_key, settings.mineru_token, settings.api_key):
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


async def call_model(prompt: str, config: Dict[str, Any], on_usage: Optional[Callable[[Dict[str, Any]], None]] = None) -> str:
    """调用 DeepSeek，返回模型输出的文本（应为 JSON 字符串）。

    on_usage：回调函数，用来记录本次调用的 token 用量（即使输出被截断也会计费，所以先记再检查）。
    """
    check_context(prompt, config)
    if not settings.deepseek_api_key:
        raise ModelError('DEEPSEEK_API_KEY 未配置')
    body = {
        'model': config['model'],
        'messages': [{'role': 'user', 'content': prompt}],
        'response_format': {'type': 'json_object'},  # 要求只输出 JSON
        'max_tokens': config['output_tokens'],
        'stream': False,
    }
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
                         f"输出 {(data.get('usage') or {}).get('completion_tokens', '未知')} tokens，上限 {config['output_tokens']}），"
                         f"请检查 DEEPSEEK_OUTPUT_TOKENS", validation=True)
    return (choice.get('message') or {}).get('content') or ''
