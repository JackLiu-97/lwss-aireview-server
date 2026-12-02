import pytest

from app.review.validator import ValidationFailed, validate_detailed, validate_synthesis
from tests.helpers import BLOCKS, METADATA, detailed_raw, synthesis_raw


def test_scores_grade_and_recommendation():
    # 专硕权重 [15,10,25,20,20,10]；全部 80 分 → 80，B／良好；有 minor 意见 → 修改后答辩。
    result = validate_detailed(detailed_raw(['b1']), BLOCKS, METADATA, 't1')
    assert result['total_score'] == 80 and isinstance(result['total_score'], int)
    assert result['grade'] == 'B／良好' and result['recommendation'] == '修改后答辩'
    issue = result['reviews'][0]['issues'][0]
    assert issue['id'] == 't1-1-1' and issue['evidence'][0]['quote'] == '本文研究了某问题'
    assert len(result['compliance']) == 3


def test_core_dimension_below_60_blocks_defense():
    result = validate_detailed(detailed_raw(['b1'], scores=[90, 90, 55, 90, 90, 90]), BLOCKS, METADATA, 't')
    assert result['recommendation'] == '暂不建议答辩，实质修改后重新评审'


def test_concern_compliance_tightens_recommendation():
    raw = detailed_raw(['b1'], scores=[95] * 6, severity='positive')
    raw['compliance'][1] = {'code': raw['compliance'][1]['code'], 'status': 'concern', 'finding': '题目偏大', 'evidence_ids': ['b2']}
    result = validate_detailed(raw, BLOCKS, METADATA, 't')
    assert result['recommendation'] == '较大修改后重新评审'


@pytest.mark.parametrize('mutate, message', [
    (lambda r: r['dimensions'].pop(), '六个维度'),
    (lambda r: r['dimensions'][0]['criteria'][0].update(score=101), '分数'),
    (lambda r: r.pop('compliance'), '顶层'),
])
def test_invalid_output_is_rejected(mutate, message):
    raw = detailed_raw(['b1'])
    mutate(raw)
    with pytest.raises(ValidationFailed, match=message):
        validate_detailed(raw, BLOCKS, METADATA, 't')


def test_synthesis_must_cover_every_issue_and_keep_recommendation():
    detailed = validate_detailed(detailed_raw(['b1']), BLOCKS, METADATA, 't')
    ok = synthesis_raw(detailed)
    assert validate_synthesis(ok, detailed)['recommendation'] == detailed['recommendation']
    with pytest.raises(ValidationFailed, match='遗漏'):
        validate_synthesis({**ok, 'revision_plan': [{**ok['revision_plan'][0], 'issue_ids': ok['revision_plan'][0]['issue_ids'][:1]}]}, detailed)
    with pytest.raises(ValidationFailed, match='固定建议'):
        validate_synthesis({**ok, 'recommendation': '答辩'}, detailed)


@pytest.mark.parametrize('change', [
    {'evidence_ids': ['b999']},
    {'evidence_status': 'unlocated'},
    {'detail': ''},
    {'severity': 'unknown'},
])
def test_invalid_issue_is_dropped_without_losing_valid_issues(change):
    raw = detailed_raw(['b1'])
    raw['dimensions'][0]['issues'][0].update(change)
    result = validate_detailed(raw, BLOCKS, METADATA, 't')
    assert result['reviews'][0]['issues'] == []
    assert len(result['reviews'][1]['issues']) == 1
    assert len(result['validation_warnings']) == 1
    synthesis = synthesis_raw(result)
    assert validate_synthesis(synthesis, result)
    assert 't-1-1' not in synthesis['revision_plan'][0]['issue_ids']


def test_invalid_scoring_references_are_cleaned_without_mutation():
    raw = detailed_raw(['b1'])
    raw['dimensions'][0]['criteria'][0]['evidence_ids'] = ['b1', 'b999', 'b1']
    result = validate_detailed(raw, BLOCKS, METADATA, 't')
    assert result['reviews'][0]['criteria'][0]['evidence_ids'] == ['b1']
    assert raw['dimensions'][0]['criteria'][0]['evidence_ids'] == ['b1', 'b999', 'b1']
    assert result['total_score'] == 80
    assert result['validation_warnings']
