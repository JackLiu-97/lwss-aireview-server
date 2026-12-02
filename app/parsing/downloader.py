"""Step 1 · 论文 PDF 安全流式下载器。

职责与安全边界：
- 仅允许 `http` / `https` 协议；
- 支持通过 `PAPER_URL_ALLOWED_HOSTS` 限制允许下载的来源域名（含子域名）；
- 默认拦截所有解析到内网、本机环回、链路本地或保留网段的目标地址（防 SSRF 服务端请求伪造），
  且关闭客户端自动跳转，手动逐跳校验每一次 HTTP 30x 重定向目标，防止“公网跳内网”绕过；
- 边流式下载边统计字节数并计算 `SHA-256` 哈希，超限立即中断，落盘前校验 `%PDF-` 文件魔数头。
"""
import asyncio
import hashlib
import ipaddress
import socket
from pathlib import Path
from urllib.parse import unquote, urljoin, urlparse

import httpx

from ..config import settings


class DownloadError(RuntimeError):
    """论文下载失败异常（`transient=True` 表示网络/上游临时故障，可自动重试）。"""

    def __init__(self, message: str, transient: bool = False):
        super().__init__(message)
        self.transient = transient


def filename_from_url(url: str) -> str:
    """从下载 URL 路径中提取并解码文件名，作为未传论文标题时的兜底名称。"""
    name = unquote(Path(urlparse(url).path).name)
    return name[:200] if name else 'paper.pdf'


async def check_url(url: str) -> None:
    """对单跳请求地址执行协议校验、域名白名单校验与 DNS 内网 IP 拦截检查。"""
    parsed = urlparse(url)
    if parsed.scheme not in ('http', 'https'):
        raise DownloadError('论文地址只支持 http/https')
    host = (parsed.hostname or '').lower().rstrip('.')
    if not host:
        raise DownloadError('论文地址缺少域名')

    # 若配置了来源域名白名单，则要求完全匹配白名单域名或其子域名。
    if settings.allowed_hosts and not any(host == h or host.endswith('.' + h) for h in settings.allowed_hosts):
        raise DownloadError(f'论文地址域名不在白名单内：{host}')

    if settings.allow_private_urls:
        return

    # 解析目标主机全部 A / AAAA 记录，任一 IP 落入内网/环回/保留网段即拒绝访问。
    port = parsed.port or (443 if parsed.scheme == 'https' else 80)
    try:
        infos = await asyncio.get_running_loop().getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except socket.gaierror as exc:
        raise DownloadError('论文地址无法解析：' + host, transient=True) from exc

    for info in infos:
        raw_ip = info[4][0].split('%')[0]  # 剥离 IPv6 作用域后缀（如 %eth0）
        addr = ipaddress.ip_address(raw_ip)
        if (
            addr.is_private
            or addr.is_loopback
            or addr.is_link_local
            or addr.is_reserved
            or addr.is_multicast
            or addr.is_unspecified
        ):
            raise DownloadError('不允许访问内网或本机地址（如论文在内网存储，请设置 ALLOW_PRIVATE_URLS=true）')


async def download_pdf(url: str, dest: Path) -> str:
    """安全下载论文 PDF 到 `dest`，校验合法后原子落盘并返回文件内容的 `SHA-256` 十六进制摘要。"""
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp_file = dest.with_suffix('.part')  # 先写临时文件，全部校验通过后再原子改名
    limit = settings.max_download_bytes
    timeout = httpx.Timeout(settings.download_timeout_seconds, connect=30)

    # 禁用自动重定向，逐跳调用 check_url 防止 302 跳转至内网敏感地址。
    async with httpx.AsyncClient(follow_redirects=False, timeout=timeout) as client:
        current = url
        for _ in range(6):  # 最多允许跟随 5 次重定向
            await check_url(current)
            async with client.stream('GET', current) as resp:
                if resp.status_code in (301, 302, 303, 307, 308) and resp.headers.get('location'):
                    current = urljoin(current, resp.headers['location'])
                    continue
                if resp.status_code >= 400:
                    is_temp = resp.status_code in (408, 429, 500, 502, 503, 504)
                    raise DownloadError(f'论文下载失败：HTTP {resp.status_code}', transient=is_temp)

                # 若响应头 Content-Length 已超出上限，无需开始接收正文直接拒绝。
                if int(resp.headers.get('content-length') or 0) > limit:
                    raise DownloadError(f'论文文件超过 {limit // 1024 // 1024} MB 限制')

                digest = hashlib.sha256()
                total = 0
                with tmp_file.open('wb') as out:
                    async for chunk in resp.aiter_bytes():
                        total += len(chunk)
                        if total > limit:
                            raise DownloadError(f'论文文件超过 {limit // 1024 // 1024} MB 限制')
                        digest.update(chunk)
                        out.write(chunk)
                break
        else:
            raise DownloadError('论文地址重定向次数过多')

    # 校验前 1024 字节内必须包含 PDF 标准文件头 %PDF-（拦截鉴权过期返回的 HTML 登录页）。
    with tmp_file.open('rb') as check_fp:
        if b'%PDF-' not in check_fp.read(1024):
            tmp_file.unlink(missing_ok=True)
            raise DownloadError('下载内容不是有效的 PDF 文件')

    tmp_file.replace(dest)
    return digest.hexdigest()
