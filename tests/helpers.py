"""测试公共夹具与辅助构造方法。"""
import asyncio
import httpx

from app.review.standards import COMPLIANCE_CHECKS, DIMENSIONS, STANDARD, validate_metadata

REAL_ASYNC_CLIENT = httpx.AsyncClient


def use_transport(monkeypatch, module, handler) -> None:
    """将目标模块内的 `httpx.AsyncClient` 替换为内存 `MockTransport`，不发起真实网络请求。"""
    monkeypatch.setattr(
        module.httpx,
        'AsyncClient',
        lambda **kw: REAL_ASYNC_CLIENT(transport=httpx.MockTransport(handler), **kw),
    )


def run_async(coro):
    """在同步测试函数中运行单个协程并返回结果。"""
    return asyncio.run(coro)


def detailed_raw(block_ids, scores=None, severity='minor'):
    """构造一份合法完整的六维度模型原始 JSON 输出。"""
    scores = scores or [80] * 6
    dims = []
    for i, name in enumerate(DIMENSIONS):
        codes = [c['code'] for c in STANDARD['rubric'][i]['criteria']]
        dims.append({
            'dimension': name,
            'summary': f'{name}总结',
            'assessment_status': 'assessed',
            'criteria': [
                {'code': c, 'score': scores[i], 'reason': '理由', 'evidence_ids': [block_ids[0]]}
                for c in codes
            ],
            'issues': [{
                'criterion_code': codes[0],
                'title': '问题',
                'severity': severity,
                'detail': '详细',
                'evidence_ids': [block_ids[0]],
                'evidence_quotes': ['本文研究了某问题'],
                'evidence_status': 'located',
                'suggestion': '建议',
            }],
        })
    compliance = [{'code': c['code'], 'status': 'pass', 'finding': '未发现问题', 'evidence_ids': []} for c in COMPLIANCE_CHECKS]
    return {'dimensions': dims, 'compliance': compliance}


def synthesis_raw(detailed):
    """构造一份覆盖全部非 positive 意见的综合评议原始 JSON 输出。"""
    ids = [i['id'] for r in detailed['reviews'] for i in r['issues'] if i['severity'] != 'positive']
    return {
        'overall_summary': '综合',
        'strengths': ['优点'],
        'limitations': ['局限'],
        'revision_plan': [{'title': '修改', 'priority': 'medium', 'action': '行动', 'issue_ids': ids}] if ids else [],
        'recommendation': detailed['recommendation'],
        'recommendation_reason': '原因',
    }


METADATA = validate_metadata({
    'title': '测试论文',
    'degree_level': 'master',
    'degree_category': 'professional',
    'discipline_category': '08',
    'major': '电子信息',
    'completion_month': '2026-06',
})

BLOCKS = [
    {'id': 'b1', 'type': 'text', 'text': '摘要：本文研究了某问题，并提出方法。', 'page': 1, 'bbox': None},
    {'id': 'b2', 'type': 'text', 'text': '第一章 绪论', 'page': 2, 'bbox': None},
]
