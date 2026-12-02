"""平台评审标准加载、论文背景参数校验与确定性计分规则模块。

设计说明：
- 所有六维度细则、学位权重、学科要求、默认维度提示词、专项审查与专业目录均存储在 `app/standard.json` 中，
  由 `scripts/export_standard.mjs` 从原 WenhengReview 系统一键导出，确保两边口径严格一致，请勿手工修改该 JSON；
- 大模型仅负责给出每个分项的 `0~100` 整数分与带原文证据的定性意见；
  维度得分、加权总分、等级（A~E）及答辩建议均由本模块的确定性程序规则计算，杜绝模型算错算偏。
"""
import json
import math
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

# ==================== 加载平台评审标准快照 ====================
_STANDARD_PATH = Path(__file__).resolve().parent.parent / 'standard.json'
DATA = json.loads(_STANDARD_PATH.read_text(encoding='utf-8'))

DIMENSIONS: List[str] = DATA['dimensions']                            # 六个固定评审维度名称
FOCUS: List[str] = DATA['focus']                                      # 六个维度的默认评审关注点
STANDARD: Dict[str, Any] = DATA['standard']                           # 细则、学位画像与权重、学科画像、评分锚点
COMPLIANCE_CHECKS: List[Dict[str, str]] = DATA['compliance_checks']   # 三项专项审查定义
COMPLIANCE_STATUS: Dict[str, str] = DATA['compliance_status']         # pass / concern / fail / insufficient
COMPLIANCE_SECTION: str = DATA['compliance_section']                  # 拼入初审提示词的专项审查要求
COMPLIANCE_OUTPUT_SPEC: str = DATA['compliance_output_spec']          # 拼入初审提示词的专项审查输出规范
COMPLIANCE_VERSION: str = DATA['compliance_version']
PROMPT_TEMPLATE_VERSION: str = DATA['prompt_template_version']
CATALOG: Dict[str, Any] = DATA['catalog']                             # 学科门类与专业目录树

DEGREE_PROFILES = STANDARD['degree_profiles']
DISCIPLINE_PROFILES = STANDARD['discipline_profiles']
DEGREE_LEVELS = CATALOG['levels']                                     # bachelor / master / doctor
DEGREE_CATEGORIES = CATALOG['degree_categories']                      # academic / professional
CATEGORIES = CATALOG['categories']                                    # 01–14 学科门类代码表

SHANGHAI = timezone(timedelta(hours=8))  # 论文完成年月按北京时间校验“不得晚于当前月份”


class MetadataError(ValueError):
    """论文背景元数据业务校验不通过异常（接口层捕获后返回 HTTP 400）。"""


def js_round(value: float) -> int:
    """对齐 JavaScript `Math.round`（`.5` 向正无穷舍入），避免 Python 默认银行家舍入造成跨系统分数尾差。"""
    return math.floor(value + 0.5)


def js_num(value: Any) -> Any:
    """将恰好等于整数的浮点数转为 `int`（如 `85.0 -> 85`），保持序列化 JSON 与原系统一致。"""
    return int(value) if isinstance(value, float) and value.is_integer() else value


def major_groups(level: str, category: str, category_code: str) -> List[Dict[str, Any]]:
    """查询指定“学位层次 + 学位类型 + 学科门类代码”下可用的专业分组；空列表代表该组合不适用。"""
    return CATALOG['tree'].get(f'{category}_{level}', {}).get(category_code, [])


def find_major(level: str, category: str, category_code: str, name: str) -> Optional[Dict[str, Any]]:
    """在标准专业目录中按名称查找专业条目（命中时自动补全专业代码）；自定义专业名称未命中时返回 `None`。"""
    for group in major_groups(level, category, category_code):
        for major in group['majors']:
            if major['name'] == name:
                return major
    return None


def validate_metadata(data: Any, filename: str = '', now: Optional[datetime] = None) -> Dict[str, Any]:
    """校验并规范化接口传入的论文背景参数 `metadata`，推导学位画像键 `degree_type` 与学科大类键 `discipline`。"""
    if not isinstance(data, dict):
        raise MetadataError('请填写论文背景参数')

    def read(key: str, max_len: int, required: bool = False) -> str:
        val = data.get(key)
        val = '' if val is None else val
        if not isinstance(val, str) or len(val) > max_len or (required and not val.strip()):
            raise MetadataError(f'无效或缺少参数：{key}')
        return val.strip()

    # 1. 学位层次与学位类型
    level, category = read('degree_level', 20), read('degree_category', 20)
    if level not in DEGREE_LEVELS:
        raise MetadataError('请选择学位（学士、硕士或博士）')
    if category not in DEGREE_CATEGORIES:
        raise MetadataError('请选择学位类型（学术学位或专业学位）')
    degree_type = f'{category}_{level}'

    # 2. 学科门类代码（必须与学位层次/类型匹配）
    category_code = read('discipline_category', 4)
    if not category_code:
        raise MetadataError('请选择学科门类')
    found = next((c for c in CATEGORIES if c['code'] == category_code and major_groups(level, category, c['code'])), None)
    if not found:
        raise MetadataError('所选学科门类不适用于该学位类型')
    discipline = found['profile']

    # 3. 专业名称与可选代码补全
    major = read('major', 120, True)
    catalog_major = find_major(level, category, category_code, major)

    # 保持固定键序，确保序列化进提示词时与快照完全一致
    result: Dict[str, Any] = {
        'title': read('title', 300) or re.sub(r'\.pdf$', '', filename, flags=re.I),
        'degree_level': level,
        'degree_category': category,
        'degree_type': degree_type,
        'discipline_category': category_code,
        'discipline': discipline,
        'major': major,
    }
    if catalog_major and catalog_major.get('code'):
        result['major_code'] = catalog_major['code']

    # 4. 完成年月校验（YYYY-MM，且不晚于北京时间当前月）
    result['completion_month'] = read('completion_month', 7, True)
    current_month = (now or datetime.now(SHANGHAI)).astimezone(SHANGHAI).strftime('%Y-%m')
    if not re.fullmatch(r'(19|20)\d{2}-(0[1-9]|1[0-2])', result['completion_month']) or result['completion_month'] > current_month:
        raise MetadataError('完成年月无效或晚于当前月份')
    return result


def describe_metadata(meta: Dict[str, Any]) -> Dict[str, str]:
    """将规范化元数据转换为供提示词和 PDF 报告展示的中文可读标签。"""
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
    """根据六个维度的分项分与有效意见级别，由程序确定性计算维度分、加权总分、等级与答辩建议。

    答辩建议阶梯规则：
    - 任一维度标记 `insufficient` → 不计总分，建议「材料不足，补充后评审」；
    - 总分 < 60，或核心维度（第 3 维逻辑严谨性、第 5 维创新性及论文价值）得分 < 60 → 「暂不建议答辩，实质修改后重新评审」；
    - 总分 < 70，或存在任意 `major` 主要问题 → 「较大修改后重新评审」；
    - 存在任意 `minor` 次要问题 → 「修改后答辩」；
    - 其余 → 「答辩」。
    """
    weights = policy['degree_profiles'][metadata['degree_type']]['weights']
    scored = []
    for review, weight in zip(reviews, weights):
        insufficient = review['assessment_status'] == 'insufficient'
        score = None if insufficient else js_num(sum(c['score'] for c in review['criteria']) / 3)
        scored.append({**review, 'weight': weight, 'score': score})

    if any(r['score'] is None for r in scored):
        return {
            'reviews': scored,
            'total_score': None,
            'grade': None,
            'assessment_status': 'insufficient',
            'recommendation': '材料不足，补充后评审',
        }

    # 先按整数累加“三分项之和 × 百分制权重”，最后统一除以 30 并保留一位小数，规避中间二进制浮点误差。
    numerator = sum(sum(c['score'] for c in r['criteria']) * r['weight'] for r in scored)
    total = js_num(js_round(numerator / 30) / 10)

    if total >= 90:
        grade = 'A／优秀'
    elif total >= 80:
        grade = 'B／良好'
    elif total >= 70:
        grade = 'C／合格'
    elif total >= 60:
        grade = 'D／需较大修改'
    else:
        grade = 'E／未达到要求'

    issues = [i for r in scored for i in r['issues']]
    if total < 60 or scored[2]['score'] < 60 or scored[4]['score'] < 60:
        recommendation = '暂不建议答辩，实质修改后重新评审'
    elif total < 70 or any(i['severity'] == 'major' for i in issues):
        recommendation = '较大修改后重新评审'
    elif any(i['severity'] == 'minor' for i in issues):
        recommendation = '修改后答辩'
    else:
        recommendation = '答辩'

    return {
        'reviews': scored,
        'total_score': total,
        'grade': grade,
        'recommendation': recommendation,
        'assessment_status': 'assessed',
    }


_RECOMMENDATION_LADDER = ['答辩', '修改后答辩', '较大修改后重新评审', '暂不建议答辩，实质修改后重新评审']


def apply_compliance(result: Dict[str, Any], compliance: Optional[List[Dict[str, Any]]]) -> Dict[str, Any]:
    """叠加三项专项审查结论：不改变数值分数，但对存在 `fail` 或 `concern` 的论文刚性收紧答辩建议。"""
    if not compliance:
        return result
    recommendation = result['recommendation']
    if any(c['status'] == 'fail' for c in compliance):
        recommendation = _RECOMMENDATION_LADDER[3]
    elif (
        any(c['status'] == 'concern' for c in compliance)
        and recommendation in _RECOMMENDATION_LADDER
        and _RECOMMENDATION_LADDER.index(recommendation) < 2
    ):
        recommendation = _RECOMMENDATION_LADDER[2]
    return {**result, 'recommendation': recommendation, 'compliance': compliance}
