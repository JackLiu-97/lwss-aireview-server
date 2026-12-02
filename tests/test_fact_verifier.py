"""Step 5 出报告前原 PDF 整页截图事实核验 Agent 单元测试。"""
import json

from reportlab.lib.pagesizes import A4
from reportlab.pdfgen import canvas

from app.config import settings
from app.reporting.pdf_report import FONT
from app.review import fact_verifier
from app.review.validator import validate_detailed
from tests.helpers import METADATA, detailed_raw, run_async


def test_verifier_drops_false_major_recomputes_recommendation_and_fails_open(monkeypatch, tmp_path):
    monkeypatch.setattr(settings, 'deepseek_api_key', 'k-test')
    monkeypatch.setattr(settings, 'deepseek_base_url', 'https://api.deepseek.com')
    monkeypatch.setattr(settings, 'deepseek_flash_model', 'deepseek-flash')

    pdf_path = tmp_path / 'paper.pdf'
    c = canvas.Canvas(str(pdf_path), pagesize=A4)
    c.setFont(FONT, 11)
    c.drawString(50, 750, '图 1-1 系统总体架构图（位于页面上方）')
    c.drawString(50, 350, '图 1-2 模块交互流程图（位于页面下方）')
    c.showPage()
    c.setFont(FONT, 11)
    c.drawString(50, 750, '第 2 页：原稿确实写错为“控制变亮”。')
    c.showPage()
    c.save()

    blocks = [
        {'id': 'b1', 'type': 'text', 'page': 1, 'bbox': [50, 100, 800, 200], 'text': '图 1-2 与图 1-1 顺序展示'},
        {'id': 'b2', 'type': 'text', 'page': 2, 'bbox': [50, 100, 800, 200], 'text': '采用控制变亮法完成对比实验'},
    ]
    raw = detailed_raw(['b1', 'b2'])
    raw['dimensions'][5]['issues'] = [
        {
            'criterion_code': 'd6c1',
            'title': '图 1-2 出现在图 1-1 之前',
            'severity': 'major',
            'detail': '第 1 页图 1-2 排在图 1-1 前面，顺序颠倒。',
            'evidence_ids': ['b1'],
            'evidence_status': 'located',
            'suggestion': '调整顺序',
        },
        {
            'criterion_code': 'd6c2',
            'title': '存在错别字“控制变亮”',
            'severity': 'minor',
            'detail': '第 2 页将“控制变量”误写为“控制变亮”。',
            'evidence_ids': ['b2'],
            'evidence_status': 'located',
            'suggestion': '改为控制变量',
        },
        {
            'criterion_code': 'd6c3',
            'title': '排版清晰',
            'severity': 'positive',
            'detail': '结构清楚。',
            'evidence_ids': ['b1'],
            'evidence_status': 'located',
            'suggestion': '保持',
        },
    ]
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
        if '图 1-2 出现在图 1-1 之前' in text_joined:
            return json.dumps({
                'verdict': 'drop',
                'factual_error': True,
                'reason': '原 PDF 第 1 页截图显示图 1-1 在上方、图 1-2 在下方，顺序正常。',
            }, ensure_ascii=False)
        return json.dumps({
            'verdict': 'keep',
            'factual_error': False,
            'reason': '原 PDF 第 2 页确实印有“控制变亮”。',
        }, ensure_ascii=False)

    monkeypatch.setattr(fact_verifier, 'call_model', fake_verify_call)
    usage_hits = []
    updated, report = run_async(fact_verifier.verify_detailed_issues(
        detailed, pdf_path, METADATA, on_usage=lambda u: usage_hits.append(u),
    ))
    assert len(calls) == 2 and len(usage_hits) == 2
    assert report['checked_count'] == 2 and report['dropped_count'] == 1 and report['kept_count'] == 1
    assert report['dropped_issues'][0]['title'] == '图 1-2 出现在图 1-1 之前'
    remaining_titles = [i['title'] for i in updated['reviews'][5]['issues']]
    assert remaining_titles == ['存在错别字“控制变亮”', '排版清晰']
    assert updated['recommendation'] == '修改后答辩'

    # Fail-open 验证：核验调用报错时自动保留，不中断主任务
    async def broken_call(*args, **kwargs):
        raise RuntimeError('network down')

    monkeypatch.setattr(fact_verifier, 'call_model', broken_call)
    fallback_res, fallback_rep = run_async(fact_verifier.verify_detailed_issues(detailed, pdf_path, METADATA))
    assert fallback_rep['dropped_count'] == 0 and fallback_rep['kept_count'] == 2
    assert len(fallback_res['reviews'][5]['issues']) == 3
