"""Step 2a · MinerU v4 云端批量解析协议客户端与结果安全解压模块。

职责边界：
- 本模块只负责与 MinerU 云端服务的网络通信与压缩包落盘安全解压，不掺杂任何文本块清洗、校准或裁图逻辑；
- 协议步骤：
  1. `POST /file-urls/batch` 申请预签名上传地址与 `batch_id`；
  2. `PUT` 上传本地 PDF（大文件采用分块流式上传，防止多并发占满内存）；
  3. 循环轮询 `GET /extract-results/batch/{batch_id}`，将已解析页数实时换算为阶段进度回调；
  4. 下载解析结果压缩包 `mineru.zip` 并校验路径安全（防止 `../` 目录穿越）解压至 `target/mineru/`。
"""
import asyncio
import shutil
import zipfile
from pathlib import Path
from typing import AsyncIterator

import httpx

from ..config import settings
from .constants import ParseError, ProgressCallback


async def _checked_request(client: httpx.AsyncClient, label: str, method: str, url: str, **kwargs) -> httpx.Response:
    """发起 HTTP 请求并统一包装网络异常与状态码错误（408/429/5xx 标记为可重试临时故障）。"""
    try:
        resp = await client.request(method, url, **kwargs)
    except httpx.TransportError as exc:
        raise ParseError(f'{label}：{exc.__class__.__name__}', transient=True) from exc
    if resp.status_code >= 400:
        is_temp = resp.status_code in (408, 429, 500, 502, 503, 504)
        raise ParseError(f'{label}：HTTP {resp.status_code}', transient=is_temp)
    return resp


async def _stream_file_chunks(path: Path, chunk_size: int = 1024 * 1024) -> AsyncIterator[bytes]:
    """按固定块大小流式读取本地大 PDF 文件，控制并发上传时的内存峰值。"""
    with path.open('rb') as fp:
        while True:
            chunk = fp.read(chunk_size)
            if not chunk:
                break
            yield chunk


def unpack_mineru_zip(zip_bytes: bytes, target: Path) -> Path:
    """保存 `mineru.zip` 并安全解压至 `target/mineru/` 目录（含 Zip Slip 路径穿越防护）。"""
    target.mkdir(parents=True, exist_ok=True)
    zip_path = target / 'mineru.zip'
    unpack_dir = target / 'mineru'
    zip_path.write_bytes(zip_bytes)

    if unpack_dir.exists():
        shutil.rmtree(unpack_dir)
    unpack_dir.mkdir()

    with zipfile.ZipFile(zip_path) as archive:
        resolved_root = unpack_dir.resolve()
        for member in archive.infolist():
            dest_member = (unpack_dir / member.filename).resolve()
            if not dest_member.is_relative_to(resolved_root):
                raise ParseError('MinerU 结果包含非法路径')
        archive.extractall(unpack_dir)
    return unpack_dir


async def fetch_mineru_archive(pdf: Path, target: Path, progress: ProgressCallback) -> bytes:
    """调用 MinerU v4 接口上传 PDF、轮询解析进度并返回结果压缩包原始字节流。"""
    if not settings.mineru_token:
        raise ParseError('MINERU_TOKEN 未配置')
    target.mkdir(parents=True, exist_ok=True)

    base = settings.mineru_api_base.rstrip('/')
    auth = {'Authorization': f'Bearer {settings.mineru_token}'}
    loop = asyncio.get_running_loop()
    timeout = httpx.Timeout(connect=30.0, read=120.0, write=600.0, pool=60.0)

    async with httpx.AsyncClient(timeout=timeout) as client:
        # 1. 申请上传预签名 URL（data_id 使用 PDF 哈希目录名前 64 位以便后台追踪）。
        progress('正在申请解析服务上传地址', 0.02)
        init_resp = await _checked_request(
            client,
            'MinerU 申请上传地址失败',
            'POST',
            f'{base}/file-urls/batch',
            headers=auth,
            json={'files': [{'name': pdf.name, 'data_id': target.name[:64]}], 'model_version': settings.mineru_model_version},
        )
        payload = init_resp.json()
        data = payload.get('data') or {}
        if not data.get('batch_id') or not data.get('file_urls'):
            raise ParseError('MinerU 返回缺少 batch_id 或上传地址：' + str(payload.get('msg') or '')[:200])

        # 2. 上传 PDF 文件（<=10 MiB 直接发送字节流兼容轻量 MockTransport，>10 MiB 启用分块流式上传）。
        progress('正在上传论文 PDF 到解析服务', 0.06)
        file_size = pdf.stat().st_size
        if file_size <= 10 * 1024 * 1024:
            await _checked_request(client, 'MinerU 上传 PDF 失败', 'PUT', data['file_urls'][0], content=pdf.read_bytes())
        else:
            await _checked_request(
                client,
                'MinerU 上传 PDF 失败',
                'PUT',
                data['file_urls'][0],
                content=_stream_file_chunks(pdf),
                headers={'Content-Length': str(file_size)},
            )

        # 3. 轮询解析状态，直到 done、failed 或超过最长等待时间。
        deadline = loop.time() + settings.mineru_timeout_seconds
        extract_info = None
        while loop.time() < deadline:
            await asyncio.sleep(settings.mineru_poll_seconds)
            poll_resp = await _checked_request(
                client,
                'MinerU 查询失败',
                'GET',
                f"{base}/extract-results/batch/{data['batch_id']}",
                headers=auth,
            )
            extract_info = ((poll_resp.json().get('data') or {}).get('extract_result') or [None])[0]
            state = (extract_info or {}).get('state')
            if state == 'done':
                break
            if state == 'failed':
                raise ParseError('MinerU 解析失败：' + str((extract_info or {}).get('err_msg') or 'unknown'))

            # 阶段内部进度映射：排队 10% | 页级解析中 15%~85% | 格式转换 86% | 下载 90% | 本地校准 95%
            ep = (extract_info or {}).get('extract_progress') or {}
            done_pages = int(ep.get('extracted_pages') or 0)
            total_pages = int(ep.get('total_pages') or 0)
            if state == 'running' and total_pages > 0:
                done_pages = min(done_pages, total_pages)
                progress(f'MinerU 正在解析：已完成 {done_pages} / {total_pages} 页', 0.15 + 0.7 * done_pages / total_pages)
            elif state == 'running':
                progress('MinerU 正在解析论文', 0.2)
            elif state == 'converting':
                progress('MinerU 正在转换解析结果', 0.86)
            else:
                progress('论文已上传，等待解析服务排队', 0.1)

        if not extract_info or extract_info.get('state') != 'done' or not extract_info.get('full_zip_url'):
            raise ParseError('MinerU 解析超时', transient=True)

        # 4. 下载解析结果压缩包。
        progress('正在下载解析结果', 0.9)
        zip_resp = await _checked_request(client, 'MinerU 结果下载失败', 'GET', extract_info['full_zip_url'], timeout=300)
        return zip_resp.content
