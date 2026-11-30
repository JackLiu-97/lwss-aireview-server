"""模型输出的结构化校验（移植自原项目 src/review-schema.mjs 与 src/compliance.mjs）。

为什么要校验：模型可能漏维度、编造不存在的文本块编号、分数越界、给“优点”却不给证据……
这些结果一旦入库就会误导用户。校验不通过时抛出 ValidationFailed，流水线会把错误回传给模型纠正一次。
"""
import re
import unicodedata
from typing import Any, Dict, List

from .standards import COMPLIANCE_CHECKS, COMPLIANCE_STATUS, DIMENSIONS, STANDARD, apply_compliance, calculate_scores


class ValidationFailed(ValueError):
    """模型输出未通过校验。"""


def _invalid(message: str):
    raise ValidationFailed('结果校验失败：' + message)


def _text(value, label):
    """必须是非空字符串。"""
    if not isinstance(value, str) or not value.strip():
        _invalid(label + '不能为空')


def _exact_keys(value, keys, label):
    """必须是对象，且字段恰好等于 keys（不多不少）。"""
    if not isinstance(value, dict) or set(value) != set(keys):
        _invalid(label + '字段不完整或包含未知字段')


def _ids(value, allowed, label):
    """证据 id 列表：必须是字符串数组、不重复，且每个 id 都在允许范围内（真实存在的文本块）。"""
    if not isinstance(value, list) or len(set(map(str, value))) != len(value) or any(not isinstance(v, str) or v not in allowed for v in value):
        _invalid(label + '包含重复或无效的引用')


def _int_score(value):
    """分数必须是整数。模型可能输出 85.0，与 JavaScript Number.isInteger 一致地接受并转成 85。

    返回 (整数分数, 是否合法)；布尔值在 Python 中是 int 的子类，需要单独排除。
    """
    if isinstance(value, bool):
        return None, False
    if isinstance(value, int):
        return value, True
    if isinstance(value, float) and value.is_integer():
        return int(value), True
    return None, False


def _comparable(value) -> str:
    """用于比较摘录与原文：统一全角/半角（NFKC），去掉所有空白。"""
    return re.sub(r'\s+', '', unicodedata.normalize('NFKC', str(value or '')))


def _evidence_with_quotes(ids: List[str], quotes, block_map: Dict[str, Dict[str, Any]]):
    """把证据 id 展开成完整文本块，并附上模型给出的逐字摘录（quote）。

    摘录只有在确实出现在对应文本块里时才保留，用于精确定位到句子；
    摘录缺失、数量对不上或不是原文时直接丢弃，该证据按整块展示——摘录问题不会导致评审失败。
    """
    aligned = isinstance(quotes, list) and len(quotes) == len(ids)
    out = []
    for j, k in enumerate(ids):
        block = block_map[k]
        quote = quotes[j].strip() if aligned and isinstance(quotes[j], str) else ''
        if quote and len(_comparable(quote)) >= 4 and _comparable(quote) in _comparable(block['text']):
            out.append({**block, 'quote': quote})
        else:
            out.append(block)
    return out


def validate_compliance(raw, block_map):
    """校验专项审查（专业培养要求、文题一致性、政治方向）：每项恰好一条，判为存疑/不符合时必须给原文证据。"""
    if not isinstance(raw, list) or len(raw) != len(COMPLIANCE_CHECKS):
        _invalid(f'专项审查必须恰好 {len(COMPLIANCE_CHECKS)} 项')
    out = []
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
        out.append({'code': check['code'], 'name': check['name'], 'status': item['status'], 'finding': item['finding'].strip(), 'evidence_ids': ev})
    return out


def validate_detailed(raw, blocks, metadata, task_id, policy=STANDARD, compliance=True):
    """校验六维度评审输出，通过后计算分数与答辩建议。

    检查内容：
    - 顶层只有 dimensions（和 compliance）；六个维度各出现一次；
    - 每个维度恰好三个分项，分数为 0–100 的整数或 null（材料不足），且与 assessment_status 一致；
    - 单条意见校验失败时丢弃该条并记录警告；分项证据去重并移除无效编号。
    - 维度、评分结构及专项审查继续严格校验。
    返回值由 standards.calculate_scores 计算总分、等级、建议，再由 apply_compliance 根据专项审查收紧建议。
    """
    _exact_keys(raw, ['dimensions', 'compliance'] if compliance else ['dimensions'], '顶层')
    if not isinstance(raw['dimensions'], list) or len(raw['dimensions']) != 6:
        _invalid('必须恰好包含六个维度')
    if len({r.get('dimension') if isinstance(r, dict) else None for r in raw['dimensions']}) != 6:
        _invalid('维度重复')
    block_map = {b['id']: b for b in blocks}  # 文本块 id → 文本块
    reviews = []
    warnings = []
    # 按标准中固定的维度顺序处理，模型输出的顺序不影响结果。
    for i, dimension in enumerate(DIMENSIONS):
        r = next((r for r in raw['dimensions'] if isinstance(r, dict) and r.get('dimension') == dimension), None)
        if not r:
            _invalid('缺少维度 ' + dimension)
        _exact_keys(r, ['dimension', 'summary', 'assessment_status', 'criteria', 'issues'], dimension)
        _text(r['summary'], '总结')
        if r['assessment_status'] not in ('assessed', 'insufficient'):
            _invalid('维度状态无效')

        # ---- 分项评分 ----
        codes = [c['code'] for c in policy['rubric'][i]['criteria']]  # 该维度的三个分项编号，如 d1c1、d1c2、d1c3
        crit = r['criteria']
        if not isinstance(crit, list) or len(crit) != 3 or len({c.get('code') if isinstance(c, dict) else None for c in crit}) != 3:
            _invalid('分项必须恰好三项且不重复')
        criteria = []
        for code in codes:
            c = next((c for c in crit if isinstance(c, dict) and c.get('code') == code), None)
            _exact_keys(c, ['code', 'score', 'reason', 'evidence_ids'], '分项')
            _text(c['reason'], '评分理由')
            if c['score'] is not None:
                score, ok = _int_score(c['score'])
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
        # 有分项为 null（材料不足无法评价）⇔ 维度状态为 insufficient。
        if any(c['score'] is None for c in criteria) != (r['assessment_status'] == 'insufficient'):
            _invalid('材料不足状态与空分数不一致')

        # ---- 评审意见 ----
        if not isinstance(r['issues'], list):
            _invalid('意见必须为数组')
        issues = []
        for n, item in enumerate(r['issues']):
            try:
                keys = ['criterion_code', 'title', 'severity', 'detail', 'evidence_ids', 'evidence_status', 'suggestion']
                if isinstance(item, dict) and 'evidence_quotes' in item:
                    keys.append('evidence_quotes')  # 逐字摘录是可选字段
                _exact_keys(item, keys, '意见')
                v = {k: val for k, val in item.items() if k != 'evidence_quotes'}
                for k in ('title', 'detail', 'suggestion'):
                    _text(v[k], k)
                if v['criterion_code'] not in codes or v['severity'] not in ('major', 'minor', 'positive'):
                    _invalid('意见分项或级别无效')
                _ids(v['evidence_ids'], block_map, '意见证据')
                # located 必须有证据，unlocated 必须没有证据。
                if v['evidence_status'] not in ('located', 'unlocated') or (v['evidence_status'] == 'located') != bool(v['evidence_ids']):
                    _invalid('证据状态与引用不一致')
                if v['severity'] == 'positive' and not v['evidence_ids']:
                    _invalid('优点需要原文证据')
                # 给每条意见一个全局唯一 id（任务 id-维度序号-意见序号），综合评议的修改清单用它来关联意见。
                issues.append({**v, 'id': f'{task_id}-{i + 1}-{n + 1}', 'dimension': dimension, 'dimension_index': i,
                               'evidence': _evidence_with_quotes(v['evidence_ids'], item.get('evidence_quotes'), block_map)})
            except ValidationFailed as error:
                warnings.append(f'{dimension}/意见{n + 1}：已丢弃，{error}')
        reviews.append({**r, 'criteria': criteria, 'issues': issues, 'score_reason': '\n'.join(c['reason'] for c in criteria)})

    # 专项审查，附上证据原文。
    checks = None
    if compliance:
        checks = [{**c, 'evidence': [block_map[k] for k in c['evidence_ids']]} for c in validate_compliance(raw['compliance'], block_map)]
    # 分数、等级、答辩建议由程序计算；专项审查结果可能进一步收紧建议。
    result = apply_compliance(calculate_scores(reviews, metadata, policy), checks)
    if warnings:
        result['validation_warnings'] = warnings
    return result


_PRIORITY = ['high', 'medium', 'low']


def validate_synthesis(raw, result):
    """校验综合评议输出。

    - 不允许改动程序算好的答辩建议；
    - 修改清单的每一项必须关联已有意见，且所有非“优点”的意见都要被至少一项覆盖；
    - 修改清单按 high → medium → low 排序后返回。
    """
    _exact_keys(raw, ['overall_summary', 'strengths', 'limitations', 'revision_plan', 'recommendation', 'recommendation_reason'], '综合评议')
    for k in ('overall_summary', 'recommendation_reason'):
        _text(raw[k], k)
    for k in ('strengths', 'limitations'):
        if not isinstance(raw[k], list) or any(not isinstance(v, str) or not v.strip() for v in raw[k]):
            _invalid(k + '格式无效')
    if raw['recommendation'] != result['recommendation']:
        _invalid('综合评议改变了固定建议')
    issues = {i['id'] for r in result['reviews'] for i in r['issues'] if i['severity'] != 'positive'}  # 需要覆盖的问题
    covered = set()
    if not isinstance(raw['revision_plan'], list):
        _invalid('修改清单无效')
    for p in raw['revision_plan']:
        _exact_keys(p, ['title', 'priority', 'action', 'issue_ids'], '修改事项')
        _text(p['title'], '修改标题')
        _text(p['action'], '修改行动')
        if p['priority'] not in _PRIORITY:
            _invalid('优先级无效')
        _ids(p['issue_ids'], issues, '修改清单')
        if not p['issue_ids']:
            _invalid('修改事项必须关联已有问题')
        covered.update(p['issue_ids'])
    if issues - covered:
        _invalid('修改清单遗漏已有问题')
    return {**raw, 'revision_plan': sorted(raw['revision_plan'], key=lambda p: _PRIORITY.index(p['priority']))}
