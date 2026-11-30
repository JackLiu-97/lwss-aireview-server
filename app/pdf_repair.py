"""利用原 PDF 原生文字层对 MinerU 解析出的文本块做定向补洞与符号校准。

设计原则（保守、精准、零误伤）：
- 绝不用原生文字层整体替换 MinerU 的公式与排版（Word 里的 MathType/图片公式在原生层可能是空白或私有编码）；
- 仅在 MinerU 明显“吞掉内容”或出现典型视觉 OCR 混淆时，拿同一页的原 PDF 原生文字做上下文锚点比对，
  确认原稿中确有清晰合法字符（无 PUA 私有码、无乱码）后才精准回填；
- 纯扫描件 PDF（原生文字极少）或无法读取的文件自动跳过，保证零副作用。

覆盖四类高频失真：
1. 丢失的图/表/公式编号：如“（表 ）”、“图 展示了”、“图 试样尺度灌浆模型”、“表 现场每轮……”；
2. 丢失的行内数值或短语：如“最大可达 ，滑移量约为cm”、“绝对强度约为 。”、“浊度在 之间……不足 。”、“从可以看出”；
3. 表格/正文里易混希腊字母视觉 OCR 偏差：如原稿为 ξ=0.7（U+03BE）却被识别成 \\zeta=0.7；
4. 千分位逗号误识为小数点：如原稿为 1,179.89 却被识别成 1.179.89。
"""
import logging
import re
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

log = logging.getLogger('review.pdf_repair')

# 易混希腊字母成对映射：(MinerU 可能误识的 LaTeX, 对应 Unicode, 真实 LaTeX, 真实 Unicode)
_GREEK_PAIRS = [
    ('zeta', 'ζ', 'xi', 'ξ'),
    ('xi', 'ξ', 'zeta', 'ζ'),
    ('upsilon', 'υ', 'nu', 'ν'),
    ('nu', 'ν', 'upsilon', 'υ'),
]
_GREEK_EQ_RE = re.compile(r'\\(zeta|xi|upsilon|nu)\s*=\s*([+-]?\d+(?:\.\d+)?)')

# 双小数点千分位误识（如 1.179.89 -> 1,179.89）。
_DOUBLE_DOT_NUM_RE = re.compile(r'(?<![\d.])(\d{1,3})\.(\d{3})\.(\d+)(?!\d)')

# 捕获“缺少编号的图/表/式引用或题注”：
# - 括号内空引用：（表 ） / （图 ） / (式 )
# - 句首或行首无号图题/表题/主语：图 展示了 / 图 试样尺度… / 表 现场每轮…
# - 句中“如图 所示 / 如表 所示 / 见图 / 见表 / 图 为 / 表 为”
_MISSING_REF_RE = re.compile(
    r'(?P<head>(?:(?<=^)|(?<=\n)|(?<=[（(])|(?<=[。！？；：，、\s])|(?<=如)|(?<=见)|(?<=详见)|(?<=由)|(?<=在)|(?<=为))'
    r'[图表式])'
    r'(?P<gap>\s+)'
    r'(?=(?:[）)，。；：、]|所示|展示|给出|列出|对比|比较|为|中|的|[\u4e00-\u9fff]{2,}))'
)

# 捕获“疑似被 MinerU 吞掉的行内数值或表/图指代”：
# 1) 谓词 + 空白 + 标点/介词/单位：可达 ， / 约为 。 / 约为cm / 在 之间 / 不足 。 / 位于 左右 / 约在 至
# 2) “从可以看出” / “其中 和 裂缝” / “均在水下 左右”
_MISSING_VAL_PATTERNS = [
    # 成对丢失（如“其中 和 裂缝”→“其中 5# 和 6# 裂缝”）
    re.compile(r'(?P<pre>(?:其中|包括))(?P<gap>\s+(?:和|与)\s+)(?=[\u4e00-\u9fff])'),
    # 动词后紧跟空白 + 标点或单位（如“最大可达 ，”、“绝对强度约为 。”、“滑移量约为cm”、“可视距离不足 。”）
    re.compile(r'(?P<pre>(?:可达|达到|约为|约|不足|超过|大于|小于|介于|范围为|为|在|位于|水下|之间|变化趋势及修正|、))'
               r'(?P<gap>\s+)'
               r'(?=(?:[，。,；;：:、]|之间|左右|以内|以上|以下|检验|裂缝|和|与|cm|mm|m/s|cm/s|mL/min|ml/min|kPa|MPa|NTU|%|°|℃))'),
    # 紧贴无空格的“约为cm / 可达mm / 不足m”（MinerU 吞掉数字及前后空格）
    re.compile(r'(?P<pre>(?:约为|可达|达到|不足|超过))(?P<gap>)(?=(?:cm|mm|m/s|cm/s|mL/min|ml/min|kPa|MPa|NTU|%)\b)'),
    # “从可以看出” / “由可见”（吞掉了“表 6.2”或“图 3-5”）
    re.compile(r'(?P<pre>(?:从|由))(?P<gap>)(?=(?:可以看出|可见|可知))'),
    # 顿号/标点后的空主语（如“， 裂缝均在水下”、“其中 和 裂缝”）
    re.compile(r'(?P<pre>(?:其中|包括|，|,))(?P<gap>\s+)(?=(?:和|与|裂缝|均在))'),
]

# 仅允许合法的图/表/式编号格式（防止把无关汉字误填入编号位）。
_REF_NUM_VALID_RE = re.compile(r'^[0-9A-Za-z][0-9A-Za-z.\-–—~()（）#]{0,15}$')
# 行内数值/短语必须含有效信息（数字/字母/#/表/图），且不含句末标点。
_VAL_HAS_CONTENT_RE = re.compile(r'[0-9A-Za-z#%表图]')
_BAD_CHARS_RE = re.compile(r'[\uf000-\uf8ff\ufffd\x00-\x08\x0b\x0c\x0e-\x1f]')


class _PageIndex:
    """单页原 PDF 文本的无空白字符索引，支持跨换行精确上下文锚点匹配并保留原空格。"""

    def __init__(self, raw_text: str):
        self.raw = raw_text
        compact_chars: List[str] = []
        orig_positions: List[int] = []
        for idx, ch in enumerate(raw_text):
            if not ch.isspace():
                compact_chars.append(ch)
                orig_positions.append(idx)
        self.compact = ''.join(compact_chars)
        self.positions = orig_positions

    def slice_original(self, c_start: int, c_end: int) -> str:
        """把 compact 串中的 [c_start, c_end) 还原为原 PDF 中带自然空格的字符串。"""
        if c_start >= c_end or c_start < 0 or c_end > len(self.positions):
            return ''
        raw_slice = self.raw[self.positions[c_start]:self.positions[c_end - 1] + 1]
        return re.sub(r'\s+', ' ', raw_slice).strip()


def extract_native_pages(pdf_path: Path) -> Dict[int, _PageIndex]:
    """用 pypdfium2 提取 PDF 每一页（1-based）的原生文字层；扫描页或读取失败自动跳过。"""
    try:
        import pypdfium2 as pdfium
    except ImportError:
        return {}
    pages: Dict[int, _PageIndex] = {}
    doc = None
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


def _strip_markup(s: str) -> str:
    """去掉 Markdown/HTML/LaTeX 轻度标记，便于与原 PDF 文本做上下文锚点匹配。"""
    s = re.sub(r'<[^>]+>', '', s)
    s = re.sub(r'\$\$?', '', s)
    s = re.sub(r'^#{1,6}\s*', '', s)
    return re.sub(r'\s+', '', s)


def _anchor_search(page_idx: _PageIndex, left: str, right: str, max_fill_chars: int) -> Optional[str]:
    """在单页 compact 文本中用左右锚点夹出缺失片段；有歧义（多处不同候选）时返回 None。"""
    c = page_idx.compact
    if left and right:
        # 优先用较长锚点，逐步回退到最短 3 字锚点，保证抗标点/空格微小差异。
        for llen in (min(len(left), 10), min(len(left), 6), min(len(left), 4), min(len(left), 3)):
            for rlen in (min(len(right), 10), min(len(right), 6), min(len(right), 4), min(len(right), 3)):
                if llen < 2 or rlen < 2 or (llen + rlen) < 5:
                    continue
                la, ra = left[-llen:], right[:rlen]
                pat = re.compile(re.escape(la) + r'(.{1,' + str(max_fill_chars) + r'}?)' + re.escape(ra))
                matches = list(pat.finditer(c))
                if not matches:
                    continue
                candidates = set()
                for m in matches:
                    orig = page_idx.slice_original(m.start(1), m.end(1))
                    if orig and not _BAD_CHARS_RE.search(orig):
                        candidates.add(orig)
                if len(candidates) == 1:
                    return next(iter(candidates))
                if len(candidates) > 1:
                    return None
        return None

    # 仅有右锚点（常见于句首/独立图题/表题，如“图 试样尺度灌浆模型”或“图 展示了……”）。
    if right and len(right) >= 5:
        for rlen in (min(len(right), 12), min(len(right), 8), min(len(right), 6)):
            ra = right[:rlen]
            # 左边要求紧接“图/表/式” + 编号
            pat = re.compile(r'([图表式])([0-9A-Za-z][0-9A-Za-z.\-–—~()（）#]{0,15})' + re.escape(ra))
            matches = list(pat.finditer(c))
            if not matches:
                continue
            candidates = {page_idx.slice_original(m.start(2), m.end(2)) for m in matches}
            candidates = {x for x in candidates if x and not _BAD_CHARS_RE.search(x)}
            if len(candidates) == 1:
                return next(iter(candidates))
    return None


def _search_pages(pages: Dict[int, _PageIndex], page: int, left: str, right: str, max_fill_chars: int) -> Optional[str]:
    """先查当前页，跨页段落再回退相邻页。"""
    for p in (page, page + 1, page - 1):
        idx = pages.get(p)
        if idx is None:
            continue
        found = _anchor_search(idx, left, right, max_fill_chars)
        if found is not None:
            return found
    return None


def _repair_missing_refs(text: str, page: int, pages: Dict[int, _PageIndex], repairs: List[Dict[str, Any]], bid: str) -> str:
    """补回丢失的图/表/公式编号（如“（表 ）”→“（表 2-1）”、“图 展示了”→“图 1-7 展示了”）。"""
    out = []
    pos = 0
    for m in _MISSING_REF_RE.finditer(text):
        head_char = m.group('head')  # '图' / '表' / '式'
        gap_start, gap_end = m.start('gap'), m.end('gap')
        before_raw = text[:gap_start]
        after_raw = text[gap_end:]

        # 仅在当前行内取左右锚点，避免跨行混入无关 HTML/题注。
        line_before = before_raw.rsplit('\n', 1)[-1]
        line_after = after_raw.split('\n', 1)[0]
        left = _strip_markup(line_before)
        right = _strip_markup(line_after)
        # 若行首紧挨“图/表/式”（left == head_char），改用纯右锚点精确匹配同页“图X-X<right>”。
        if left == head_char:
            fill = _search_pages(pages, page, '', right, max_fill_chars=16)
            # 校验原 PDF 中该编号前确实是同一个 head_char（图对图、表对表）。
            if fill:
                page_idx = pages.get(page) or pages.get(page + 1) or pages.get(page - 1)
                if page_idx and (head_char + re.sub(r'\s+', '', fill)) not in page_idx.compact:
                    fill = None
        else:
            fill = _search_pages(pages, page, left, right, max_fill_chars=16)

        if fill and _REF_NUM_VALID_RE.fullmatch(re.sub(r'\s+', '', fill)):
            # 确认原稿中编号后面是空格还是紧接标点，保持干净可读。
            after_space = '' if (after_raw and after_raw[0] in '）)，。；：、') else ' '
            replacement = f' {fill}{after_space}'
            out.append(text[pos:gap_start])
            out.append(replacement)
            pos = gap_end
            repairs.append({'block_id': bid, 'page': page, 'rule': 'missing_ref', 'head': head_char, 'filled': fill})
    out.append(text[pos:])
    return ''.join(out)


def _repair_missing_values(text: str, page: int, pages: Dict[int, _PageIndex], repairs: List[Dict[str, Any]], bid: str) -> str:
    """补回 MinerU 吞掉的行内数值/短语（如“最大可达 ，”→“最大可达 1.85 ml/min，”、“约为cm”→“约为 8 cm”）。"""
    cur = text
    for pat in _MISSING_VAL_PATTERNS:
        out = []
        pos = 0
        changed = False
        for m in pat.finditer(cur):
            gap_start, gap_end = m.start('gap'), m.end('gap')
            before_raw = cur[:gap_start]
            after_raw = cur[gap_end:]
            line_before = before_raw.rsplit('\n', 1)[-1]
            line_after = after_raw.split('\n', 1)[0]
            left = _strip_markup(line_before)
            right = _strip_markup(line_after)
            if len(left) < 2 or len(right) < 2:
                continue
            fill = _search_pages(pages, page, left, right, max_fill_chars=28)
            if (fill and len(fill) <= 32
                    and _VAL_HAS_CONTENT_RE.search(fill)
                    and not re.search(r'[。！？\n]', fill)):
                # 如果右边直接跟字母/单位（如 cm），数字后留一空格；跟标点则不加多余空格。
                pre_space = ' ' if (before_raw and before_raw[-1] not in ' （(，,、：:') else ''
                post_space = ' ' if (after_raw and re.match(r'[A-Za-z\u4e00-\u9fff]', after_raw[0])) else ''
                out.append(cur[pos:gap_start])
                out.append(f'{pre_space}{fill}{post_space}')
                pos = gap_end
                changed = True
                repairs.append({'block_id': bid, 'page': page, 'rule': 'missing_value', 'pre': m.group('pre'), 'filled': fill})
        out.append(cur[pos:])
        if changed:
            cur = ''.join(out)
    return cur


def _repair_greek_symbols(text: str, page: int, pages: Dict[int, _PageIndex], repairs: List[Dict[str, Any]], bid: str) -> str:
    """校对表格/公式中 MinerU 易混希腊字母（如原 PDF 为 ξ=0.7 而 MinerU 识别为 \\zeta=0.7）。"""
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
    """校对千分位逗号被误识为小数点的情况（如 1.179.89 → 1,179.89）。"""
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
    """结合原 PDF 原生文字层，对清洗后的 blocks 做定向补洞与符号校准。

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
        # 仅跳过纯公式块（equation）以免破坏 LaTeX；普通文本、表格、图注、代码块均可安全校验。
        if block.get('type') != 'equation':
            text = _repair_missing_refs(text, page, pages, repairs, bid)
            text = _repair_missing_values(text, page, pages, repairs, bid)
            text = _repair_double_dot_numbers(text, page, pages, repairs, bid)
        text = _repair_greek_symbols(text, page, pages, repairs, bid)
        if text != block['text']:
            repaired_blocks.append({**block, 'text': text})
        else:
            repaired_blocks.append(block)
    if repairs:
        log.info('原 PDF 原生文字层校准完成（%s）：共修复 %d 处解析失真', pdf_path.name, len(repairs))
    return repaired_blocks, repairs
