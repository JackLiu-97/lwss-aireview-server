"""公共异常分类与错误信息安全脱敏工具。

职责说明：
- 统一判定下载、云端解析与大模型调用过程中出现的异常是否属于“值得自动退避重试的临时故障”；
- 在将异常写入数据库日志或对外返回给接口调用方之前，统一抹除可能夹带的 API 密钥与 Bearer Token。
"""
import re
from typing import Any

import httpx

from ..config import settings

# 视为临时故障的 HTTP 状态码集合（请求超时、冲突、限流、上游网关或服务端暂时不可用）。
TRANSIENT_HTTP_STATUS = frozenset({408, 409, 425, 429, 500, 502, 503, 504})


def is_transient(error: BaseException) -> bool:
    """判断异常是否属于可自动重试的临时性故障。

    判定优先级：
    1. 自定义异常显式标记了 `transient=True`（如 DownloadError / ParseError / ModelError）；
    2. HTTP 状态码属于超时、限流或 5xx 临时错误；
    3. 底层网络传输异常（连接断开、读写超时、DNS 抖动等）。
    """
    if getattr(error, 'transient', False):
        return True
    if isinstance(error, httpx.HTTPStatusError):
        return error.response.status_code in TRANSIENT_HTTP_STATUS
    status = getattr(error, 'status', None)
    if isinstance(status, int):
        return status in TRANSIENT_HTTP_STATUS
    return isinstance(error, (httpx.TransportError, TimeoutError))


def safe_error(error: Any) -> str:
    """将异常对象转换为可安全落库与对外展示的文本：抹除敏感密钥并限制最大长度。"""
    message = str(error) or error.__class__.__name__
    for secret in (settings.deepseek_api_key, settings.mineru_token, settings.api_key):
        if secret:
            message = message.replace(secret, '[redacted]')
    return re.sub(r'Bearer\s+\S+', 'Bearer [redacted]', message, flags=re.I)[:1200]
