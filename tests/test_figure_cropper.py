"""Step 3b 原版 PDF 原排版整图裁切、体积预算编码与图文穿插提示词测试。"""
from datetime import datetime, timezone

from reportlab.lib.pagesizes import A4
from reportlab.pdfgen import canvas

from app.parsing.block_cleaner import normalize_blocks
from app.parsing.figure_cropper import extract_whole_figures, prepare_block_figure_urls
from app.review.prompts import build_detailed_content, format_prompt_for_audit
from app.review.standards import validate_metadata


def test_whole_figure_merging_cropping_and_interleaved_prompt(tmp_path):
    raw = [
        {'type': 'chart', 'img_path': 'images/a.jpg', 'chart_caption': ['(a) 工况1'], 'bbox': [100, 100, 480, 320], 'page_idx': 0},
        {'type': 'chart', 'img_path': 'images/b.jpg', 'chart_caption': ['(b) 工况2', '图 1-1 两组工况对比'], 'bbox': [520, 100, 900, 320], 'page_idx': 0},
        {'type': 'image', 'img_path': 'images/c.jpg', 'image_caption': ['图 1-2 另一独立图'], 'bbox': [100, 400, 900, 620], 'page_idx': 0},
        {
            'type': 'table',
            'table_caption': ['表 1.1 图像扩增示例'],
            'table_body': '<table><tr><td>类别</td><td>原图</td><td>平移</td><td>旋转</td></tr><tr><td>样本</td><td></td><td></td><td></td></tr></table>',
            'bbox': [100, 660, 900, 820],
            'page_idx': 0,
        },
        {
            'type': 'table',
            'table_caption': ['表 1.2 常规数值表'],
            'table_body': '<table><tr><td>A</td><td>1.0</td></tr></table>',
            'bbox': [100, 840, 900, 920],
            'page_idx': 0,
        },
    ]
    blocks = normalize_blocks(raw)
    assert len(blocks) == 4
    assert blocks[0]['id'] == 'b1' and blocks[0]['bbox'] == [100, 100, 900, 320]
    assert '(a) 工况1' in blocks[0]['text'] and '图 1-1 两组工况对比' in blocks[0]['text']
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
    assert blocks[0].get('figure_path') == 'figures/b1_p1.jpg'
    assert blocks[1].get('figure_path') == 'figures/b2_p1.jpg'
    assert blocks[2].get('figure_path') == 'figures/b3_p1.jpg'
    assert 'figure_path' not in blocks[3]

    urls = prepare_block_figure_urls(blocks, parse_dir, max_images=10, max_total_mb=5.0)
    assert set(urls) == {'b1', 'b2', 'b3'}

    meta = validate_metadata(
        {
            'title': '测试',
            'degree_level': 'master',
            'degree_category': 'academic',
            'discipline_category': '08',
            'major': '力学',
            'completion_month': '2026-06',
        },
        'fig.pdf',
        datetime(2026, 11, 9, tzinfo=timezone.utc),
    )
    content = build_detailed_content(blocks, meta, urls)
    assert isinstance(content, list)
    assert sum(1 for p in content if p.get('type') == 'image_url') == 3
    audit_txt = format_prompt_for_audit(content)
    assert '[ATTACHED_IMAGE: figures/b1_p1.jpg' in audit_txt and 'data:image/jpeg;base64,' not in audit_txt
