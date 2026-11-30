"""评审标准、论文背景参数校验与分数计算（移植自原项目 src/standards.mjs、src/compliance.mjs）。

规则数据（六维度细则、学位/学科要求与权重、默认评审提示词、专项审查、学科专业目录）都在 standard.json 中，
由 scripts/export_standard.mjs 从原 WenhengReview 项目导出，保证两边评审口径完全一致。不要手工修改该文件。
"""
import json
import math
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

# ==================== 从 standard.json 读取的规则数据 ====================
DATA = json.loads((Path(__file__).with_name('standard.json')).read_text(encoding='utf-8'))
DIMENSIONS: List[str] = DATA['dimensions']                     # 六个评审维度名称（固定顺序）
FOCUS: List[str] = DATA['focus']                               # 六个维度的默认评审提示词（最新版本）
STANDARD: Dict[str, Any] = DATA['standard']                    # 评审标准：细则、学位要求与权重、学科要求、评分锚点
COMPLIANCE_CHECKS: List[Dict[str, str]] = DATA['compliance_checks']  # 专项审查项目
COMPLIANCE_STATUS: Dict[str, str] = DATA['compliance_status']  # 专项审查结论：pass 符合 / concern 存疑 / fail 不符合 / insufficient 材料不足
COMPLIANCE_SECTION: str = DATA['compliance_section']           # 拼进提示词的专项审查说明
COMPLIANCE_OUTPUT_SPEC: str = DATA['compliance_output_spec']   # 拼进提示词的专项审查输出格式
COMPLIANCE_VERSION: str = DATA['compliance_version']
PROMPT_TEMPLATE_VERSION: str = DATA['prompt_template_version']
CATALOG: Dict[str, Any] = DATA['catalog']                      # 学科专业目录
DEGREE_PROFILES = STANDARD['degree_profiles']                  # 学位类型（如 professional_master）→ 要求与六维度权重
DISCIPLINE_PROFILES = STANDARD['discipline_profiles']          # 学科大类（如 engineering）→ 评审要求
DEGREE_LEVELS = CATALOG['levels']                              # bachelor / master / doctor
DEGREE_CATEGORIES = CATALOG['degree_categories']               # academic / professional
CATEGORIES = CATALOG['categories']                             # 学科门类 01–14 及其对应的学科大类

SHANGHAI = timezone(timedelta(hours=8))  # 完成年月按北京时间判断“不能晚于当前月份”


class MetadataError(ValueError):
    """论文背景参数无效，接口返回 400。"""


def js_round(value: float) -> int:
    """与 JavaScript Math.round 一致（.5 向上取整）。Python 的 round 是银行家舍入，会造成与原系统的分数差异。"""
    return math.floor(value + 0.5)


def js_num(value):
    """整数值的浮点数按整数输出（85.0 → 85），使返回的 JSON 与原系统一致。"""
    return int(value) if isinstance(value, float) and value.is_integer() else value


def major_groups(level: str, category: str, category_code: str) -> List[Dict[str, Any]]:
    """某学位层次 + 学位类型 + 学科门类下可选的专业分组；为空表示该门类不适用于这个学位类型。"""
    return CATALOG['tree'].get(f'{category}_{level}', {}).get(category_code, [])


def find_major(level: str, category: str, category_code: str, name: str) -> Optional[Dict[str, Any]]:
    """在目录中按名称查找专业（用于补全专业代码，如 电子信息 → 0854）；目录外的专业返回 None。"""
    for group in major_groups(level, category, category_code):
        for major in group['majors']:
            if major['name'] == name:
                return major
    return None


def validate_metadata(data: Any, filename: str = '', now: Optional[datetime] = None) -> Dict[str, Any]:
    """校验并规范化论文背景参数，规则与原项目 validateMetadata 相同。

    入参：degree_level（学位层次）+ degree_category（学位类型）+ discipline_category（学科门类代码）+ major（专业）
          + completion_month（完成年月）+ title（可选）。
    返回规范化后的参数，其中由入参推导出的 degree_type、discipline 决定提示词中的学位/学科要求与维度权重。
    """
    if not isinstance(data, dict):
        raise MetadataError('请填写论文背景参数')

    def read(key: str, max_len: int, required: bool = False) -> str:
        """读取字符串参数：缺省视为空串；类型不对、超长或必填却为空时报错。"""
        value = data.get(key)
        value = '' if value is None else value
        if not isinstance(value, str) or len(value) > max_len or (required and not value.strip()):
            raise MetadataError(f'无效或缺少参数：{key}')
        return value.strip()

    # ---- 学位：层次 + 类型 ----
    level, category = read('degree_level', 20), read('degree_category', 20)
    if level not in DEGREE_LEVELS:
        raise MetadataError('请选择学位（学士、硕士或博士）')
    if category not in DEGREE_CATEGORIES:
        raise MetadataError('请选择学位类型（学术学位或专业学位）')
    degree_type = f'{category}_{level}'

    # ---- 学科：学科门类代码必填，映射到学科大类 ----
    category_code = read('discipline_category', 4)
    if not category_code:
        raise MetadataError('请选择学科门类')
    found = next((c for c in CATEGORIES if c['code'] == category_code and major_groups(level, category, c['code'])), None)
    if not found:
        raise MetadataError('所选学科门类不适用于该学位类型')
    discipline = found['profile']

    # ---- 专业：必填；在目录中能找到时补上专业代码 ----
    major = read('major', 120, True)
    catalog_major = find_major(level, category, category_code, major)

    # 字段顺序与原系统一致（会被序列化进提示词）。
    result: Dict[str, Any] = {
        'title': read('title', 300) or re.sub(r'\.pdf$', '', filename, flags=re.I),  # 标题留空时用文件名
        'degree_level': level,
        'degree_category': category,
        'degree_type': degree_type,
        'discipline_category': category_code,
        'discipline': discipline,
        'major': major,
    }
    if catalog_major and catalog_major.get('code'):
        result['major_code'] = catalog_major['code']

    # ---- 完成年月：YYYY-MM，且不能晚于当前月份 ----
    result['completion_month'] = read('completion_month', 7, True)
    current_month = (now or datetime.now(SHANGHAI)).astimezone(SHANGHAI).strftime('%Y-%m')
    if not re.fullmatch(r'(19|20)\d{2}-(0[1-9]|1[0-2])', result['completion_month']) or result['completion_month'] > current_month:
        raise MetadataError('完成年月无效或晚于当前月份')
    return result


def describe_metadata(meta: Dict[str, Any]) -> Dict[str, str]:
    """生成提示词中使用的可读背景说明，例如 学位“硕士 · 专业学位（专硕）”、学科门类“08 工学”、专业“0854 电子信息”。"""
    profile = DEGREE_PROFILES.get(meta.get('degree_type') or '')
    category = next((c for c in CATEGORIES if c['code'] == meta.get('discipline_category')), None)
    degree = ''
    if profile:
        degree = f"{DEGREE_LEVELS[profile['level']]['label']} · {DEGREE_CATEGORIES[profile['category']]['label']}（{profile['label']}）"
    if category:
        discipline = f"{category['code']} {category['name']}"
    else:
        discipline = (DISCIPLINE_PROFILES.get(meta.get('discipline') or '') or {}).get('label', '')
    major = f"{meta['major_code'] + ' ' if meta.get('major_code') else ''}{meta['major']}" if meta.get('major') else ''
    return {'degree': degree, 'discipline': discipline, 'major': major}


def calculate_scores(reviews: List[Dict[str, Any]], metadata: Dict[str, Any], policy: Dict[str, Any] = STANDARD) -> Dict[str, Any]:
    """计算分数、等级与答辩建议——全部由程序决定，不交给模型。

    - 维度分 = 三个分项分的平均；
    - 总分 = 六个维度按学位权重加权（权重见 standard.json 的 degree_profiles）；
    - 任一维度材料不足：不给总分，建议“材料不足，补充后评审”；
    - 等级：≥90 A／优秀，≥80 B／良好，≥70 C／合格，≥60 D／需较大修改，否则 E；
    - 答辩建议：总分 <60 或核心维度（逻辑严谨性、创新性）<60 → 暂不建议答辩；
               总分 <70 或存在 major 问题 → 较大修改后重新评审；存在 minor 问题 → 修改后答辩；否则 → 答辩。
    """
    weights = policy['degree_profiles'][metadata['degree_type']]['weights']
    scored = []
    for review, weight in zip(reviews, weights):
        insufficient = review['assessment_status'] == 'insufficient'
        score = None if insufficient else js_num(sum(c['score'] for c in review['criteria']) / 3)
        scored.append({**review, 'weight': weight, 'score': score})
    if any(r['score'] is None for r in scored):
        return {'reviews': scored, 'total_score': None, 'grade': None, 'assessment_status': 'insufficient', 'recommendation': '材料不足，补充后评审'}
    # 用“整数分项和 × 整数权重”计算，最后再除，避免 x.x5 边界上的浮点误差；结果保留一位小数。
    numerator = sum(sum(c['score'] for c in r['criteria']) * r['weight'] for r in scored)
    total = js_num(js_round(numerator / 30) / 10)
    if total >= 90: grade = 'A／优秀'
    elif total >= 80: grade = 'B／良好'
    elif total >= 70: grade = 'C／合格'
    elif total >= 60: grade = 'D／需较大修改'
    else: grade = 'E／未达到要求'
    issues = [i for r in scored for i in r['issues']]
    # scored[2] 为逻辑严谨性，scored[4] 为创新性及论文价值。
    if total < 60 or scored[2]['score'] < 60 or scored[4]['score'] < 60:
        recommendation = '暂不建议答辩，实质修改后重新评审'
    elif total < 70 or any(i['severity'] == 'major' for i in issues):
        recommendation = '较大修改后重新评审'
    elif any(i['severity'] == 'minor' for i in issues):
        recommendation = '修改后答辩'
    else:
        recommendation = '答辩'
    return {'reviews': scored, 'total_score': total, 'grade': grade, 'recommendation': recommendation, 'assessment_status': 'assessed'}


# 答辩建议从宽到严的顺序。
_LADDER = ['答辩', '修改后答辩', '较大修改后重新评审', '暂不建议答辩，实质修改后重新评审']


def apply_compliance(result: Dict[str, Any], compliance: Optional[List[Dict[str, Any]]]) -> Dict[str, Any]:
    """专项审查不改分数，但会收紧答辩建议：任何一项“不符合”→ 暂不建议答辩；“存疑”→ 至少较大修改后重新评审。"""
    if not compliance:
        return result
    recommendation = result['recommendation']
    if any(c['status'] == 'fail' for c in compliance):
        recommendation = _LADDER[3]
    elif any(c['status'] == 'concern' for c in compliance) and recommendation in _LADDER and _LADDER.index(recommendation) < 2:
        recommendation = _LADDER[2]
    return {**result, 'recommendation': recommendation, 'compliance': compliance}
