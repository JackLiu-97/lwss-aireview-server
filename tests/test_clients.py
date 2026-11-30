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


def test_normalize_blocks_cleans_headers_codes_tables_and_contiguous_ids():
    raw = [
        {'type': 'header', 'text': '某某大学博士学位论文', 'page_idx': 0},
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
            'table_caption': ['表 3.4 回归结果'],
            'table_body': (
                '<table><tr><td>变量</td><td>(1)</td><td>(2)</td><td>(3)</td><td>(4)</td></tr>'
                '<tr><td>Observations</td><td></td><td></td><td>2,631</td><td></td></tr></table>'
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
            'table_caption': ['表 3.3 扩增效果'],
            'table_body': '<table><tr><td>模态</td><td>原始</td><td>平移</td><td>旋转</td><td>缩放</td></tr>'
                          '<tr><td>声学</td><td></td><td></td><td></td><td></td></tr></table>',
            'page_idx': 3,
        },
    ]
    blocks = mineru.normalize_blocks(raw)
    # 编号必须连续无空洞，且页眉/页码已过滤。
    assert [b['id'] for b in blocks] == ['b1', 'b2', 'b3', 'b4', 'b5']
    assert blocks[0]['text'] == '# 第一章 绪论'
    assert '包含 2 张图片/图表' in blocks[1]['text']
    assert '算法 1 核心伪码' in blocks[2]['text'] and '1: x = 1' in blocks[2]['text'] and '<div' not in blocks[2]['text']
    # 跨页续表已合并，且居中单值已转为 colspan="4"。
    assert '<td colspan="4">2,631</td>' in blocks[3]['text']
    assert '<td>R2</td>' in blocks[3]['text']
    assert '表 3.4 回归结果' in blocks[3]['text']
    # 全空数据行（图片表格）附加了说明。
    assert '可能为内嵌图片' in blocks[4]['text']


def test_pdf_repair_restores_dropped_refs_values_greek_and_keeps_real_typos(tmp_path):
    from reportlab.lib.pagesizes import A4
    from reportlab.pdfgen import canvas
    from app.pdf_repair import repair_blocks_with_pdf
    from app.reports import FONT

    pdf_path = tmp_path / 'sample.pdf'
    c = canvas.Canvas(str(pdf_path), pagesize=A4)
    c.setFont(FONT, 11)
    y = 780
    for line in [
        '本研究综合采用多源遥感及专题地理资料（表 2-1）。区域分析如下。',
        '图 1-7 展示了国内外常见的两种三角闸门驱动方式。',
        '该砂质土坝模型渗流量最大可达 1.85 ml/min，下游流土左侧滑移量约为 8 cm，需加固。',
        '其中 5# 和 6# 裂缝均被检出，实际原稿此处留空：真实为空 。',
        '图 4-7 试样尺度灌浆模型',
        '临界状态参数 ξ = 0.7',
        '集团归母营运利润为 1,179.89 亿元，但另处原稿真写错为 2.345.67 亿元。',
    ]:
        c.drawString(50, y, line)
        y -= 28
    c.showPage()
    c.save()

    blocks = [
        {'id': 'b1', 'type': 'text', 'page': 1, 'bbox': None,
         'text': '本研究综合采用多源遥感及专题地理资料（表 ）。区域分析如下。'},
        {'id': 'b2', 'type': 'text', 'page': 1, 'bbox': None,
         'text': '图 展示了国内外常见的两种三角闸门驱动方式。'},
        {'id': 'b3', 'type': 'text', 'page': 1, 'bbox': None,
         'text': '该砂质土坝模型渗流量最大可达 ，下游流土左侧滑移量约为cm，需加固。'},
        {'id': 'b4', 'type': 'text', 'page': 1, 'bbox': None,
         'text': '其中 和 裂缝均被检出，实际原稿此处留空：真实为空 。'},
        {'id': 'b5', 'type': 'image', 'page': 1, 'bbox': None,
         'text': '图 试样尺度灌浆模型'},
        {'id': 'b6', 'type': 'table', 'page': 1, 'bbox': None,
         'text': '<table><tr><td> $\\zeta = 0.7$ </td></tr></table>'},
        {'id': 'b7', 'type': 'text', 'page': 1, 'bbox': None,
         'text': '集团归母营运利润为 1.179.89 亿元，但另处原稿真写错为 2.345.67 亿元。'},
    ]
    repaired, logs = repair_blocks_with_pdf(blocks, pdf_path)
    assert '（表 2-1）' in repaired[0]['text']
    assert repaired[1]['text'].startswith('图 1-7 展示了')
    assert '1.85 ml/min' in repaired[2]['text'] and '约为 8 cm' in repaired[2]['text']
    assert '5# 和 6#' in repaired[3]['text'] and '真实为空 。' in repaired[3]['text']
    assert repaired[4]['text'] == '图 4-7 试样尺度灌浆模型'
    assert '\\xi = 0.7' in repaired[5]['text'] and '\\zeta' not in repaired[5]['text']
    assert '1,179.89' in repaired[6]['text'] and '2.345.67' in repaired[6]['text']
    assert len(logs) >= 7


def test_pdf_repair_diff_handles_general_gaps_acronyms_formulas_and_guardrails(tmp_path):
    from reportlab.lib.pagesizes import A4
    from reportlab.pdfgen import canvas
    from app.pdf_repair import repair_blocks_with_pdf
    from app.reports import FONT

    pdf_path = tmp_path / 'diff_sample.pdf'
    c = canvas.Canvas(str(pdf_path), pagesize=A4)
    c.setFont(FONT, 11)
    y = 780
    for line in [
        '根据式（3-11）可知，本实验共 10 组工况，采集样本总量为 12960 张。',
        '当含盐量由 0% 增加至 2% 时，分形维数 Ds 由 1.25 增至 1.84。',
        '本文采用 ECMWF 再分析气象数据驱动模型，该方法已被广泛应用1，并在工程中推广。',
        '32',
        '从表 6.2 可以看出，模型在验证集上具有较高稳定性。',
    ]:
        c.drawString(50, y, line)
        y -= 28
    c.showPage()
    c.save()

    blocks = [
        {'id': 'b1', 'type': 'text', 'page': 1, 'bbox': None,
         'text': '根据式（ ）可知，本实验共 组工况，采集样本总量为 张。'},
        {'id': 'b2', 'type': 'text', 'page': 1, 'bbox': None,
         'text': '当含盐量由 增加至 时，分形维数 $D_s$ 由 增至 。'},
        {'id': 'b3', 'type': 'text', 'page': 1, 'bbox': None,
         'text': '本文采用 ECMWE 再分析气象数据驱动模型，该方法已被广泛应用，并在工程中推广。'},
        {'id': 'b4', 'type': 'text', 'page': 1, 'bbox': None,
         'text': '从可以看出，模型在验证集上具有较高稳定性。'},
        {'id': 'b5', 'type': 'table', 'page': 1, 'bbox': None,
         'text': '<table><tr><td>ECMWE</td></tr></table>'},
    ]
    repaired, _ = repair_blocks_with_pdf(blocks, pdf_path)
    assert repaired[0]['text'] == '根据式（3-11）可知，本实验共 10 组工况，采集样本总量为 12960 张。'
    # 行内 LaTeX $D_s$ 保持完整，且其前后被吞掉的 4 处数值全部恢复。
    assert '$D_s$' in repaired[1]['text']
    assert '由 0% 增加至 2% 时' in repaired[1]['text'] and '由 1.25 增至 1.84。' in repaired[1]['text']
    # 大写缩写 OCR 错字修正，同时不把无空格上标脚注数字“1”注入“广泛应用，”。
    assert 'ECMWF' in repaired[2]['text'] and 'ECMWE' not in repaired[2]['text']
    assert '广泛应用，并在' in repaired[2]['text']
    assert '从表 6.2 可以看出' in repaired[3]['text']
    assert '<td>ECMWF</td>' in repaired[4]['text']


def test_models_multimodal_images_and_pdf_render(monkeypatch, tmp_path):
    from reportlab.lib.pagesizes import A4
    from reportlab.pdfgen import canvas

    monkeypatch.setattr(settings, 'deepseek_api_key', 'k-test')
    monkeypatch.setattr(settings, 'deepseek_base_url', 'https://api.deepseek.com')
    monkeypatch.setattr(settings, 'deepseek_flash_model', 'deepseek-flash')
    monkeypatch.setattr(settings, 'deepseek_pro_model', 'deepseek-v4-pro')

    # 生成 1 页测试 PDF 并验证渲染为合法 PNG 字节流。
    pdf_path = tmp_path / 'one.pdf'
    c = canvas.Canvas(str(pdf_path), pagesize=A4)
    c.drawString(72, 720, 'Hello Vision')
    c.showPage()
    c.save()
    png_bytes = models.render_pdf_page_png(pdf_path, 1, dpi=72)
    assert png_bytes.startswith(b'\x89PNG\r\n\x1a\n')

    # 校验 build_user_content：无图保持纯字符串；有图输出标准 OpenAI image_url 数组。
    assert models.build_user_content('纯文本') == '纯文本'
    parts = models.build_user_content(
        '请看图',
        [{'image': png_bytes, 'caption': '第1页截图', 'detail': 'low'}, 'https://example.com/chart.png'],
    )
    assert isinstance(parts, list) and parts[0] == {'type': 'text', 'text': '请看图'}
    assert parts[1] == {'type': 'text', 'text': '第1页截图'}
    assert parts[2]['type'] == 'image_url' and parts[2]['image_url']['url'].startswith('data:image/png;base64,')
    assert parts[2]['image_url']['detail'] == 'low'
    assert parts[3] == {'type': 'image_url', 'image_url': {'url': 'https://example.com/chart.png'}}

    # deepseek-flash 支持传图且 json_mode=False 时不下发 response_format。
    captured = {}

    def handler(req):
        captured['body'] = json.loads(req.content)
        return httpx.Response(200, json={
            'choices': [{'finish_reason': 'stop', 'message': {'content': '图里是测试文字'}}],
            'usage': {'prompt_tokens': 120, 'completion_tokens': 15},
        })

    use_transport(monkeypatch, models, handler)
    out = run(models.describe_images('描述此图', [png_bytes], image_detail='high'))
    assert out == '图里是测试文字'
    assert captured['body']['model'] == 'deepseek-flash'
    assert 'response_format' not in captured['body']
    msg_content = captured['body']['messages'][0]['content']
    assert isinstance(msg_content, list) and msg_content[1]['type'] == 'image_url'
    assert msg_content[1]['image_url']['detail'] == 'high'

    # deepseek-v4-pro 不支持传图，应直接拒绝。
    pro_cfg = models.model_config('deepseek-v4-pro')
    with pytest.raises(models.ModelError, match='不支持图片输入'):
        run(models.call_model('请看图', pro_cfg, images=[png_bytes], json_mode=False))


def test_whole_figure_merging_cropping_and_interleaved_prompt(tmp_path):
    from reportlab.lib.pagesizes import A4
    from reportlab.pdfgen import canvas
    from app.figures import extract_whole_figures, prepare_block_figure_urls
    from app.prompts import build_detailed_content, format_prompt_for_audit
    from app.standards import validate_metadata
    from datetime import datetime, timezone

    raw = [
        {'type': 'chart', 'img_path': 'images/a.jpg', 'chart_caption': ['(a) 工况1'], 'bbox': [100, 100, 480, 320], 'page_idx': 0},
        {'type': 'chart', 'img_path': 'images/b.jpg', 'chart_caption': ['(b) 工况2', '图 3-1 两组工况对比'], 'bbox': [520, 100, 900, 320], 'page_idx': 0},
        {'type': 'image', 'img_path': 'images/c.jpg', 'image_caption': ['图 3-2 另一独立图'], 'bbox': [100, 400, 900, 620], 'page_idx': 0},
        {'type': 'table', 'table_caption': ['表 3.3 图片扩增'], 'table_body': '<table><tr><td>模态</td><td>原始</td><td>平移</td><td>旋转</td></tr><tr><td>声学</td><td></td><td></td><td></td></tr></table>', 'bbox': [100, 660, 900, 820], 'page_idx': 0},
        {'type': 'table', 'table_caption': ['表 3.4 普通数字表'], 'table_body': '<table><tr><td>A</td><td>1.0</td></tr></table>', 'bbox': [100, 840, 900, 920], 'page_idx': 0},
    ]
    blocks = mineru.normalize_blocks(raw)
    # 两个子图应合并为 b1（并集 bbox），独立图 3-2 保持为 b2，两张表为 b3/b4。
    assert len(blocks) == 4
    assert blocks[0]['id'] == 'b1' and blocks[0]['bbox'] == [100, 100, 900, 320]
    assert '(a) 工况1' in blocks[0]['text'] and '图 3-1 两组工况对比' in blocks[0]['text']
    assert blocks[1]['id'] == 'b2' and blocks[1]['bbox'] == [100, 400, 900, 620]

    pdf_path = tmp_path / 'fig.pdf'
    c = canvas.Canvas(str(pdf_path), pagesize=A4)
    c.rect(60, 500, 470, 220)
    c.rect(60, 260, 470, 180)
    c.rect(60, 120, 470, 110)
    c.showPage()
    c.save()

    parse_dir = tmp_path / 'parse'
    parse_dir.mkdir()
    blocks = extract_whole_figures(blocks, pdf_path, parse_dir, dpi=72)
    # b1（合并图）、b2（独立图）、b3（空单元格图片表）均应生成整图，b4（普通完整表）不截。
    assert blocks[0].get('figure_path') == 'figures/b1_p1.jpg'
    assert blocks[1].get('figure_path') == 'figures/b2_p1.jpg'
    assert blocks[2].get('figure_path') == 'figures/b3_p1.jpg'
    assert 'figure_path' not in blocks[3]

    urls = prepare_block_figure_urls(blocks, parse_dir, max_images=10, max_total_mb=5.0)
    assert set(urls) == {'b1', 'b2', 'b3'}
    meta = validate_metadata(
        {'title': '测试', 'degree_level': 'master', 'degree_category': 'academic',
         'discipline_category': '08', 'major': '力学', 'completion_month': '2026-06'},
        'fig.pdf', datetime(2026, 11, 9, tzinfo=timezone.utc),
    )
    content = build_detailed_content(blocks, meta, urls)
    assert isinstance(content, list)
    assert sum(1 for p in content if p.get('type') == 'image_url') == 3
    audit_txt = format_prompt_for_audit(content)
    assert '[ATTACHED_IMAGE: figures/b1_p1.jpg' in audit_txt and 'data:image/jpeg;base64,' not in audit_txt


def test_single_column_order_repair_and_cross_page_diff_guards(tmp_path):
    from reportlab.lib.pagesizes import A4
    from reportlab.pdfgen import canvas
    from app.pdf_repair import repair_blocks_with_pdf
    from app.reports import FONT

    # 1) 单栏页内上下坐标明显颠倒（图 4-6 在底却排在图 4-5 前面）应按从上到下校正顺序。
    raw = [
        {'type': 'chart', 'img_path': 'images/f6.jpg', 'chart_caption': ['图 4-6 运移过程'], 'bbox': [213, 548, 779, 848], 'page_idx': 0},
        {'type': 'chart', 'img_path': 'images/f5.jpg', 'chart_caption': ['图 4-5 压力分布'], 'bbox': [260, 101, 727, 348], 'page_idx': 0},
        {'type': 'text', 'text': '由上图可知，压力从入口到出口不断减小，下图 4-6 展示了运移过程。', 'bbox': [144, 417, 852, 531], 'page_idx': 0},
    ]
    ordered = mineru.normalize_blocks(raw)
    assert [b['text'][:5] for b in ordered] == ['图 4-5', '由上图可知', '图 4-6']

    # 2) 跨页段落：前半截在 p1 丢了段首“（4）”，后半截在 p2 更长且 p2 顶部含孤立页码“52”；
    #    应成功补回 p1 的“（4）”，且绝不把 p2 孤立页码“52”的尾巴“2”拼进“图 3-15”。
    pdf_path = tmp_path / 'cross_page.pdf'
    c = canvas.Canvas(str(pdf_path), pagesize=A4)
    c.setFont(FONT, 11)
    c.drawString(50, 760, '（3）前文已完成正向水头启门过程分析并得出明确结论。')
    c.drawString(50, 730, '（4）非恒定流动水闭门水流作用力矩的主要影响因素包括水头方向。')
    c.drawString(50, 700, '相比之下，降水与太阳辐射的空间变化更具区域集聚特征。从图 3-15')
    c.showPage()
    c.setFont(FONT, 11)
    c.drawString(50, 780, '52')
    c.drawString(50, 750, '的空间分布来看，生长季降水正斜率覆盖面积比例显著增加，并在多流域表现出明显差异。')
    c.drawString(50, 720, '此外在后续验证阶段中，闸室流速与淹没水深共同决定了力矩峰值演化规律，')
    c.drawString(50, 690, '且不同开度下动水闭门力矩峰值呈现清晰的非线性变化趋势，可用于工程校核。')
    c.showPage()
    c.save()

    blocks = [
        {'id': 'b1', 'type': 'text', 'page': 1, 'bbox': None,
         'text': '（ ）非恒定流动水闭门水流作用力矩的主要影响因素包括水头方向。此外在后续验证阶段中，闸室流速与淹没水深共同决定了力矩峰值演化规律，且不同开度下动水闭门力矩峰值呈现清晰的非线性变化趋势，可用于工程校核。'},
        {'id': 'b2', 'type': 'text', 'page': 1, 'bbox': None,
         'text': '相比之下，降水与太阳辐射的空间变化更具区域集聚特征。从图 3-15 的空间分布来看，生长季降水正斜率覆盖面积比例显著增加，并在多流域表现出明显差异。'},
    ]
    repaired, _ = repair_blocks_with_pdf(blocks, pdf_path)
    assert repaired[0]['text'].startswith('（4）非恒定流动水闭门')
    assert '图 3-15 ' in repaired[1]['text'] and '图 3-152' not in repaired[1]['text']


def test_verifier_drops_false_major_recomputes_recommendation_and_fails_open(monkeypatch, tmp_path):
    from reportlab.lib.pagesizes import A4
    from reportlab.pdfgen import canvas
    from app import verifier
    from app.reports import FONT
    from app.validation import validate_detailed
    from tests.helpers import METADATA, detailed_raw

    monkeypatch.setattr(settings, 'deepseek_api_key', 'k-test')
    monkeypatch.setattr(settings, 'deepseek_base_url', 'https://api.deepseek.com')
    monkeypatch.setattr(settings, 'deepseek_flash_model', 'deepseek-flash')

    pdf_path = tmp_path / 'paper.pdf'
    c = canvas.Canvas(str(pdf_path), pagesize=A4)
    c.setFont(FONT, 11)
    c.drawString(50, 750, '图 4-5 压力分布特征（位于页面上方）')
    c.drawString(50, 350, '图 4-6 微生物运移过程（位于页面下方）')
    c.showPage()
    c.setFont(FONT, 11)
    c.drawString(50, 750, '第 2 页：原稿确实写错为“爱他变量”。')
    c.showPage()
    c.save()

    blocks = [
        {'id': 'b1', 'type': 'text', 'page': 1, 'bbox': [50, 100, 800, 200], 'text': '图 4-6 与图 4-5 顺序展示'},
        {'id': 'b2', 'type': 'text', 'page': 2, 'bbox': [50, 100, 800, 200], 'text': '与气温、风速等爱他变量不同'},
    ]
    raw = detailed_raw(['b1', 'b2'])
    # 构造 1 条误判 major（定位 p1）+ 1 条真实 minor（定位 p2）+ 1 条 positive（不核验）。
    raw['dimensions'][5]['issues'] = [
        {
            'criterion_code': 'd6c1', 'title': '图 4-6 出现在图 4-5 之前', 'severity': 'major',
            'detail': '第 1 页图 4-6 排在图 4-5 前面，顺序颠倒。',
            'evidence_ids': ['b1'], 'evidence_status': 'located', 'suggestion': '调整顺序',
        },
        {
            'criterion_code': 'd6c2', 'title': '存在错别字“爱他变量”', 'severity': 'minor',
            'detail': '第 2 页将“其他变量”误写为“爱他变量”。',
            'evidence_ids': ['b2'], 'evidence_status': 'located', 'suggestion': '改为其他变量',
        },
        {
            'criterion_code': 'd6c3', 'title': '排版清晰', 'severity': 'positive',
            'detail': '结构清楚。',
            'evidence_ids': ['b1'], 'evidence_status': 'located', 'suggestion': '保持',
        },
    ]
    # 清除其他维度的默认 minor，便于观察 major 被丢弃后答辩建议自动放宽。
    for dim in raw['dimensions'][:5]:
        dim['issues'] = []

    detailed = validate_detailed(raw, blocks, METADATA, 't-ver')
    assert detailed['recommendation'] == '较大修改后重新评审'

    calls = []

    async def fake_verify_call(content, cfg, on_usage=None, json_mode=True):
        assert isinstance(content, list) and any(p.get('type') == 'image_url' for p in content)
        assert cfg['supports_vision'] is True
        text_joined = '\n'.join(p['text'] for p in content if p.get('type') == 'text')
        calls.append(text_joined)
        if on_usage:
            on_usage({'prompt_tokens': 300, 'completion_tokens': 40})
        if '图 4-6 出现在图 4-5 之前' in text_joined:
            return json.dumps({'verdict': 'drop', 'factual_error': True, 'reason': '原 PDF 第 1 页截图显示图 4-5 在上方、图 4-6 在下方，顺序正常。'}, ensure_ascii=False)
        return json.dumps({'verdict': 'keep', 'factual_error': False, 'reason': '原 PDF 第 2 页确实印有“爱他变量”。'}, ensure_ascii=False)

    monkeypatch.setattr(verifier, 'call_model', fake_verify_call)
    usage_hits = []
    updated, report = run(verifier.verify_detailed_issues(
        detailed, pdf_path, METADATA, on_usage=lambda u: usage_hits.append(u),
    ))
    # 只核验 2 条负面意见，跳过 positive。
    assert len(calls) == 2 and len(usage_hits) == 2
    assert report['checked_count'] == 2 and report['dropped_count'] == 1 and report['kept_count'] == 1
    assert report['dropped_issues'][0]['title'] == '图 4-6 出现在图 4-5 之前'
    # 误判 major 已被丢弃，仅剩 1 条 minor + 1 条 positive，且答辩建议自动从“较大修改后重新评审”更新为“修改后答辩”。
    remaining_titles = [i['title'] for i in updated['reviews'][5]['issues']]
    assert remaining_titles == ['存在错别字“爱他变量”', '排版清晰']
    assert updated['recommendation'] == '修改后答辩'

    # Fail-open 测试：核验调用抛错时不崩任务、默认保留原意见。
    async def broken_call(*args, **kwargs):
        raise RuntimeError('network down')

    monkeypatch.setattr(verifier, 'call_model', broken_call)
    fallback_res, fallback_rep = run(verifier.verify_detailed_issues(detailed, pdf_path, METADATA))
    assert fallback_rep['dropped_count'] == 0 and fallback_rep['kept_count'] == 2
    assert len(fallback_res['reviews'][5]['issues']) == 3






