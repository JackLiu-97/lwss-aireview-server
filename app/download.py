"""按论文地址下载 PDF。

安全与健壮性处理：
- 只允许 http/https；
- 默认禁止下载内网 / 本机地址（防 SSRF：防止有人借本服务去访问内网服务），
  并且手动处理重定向，每一跳都重新检查，防止先给公网地址再 302 跳到内网；
- 可用 PAPER_URL_ALLOWED_HOSTS 限定论文来源域名；
- 边下载边写盘并统计大小，超过上限立即中止；下载完成后检查 PDF 文件头。
"""
import asyncio
import hashlib
import ipaddress
import socket
from pathlib import Path
from urllib.parse import unquote, urljoin, urlparse

import httpx

from .config import settings


class DownloadError(RuntimeError):
    """下载失败。transient=True 表示临时故障（如 5xx、DNS 解析失败），可以重试。"""

    def __init__(self, message: str, transient: bool = False):
        super().__init__(message)
        self.transient = transient


def filename_from_url(url: str) -> str:
    """从地址中取文件名（URL 解码），作为论文标题的后备值。"""
    name = unquote(Path(urlparse(url).path).name)
    return name[:200] if name else 'paper.pdf'


async def check_url(url: str) -> None:
    """检查地址是否允许访问：协议、域名白名单、是否解析到内网 / 本机地址。"""
    p = urlparse(url)
    if p.scheme not in ('http', 'https'):
        raise DownloadError('论文地址只支持 http/https')
    host = (p.hostname or '').lower().rstrip('.')
    if not host:
        raise DownloadError('论文地址缺少域名')
    # 白名单：域名本身或其子域名。
    if settings.allowed_hosts and not any(host == h or host.endswith('.' + h) for h in settings.allowed_hosts):
        raise DownloadError(f'论文地址域名不在白名单内：{host}')
    if settings.allow_private_urls:
        return
    # 解析域名的所有 IP，只要有一个是内网 / 本机 / 保留地址就拒绝。
    try:
        infos = await asyncio.get_running_loop().getaddrinfo(host, p.port or (443 if p.scheme == 'https' else 80), type=socket.SOCK_STREAM)
    except socket.gaierror as e:
        raise DownloadError('论文地址无法解析：' + host, transient=True) from e
    for info in infos:
        addr = ipaddress.ip_address(info[4][0].split('%')[0])  # 去掉 IPv6 的 %网卡 后缀
        if addr.is_private or addr.is_loopback or addr.is_link_local or addr.is_reserved or addr.is_multicast or addr.is_unspecified:
            raise DownloadError('不允许访问内网或本机地址（如论文在内网存储，请设置 ALLOW_PRIVATE_URLS=true）')


async def download_pdf(url: str, dest: Path) -> str:
    """下载论文到 dest，返回文件内容的 SHA-256（用于识别相同 PDF、复用解析结果）。"""
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_suffix('.part')  # 先写临时文件，校验通过后再改名，避免留下半个文件
    limit = settings.max_download_bytes
    timeout = httpx.Timeout(settings.download_timeout_seconds, connect=30)
    # follow_redirects=False：重定向由下面的循环手动处理，以便每一跳都做安全检查。
    async with httpx.AsyncClient(follow_redirects=False, timeout=timeout) as client:
        current = url
        for _ in range(6):  # 最多跟随 5 次重定向
            await check_url(current)
            async with client.stream('GET', current) as r:
                if r.status_code in (301, 302, 303, 307, 308) and r.headers.get('location'):
                    current = urljoin(current, r.headers['location'])  # 相对地址按当前地址补全
                    continue
                if r.status_code >= 400:
                    raise DownloadError(f'论文下载失败：HTTP {r.status_code}', transient=r.status_code in (408, 429, 500, 502, 503, 504))
                # 响应头已声明超大时直接拒绝，不必下载。
                if int(r.headers.get('content-length') or 0) > limit:
                    raise DownloadError(f'论文文件超过 {limit // 1024 // 1024} MB 限制')
                # 流式写盘，同时计算哈希和累计大小。
                digest, total = hashlib.sha256(), 0
                with tmp.open('wb') as f:
                    async for chunk in r.aiter_bytes():
                        total += len(chunk)
                        if total > limit:
                            raise DownloadError(f'论文文件超过 {limit // 1024 // 1024} MB 限制')
                        digest.update(chunk)
                        f.write(chunk)
                break
        else:
            raise DownloadError('论文地址重定向次数过多')
    # PDF 文件头 %PDF- 应出现在前 1024 字节内（有些地址返回的是登录页 HTML）。
    with tmp.open('rb') as f:
        if b'%PDF-' not in f.read(1024):
            tmp.unlink(missing_ok=True)
            raise DownloadError('下载内容不是有效的 PDF 文件')
    tmp.replace(dest)
    return digest.hexdigest()
