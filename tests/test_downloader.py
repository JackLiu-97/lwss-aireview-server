"""Step 1 论文安全下载器与基础配置隔离单元测试。"""
import httpx
import pytest

from app.config import Settings, settings
from app.parsing import downloader
from app.parsing.downloader import DownloadError
from tests.helpers import run_async, use_transport


def test_download_blocks_private_hosts_and_private_redirects(monkeypatch, tmp_path):
    monkeypatch.setattr(settings, 'allow_private_urls', False)
    with pytest.raises(DownloadError, match='内网'):
        run_async(downloader.download_pdf('http://127.0.0.1/a.pdf', tmp_path / 'a.pdf'))

    async def fake_check(url):
        if '10.0.0.1' in url:
            raise DownloadError('不允许访问内网或本机地址')

    monkeypatch.setattr(downloader, 'check_url', fake_check)
    use_transport(monkeypatch, downloader, lambda req: httpx.Response(302, headers={'location': 'http://10.0.0.1/secret'}))
    with pytest.raises(DownloadError, match='内网'):
        run_async(downloader.download_pdf('https://public.example.com/a.pdf', tmp_path / 'b.pdf'))


def test_download_validates_pdf_and_size(monkeypatch, tmp_path):
    async def ok(url):
        return None

    monkeypatch.setattr(downloader, 'check_url', ok)
    use_transport(monkeypatch, downloader, lambda req: httpx.Response(200, content=b'<html>login</html>'))
    with pytest.raises(DownloadError, match='不是有效的 PDF'):
        run_async(downloader.download_pdf('https://e.com/a.pdf', tmp_path / 'a.pdf'))

    monkeypatch.setattr(settings, 'max_download_bytes', 10)
    use_transport(monkeypatch, downloader, lambda req: httpx.Response(200, content=b'%PDF-' + b'x' * 100))
    with pytest.raises(DownloadError, match='超过'):
        run_async(downloader.download_pdf('https://e.com/a.pdf', tmp_path / 'a.pdf'))

    monkeypatch.setattr(settings, 'max_download_bytes', 1000)
    use_transport(monkeypatch, downloader, lambda req: httpx.Response(200, content=b'%PDF-1.7 ok'))
    sha = run_async(downloader.download_pdf('https://e.com/a.pdf', tmp_path / 'a.pdf'))
    assert len(sha) == 64 and (tmp_path / 'a.pdf').read_bytes() == b'%PDF-1.7 ok'


def test_allowed_hosts(monkeypatch):
    monkeypatch.setattr(settings, 'paper_url_allowed_hosts', 'files.example.com')
    with pytest.raises(DownloadError, match='白名单'):
        run_async(downloader.check_url('https://evil.com/a.pdf'))


def test_old_node_database_path_is_ignored(monkeypatch):
    monkeypatch.setenv('DATABASE_PATH', './data/review.sqlite')
    monkeypatch.delenv('API_DATABASE_PATH', raising=False)
    s = Settings(_env_file=None, data_dir='/tmp/x')
    assert str(s.db_path) == '/tmp/x/api.sqlite3'
    monkeypatch.setenv('API_DATABASE_PATH', '/tmp/y.sqlite3')
    assert str(Settings(_env_file=None).db_path) == '/tmp/y.sqlite3'
