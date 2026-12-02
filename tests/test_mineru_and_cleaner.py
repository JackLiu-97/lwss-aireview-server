"""Step 2 MinerU 云端协议客户端与原始文本块清洗规整单元测试。"""
import io
import json
import zipfile

import httpx
import pytest

from app.config import settings
from app.parsing import mineru_client
from app.parsing.block_cleaner import normalize_blocks
from app.parsing.constants import ParseError
from app.parsing.service import load_cached, parse_pdf
from tests.helpers import run_async, use_transport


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
    polls = iter([
        {'state': 'pending'},
        {'state': 'running', 'extract_progress': {'extracted_pages': 1, 'total_pages': 2}},
        {'state': 'done', 'full_zip_url': 'https://cdn.mineru/x.zip'},
    ])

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

    use_transport(monkeypatch, mineru_client, handler)
    pdf = tmp_path / 'source.pdf'
    pdf.write_bytes(b'%PDF-1.7')
    seen = []
    result = run_async(parse_pdf(pdf, tmp_path / 'parse', lambda m, f: seen.append((m, f))))
    assert [b['id'] for b in result['blocks']] == ['b1', 'b2']
    assert result['blocks'][0] == {'id': 'b1', 'type': 'text', 'text': '标题', 'page': 1, 'bbox': [1, 2, 3, 4]}
    assert result['blocks'][1]['text'] == '图 1 结构' and result['blocks'][1]['bbox'] is None and result['blocks'][1]['page'] == 2
    assert (tmp_path / 'parse' / 'paper.md').read_text(encoding='utf-8').startswith('# 标题')
    assert load_cached(tmp_path / 'parse')['blocks'] == result['blocks']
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

    use_transport(monkeypatch, mineru_client, handler)
    pdf = tmp_path / 'a.pdf'
    pdf.write_bytes(b'%PDF')
    with pytest.raises(ParseError, match='encrypted pdf'):
        run_async(parse_pdf(pdf, tmp_path / 'p', lambda *a: None))


def test_normalize_blocks_cleans_headers_codes_tables_and_contiguous_ids():
    raw = [
        {'type': 'header', 'text': '某某大学学位论文', 'page_idx': 0},
        {'type': 'text', 'text': '第一章 绪论', 'text_level': 1, 'page_idx': 0},
        {'type': 'image', 'img_path': 'images/a.jpg', 'image_caption': [], 'page_idx': 0},
        {'type': 'chart', 'img_path': 'images/b.jpg', 'chart_caption': [], 'page_idx': 0},
        {'type': 'page_number', 'text': '1', 'page_idx': 0},
        {
            'type': 'code',
            'code_caption': ['算法 1 核心伪码'],
            'code_body': '<div class="mineru-algorithm">\n1: x = 1\n</div>',
            'page_idx': 1,
        },
        {
            'type': 'table',
            'table_caption': ['表 2.1 回归结果'],
            'table_body': (
                '<table><tr><td>变量</td><td>(1)</td><td>(2)</td><td>(3)</td><td>(4)</td></tr>'
                '<tr><td>样本量</td><td></td><td></td><td>2,631</td><td></td></tr></table>'
            ),
            'page_idx': 1,
        },
        {'type': 'header', 'text': '页眉', 'page_idx': 2},
        {'type': 'page_number', 'text': '3', 'page_idx': 2},
        {
            'type': 'table',
            'table_caption': [],
            'table_body': '<table><tr><td>R2</td><td>0.1</td><td>0.2</td><td>0.3</td><td>0.4</td></tr></table>',
            'page_idx': 2,
        },
        {
            'type': 'table',
            'table_caption': ['表 2.2 图像对比'],
            'table_body': (
                '<table><tr><td>类别</td><td>原图</td><td>平移</td><td>旋转</td><td>缩放</td></tr>'
                '<tr><td>样本A</td><td></td><td></td><td></td><td></td></tr></table>'
            ),
            'page_idx': 3,
        },
    ]
    blocks = normalize_blocks(raw)
    assert [b['id'] for b in blocks] == ['b1', 'b2', 'b3', 'b4', 'b5']
    assert blocks[0]['text'] == '# 第一章 绪论'
    assert '包含 2 张图片/图表' in blocks[1]['text']
    assert '算法 1 核心伪码' in blocks[2]['text'] and '1: x = 1' in blocks[2]['text'] and '<div' not in blocks[2]['text']
    assert '<td colspan="4">2,631</td>' in blocks[3]['text']
    assert '<td>R2</td>' in blocks[3]['text']
    assert '表 2.1 回归结果' in blocks[3]['text']
    assert '可能为内嵌图片' in blocks[4]['text']


def test_single_column_vertical_inversion_is_reordered():
    raw = [
        {'type': 'chart', 'img_path': 'images/f2.jpg', 'chart_caption': ['图 1-2 下方分布图'], 'bbox': [213, 548, 779, 848], 'page_idx': 0},
        {'type': 'chart', 'img_path': 'images/f1.jpg', 'chart_caption': ['图 1-1 上方过程图'], 'bbox': [260, 101, 727, 348], 'page_idx': 0},
        {'type': 'text', 'text': '由上图可知变化规律明显，下图展示了空间分布。', 'bbox': [144, 417, 852, 531], 'page_idx': 0},
    ]
    ordered = normalize_blocks(raw)
    assert [b['text'][:5] for b in ordered] == ['图 1-1', '由上图可知', '图 1-2']
