"""利用原 PDF 原生文字层，通过局部 Diff 对齐对 MinerU 解析出的文本块做自动补洞与 OCR 纠错。

设计原则（通用、精准、零误伤）：
- 不靠穷举词表/句式正则猜“洞前后是什么词”，而是把 MinerU 文本块与原 PDF 同页底层文字
  做局部字符 Diff 对齐：只要左右上下文一致、中间出现缺漏或典型 OCR 单字误识，即自动校准；
- 绝不删除 MinerU 已有内容（防止原 PDF 缺少图片公式/扫描字时反删正文），也绝不改写
  `$...$` / `$$...$$` 公式与 HTML 标签，避免被 Word MathType 乱码污染；
- 严格白名单校验回填内容（合法编号/数值/单位/缩写、非页码孤立行、非乱码），作者真实笔误
  在原 PDF 与 MinerU 中一致，Diff 不会触发任何修改；
- 纯扫描件 PDF（原生文字极少）或无法读取的文件自动跳过，保证零副作用。
"""
import difflib
import logging
import re
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

from .models import PDFIUM_LOCK

log = logging.getLogger('review.pdf_repair')

# 1:1 标点宽窄与连接符归一化，仅用于 Diff 对齐（保留 MinerU 原中文标点）。
_PUNCT_NORM = str.maketrans({
    '（': '(', '）': ')',
    '，': ',', '：': ':', '；': ';',
    '！': '!', '？': '?',
    '–': '-', '—': '-', '−': '-', '－': '-',
    '～': '~',
    '“': '"', '”': '"', '‘': "'", '’': "'",
    '【': '[', '】': ']',
})

# 易混希腊字母成对映射：(MinerU 可能误识的 LaTeX, 对应 Unicode, 真实 LaTeX, 真实 Unicode)
_GREEK_PAIRS = [
    ('zeta', 'ζ', 'xi', 'ξ'),
    ('xi', 'ξ', 'zeta', 'ζ'),
    ('upsilon', 'υ', 'nu', 'ν'),
    ('nu', 'ν', 'upsilon', 'υ'),
]
_GREEK_UNICODE_PAIRS = {('ζ', 'ξ'), ('ξ', 'ζ'), ('υ', 'ν'), ('ν', 'υ')}
_GREEK_EQ_RE = re.compile(r'\\(zeta|xi|upsilon|nu)\s*=\s*([+-]?\d+(?:\.\d+)?)')

# 双小数点千分位误识（如 1.179.89 -> 1,179.89）。
_DOUBLE_DOT_NUM_RE = re.compile(r'(?<![\d.])(\d{1,3})\.(\d{3})\.(\d+)(?!\d)')

# 数字内的常见视觉 OCR 混淆（例如 202O -> 2020、0.l5 -> 0.15）。
_OCR_DIGIT_CONFUSIONS = {
    'O': '0', 'o': '0', 'D': '0', 'Q': '0',
    'l': '1', 'I': '1', 'i': '1', '|': '1',
    'S': '5', 's': '5',
    'B': '8',
    'Z': '2', 'z': '2',
    'g': '9', 'q': '9',
}

# 受保护区间（不参与 Diff，也不会被 Diff 修改）。
_LINE_HEADING_RE = re.compile(r'(?m)^#{1,6}[ \t]+')
_HTML_TAG_RE = re.compile(r'<[^>]+>')
_BLOCK_MATH_RE = re.compile(r'\$\$.*?\$\$', re.DOTALL)
_INLINE_MATH_RE = re.compile(r'(?<!\\)(?<!\$)\$(?!\$)([^$\n]+?)(?<!\\)(?<!\$)\$(?!\$)')

# HTML 表格拆分与单元格匹配。
_TABLE_BLOCK_RE = re.compile(r'(<table\b.*?</table>)', re.DOTALL | re.IGNORECASE)
_TABLE_CELL_RE = re.compile(r'(<t[dh]\b[^>]*>)(.*?)(</t[dh]>)', re.DOTALL | re.IGNORECASE)

# 字符与内容校验规则。
_BAD_CHARS_RE = re.compile(r'[\uf000-\uf8ff\ufffd\x00-\x08\x0b\x0c\x0e-\x1f]')
_SENTENCE_END_RE = re.compile(r'[。！？；]')
_ASCII_TOK_CHARS = frozenset('ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789.,-_/%#')
_NUMERIC_TOKEN_RE = re.compile(r'^[+-]?\d[\d.,]*$')
_UPPER_ACRONYM_RE = re.compile(r'^[A-Z0-9][A-Z0-9\-_]{2,15}$')
_SUBFIG_LABEL_RE = re.compile(r'^[（(]?[a-zA-Z][）)]?$')
_UNIT_PREFIX_RE = re.compile(
    r'^(?:cm|mm|km|μm|um|nm|m|kg|mg|μg|ug|g|mL|ml|L|ms|ns|min|h|s|'
    r'GPa|MPa|kPa|Pa|MHz|kHz|Hz|NTU|ppm|ppb|dB|mol|kW|MW|W|kV|V|mA|A|Ω|K)(?![A-Za-z])'
)
_ZERO_GAP_LEFT_CUES = frozenset('图表式第约达为足超于至到由从共含占增降减加（([~–—-')
_PRE_NO_SPACE_CHARS = frozenset('（([{\'"“‘，,、：:；;。！？!?\n\t-/~–—·')
_POST_NO_SPACE_CHARS = frozenset('）)]}\'"”’，,、：:；;。！？!?\n\t-/~–—·.%℃°#')


def _is_cjk(ch: str) -> bool:
    return '\u4e00' <= ch <= '\u9fff'


class _PageIndex:
    """单页原 PDF 文本的无空白索引（含 1:1 标点归一化串），支持局部对齐与原空格还原。"""

    def __init__(self, raw_text: str):
        self.raw = raw_text
        compact_chars: List[str] = []
        orig_positions: List[int] = []
        for idx, ch in enumerate(raw_text):
            if not ch.isspace():
                compact_chars.append(ch)
                orig_positions.append(idx)
        self.compact = ''.join(compact_chars)
        self.norm = self.compact.translate(_PUNCT_NORM)
        self.positions = orig_positions
        self._upper_tokens: Optional[Set[str]] = None

    def upper_tokens(self) -> Set[str]:
        """延迟提取本页所有大写缩写/代码词（用于表格短单元格单字 OCR 校对）。"""
        if self._upper_tokens is None:
            self._upper_tokens = {
                m.group(0)
                for m in re.finditer(r'(?<![A-Za-z0-9])[A-Z0-9][A-Z0-9\-_]{2,15}(?![A-Za-z0-9])', self.raw)
                if sum(c.isupper() for c in m.group(0)) >= 2
            }
        return self._upper_tokens

    def slice_original(self, c_start: int, c_end: int) -> str:
        """把 compact 串中的 [c_start, c_end) 还原为原 PDF 中带自然空格的字符串。"""
        if c_start >= c_end or c_start < 0 or c_end > len(self.positions):
            return ''
        raw_slice = self.raw[self.positions[c_start]:self.positions[c_end - 1] + 1]
        return re.sub(r'\s+', ' ', raw_slice).strip()

    def raw_substring(self, c_start: int, c_end: int) -> str:
        if c_start >= c_end or c_start < 0 or c_end > len(self.positions):
            return ''
        return self.raw[self.positions[c_start]:self.positions[c_end - 1] + 1]

    def has_space_between(self, c_left: int, c_right: int) -> bool:
        """判断 compact 中相邻两个字符在原 PDF 中间是否存在空白。"""
        if c_left < 0 or c_right >= len(self.positions) or c_left >= c_right:
            return False
        return (self.positions[c_right] - self.positions[c_left]) > 1

    def is_standalone_line(self, c_start: int, c_end: int) -> bool:
        """判断 [c_start, c_end) 在原 PDF 中是否独占一整行（典型特征：页码、页眉、页脚）。"""
        if c_start >= c_end or c_start < 0 or c_end > len(self.positions):
            return False
        raw_s = self.positions[c_start]
        raw_e = self.positions[c_end - 1] + 1
        prev_nl = self.raw.rfind('\n', 0, raw_s)
        before_empty = self.raw[prev_nl + 1:raw_s].strip() == ''
        next_nl = self.raw.find('\n', raw_e)
        after_slice = self.raw[raw_e:] if next_nl == -1 else self.raw[raw_e:next_nl]
        after_empty = after_slice.strip() == ''
        return before_empty and after_empty

    def is_part_of_standalone_page_number(self, c_start: int, c_end: int) -> bool:
        """判断 [c_start, c_end) 是否属于某行孤立页码（含截出其中一位数字的情况，如从孤立行 '52' 截出 '2'）。"""
        if c_start >= c_end or c_start < 0 or c_end > len(self.positions):
            return False
        if not self.compact[c_start:c_end].isdigit():
            return False
        s, e = c_start, c_end
        while s > 0 and self.positions[s] == self.positions[s - 1] + 1 and self.compact[s - 1].isdigit():
            s -= 1
        while e < len(self.positions) and self.positions[e] == self.positions[e - 1] + 1 and self.compact[e].isdigit():
            e += 1
        return (e - s) <= 4 and self.is_standalone_line(s, e)


class _TextView:
    """MinerU 文本的归一化对齐视图：自动跳过公式/HTML/标题前缀，保留原字符下标映射。"""

    def __init__(self, text: str):
        self.raw = text
        skip_mask = _build_skip_mask(text)
        self.skip_mask = skip_mask
        norm_chars: List[str] = []
        orig_positions: List[int] = []
        for idx, ch in enumerate(text):
            if ch.isspace() or skip_mask[idx]:
                continue
            norm_chars.append(ch.translate(_PUNCT_NORM))
            orig_positions.append(idx)
        self.norm = ''.join(norm_chars)
        self.positions = orig_positions


def _build_skip_mask(text: str) -> bytearray:
    """标记不参与 Diff 的区间（Markdown # 前缀、HTML 标签、$$...$$ 与 $...$ 公式）。"""
    mask = bytearray(len(text))
    for pat in (_LINE_HEADING_RE, _HTML_TAG_RE, _BLOCK_MATH_RE, _INLINE_MATH_RE):
        for m in pat.finditer(text):
            for k in range(m.start(), m.end()):
                mask[k] = 1
    return mask


def extract_native_pages(pdf_path: Path) -> Dict[int, _PageIndex]:
    """用 pypdfium2 提取 PDF 每一页（1-based）的原生文字层；扫描页或读取失败自动跳过。"""
    try:
        import pypdfium2 as pdfium
    except ImportError:
        return {}
    pages: Dict[int, _PageIndex] = {}
    doc = None
    with PDFIUM_LOCK:
        try:
            doc = pdfium.PdfDocument(str(pdf_path))
            for i in range(len(doc)):
                page = doc[i]
                tp = None
                try:
                    tp = page.get_textpage()
                    txt = (tp.get_text_range() or '').replace('\r\n', '\n').replace('\r', '\n')
                    idx = _PageIndex(txt)
                    if len(idx.compact) >= 20:
                        pages[i + 1] = idx
                finally:
                    if tp is not None:
                        tp.close()
                    page.close()
        except Exception as e:  # noqa: BLE001
            log.debug('跳过原生 PDF 文本提取（%s）：%s', pdf_path, e)
            return {}
        finally:
            if doc is not None:
                doc.close()
    return pages


def _dedup_windows(windows: List[Tuple[int, int]], limit: int = 4) -> List[Tuple[int, int]]:
    out: List[Tuple[int, int]] = []
    for ws, we in windows:
        if any(
            (min(we, owe) - max(ws, ows)) > 0.5 * max(1, min(we - ws, owe - ows))
            for ows, owe in out
        ):
            continue
        out.append((ws, we))
        if len(out) >= limit:
            break
    return out


def _kgram_windows(a_norm: str, p_norm: str, k: int) -> List[Tuple[int, int]]:
    """通过 k-gram 对角线投票快速定位 MinerU 段落对应到原 PDF 页内的紧致窗口。"""
    m, n = len(a_norm), len(p_norm)
    if m < k or n < k:
        return []
    step = max(2, min(k - 1, m // 12)) if m >= 30 else 2
    hits: List[Tuple[int, int, int]] = []  # (diag, ai, pj)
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
    r = 0
    for l in range(len(hits)):
        while r < len(hits) and hits[r][0] - hits[l][0] <= band:
            r += 1
        distinct_ai = len({hits[t][1] for t in range(l, r)})
        if distinct_ai >= 2:
            if distinct_ai > best_score:
                best_score = distinct_ai
                best_clusters = [hits[l:r]]
            elif distinct_ai == best_score:
                best_clusters.append(hits[l:r])

    raw_windows = [
        (
            max(0, min(pj - ai for _, ai, pj in cl) - 45),
            min(n, max(pj + (m - ai) for _, ai, pj in cl) + 60),
        )
        for cl in best_clusters
    ]
    return _dedup_windows(raw_windows, limit=4)


def _seed_windows(a_norm: str, p_norm: str) -> List[Tuple[int, int]]:
    """短文本/图题/表题回退：用最长公共子串定位所有候选窗口。"""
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
    if len(a_norm) >= 24:
        wins = _kgram_windows(a_norm, p_norm, 6)
        if wins:
            return wins
        wins = _kgram_windows(a_norm, p_norm, 4)
        if wins:
            return wins
    return _seed_windows(a_norm, p_norm)


def _is_valid_insert(
    page_idx: _PageIndex,
    p_j1: int,
    p_j2: int,
    char_before: str,
    char_after: str,
    after_tail: str,
    has_ws_gap: bool,
) -> Optional[str]:
    """校验 Diff 发现的缺失片段是否属于安全、合法的回填内容；通过返回规范化字符串，否则 None。"""
    compact_fill = page_idx.compact[p_j1:p_j2]
    if not compact_fill or len(compact_fill) > 24:
        return None
    raw_fill = page_idx.slice_original(p_j1, p_j2)
    if not raw_fill or len(raw_fill) > 32:
        return None
    if _BAD_CHARS_RE.search(raw_fill) or _SENTENCE_END_RE.search(raw_fill):
        return None

    # 原始 PDF 片段跨过多行（>1 个换行）通常是页眉/表格插队，拒绝。
    pdf_sub = page_idx.raw_substring(p_j1, p_j2)
    if pdf_sub.count('\n') > 1:
        return None

    standalone = page_idx.is_standalone_line(p_j1, p_j2)
    if standalone:
        if not has_ws_gap:
            return None
        # 即便有空白，也拒绝把孤立页码行填进普通句子中。
        if re.fullmatch(r'\d{1,4}', compact_fill) and char_before not in '图表式第共约达为于至到（(':
            return None
    elif page_idx.is_part_of_standalone_page_number(p_j1, p_j2):
        # 绝不从独占一行的页码中截取部分数字拼入正文（如跨页时把页码“52”的“2”拼成“图 3-152”）。
        return None

    # 有效信息校验：
    # 1) 含数字（覆盖编号 2-1/3-11、数值 1.85 ml/min、整数 10/12960、范围 0%、5# 和 6#、表 6.2）
    # 2) 或有空白洞时的纯大写英文缩写/单位（如 ECMWF/NDVI/MPa）
    # 3) 或紧邻括号/图/表的子图字母标号（如 (a)/（a）/a）
    has_digit = any(c.isdigit() for c in compact_fill)
    cjk_count = sum(1 for c in compact_fill if _is_cjk(c))
    if cjk_count > 3:
        return None
    if has_digit:
        # 带数字时允许少量连接词/量词/指代字（如“表 6.2”、“5# 和 6#”、“10 万”），防止整句中文混入。
        if cjk_count > 2 and not compact_fill[0] in '图表式':
            return None
    elif has_ws_gap and _UPPER_ACRONYM_RE.fullmatch(compact_fill) and sum(c.isupper() for c in compact_fill) >= 2:
        pass
    elif _SUBFIG_LABEL_RE.fullmatch(compact_fill) and (char_before in '图表式（(' or char_after in '）)'):
        pass
    else:
        return None

    # 若 MinerU 原处没有任何空格（如“约为cm”、“式（）”、“从可以看出”），做更严格的上下文约束，
    # 避免误注入上标脚注数字（如“广泛应用1，”）或英文断词连字符。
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
    page_idx: _PageIndex,
    p_j1: int,
    p_j2: int,
) -> str:
    """根据左右字符类型与原 PDF 空白情况，输出干净自然的回填片段。"""
    # 前导空格
    if not char_before or char_before in _PRE_NO_SPACE_CHARS:
        pre_space = ''
    elif _is_cjk(char_before) and (_is_cjk(fill[0]) or fill[0] in '（('):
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

    # 后随空格
    if not char_after or char_after in _POST_NO_SPACE_CHARS:
        post_space = ''
    elif (_is_cjk(fill[-1]) or fill[-1] in '）)') and _is_cjk(char_after):
        post_space = ''
    elif fill[-1].isdigit() and char_after.isdigit():
        post_space = ' ' if page_idx.has_space_between(p_j2 - 1, p_j2) else ''
    elif fill[-1].isascii() and fill[-1].isalpha() and char_after.isascii() and char_after.isalpha():
        post_space = ' ' if page_idx.has_space_between(p_j2 - 1, p_j2) else ''
    elif fill[-1] in '）)]' and not gap_raw and not _is_cjk(char_after):
        post_space = ''
    else:
        post_space = ' '

    return f'{pre_space}{fill}{post_space}'


def _expand_ascii_token_in_view(view: _TextView, i1: int, i2: int) -> Tuple[int, int, str]:
    """把 Diff 的替换区间向外扩展到完整的连续 ASCII 词（不跨越空格或跳过区间）。"""
    n = len(view.positions)
    s, e = i1, i2
    while s > 0 and view.positions[s] == view.positions[s - 1] + 1 and view.raw[view.positions[s - 1]] in _ASCII_TOK_CHARS:
        s -= 1
    while e < n and view.positions[e] == view.positions[e - 1] + 1 and view.raw[view.positions[e]] in _ASCII_TOK_CHARS:
        e += 1
    raw_s = view.positions[s]
    raw_e = view.positions[e - 1] + 1
    return raw_s, raw_e, view.raw[raw_s:raw_e]


def _expand_ascii_token_in_page(page_idx: _PageIndex, j1: int, j2: int) -> Tuple[int, int, str]:
    n = len(page_idx.positions)
    s, e = j1, j2
    while s > 0 and page_idx.positions[s] == page_idx.positions[s - 1] + 1 and page_idx.raw[page_idx.positions[s - 1]] in _ASCII_TOK_CHARS:
        s -= 1
    while e < n and page_idx.positions[e] == page_idx.positions[e - 1] + 1 and page_idx.raw[page_idx.positions[e]] in _ASCII_TOK_CHARS:
        e += 1
    raw_s = page_idx.positions[s]
    raw_e = page_idx.positions[e - 1] + 1
    return raw_s, raw_e, page_idx.raw[raw_s:raw_e]


def _classify_ocr_replace(old_tok: str, new_tok: str, page_idx: _PageIndex) -> Optional[str]:
    """判断一对 ASCII 词差异是否属于高置信视觉 OCR 误识；返回规则名或 None。"""
    if not old_tok or not new_tok or old_tok == new_tok:
        return None
    if _BAD_CHARS_RE.search(new_tok) or not (old_tok.isascii() and new_tok.isascii()):
        return None

    # 1) 千分位逗号误识为小数点（1.179.89 -> 1,179.89）
    m = _DOUBLE_DOT_NUM_RE.fullmatch(old_tok)
    if m and f'{m.group(1)},{m.group(2)}.{m.group(3)}' == new_tok:
        return 'diff_thousands_comma'

    # 2) 数字里的单字混淆（202O -> 2020、0.l5 -> 0.15）
    if len(old_tok) == len(new_tok) and len(old_tok) >= 2 and _NUMERIC_TOKEN_RE.fullmatch(new_tok):
        diffs = [(a, b) for a, b in zip(old_tok, new_tok) if a != b]
        if len(diffs) == 1 and _OCR_DIGIT_CONFUSIONS.get(diffs[0][0]) == diffs[0][1]:
            return 'diff_numeric_ocr'

    # 3) 大写缩写/技术代号单字母 OCR 误识（如 ECMWE -> ECMWF、M0DIS -> MODIS）
    if (
        len(old_tok) == len(new_tok)
        and 3 <= len(old_tok) <= 16
        and _UPPER_ACRONYM_RE.fullmatch(new_tok)
        and sum(c.isupper() for c in new_tok) >= 2
        and re.fullmatch(r'[A-Za-z0-9\-_]+', old_tok)
    ):
        diffs = [(a, b) for a, b in zip(old_tok, new_tok) if a != b]
        if len(diffs) == 1:
            # 确认错词本身在原 PDF 这一页并不存在，杜绝误改两个真实并存的相似代号（如 RCP45/RCP85）。
            if not re.search(r'(?<![A-Za-z0-9])' + re.escape(old_tok) + r'(?![A-Za-z0-9])', page_idx.raw):
                return 'diff_acronym_ocr'

    return None


def _extract_edits_from_window(
    view: _TextView,
    page_idx: _PageIndex,
    w_start: int,
    w_end: int,
) -> Tuple[int, int, int, List[Tuple[int, int, str, Dict[str, Any]]]]:
    """对单个候选窗口做 SequenceMatcher 对齐，返回 (匹配字数, 首个匹配位置, 最后匹配位置, 建议编辑列表)。"""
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
            # 仅用 >=4 字的连续锚点界定跨页起止位置，避免未匹配前/后半截里的单个巧合字（如“的”“。”）拉偏切分点。
            if seg_len >= 4:
                first_matched_i = min(first_matched_i, i1)
                last_matched_i = max(last_matched_i, i2)

    min_match = min(6, len(a_norm))
    if matched_chars < min_match:
        return matched_chars, first_matched_i, last_matched_i, []

    # 对短文本要求更高比例匹配，长跨页段落放宽至已匹配子段即可。
    coverage = matched_chars / max(1, len(a_norm))
    if coverage < 0.55 and matched_chars < 15:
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
        left_eq = pi2 - pi1
        right_eq = ni2 - ni1
        if left_eq < 1 or right_eq < 1 or (left_eq < 2 and right_eq < 2):
            continue

        if tag == 'insert':
            # 左右两个字符在原 MinerU 文本中之间只能是纯空白（不能跨过被跳过的 $...$ 公式或 HTML 标签）。
            left_raw_pos = view.positions[i1 - 1]
            right_raw_pos = view.positions[i1]
            gap_start = left_raw_pos + 1
            gap_end = right_raw_pos
            gap_raw = text[gap_start:gap_end]
            if gap_raw.strip() != '':
                continue

            # 若段首/段尾锚点仅 1-2 字（如“图 试样尺度…”、“绝对强度约为 。”），贴近紧邻锚点防止跨句误吸。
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
            raw_s = view.positions[i1]
            raw_e = view.positions[i2 - 1] + 1
            if any(view.skip_mask[k] for k in range(raw_s, raw_e)):
                continue

            p_j1, p_j2 = w_start + j1, w_start + j2

            # 1) 正文中的易混 Unicode 希腊字母（如 ζ <-> ξ）
            if (i2 - i1) == 1 and (j2 - j1) == 1:
                old_ch = text[raw_s]
                new_ch = page_idx.raw[page_idx.positions[p_j1]]
                if (old_ch, new_ch) in _GREEK_UNICODE_PAIRS and (left_eq + right_eq) >= 4:
                    edits.append((raw_s, raw_e, new_ch, {'rule': 'diff_greek_ocr', 'from': old_ch, 'to': new_ch}))
                    continue

            # 2) ASCII 词内的视觉 OCR 误识（ECMWE->ECMWF、1.179.89->1,179.89、202O->2020）
            if (left_eq + right_eq) < 4:
                continue
            tok_raw_s, tok_raw_e, old_tok = _expand_ascii_token_in_view(view, i1, i2)
            _, _, new_tok = _expand_ascii_token_in_page(page_idx, p_j1, p_j2)
            # 剥离边界处的孤立逗号/句号（避免“ECMWE,”与“ECMWF，”因标点宽窄不同导致长度不等）。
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
    view: _TextView,
    page_idx: _PageIndex,
) -> Tuple[int, int, int, List[Tuple[int, int, str, Dict[str, Any]]]]:
    """在单页内定位候选窗口并提取一致、无歧义的编辑列表。"""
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

    # 多处同分候选窗口时，只采纳所有候选窗口完全一致的编辑，有歧义则放弃。
    common_keys = set((s, e, rep) for s, e, rep, _ in tied[0][3])
    for _, _, _, ed_list in tied[1:]:
        common_keys &= set((s, e, rep) for s, e, rep, _ in ed_list)
    agreed_edits = [ed for ed in tied[0][3] if (ed[0], ed[1], ed[2]) in common_keys]
    return best_match, tied[0][1], tied[0][2], agreed_edits


def _apply_edits(
    text: str,
    edits: List[Tuple[int, int, str, Dict[str, Any]]],
    repairs: List[Dict[str, Any]],
    bid: str,
    page: int,
) -> str:
    if not edits:
        return text
    edits_sorted = sorted(edits, key=lambda x: (x[0], x[1]))
    out: List[str] = []
    pos = 0
    for raw_s, raw_e, replacement, meta in edits_sorted:
        if raw_s < pos:
            continue  # 跳过重叠编辑
        out.append(text[pos:raw_s])
        out.append(replacement)
        pos = raw_e
        repairs.append({'block_id': bid, 'page': page, **meta})
    out.append(text[pos:])
    return ''.join(out)


def _repair_segment_by_diff(
    text: str,
    page: int,
    pages: Dict[int, _PageIndex],
    repairs: List[Dict[str, Any]],
    bid: str,
    allow_cross_page: bool = True,
) -> str:
    """用局部 Diff 对齐修复一段纯文本（自动跳过公式/HTML，支持跨页长段落前后半截双向续接）。"""
    view = _TextView(text)
    if len(view.norm) < 4:
        return text

    # 优先比对当前页；若匹配度偏低（如 MinerU 页码偏差或跨页），再尝试相邻页选最佳。
    best_page = page
    best_matched = 0
    best_first_i = len(view.norm)
    best_last_i = 0
    best_edits: List[Tuple[int, int, str, Dict[str, Any]]] = []

    cur_idx = pages.get(page)
    if cur_idx is not None:
        best_matched, best_first_i, best_last_i, best_edits = _align_against_page(view, cur_idx)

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

    # 跨页续接 1：主匹配落在当前页、但后半截仍有 >=6 字未匹配 → 交给下一页补后半截。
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
        head_fixed = _apply_edits(text[:cut_raw], head_edits, repairs, bid, best_page)
        tail_fixed = _repair_segment_by_diff(text[cut_raw:], page + 1, pages, repairs, bid, allow_cross_page=False)
        return head_fixed + tail_fixed

    # 跨页续接 2：主匹配落在下一页（后半截更长）、但前半截仍有 >=6 字未匹配 → 交给当前页补前半截。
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
        head_fixed = _repair_segment_by_diff(text[:cut_raw], page, pages, repairs, bid, allow_cross_page=False)
        tail_fixed = _apply_edits(text[cut_raw:], tail_edits, repairs, bid, best_page)
        return head_fixed + tail_fixed

    return _apply_edits(text, best_edits, repairs, bid, best_page)


def _repair_isolated_acronym(text: str, page: int, pages: Dict[int, _PageIndex], repairs: List[Dict[str, Any]], bid: str) -> str:
    """对表格短单元格里的独立大写缩写做单字母 OCR 校对（如 <td>ECMWE</td> -> <td>ECMWF</td>）。"""
    stripped = text.strip()
    if not (3 <= len(stripped) <= 16 and re.fullmatch(r'[A-Za-z0-9\-_]+', stripped) and sum(c.isupper() for c in stripped) >= 2):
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
            repairs.append({'block_id': bid, 'page': p, 'rule': 'table_acronym_ocr', 'from': stripped, 'to': fixed})
            return text.replace(stripped, fixed, 1)
    return text


def _repair_table_block(text: str, page: int, pages: Dict[int, _PageIndex], repairs: List[Dict[str, Any]], bid: str) -> str:
    """表格块拆分修复：表题/表注走完整 Diff 对齐；表内长单元格走 Diff，短单元格校对独立缩写。"""
    parts = _TABLE_BLOCK_RE.split(text)
    out: List[str] = []
    for part in parts:
        if not part:
            continue
        if _TABLE_BLOCK_RE.fullmatch(part):
            def _fix_cell(m: re.Match) -> str:
                open_tag, inner, close_tag = m.group(1), m.group(2), m.group(3)
                cell_view = _TextView(inner)
                # 仅对含连续中文叙述的长单元格做 Diff，避免纯数值单元格错配相邻列。
                if len(cell_view.norm) >= 6 and sum(1 for c in cell_view.norm if _is_cjk(c)) >= 4:
                    fixed = _repair_segment_by_diff(inner, page, pages, repairs, bid, allow_cross_page=False)
                else:
                    fixed = _repair_isolated_acronym(inner, page, pages, repairs, bid)
                return f'{open_tag}{fixed}{close_tag}'

            out.append(_TABLE_CELL_RE.sub(_fix_cell, part))
        else:
            out.append(_repair_segment_by_diff(part, page, pages, repairs, bid))
    return ''.join(out)


def _repair_greek_symbols(text: str, page: int, pages: Dict[int, _PageIndex], repairs: List[Dict[str, Any]], bid: str) -> str:
    """校对 LaTeX 公式/表格中 MinerU 易混希腊字母（如原 PDF 为 ξ=0.7 而 MinerU 识别为 \\zeta=0.7）。"""
    idx = pages.get(page)
    if idx is None or '\\' not in text:
        return text
    raw_page = idx.raw
    pair_map = {p[0]: p for p in _GREEK_PAIRS}

    def _sub(m: re.Match) -> str:
        wrong_cmd, val = m.group(1), m.group(2)
        _, wrong_uni, right_cmd, right_uni = pair_map[wrong_cmd]
        has_right = bool(re.search(re.escape(right_uni) + r'\s*=\s*' + re.escape(val) + r'(?!\d)', raw_page))
        has_wrong = bool(re.search(re.escape(wrong_uni) + r'\s*=\s*' + re.escape(val) + r'(?!\d)', raw_page))
        if has_right and not has_wrong:
            repairs.append({'block_id': bid, 'page': page, 'rule': 'greek_ocr', 'from': f'\\{wrong_cmd}={val}', 'to': f'\\{right_cmd}={val}'})
            return m.group(0).replace('\\' + wrong_cmd, '\\' + right_cmd, 1)
        return m.group(0)

    return _GREEK_EQ_RE.sub(_sub, text)


def _repair_double_dot_numbers(text: str, page: int, pages: Dict[int, _PageIndex], repairs: List[Dict[str, Any]], bid: str) -> str:
    """兜底校对短表格单元格里的千分位逗号误识（如 <td>1.179.89</td> -> <td>1,179.89</td>）。"""
    idx = pages.get(page)
    if idx is None or '.' not in text:
        return text
    compact = idx.compact

    def _sub(m: re.Match) -> str:
        bad = m.group(0)
        fixed = f'{m.group(1)},{m.group(2)}.{m.group(3)}'
        if fixed in compact and bad not in compact:
            repairs.append({'block_id': bid, 'page': page, 'rule': 'thousands_comma', 'from': bad, 'to': fixed})
            return fixed
        return bad

    return _DOUBLE_DOT_NUM_RE.sub(_sub, text)


def repair_blocks_with_pdf(blocks: List[Dict[str, Any]], pdf_path: Path) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """结合原 PDF 原生文字层，通过局部 Diff 对齐与符号校准修复 MinerU 解析失真。

    返回 (校准后的新 blocks 列表, 修复审计记录列表)。不修改入参对象。
    """
    pages = extract_native_pages(pdf_path)
    if not pages:
        return blocks, []
    repairs: List[Dict[str, Any]] = []
    repaired_blocks: List[Dict[str, Any]] = []
    for block in blocks:
        text = block['text']
        page = block['page']
        bid = block['id']
        btype = block.get('type')

        # 跳过纯公式块（equation）与自动生成的无题注图片占位符。
        if btype == 'table':
            text = _repair_table_block(text, page, pages, repairs, bid)
            text = _repair_double_dot_numbers(text, page, pages, repairs, bid)
        elif btype != 'equation' and not text.startswith('[本页包含 '):
            text = _repair_segment_by_diff(text, page, pages, repairs, bid)
            text = _repair_double_dot_numbers(text, page, pages, repairs, bid)

        text = _repair_greek_symbols(text, page, pages, repairs, bid)
        if text != block['text']:
            repaired_blocks.append({**block, 'text': text})
        else:
            repaired_blocks.append(block)

    if repairs:
        log.info('原 PDF 原生文字层 Diff 校准完成（%s）：共修复 %d 处解析失真', pdf_path.name, len(repairs))
    return repaired_blocks, repairs
