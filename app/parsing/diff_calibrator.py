"""Step 3a-2 · 基于原 PDF 原生文字层的局部字符级 Diff 对齐、安全补洞与跨页续接算法。

核心算法思路：
1. 快速窗口定位：对长段落采用 k-gram 对角线投票聚类定位原 PDF 同页内的候选窗口；短文本回退到最长公共子串定位；
2. 局部字符级对齐：在候选窗口上运行 `difflib.SequenceMatcher`，仅采纳左右两侧均有确定相同上下文锚点（`equal`）夹持的差异；
3. 安全补洞（只增不删）：
   - 绝不删除 MinerU 已有文字（防止原 PDF 缺扫描字时反删正文）；
   - 严格校验待补回内容（合法编号、数值、单位、大写缩写或子图标号，拒绝乱码、整句中文、跨多行页眉及独占一行的页码）；
   - 无空白间隙处启用更严格的上下文门卫，防止把原 PDF 中的上标引用序号误塞进正文；
4. 跨页段落双向续接：当跨页合并的长段落在当前页匹配了前半截、后半截未匹配（或反之匹配到下一页后半截、前半截未匹配）时，
   自动切分未匹配半截递归对齐相邻页，完整修复跨页段落首尾两端的解析缺漏。
"""
import difflib
import re
from typing import Any, Dict, List, Optional, Tuple

from .page_text_index import PageTextIndex, TextView, is_cjk

# 字符合法性与内容类别判定规则
_BAD_CHARS_RE = re.compile(r'[\uf000-\uf8ff\ufffd\x00-\x08\x0b\x0c\x0e-\x1f]')
_SENTENCE_END_RE = re.compile(r'[。！？；]')
_ASCII_TOK_CHARS = frozenset('ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789.,-_/%#')
_NUMERIC_TOKEN_RE = re.compile(r'^[+-]?\d[\d.,]*$')
_UPPER_ACRONYM_RE = re.compile(r'^[A-Z0-9][A-Z0-9\-_]{2,15}$')
_SUBFIG_LABEL_RE = re.compile(r'^[（(]?[a-zA-Z][）)]?$')
_DOUBLE_DOT_NUM_RE = re.compile(r'(?<![\d.])(\d{1,3})\.(\d{3})\.(\d+)(?!\d)')

# 常见计量单位前缀（用于识别紧贴单位前被漏掉的数值，例如“约为cm”→“约为 8 cm”）。
_UNIT_PREFIX_RE = re.compile(
    r'^(?:cm|mm|km|μm|um|nm|m|kg|mg|μg|ug|g|mL|ml|L|ms|ns|min|h|s|'
    r'GPa|MPa|kPa|Pa|MHz|kHz|Hz|NTU|ppm|ppb|dB|mol|kW|MW|W|kV|V|mA|A|Ω|K)(?![A-Za-z])'
)

# 零空白间隙允许补洞的左侧引导字与首尾空白排版控制集
_ZERO_GAP_LEFT_CUES = frozenset('图表式第约达为足超于至到由从共含占增降减加（([~–—-')
_PRE_NO_SPACE_CHARS = frozenset('（([{\'"“‘，,、：:；;。！？!?\n\t-/~–—·')
_POST_NO_SPACE_CHARS = frozenset('）)]}\'"”’，,、：:；;。！？!?\n\t-/~–—·.%℃°#')

# 数字内部典型单字符视觉混淆映射（例如 202O -> 2020、0.l5 -> 0.15）。
_OCR_DIGIT_CONFUSIONS = {
    'O': '0', 'o': '0', 'D': '0', 'Q': '0',
    'l': '1', 'I': '1', 'i': '1', '|': '1',
    'S': '5', 's': '5',
    'B': '8',
    'Z': '2', 'z': '2',
    'g': '9', 'q': '9',
}

# 正文中易混淆的单字符 Unicode 希腊字母对
_GREEK_UNICODE_PAIRS = frozenset({('ζ', 'ξ'), ('ξ', 'ζ'), ('υ', 'ν'), ('ν', 'υ')})


def _dedup_windows(windows: List[Tuple[int, int]], limit: int = 4) -> List[Tuple[int, int]]:
    """去除高度重叠的候选区间，最多保留得分最高的 `limit` 个候选窗口。"""
    out: List[Tuple[int, int]] = []
    for ws, we in windows:
        if any((min(we, owe) - max(ws, ows)) > 0.5 * max(1, min(we - ws, owe - ows)) for ows, owe in out):
            continue
        out.append((ws, we))
        if len(out) >= limit:
            break
    return out


def _kgram_windows(a_norm: str, p_norm: str, k: int) -> List[Tuple[int, int]]:
    """利用 k-gram 对角线偏移聚类，在整页文本中快速框定段落对应的紧致窗口。"""
    m, n = len(a_norm), len(p_norm)
    if m < k or n < k:
        return []
    step = max(2, min(k - 1, m // 12)) if m >= 30 else 2
    hits: List[Tuple[int, int, int]] = []  # (diagonal_offset, a_pos, page_pos)
    for ai in range(0, m - k + 1, step):
        gram = a_norm[ai:ai + k]
        positions: List[int] = []
        start = 0
        while True:
            pj = p_norm.find(gram, start)
            if pj == -1:
                break
            positions.append(pj)
            if len(positions) > 6:
                break
            start = pj + 1
        if 1 <= len(positions) <= 6:
            for pj in positions:
                hits.append((pj - ai, ai, pj))
    if len(hits) < 2:
        return []

    hits.sort(key=lambda x: x[0])
    band = max(80, min(240, m // 2))
    best_score = 0
    best_clusters: List[List[Tuple[int, int, int]]] = []
    right = 0
    for left in range(len(hits)):
        while right < len(hits) and hits[right][0] - hits[left][0] <= band:
            right += 1
        distinct_ai = len({hits[t][1] for t in range(left, right)})
        if distinct_ai >= 2:
            if distinct_ai > best_score:
                best_score = distinct_ai
                best_clusters = [hits[left:right]]
            elif distinct_ai == best_score:
                best_clusters.append(hits[left:right])

    raw_windows = [
        (
            max(0, min(pj - ai for _, ai, pj in cl) - 45),
            min(n, max(pj + (m - ai) for _, ai, pj in cl) + 60),
        )
        for cl in best_clusters
    ]
    return _dedup_windows(raw_windows, limit=4)


def _seed_windows(a_norm: str, p_norm: str) -> List[Tuple[int, int]]:
    """短文本（如图题、表题）回退策略：用最长公共子串作为种子定位候选窗口。"""
    m, n = len(a_norm), len(p_norm)
    if m < 4 or n < 4:
        return []
    sm = difflib.SequenceMatcher(None, a_norm, p_norm, autojunk=False)
    match = sm.find_longest_match(0, m, 0, n)
    if match.size < min(4, m):
        return []
    seed = a_norm[match.a:match.a + match.size]
    raw_windows: List[Tuple[int, int]] = []
    start = 0
    while len(raw_windows) < 6:
        pj = p_norm.find(seed, start)
        if pj == -1:
            break
        raw_windows.append((max(0, pj - match.a - 32), min(n, pj + (m - match.a) + 32)))
        start = pj + 1
    return _dedup_windows(raw_windows, limit=4)


def _find_candidate_windows(a_norm: str, p_norm: str) -> List[Tuple[int, int]]:
    """按段落长度分级挑选候选对齐窗口。"""
    if len(a_norm) >= 24:
        wins = _kgram_windows(a_norm, p_norm, 6)
        if wins:
            return wins
        wins = _kgram_windows(a_norm, p_norm, 4)
        if wins:
            return wins
    return _seed_windows(a_norm, p_norm)


def _is_valid_insert(
    page_idx: PageTextIndex,
    p_j1: int,
    p_j2: int,
    char_before: str,
    char_after: str,
    after_tail: str,
    has_ws_gap: bool,
) -> Optional[str]:
    """安全校验待回填片段：仅放行短小合法的编号、数值、单位、缩写或子图标号，拦截页码与噪声。"""
    compact_fill = page_idx.compact[p_j1:p_j2]
    if not compact_fill or len(compact_fill) > 24:
        return None
    raw_fill = page_idx.slice_original(p_j1, p_j2)
    if not raw_fill or len(raw_fill) > 32:
        return None
    if _BAD_CHARS_RE.search(raw_fill) or _SENTENCE_END_RE.search(raw_fill):
        return None

    # 跨越超过 1 个换行符通常是跨栏、页眉或浮动表文字插队，直接拒绝。
    if page_idx.raw_substring(p_j1, p_j2).count('\n') > 1:
        return None

    # 拦截原 PDF 中独占一行的页码/页眉，或从独立页码行中截出的部分数字。
    if page_idx.is_standalone_line(p_j1, p_j2):
        if not has_ws_gap:
            return None
        if re.fullmatch(r'\d{1,4}', compact_fill) and char_before not in '图表式第共约达为于至到（(':
            return None
    elif page_idx.is_part_of_standalone_page_number(p_j1, p_j2):
        return None

    # 内容白名单校验：含数字片段 / 有空白洞的大写英文缩写 / 括号旁子图字母标号
    has_digit = any(c.isdigit() for c in compact_fill)
    cjk_count = sum(1 for c in compact_fill if is_cjk(c))
    if cjk_count > 3:
        return None
    if has_digit:
        if cjk_count > 2 and compact_fill[0] not in '图表式':
            return None
    elif has_ws_gap and _UPPER_ACRONYM_RE.fullmatch(compact_fill) and sum(c.isupper() for c in compact_fill) >= 2:
        pass
    elif _SUBFIG_LABEL_RE.fullmatch(compact_fill) and (char_before in '图表式（(' or char_after in '）)'):
        pass
    else:
        return None

    # 若 MinerU 原处无任何空白间隙，要求满足明确的空括号、引导词、单位前或断裂数字上下文，防止误插上标参考文献角标。
    if not has_ws_gap:
        in_empty_brackets = (char_before in '（([' and char_after in '）)]')
        after_cue = char_before in _ZERO_GAP_LEFT_CUES
        before_unit = (char_after in '%℃°') or bool(_UNIT_PREFIX_RE.match(after_tail))
        inside_num = (
            (char_before.isdigit() or char_after.isdigit())
            and re.fullmatch(r'[0-9.\-–—~#%]+', compact_fill) is not None
        )
        if not (in_empty_brackets or after_cue or before_unit or inside_num):
            return None

    return raw_fill


def _format_insert(
    fill: str,
    char_before: str,
    char_after: str,
    gap_raw: str,
    page_idx: PageTextIndex,
    p_j1: int,
    p_j2: int,
) -> str:
    """结合左右邻接字符类别与原 PDF 空白分布，为补洞片段添加自然的中英文排版间距。"""
    if not char_before or char_before in _PRE_NO_SPACE_CHARS:
        pre_space = ''
    elif is_cjk(char_before) and (is_cjk(fill[0]) or fill[0] in '（('):
        pre_space = ''
    elif char_before.isdigit() and fill[0] in '.%℃°#':
        pre_space = ''
    elif char_before.isdigit() and fill[0].isdigit():
        pre_space = ' ' if page_idx.has_space_between(p_j1 - 1, p_j1) else ''
    elif char_before.isascii() and char_before.isalpha() and fill[0].isascii() and fill[0].isalpha():
        pre_space = ' ' if page_idx.has_space_between(p_j1 - 1, p_j1) else ''
    elif char_before.isascii() and char_before.isalnum() and fill[0] in '（([':
        pre_space = ''
    else:
        pre_space = ' '

    if not char_after or char_after in _POST_NO_SPACE_CHARS:
        post_space = ''
    elif (is_cjk(fill[-1]) or fill[-1] in '）)') and is_cjk(char_after):
        post_space = ''
    elif fill[-1].isdigit() and char_after.isdigit():
        post_space = ' ' if page_idx.has_space_between(p_j2 - 1, p_j2) else ''
    elif fill[-1].isascii() and fill[-1].isalpha() and char_after.isascii() and char_after.isalpha():
        post_space = ' ' if page_idx.has_space_between(p_j2 - 1, p_j2) else ''
    elif fill[-1] in '）)]' and not gap_raw and not is_cjk(char_after):
        post_space = ''
    else:
        post_space = ' '

    return f'{pre_space}{fill}{post_space}'


def _expand_ascii_token_in_view(view: TextView, i1: int, i2: int) -> Tuple[int, int, str]:
    """将归一化视图中的单字差异向外扩展为完整的连续 ASCII 词（不跨越空白或保护掩码）。"""
    n = len(view.positions)
    s, e = i1, i2
    while s > 0 and view.positions[s] == view.positions[s - 1] + 1 and view.raw[view.positions[s - 1]] in _ASCII_TOK_CHARS:
        s -= 1
    while e < n and view.positions[e] == view.positions[e - 1] + 1 and view.raw[view.positions[e]] in _ASCII_TOK_CHARS:
        e += 1
    raw_s, raw_e = view.positions[s], view.positions[e - 1] + 1
    return raw_s, raw_e, view.raw[raw_s:raw_e]


def _expand_ascii_token_in_page(page_idx: PageTextIndex, j1: int, j2: int) -> Tuple[int, int, str]:
    """将原 PDF 页紧凑索引中的差异位置向外扩展为完整 ASCII 词。"""
    n = len(page_idx.positions)
    s, e = j1, j2
    while s > 0 and page_idx.positions[s] == page_idx.positions[s - 1] + 1 and page_idx.raw[page_idx.positions[s - 1]] in _ASCII_TOK_CHARS:
        s -= 1
    while e < n and page_idx.positions[e] == page_idx.positions[e - 1] + 1 and page_idx.raw[page_idx.positions[e]] in _ASCII_TOK_CHARS:
        e += 1
    raw_s, raw_e = page_idx.positions[s], page_idx.positions[e - 1] + 1
    return raw_s, raw_e, page_idx.raw[raw_s:raw_e]


def _classify_ocr_replace(old_tok: str, new_tok: str, page_idx: PageTextIndex) -> Optional[str]:
    """判定一对同位置 ASCII 词差异是否属于高置信度的视觉 OCR 单字误识；是则返回规则名。"""
    if not old_tok or not new_tok or old_tok == new_tok:
        return None
    if _BAD_CHARS_RE.search(new_tok) or not (old_tok.isascii() and new_tok.isascii()):
        return None

    # 1. 千分位逗号被误识为小数点（如 1.000.00 -> 1,000.00）
    m = _DOUBLE_DOT_NUM_RE.fullmatch(old_tok)
    if m and f'{m.group(1)},{m.group(2)}.{m.group(3)}' == new_tok:
        return 'diff_thousands_comma'

    # 2. 数字词内的单字符形近混淆（如 202O -> 2020、0.l5 -> 0.15）
    if len(old_tok) == len(new_tok) and len(old_tok) >= 2 and _NUMERIC_TOKEN_RE.fullmatch(new_tok):
        diffs = [(a, b) for a, b in zip(old_tok, new_tok) if a != b]
        if len(diffs) == 1 and _OCR_DIGIT_CONFUSIONS.get(diffs[0][0]) == diffs[0][1]:
            return 'diff_numeric_ocr'

    # 3. 大写技术缩写/代号的单字符 OCR 误识（前提：被替换错词在本页原 PDF 中根本不存在，避免误改并存的相似代号）
    if (
        len(old_tok) == len(new_tok)
        and 3 <= len(old_tok) <= 16
        and _UPPER_ACRONYM_RE.fullmatch(new_tok)
        and sum(c.isupper() for c in new_tok) >= 2
        and re.fullmatch(r'[A-Za-z0-9\-_]+', old_tok)
    ):
        diffs = [(a, b) for a, b in zip(old_tok, new_tok) if a != b]
        if len(diffs) == 1 and not re.search(r'(?<![A-Za-z0-9])' + re.escape(old_tok) + r'(?![A-Za-z0-9])', page_idx.raw):
            return 'diff_acronym_ocr'

    return None


def _extract_edits_from_window(
    view: TextView,
    page_idx: PageTextIndex,
    w_start: int,
    w_end: int,
) -> Tuple[int, int, int, List[Tuple[int, int, str, Dict[str, Any]]]]:
    """在单个候选窗口上执行字符对齐，提取高置信度补洞与单字纠错编辑指令。"""
    a_norm = view.norm
    win_p_norm = page_idx.norm[w_start:w_end]
    sm = difflib.SequenceMatcher(None, a_norm, win_p_norm, autojunk=False)
    opcodes = sm.get_opcodes()

    matched_chars = 0
    first_matched_i = len(a_norm)
    last_matched_i = 0
    for tag, i1, i2, _, _ in opcodes:
        if tag == 'equal':
            seg_len = i2 - i1
            matched_chars += seg_len
            # 仅用 >=4 字的连续可靠锚点界定跨页起止边界，防止未匹配半截里的单字巧合拉偏跨页切分位置。
            if seg_len >= 4:
                first_matched_i = min(first_matched_i, i1)
                last_matched_i = max(last_matched_i, i2)

    if matched_chars < min(6, len(a_norm)):
        return matched_chars, first_matched_i, last_matched_i, []
    if (matched_chars / max(1, len(a_norm))) < 0.55 and matched_chars < 15:
        return matched_chars, first_matched_i, last_matched_i, []

    edits: List[Tuple[int, int, str, Dict[str, Any]]] = []
    text = view.raw

    for idx, (tag, i1, i2, j1, j2) in enumerate(opcodes):
        if idx == 0 or idx == len(opcodes) - 1:
            continue
        prev_tag, pi1, pi2, _, _ = opcodes[idx - 1]
        next_tag, ni1, ni2, _, _ = opcodes[idx + 1]
        if prev_tag != 'equal' or next_tag != 'equal':
            continue
        left_eq, right_eq = pi2 - pi1, ni2 - ni1
        if left_eq < 1 or right_eq < 1 or (left_eq < 2 and right_eq < 2):
            continue

        if tag == 'insert':
            left_raw_pos = view.positions[i1 - 1]
            right_raw_pos = view.positions[i1]
            gap_start, gap_end = left_raw_pos + 1, right_raw_pos
            gap_raw = text[gap_start:gap_end]
            # 若左右锚点之间夹有被掩码跳过的公式或 HTML 标签，绝不在中间强插文字。
            if gap_raw.strip() != '':
                continue

            eff_j1, eff_j2 = j1, j2
            if pi1 == 0 and left_eq <= 2:
                pos = win_p_norm.rfind(a_norm[pi1:pi2], eff_j1, eff_j2)
                if pos != -1:
                    eff_j1 = pos + left_eq
            if ni2 == len(a_norm) and right_eq <= 2:
                pos = win_p_norm.find(a_norm[ni1:ni2], eff_j1, eff_j2)
                if pos != -1:
                    eff_j2 = pos
            if eff_j1 >= eff_j2:
                continue

            p_j1, p_j2 = w_start + eff_j1, w_start + eff_j2
            char_before = text[left_raw_pos]
            char_after = text[right_raw_pos]
            after_tail = text[right_raw_pos:right_raw_pos + 12]
            fill = _is_valid_insert(page_idx, p_j1, p_j2, char_before, char_after, after_tail, bool(gap_raw))
            if fill is None:
                continue

            replacement = _format_insert(fill, char_before, char_after, gap_raw, page_idx, p_j1, p_j2)
            edits.append((gap_start, gap_end, replacement, {'rule': 'diff_insert', 'filled': fill}))

        elif tag == 'replace':
            if (i2 - i1) > 2 or (j2 - j1) > 2:
                continue
            raw_s, raw_e = view.positions[i1], view.positions[i2 - 1] + 1
            if any(view.skip_mask[k] for k in range(raw_s, raw_e)):
                continue

            p_j1, p_j2 = w_start + j1, w_start + j2

            # 正文单字符易混希腊字母校准
            if (i2 - i1) == 1 and (j2 - j1) == 1:
                old_ch = text[raw_s]
                new_ch = page_idx.raw[page_idx.positions[p_j1]]
                if (old_ch, new_ch) in _GREEK_UNICODE_PAIRS and (left_eq + right_eq) >= 4:
                    edits.append((raw_s, raw_e, new_ch, {'rule': 'diff_greek_ocr', 'from': old_ch, 'to': new_ch}))
                    continue

            if (left_eq + right_eq) < 4:
                continue
            tok_raw_s, tok_raw_e, old_tok = _expand_ascii_token_in_view(view, i1, i2)
            _, _, new_tok = _expand_ascii_token_in_page(page_idx, p_j1, p_j2)
            while len(old_tok) > 1 and old_tok[0] in '.,':
                old_tok = old_tok[1:]
                tok_raw_s += 1
            while len(old_tok) > 1 and old_tok[-1] in '.,':
                old_tok = old_tok[:-1]
                tok_raw_e -= 1
            new_tok = new_tok.strip('.,')
            rule = _classify_ocr_replace(old_tok, new_tok, page_idx)
            if rule:
                edits.append((tok_raw_s, tok_raw_e, new_tok, {'rule': rule, 'from': old_tok, 'to': new_tok}))

    return matched_chars, first_matched_i, last_matched_i, edits


def _align_against_page(
    view: TextView,
    page_idx: PageTextIndex,
) -> Tuple[int, int, int, List[Tuple[int, int, str, Dict[str, Any]]]]:
    """将文本视图与单页原 PDF 对齐；若存在多个同分候选窗口，仅保留所有窗口完全一致的无歧义修改。"""
    windows = _find_candidate_windows(view.norm, page_idx.norm)
    if not windows:
        return 0, len(view.norm), 0, []

    results = [_extract_edits_from_window(view, page_idx, ws, we) for ws, we in windows]
    best_match = max(r[0] for r in results)
    if best_match == 0:
        return 0, len(view.norm), 0, []

    tied = [r for r in results if r[0] == best_match]
    if len(tied) == 1:
        return tied[0]

    common_keys = set((s, e, rep) for s, e, rep, _ in tied[0][3])
    for _, _, _, ed_list in tied[1:]:
        common_keys &= set((s, e, rep) for s, e, rep, _ in ed_list)
    agreed = [ed for ed in tied[0][3] if (ed[0], ed[1], ed[2]) in common_keys]
    return best_match, tied[0][1], tied[0][2], agreed


def _apply_edits(
    text: str,
    edits: List[Tuple[int, int, str, Dict[str, Any]]],
    repairs: List[Dict[str, Any]],
    block_id: str,
    page: int,
) -> str:
    """按位置升序将无重叠的局部编辑应用到原字符串，并追加审计记录。"""
    if not edits:
        return text
    edits_sorted = sorted(edits, key=lambda x: (x[0], x[1]))
    out: List[str] = []
    pos = 0
    for raw_s, raw_e, replacement, meta in edits_sorted:
        if raw_s < pos:
            continue
        out.append(text[pos:raw_s])
        out.append(replacement)
        pos = raw_e
        repairs.append({'block_id': block_id, 'page': page, **meta})
    out.append(text[pos:])
    return ''.join(out)


def repair_segment_by_diff(
    text: str,
    page: int,
    pages: Dict[int, PageTextIndex],
    repairs: List[Dict[str, Any]],
    block_id: str,
    allow_cross_page: bool = True,
) -> str:
    """对单段文本执行局部 Diff 对齐修复（支持当前页及跨页长段落前后半截双向续接）。"""
    view = TextView(text)
    if len(view.norm) < 4:
        return text

    best_page = page
    best_matched = 0
    best_first_i = len(view.norm)
    best_last_i = 0
    best_edits: List[Tuple[int, int, str, Dict[str, Any]]] = []

    cur_idx = pages.get(page)
    if cur_idx is not None:
        best_matched, best_first_i, best_last_i, best_edits = _align_against_page(view, cur_idx)

    # 当前页覆盖率不足时，尝试相邻页寻找更优匹配（处理页码偏移或后半截更长的跨页段落）。
    if best_matched / max(1, len(view.norm)) < 0.55:
        for alt_page in (page + 1, page - 1):
            alt_idx = pages.get(alt_page)
            if alt_idx is None:
                continue
            m_chars, first_i, last_i, edits = _align_against_page(view, alt_idx)
            if m_chars > best_matched:
                best_page, best_matched, best_first_i, best_last_i, best_edits = alt_page, m_chars, first_i, last_i, edits

    if best_matched == 0:
        return text

    # 跨页续接情形 A：主匹配在当前页，但后半截落在下一页尚未对齐 -> 切分后半截交由 page+1 继续对齐
    unmatched_tail_len = len(view.norm) - best_last_i
    if (
        allow_cross_page
        and best_page == page
        and best_matched >= 15
        and unmatched_tail_len >= 6
        and (page + 1) in pages
        and best_last_i > 0
    ):
        cut_raw = view.positions[best_last_i - 1] + 1
        head_edits = [ed for ed in best_edits if ed[1] <= cut_raw]
        head_fixed = _apply_edits(text[:cut_raw], head_edits, repairs, block_id, best_page)
        tail_fixed = repair_segment_by_diff(text[cut_raw:], page + 1, pages, repairs, block_id, allow_cross_page=False)
        return head_fixed + tail_fixed

    # 跨页续接情形 B：因后半截更长导致主匹配落在 page+1，但前半截仍在当前页 -> 切分前半截交由当前页对齐
    if (
        allow_cross_page
        and best_page == page + 1
        and best_matched >= 15
        and best_first_i >= 6
        and page in pages
        and best_first_i < len(view.positions)
    ):
        cut_raw = view.positions[best_first_i]
        tail_edits = [(s - cut_raw, e - cut_raw, rep, meta) for s, e, rep, meta in best_edits if s >= cut_raw]
        head_fixed = repair_segment_by_diff(text[:cut_raw], page, pages, repairs, block_id, allow_cross_page=False)
        tail_fixed = _apply_edits(text[cut_raw:], tail_edits, repairs, block_id, best_page)
        return head_fixed + tail_fixed

    return _apply_edits(text, best_edits, repairs, block_id, best_page)
