"""用 httpx.MockTransport 模拟 MinerU、DeepSeek 与论文下载服务，覆盖真实的 HTTP 处理代码。"""
import asyncio
import io
import json
import zipfile

import httpx
import pytest

from app import download, mineru, models
from app.config import settings
from app.download import DownloadError
from app.models import ModelError


REAL_CLIENT = httpx.AsyncClient


def use_transport(monkeypatch, module, handler):
    monkeypatch.setattr(module.httpx, 'AsyncClient', lambda **kw: REAL_CLIENT(transport=httpx.MockTransport(handler), **kw))


def run(coro):
    return asyncio.run(coro)


def test_mineru_full_flow(monkeypatch, tmp_path):
    monkeypatch.setattr(settings, 'mineru_poll_seconds', 0)
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, 'w') as z:
        z.writestr('paper/full.md', '# 标题\n正文')
        z.writestr('paper/x_content_list.json', json.dumps([
            {'type': 'text', 'text': '标题', 'page_idx': 0, 'bbox': [1, 2, 3, 4]},
            {'type': 'image', 'image_caption': ['图 1 结构'], 'page_idx': 1, 'bbox': [5, 5, 1, 1]},
            {'type': 'text', 'text': '   ', 'page_idx': 1},
        ]))
    polls = iter([{'state': 'pending'}, {'state': 'running', 'extract_progress': {'extracted_pages': 1, 'total_pages': 2}},
                  {'state': 'done', 'full_zip_url': 'https://cdn.mineru/x.zip'}])

    def handler(req: httpx.Request):
        if req.url.path.endswith('/file-urls/batch'):
            assert req.headers['authorization'] == 'Bearer test-mineru'
            return httpx.Response(200, json={'data': {'batch_id': 'B1', 'file_urls': ['https://upload.mineru/put']}})
        if req.url.host == 'upload.mineru':
            assert req.method == 'PUT' and req.content.startswith(b'%PDF')
            return httpx.Response(200)
        if '/extract-results/batch/B1' in req.url.path:
            return httpx.Response(200, json={'data': {'extract_result': [next(polls)]}})
        if req.url.host == 'cdn.mineru':
            return httpx.Response(200, content=buf.getvalue())
        return httpx.Response(404)

    use_transport(monkeypatch, mineru, handler)
    pdf = tmp_path / 'source.pdf'
    pdf.write_bytes(b'%PDF-1.7')
    seen = []
    result = run(mineru.parse_pdf(pdf, tmp_path / 'parse', lambda m, f: seen.append((m, f))))
    assert [b['id'] for b in result['blocks']] == ['b1', 'b2']
    assert result['blocks'][0] == {'id': 'b1', 'type': 'text', 'text': '标题', 'page': 1, 'bbox': [1, 2, 3, 4]}
    assert result['blocks'][1]['text'] == '图 1 结构' and result['blocks'][1]['bbox'] is None and result['blocks'][1]['page'] == 2
    assert (tmp_path / 'parse' / 'paper.md').read_text(encoding='utf-8').startswith('# 标题')
    assert mineru.load_cached(tmp_path / 'parse')['blocks'] == result['blocks']
    assert any('已完成 1 / 2 页' in m for m, _ in seen)
    fractions = [f for _, f in seen]
    assert fractions == sorted(fractions)


def test_mineru_failure_is_reported(monkeypatch, tmp_path):
    monkeypatch.setattr(settings, 'mineru_poll_seconds', 0)

    def handler(req):
        if req.url.path.endswith('/file-urls/batch'):
            return httpx.Response(200, json={'data': {'batch_id': 'B', 'file_urls': ['https://u/p']}})
        if req.method == 'PUT':
            return httpx.Response(200)
        return httpx.Response(200, json={'data': {'extract_result': [{'state': 'failed', 'err_msg': 'encrypted pdf'}]}})

    use_transport(monkeypatch, mineru, handler)
    pdf = tmp_path / 'a.pdf'
    pdf.write_bytes(b'%PDF')
    with pytest.raises(mineru.ParseError, match='encrypted pdf'):
        run(mineru.parse_pdf(pdf, tmp_path / 'p', lambda *a: None))


CONFIG = {'selection_id': 'deepseek-flash', 'model': 'deepseek-flash', 'base_url': 'https://api.deepseek.com',
          'context_tokens': 100000, 'output_tokens': 1000}


def test_deepseek_ok_and_truncated(monkeypatch):
    replies = iter([
        {'choices': [{'finish_reason': 'stop', 'message': {'content': '{"a":1}'}}], 'usage': {'prompt_tokens': 3}},
        {'choices': [{'finish_reason': 'length', 'message': {'content': '{"a'}}], 'usage': {'completion_tokens': 1000}},
    ])

    def handler(req):
        body = json.loads(req.content)
        assert body['model'] == 'deepseek-flash' and body['max_tokens'] == 1000 and body['response_format'] == {'type': 'json_object'}
        return httpx.Response(200, json=next(replies))

    use_transport(monkeypatch, models, handler)
    usage = []
    assert run(models.call_model('p', CONFIG, usage.append)) == '{"a":1}' and usage == [{'prompt_tokens': 3}]
    with pytest.raises(ModelError) as e:
        run(models.call_model('p', CONFIG))
    assert e.value.validation and '输出不完整' in str(e.value)


def test_deepseek_rate_limit_is_transient(monkeypatch):
    use_transport(monkeypatch, models, lambda req: httpx.Response(429, text='slow down'))
    with pytest.raises(ModelError) as e:
        run(models.call_model('p', CONFIG))
    assert models.is_transient(e.value)


def test_context_budget_is_enforced():
    with pytest.raises(models.ContextTooLarge):
        models.check_context('字' * 40000, CONFIG)


def test_safe_error_redacts_secrets(monkeypatch):
    monkeypatch.setattr(settings, 'deepseek_api_key', 'sk-secret-123')
    assert 'sk-secret-123' not in models.safe_error(RuntimeError('bad key sk-secret-123; Authorization: Bearer abc.def'))


def test_download_blocks_private_hosts_and_private_redirects(monkeypatch, tmp_path):
    monkeypatch.setattr(settings, 'allow_private_urls', False)
    with pytest.raises(DownloadError, match='内网'):
        run(download.download_pdf('http://127.0.0.1/a.pdf', tmp_path / 'a.pdf'))

    async def fake_check(url):
        if '10.0.0.1' in url:
            raise DownloadError('不允许访问内网或本机地址')

    monkeypatch.setattr(download, 'check_url', fake_check)
    use_transport(monkeypatch, download, lambda req: httpx.Response(302, headers={'location': 'http://10.0.0.1/secret'}))
    with pytest.raises(DownloadError, match='内网'):
        run(download.download_pdf('https://public.example.com/a.pdf', tmp_path / 'b.pdf'))


def test_download_validates_pdf_and_size(monkeypatch, tmp_path):
    async def ok(url):
        return None

    monkeypatch.setattr(download, 'check_url', ok)
    use_transport(monkeypatch, download, lambda req: httpx.Response(200, content=b'<html>login</html>'))
    with pytest.raises(DownloadError, match='不是有效的 PDF'):
        run(download.download_pdf('https://e.com/a.pdf', tmp_path / 'a.pdf'))
    monkeypatch.setattr(settings, 'max_download_bytes', 10)
    use_transport(monkeypatch, download, lambda req: httpx.Response(200, content=b'%PDF-' + b'x' * 100))
    with pytest.raises(DownloadError, match='超过'):
        run(download.download_pdf('https://e.com/a.pdf', tmp_path / 'a.pdf'))
    monkeypatch.setattr(settings, 'max_download_bytes', 1000)
    use_transport(monkeypatch, download, lambda req: httpx.Response(200, content=b'%PDF-1.7 ok'))
    sha = run(download.download_pdf('https://e.com/a.pdf', tmp_path / 'a.pdf'))
    assert len(sha) == 64 and (tmp_path / 'a.pdf').read_bytes() == b'%PDF-1.7 ok'


def test_allowed_hosts(monkeypatch):
    monkeypatch.setattr(settings, 'paper_url_allowed_hosts', 'files.example.com')
    with pytest.raises(DownloadError, match='白名单'):
        run(download.check_url('https://evil.com/a.pdf'))


def test_old_node_database_path_is_ignored(monkeypatch):
    # 原 Node 项目 .env 里的 DATABASE_PATH 指向它自己的库，本服务只认 API_DATABASE_PATH。
    from app.config import Settings
    monkeypatch.setenv('DATABASE_PATH', './data/review.sqlite')
    monkeypatch.delenv('API_DATABASE_PATH', raising=False)
    s = Settings(_env_file=None, data_dir='/tmp/x')
    assert str(s.db_path) == '/tmp/x/api.sqlite3'
    monkeypatch.setenv('API_DATABASE_PATH', '/tmp/y.sqlite3')
    assert str(Settings(_env_file=None).db_path) == '/tmp/y.sqlite3'
