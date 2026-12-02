"""大模型输出结构化校验与证据引用对齐模块。

核心防线：
1. 六维度完整性校验：确保六个维度与各自三个评分分项不重不漏、分数位于 `0~100` 整数范围，且 `insufficient` 状态与 `null` 分数严格对应；
2. 证据真实性校验：所有引用的 `evidence_ids` 必须真实存在于本次解析出的文本块中，杜绝模型编造页码或块号；
   模型给出的 `evidence_quotes` 逐字摘录只有在确实命中对应文本块原文时才采纳；
3. 单条意见容错隔离：若个别评审意见字段残缺或证据状态矛盾，仅剔除该条不合格意见并记入 `validation_warnings`，不拖垮整篇评审；
4. 综合评议强约束：校验修改清单必须覆盖全部保留的非 `positive` 负面意见，且模型输出的 `recommendation` 必须与程序锁定建议逐字一致。
"""
import re
import unicodedata
from typing import Any, Dict, List

from .standards import COMPLIANCE_CHECKS, COMPLIANCE_STATUS, DIMENSIONS, STANDARD, apply_compliance, calculate_scores


class ValidationFailed(ValueError):
    """模型输出未通过结构或业务规则校验异常（流水线捕获后可触发一次自动回传纠错）。"""


def _invalid(message: str) -> None:
    raise ValidationFailed('结果校验失败：' + message)


def _require_non_empty_text(value: Any, label: str) -> None:
    """校验值必须是非空字符串。"""
    if not isinstance(value, str) or not value.strip():
        _invalid(label + '不能为空')


def _require_exact_keys(value: Any, keys: List[str], label: str) -> None:
    """校验值必须是字典且键集合与 `keys` 完全一致（既不少字段也不多未知字段）。"""
    if not isinstance(value, dict) or set(value) != set(keys):
        _invalid(label + '字段不完整或包含未知字段')


def _require_valid_ids(value: Any, allowed: Any, label: str) -> None:
    """校验 ID 数组：不重复、全为字符串，且全部落在允许集合 `allowed` 内。"""
    if (
        not isinstance(value, list)
        or len(set(map(str, value))) != len(value)
        or any(not isinstance(v, str) or v not in allowed for v in value)
    ):
        _invalid(label + '包含重复或无效的引用')


def _parse_int_score(value: Any):
    """解析 `0~100` 整数分（兼容形如 `85.0` 的无小数浮点，排除 `bool` 子类）。"""
    if isinstance(value, bool):
        return None, False
    if isinstance(value, int):
        return value, True
    if isinstance(value, float) and value.is_integer():
        return int(value), True
    return None, False


def _comparable_text(value: Any) -> str:
    """对文本执行 NFKC 全半角归一化并移除全部空白字符，用于核验模型摘录是否真实出自原文块。"""
    return re.sub(r'\s+', '', unicodedata.normalize('NFKC', str(value or '')))


def _attach_evidence_quotes(ids: List[str], quotes: Any, block_map: Dict[str, Dict[str, Any]]) -> List[Dict[str, Any]]:
    """将 `evidence_ids` 展开为完整文本块字典，并在 `quote` 确属原文子串时挂载逐字摘录。"""
    aligned = isinstance(quotes, list) and len(quotes) == len(ids)
    out: List[Dict[str, Any]] = []
    for idx, bid in enumerate(ids):
        block = block_map[bid]
        quote = quotes[idx].strip() if aligned and isinstance(quotes[idx], str) else ''
        if quote and len(_comparable_text(quote)) >= 4 and _comparable_text(quote) in _comparable_text(block['text']):
            out.append({**block, 'quote': quote})
        else:
            out.append(block)
    return out


def validate_compliance(raw: Any, block_map: Dict[str, Dict[str, Any]]) -> List[Dict[str, Any]]:
    """校验三项专项审查输出（专业培养要求、文题一致性、政治方向）；判为存疑或不符合时强制要求附带原文证据。"""
    if not isinstance(raw, list) or len(raw) != len(COMPLIANCE_CHECKS):
        _invalid(f'专项审查必须恰好 {len(COMPLIANCE_CHECKS)} 项')
    out: List[Dict[str, Any]] = []
    for check in COMPLIANCE_CHECKS:
        item = next((v for v in raw if isinstance(v, dict) and v.get('code') == check['code']), None)
        if not item:
            _invalid('缺少专项审查 ' + check['name'])
        if set(item) != {'code', 'status', 'finding', 'evidence_ids'}:
            _invalid('专项审查字段不完整或包含未知字段')
        if item['status'] not in COMPLIANCE_STATUS:
            _invalid('专项审查结论无效')
        if not isinstance(item['finding'], str) or not item['finding'].strip():
            _invalid('专项审查说明不能为空')
        ev = item['evidence_ids']
        if not isinstance(ev, list) or len(set(map(str, ev))) != len(ev) or any(e not in block_map for e in ev):
            _invalid('专项审查证据包含重复或无效的引用')
        if item['status'] in ('concern', 'fail') and not ev:
            _invalid(f"{check['name']}判为{COMPLIANCE_STATUS[item['status']]}时必须引用原文证据")
        out.append({
            'code': check['code'],
            'name': check['name'],
            'status': item['status'],
            'finding': item['finding'].strip(),
            'evidence_ids': ev,
        })
    return out


def validate_detailed(
    raw: Any,
    blocks: List[Dict[str, Any]],
    metadata: Dict[str, Any],
    task_id: str,
    policy: Dict[str, Any] = STANDARD,
    compliance: bool = True,
) -> Dict[str, Any]:
    """校验 Step 4 六维度初审原始 JSON，并调用确定性计分规则生成带总分、等级与初始建议的结果字典。"""
    _require_exact_keys(raw, ['dimensions', 'compliance'] if compliance else ['dimensions'], '顶层')
    if not isinstance(raw['dimensions'], list) or len(raw['dimensions']) != 6:
        _invalid('必须恰好包含六个维度')
    if len({r.get('dimension') if isinstance(r, dict) else None for r in raw['dimensions']}) != 6:
        _invalid('维度重复')

    block_map = {b['id']: b for b in blocks}
    reviews: List[Dict[str, Any]] = []
    warnings: List[str] = []

    for dim_idx, dimension in enumerate(DIMENSIONS):
        r = next((item for item in raw['dimensions'] if isinstance(item, dict) and item.get('dimension') == dimension), None)
        if not r:
            _invalid('缺少维度 ' + dimension)
        _require_exact_keys(r, ['dimension', 'summary', 'assessment_status', 'criteria', 'issues'], dimension)
        _require_non_empty_text(r['summary'], '总结')
        if r['assessment_status'] not in ('assessed', 'insufficient'):
            _invalid('维度状态无效')

        # 1. 校验三个评分分项
        codes = [c['code'] for c in policy['rubric'][dim_idx]['criteria']]
        crit_raw = r['criteria']
        if (
            not isinstance(crit_raw, list)
            or len(crit_raw) != 3
            or len({c.get('code') if isinstance(c, dict) else None for c in crit_raw}) != 3
        ):
            _invalid('分项必须恰好三项且不重复')

        criteria: List[Dict[str, Any]] = []
        for code in codes:
            c = next((item for item in crit_raw if isinstance(item, dict) and item.get('code') == code), None)
            _require_exact_keys(c, ['code', 'score', 'reason', 'evidence_ids'], '分项')
            _require_non_empty_text(c['reason'], '评分理由')
            if c['score'] is not None:
                score, ok = _parse_int_score(c['score'])
                if not ok or not 0 <= score <= 100:
                    _invalid('分数必须为 0–100 整数或 null')
                c = {**c, 'score': score}
            if not isinstance(c['evidence_ids'], list):
                _invalid('分项证据必须为数组')
            valid_ids = list(dict.fromkeys(v for v in c['evidence_ids'] if isinstance(v, str) and v in block_map))
            if valid_ids != c['evidence_ids']:
                warnings.append(f'{dimension}/{code}：已清理重复或无效的评分证据引用，评分保留')
                c = {**c, 'evidence_ids': valid_ids}
            criteria.append(c)

        if any(c['score'] is None for c in criteria) != (r['assessment_status'] == 'insufficient'):
            _invalid('材料不足状态与空分数不一致')

        # 2. 校验维度下的评审意见（单条异常隔离丢弃，不中断整篇评审）
        if not isinstance(r['issues'], list):
            _invalid('意见必须为数组')
        issues: List[Dict[str, Any]] = []
        for issue_idx, item in enumerate(r['issues']):
            try:
                expected_keys = ['criterion_code', 'title', 'severity', 'detail', 'evidence_ids', 'evidence_status', 'suggestion']
                if isinstance(item, dict) and 'evidence_quotes' in item:
                    expected_keys.append('evidence_quotes')
                _require_exact_keys(item, expected_keys, '意见')
                cleaned = {k: val for k, val in item.items() if k != 'evidence_quotes'}
                for field in ('title', 'detail', 'suggestion'):
                    _require_non_empty_text(cleaned[field], field)
                if cleaned['criterion_code'] not in codes or cleaned['severity'] not in ('major', 'minor', 'positive'):
                    _invalid('意见分项或级别无效')
                _require_valid_ids(cleaned['evidence_ids'], block_map, '意见证据')
                if cleaned['evidence_status'] not in ('located', 'unlocated') or (cleaned['evidence_status'] == 'located') != bool(cleaned['evidence_ids']):
                    _invalid('证据状态与引用不一致')
                if cleaned['severity'] == 'positive' and not cleaned['evidence_ids']:
                    _invalid('优点需要原文证据')

                issues.append({
                    **cleaned,
                    'id': f'{task_id}-{dim_idx + 1}-{issue_idx + 1}',
                    'dimension': dimension,
                    'dimension_index': dim_idx,
                    'evidence': _attach_evidence_quotes(cleaned['evidence_ids'], item.get('evidence_quotes'), block_map),
                })
            except ValidationFailed as err:
                warnings.append(f'{dimension}/意见{issue_idx + 1}：已丢弃，{err}')

        reviews.append({
            **r,
            'criteria': criteria,
            'issues': issues,
            'score_reason': '\n'.join(c['reason'] for c in criteria),
        })

    checks = None
    if compliance:
        checks = [
            {**c, 'evidence': [block_map[k] for k in c['evidence_ids']]}
            for c in validate_compliance(raw['compliance'], block_map)
        ]

    result = apply_compliance(calculate_scores(reviews, metadata, policy), checks)
    if warnings:
        result['validation_warnings'] = warnings
    return result


_PRIORITY_ORDER = ['high', 'medium', 'low']


def validate_synthesis(raw: Any, result: Dict[str, Any]) -> Dict[str, Any]:
    """校验 Step 6 综合评议输出：强制保持固定答辩建议，且修改清单必须覆盖所有非 `positive` 意见。"""
    _require_exact_keys(
        raw,
        ['overall_summary', 'strengths', 'limitations', 'revision_plan', 'recommendation', 'recommendation_reason'],
        '综合评议',
    )
    for key in ('overall_summary', 'recommendation_reason'):
        _require_non_empty_text(raw[key], key)
    for key in ('strengths', 'limitations'):
        if not isinstance(raw[key], list) or any(not isinstance(v, str) or not v.strip() for v in raw[key]):
            _invalid(key + '格式无效')
    if raw['recommendation'] != result['recommendation']:
        _invalid('综合评议改变了固定建议')

    required_issues = {
        iss['id']
        for rev in result['reviews']
        for iss in rev['issues']
        if iss['severity'] != 'positive'
    }
    covered = set()
    if not isinstance(raw['revision_plan'], list):
        _invalid('修改清单无效')
    for plan_item in raw['revision_plan']:
        _require_exact_keys(plan_item, ['title', 'priority', 'action', 'issue_ids'], '修改事项')
        _require_non_empty_text(plan_item['title'], '修改标题')
        _require_non_empty_text(plan_item['action'], '修改行动')
        if plan_item['priority'] not in _PRIORITY_ORDER:
            _invalid('优先级无效')
        _require_valid_ids(plan_item['issue_ids'], required_issues, '修改清单')
        if not plan_item['issue_ids']:
            _invalid('修改事项必须关联已有问题')
        covered.update(plan_item['issue_ids'])

    if required_issues - covered:
        _invalid('修改清单遗漏已有问题')

    sorted_plan = sorted(raw['revision_plan'], key=lambda p: _PRIORITY_ORDER.index(p['priority']))
    return {**raw, 'revision_plan': sorted_plan}
