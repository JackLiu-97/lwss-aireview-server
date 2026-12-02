"""元数据校验与全流程提示词快照及通用性测试。"""
import json
from datetime import datetime, timezone
from pathlib import Path

import pytest

from app.review.prompts import (
    build_correction_suffix,
    build_detailed_content,
    build_detailed_prompt,
    build_synthesis_prompt,
    build_verifier_content,
)
from app.review.standards import MetadataError, validate_metadata
from app.review.validator import validate_detailed
from tests.helpers import BLOCKS, METADATA, detailed_raw

GOLDEN = json.loads((Path(__file__).with_name('golden_prompt.json')).read_text(encoding='utf-8'))
NOW = datetime(2026, 11, 9, tzinfo=timezone.utc)


def test_metadata_matches_node():
    m = validate_metadata(
        {
            'title': '测试论文',
            'degree_level': 'master',
            'degree_category': 'professional',
            'discipline_category': '08',
            'major': '电子信息',
            'completion_month': '2026-06',
        },
        'x.pdf',
        NOW,
    )
    assert m == GOLDEN['metadata'] and list(m) == list(GOLDEN['metadata'])


def test_detailed_prompt_matches_golden_snapshot():
    prompt = build_detailed_prompt(GOLDEN['blocks'], GOLDEN['metadata'])
    assert prompt == GOLDEN['prompt']
    assert '输入可能不含图片内容' in prompt


def test_all_prompts_are_general_without_paper_specific_overfitting():
    """校验初审、纠错、事实核验与综合评议提示词均采用通用现象级描述，不含特定测试论文的个案拼接词。"""
    detailed = validate_detailed(detailed_raw(['b1']), BLOCKS, METADATA, 't-gen')
    sample_issue = detailed['reviews'][0]['issues'][0]

    texts_to_audit = [
        build_detailed_prompt(BLOCKS, METADATA),
        '\n'.join(
            p['text']
            for p in build_detailed_content(BLOCKS, METADATA, {'b1': {'url': 'data:image/jpeg;base64,AA==', 'bytes': 10}})
            if p.get('type') == 'text'
        ),
        '\n'.join(p['text'] for p in build_verifier_content(sample_issue, [(1, b'fake-jpeg')]) if p.get('type') == 'text'),
        build_synthesis_prompt(detailed, METADATA),
        build_correction_suffix('示例错误', '{}'),
    ]
    joined = '\n'.join(texts_to_audit)

    # 严禁出现此前针对特定工科测试论文个案写死的举例词句
    forbidden_overfit_phrases = [
        '两张图贴反',
        '公式条件写错',
        '把图/表/公式的先后顺序看反',
        '曲线趋势、坐标数值',
        'ECMWE',
        '1.179.89',
        '图 6-22',
        '图 3-152',
    ]
    for phrase in forbidden_overfit_phrases:
        assert phrase not in joined, f'提示词中仍残留针对特定样本的特化表述：{phrase}'


@pytest.mark.parametrize('data, message', [
    ({}, '请选择学位'),
    ({'degree_level': 'master', 'degree_category': 'academic', 'major': 'x', 'completion_month': '2026-01'}, '请选择学科门类'),
    ({'degree_type': 'academic_master', 'discipline': 'science', 'major': 'x', 'completion_month': '2026-01'}, '请选择学位'),
    ({'degree_level': 'master', 'degree_category': 'academic', 'discipline': 'science', 'major': 'x', 'completion_month': '2026-01'}, '请选择学科门类'),
    ({'degree_level': 'bachelor', 'degree_category': 'academic', 'discipline_category': '11', 'major': 'x', 'completion_month': '2026-01'}, '不适用'),
    ({'degree_level': 'master', 'degree_category': 'academic', 'discipline_category': '07', 'major': 'x', 'completion_month': '2027-01'}, '完成年月'),
    ({'degree_level': 'master', 'degree_category': 'academic', 'discipline_category': '07', 'completion_month': '2026-01'}, 'major'),
])
def test_metadata_rejects_invalid(data, message):
    with pytest.raises(MetadataError, match=message):
        validate_metadata(data, '', NOW)
