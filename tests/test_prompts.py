import json
from datetime import datetime, timezone
from pathlib import Path

import pytest

from app.prompts import build_detailed_prompt
from app.standards import MetadataError, validate_metadata

GOLDEN = json.loads((Path(__file__).with_name('golden_prompt.json')).read_text(encoding='utf-8'))
NOW = datetime(2026, 11, 9, tzinfo=timezone.utc)


def test_metadata_matches_node():
    m = validate_metadata({'title': '测试论文', 'degree_level': 'master', 'degree_category': 'professional', 'discipline_category': '08',
                           'major': '电子信息', 'completion_month': '2026-06'}, 'x.pdf', NOW)
    assert m == GOLDEN['metadata'] and list(m) == list(GOLDEN['metadata'])


def test_detailed_prompt_matches_golden_snapshot():
    prompt = build_detailed_prompt(GOLDEN['blocks'], GOLDEN['metadata'])
    assert prompt == GOLDEN['prompt']
    assert '输入可能不含图片内容' in prompt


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
