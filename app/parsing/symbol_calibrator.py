"""Step 3a-3 · 表格单元格分派、千分位标点、公式希腊字母符号校准与统一块级校准入口。

职责说明：
- 结合 `diff_calibrator.repair_segment_by_diff` 处理正文段落与表格题注；
- 对 HTML 表格内部单元格做精细化分流：
  - 含连续中文叙述的长单元格（>=4 个汉字）走局部 Diff 校准；
  - 纯数值/代号短单元格绝不做跨列 Diff（防止把相邻列数字吸进来），仅针对独立大写缩写做无歧义单字 OCR 校对；
- 对全块兜底校对“双小数点千分位误识”（如 `1.000.00` 对照原 PDF 实为 `1,000.00`）与 LaTeX 公式中的形近希腊字母误识（如 `\\zeta` 与 `\\xi`）。
"""
import logging
import re
from pathlib import Path
from typing import Any, Dict, List, Tuple

from .constants import IMAGE_PLACEHOLDER_PREFIX
from .diff_calibrator import repair_segment_by_diff
from .page_text_index import PageTextIndex, TextView, build_pdf_page_indices, is_cjk

log = logging.getLogger('review.calibrator')

# 易混 LaTeX 希腊字母与原 PDF Unicode 字符双向核对表：(疑似误识命令, 对应字符, 候选正确命令, 对应字符)
_GREEK_PAIRS = [
    ('zeta', 'ζ', 'xi', 'ξ'),
    ('xi', 'ξ', 'zeta', 'ζ'),
    ('upsilon', 'υ', 'nu', 'ν'),
    ('nu', 'ν', 'upsilon', 'υ'),
]
_GREEK_EQ_RE = re.compile(r'\\(zeta|xi|upsilon|nu)\s*=\s*([+-]?\d+(?:\.\d+)?)')
_DOUBLE_DOT_NUM_RE = re.compile(r'(?<![\d.])(\d{1,3})\.(\d{3})\.(\d+)(?!\d)')

_TABLE_BLOCK_RE = re.compile(r'(<table\b.*?</table>)', re.DOTALL | re.IGNORECASE)
_TABLE_CELL_RE = re.compile(r'(<t[dh]\b[^>]*>)(.*?)(</t[dh]>)', re.DOTALL | re.IGNORECASE)


def _repair_isolated_acronym(
    text: str,
    page: int,
    pages: Dict[int, PageTextIndex],
    repairs: List[Dict[str, Any]],
    block_id: str,
) -> str:
    """校对表格短单元格内的独立大写英文缩写（仅当错词在原 PDF 不存在且同页存在唯一 1 字符差异缩写时修正）。"""
    stripped = text.strip()
    if not (
        3 <= len(stripped) <= 16
        and re.fullmatch(r'[A-Za-z0-9\-_]+', stripped)
        and sum(c.isupper() for c in stripped) >= 2
    ):
        return text

    for p in (page, page + 1, page - 1):
        idx = pages.get(p)
        if idx is None:
            continue
        if re.search(r'(?<![A-Za-z0-9])' + re.escape(stripped) + r'(?![A-Za-z0-9])', idx.raw):
            return text
        candidates = [
            tok for tok in idx.upper_tokens()
            if len(tok) == len(stripped) and sum(a != b for a, b in zip(stripped, tok)) == 1
        ]
        if len(candidates) == 1:
            fixed = candidates[0]
            repairs.append({'block_id': block_id, 'page': p, 'rule': 'table_acronym_ocr', 'from': stripped, 'to': fixed})
            return text.replace(stripped, fixed, 1)
    return text


def _repair_table_block(
    text: str,
    page: int,
    pages: Dict[int, PageTextIndex],
    repairs: List[Dict[str, Any]],
    block_id: str,
) -> str:
    """将表格块拆分为 `<table>` 内外两部分分别安全校准，保护 HTML 标签与数值列不串位。"""
    parts = _TABLE_BLOCK_RE.split(text)
    out: List[str] = []
    for part in parts:
        if not part:
            continue
        if _TABLE_BLOCK_RE.fullmatch(part):
            def _fix_cell(match: re.Match) -> str:
                open_tag, inner, close_tag = match.group(1), match.group(2), match.group(3)
                cell_view = TextView(inner)
                if len(cell_view.norm) >= 6 and sum(1 for c in cell_view.norm if is_cjk(c)) >= 4:
                    fixed = repair_segment_by_diff(inner, page, pages, repairs, block_id, allow_cross_page=False)
                else:
                    fixed = _repair_isolated_acronym(inner, page, pages, repairs, block_id)
                return f'{open_tag}{fixed}{close_tag}'

            out.append(_TABLE_CELL_RE.sub(_fix_cell, part))
        else:
            out.append(repair_segment_by_diff(part, page, pages, repairs, block_id))
    return ''.join(out)


def _repair_greek_symbols(
    text: str,
    page: int,
    pages: Dict[int, PageTextIndex],
    repairs: List[Dict[str, Any]],
    block_id: str,
) -> str:
    """对照原 PDF 同页字符核查 LaTeX 等式中的形近希腊字母（仅当原页确有正确符号且不存在误识符号时替换）。"""
    idx = pages.get(page)
    if idx is None or '\\' not in text:
        return text
    raw_page = idx.raw
    pair_map = {p[0]: p for p in _GREEK_PAIRS}

    def _sub(match: re.Match) -> str:
        wrong_cmd, val = match.group(1), match.group(2)
        _, wrong_uni, right_cmd, right_uni = pair_map[wrong_cmd]
        has_right = bool(re.search(re.escape(right_uni) + r'\s*=\s*' + re.escape(val) + r'(?!\d)', raw_page))
        has_wrong = bool(re.search(re.escape(wrong_uni) + r'\s*=\s*' + re.escape(val) + r'(?!\d)', raw_page))
        if has_right and not has_wrong:
            repairs.append({
                'block_id': block_id,
                'page': page,
                'rule': 'greek_ocr',
                'from': f'\\{wrong_cmd}={val}',
                'to': f'\\{right_cmd}={val}',
            })
            return match.group(0).replace('\\' + wrong_cmd, '\\' + right_cmd, 1)
        return match.group(0)

    return _GREEK_EQ_RE.sub(_sub, text)


def _repair_double_dot_numbers(
    text: str,
    page: int,
    pages: Dict[int, PageTextIndex],
    repairs: List[Dict[str, Any]],
    block_id: str,
) -> str:
    """核对形如 `1.234.56` 的双小数点数字：若原 PDF 实为 `1,234.56` 则还原千分位逗号；若原稿真写错则保持不动。"""
    idx = pages.get(page)
    if idx is None or '.' not in text:
        return text
    compact = idx.compact

    def _sub(match: re.Match) -> str:
        bad = match.group(0)
        fixed = f'{match.group(1)},{match.group(2)}.{match.group(3)}'
        if fixed in compact and bad not in compact:
            repairs.append({'block_id': block_id, 'page': page, 'rule': 'thousands_comma', 'from': bad, 'to': fixed})
            return fixed
        return bad

    return _DOUBLE_DOT_NUM_RE.sub(_sub, text)


def repair_blocks_with_pdf(
    blocks: List[Dict[str, Any]],
    pdf_path: Path,
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """使用原版 PDF 原生文字层对全部文本块进行无损补洞与符号校准。

    返回 `(校准后的新文本块列表, 修复审计日志列表)`，绝不原地修改入参列表。
    """
    pages = build_pdf_page_indices(pdf_path)
    if not pages:
        return blocks, []

    repairs: List[Dict[str, Any]] = []
    repaired_blocks: List[Dict[str, Any]] = []

    for block in blocks:
        text = block['text']
        page = block['page']
        block_id = block['id']
        btype = block.get('type')

        # 独立公式块（equation）与无题注纯图片占位块不跑正文 Diff，仅做必要的希腊字母核对。
        if btype == 'table':
            text = _repair_table_block(text, page, pages, repairs, block_id)
            text = _repair_double_dot_numbers(text, page, pages, repairs, block_id)
        elif btype != 'equation' and not text.startswith(IMAGE_PLACEHOLDER_PREFIX):
            text = repair_segment_by_diff(text, page, pages, repairs, block_id)
            text = _repair_double_dot_numbers(text, page, pages, repairs, block_id)

        text = _repair_greek_symbols(text, page, pages, repairs, block_id)
        if text != block['text']:
            repaired_blocks.append({**block, 'text': text})
        else:
            repaired_blocks.append(block)

    if repairs:
        log.info('原 PDF 原生文字层校准完成（%s）：共自动修复 %d 处解析失真', pdf_path.name, len(repairs))
    return repaired_blocks, repairs
