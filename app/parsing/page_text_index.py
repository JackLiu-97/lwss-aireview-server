"""Step 3a-1 · 原版 PDF 页面原生文字紧凑索引与解析块保护掩码视图。

设计职责：
- `PageTextIndex`：将原版 PDF 某一页的底层原生文字压成无空白紧凑串 `compact` 与标点归一化串 `norm`，
  同时记录每个字符回溯到原字符串的下标 `positions`，支持：
  1) 将 Diff 匹配区间精确还原为原 PDF 中带自然空格的字符串；
  2) 判断某片段在原 PDF 中是否独占一行（用于识别并过滤页眉、页脚与独立页码行，包括被局部截断的一位页码数字）；
- `TextView`：为 MinerU 解析出的文本块建立对齐视图，对 Markdown 标题前缀、`$$...$$` / `$...$` 公式与 HTML 标签建立跳过掩码，
  保证后续字符级 Diff 绝对不会破坏公式结构或 HTML 标签（防止原 PDF 底层的公式字体私有区乱码反向污染已解析好的 LaTeX）。
"""
import re
from pathlib import Path
from typing import Dict, List, Optional, Set

from ..common.pdf_engine import extract_native_page_texts
from .constants import PUNCTUATION_NORMALIZER

# 受保护区间正则（在 TextView 中被标记为跳过，不参与字符级 Diff 对齐与改写）。
_LINE_HEADING_RE = re.compile(r'(?m)^#{1,6}[ \t]+')
_HTML_TAG_RE = re.compile(r'<[^>]+>')
_BLOCK_MATH_RE = re.compile(r'\$\$.*?\$\$', re.DOTALL)
_INLINE_MATH_RE = re.compile(r'(?<!\\)(?<!\$)\$(?!\$)([^$\n]+?)(?<!\\)(?<!\$)\$(?!\$)')


def is_cjk(ch: str) -> bool:
    """判断单个字符是否为常用中日韩统一表意文字（汉字）。"""
    return '\u4e00' <= ch <= '\u9fff'


class PageTextIndex:
    """单页原版 PDF 原生文字的无空白索引与位置回溯器。"""

    def __init__(self, raw_text: str):
        self.raw = raw_text
        compact_chars: List[str] = []
        orig_positions: List[int] = []
        for idx, ch in enumerate(raw_text):
            if not ch.isspace():
                compact_chars.append(ch)
                orig_positions.append(idx)
        self.compact = ''.join(compact_chars)
        self.norm = self.compact.translate(PUNCTUATION_NORMALIZER)
        self.positions = orig_positions
        self._upper_tokens: Optional[Set[str]] = None

    def upper_tokens(self) -> Set[str]:
        """按需提取并缓存本页所有独立大写缩写/代号词集（用于表格短单元格单字 OCR 核对）。"""
        if self._upper_tokens is None:
            self._upper_tokens = {
                m.group(0)
                for m in re.finditer(r'(?<![A-Za-z0-9])[A-Z0-9][A-Z0-9\-_]{2,15}(?![A-Za-z0-9])', self.raw)
                if sum(c.isupper() for c in m.group(0)) >= 2
            }
        return self._upper_tokens

    def slice_original(self, c_start: int, c_end: int) -> str:
        """将紧凑串区间 `[c_start, c_end)` 还原为原 PDF 中保留单词间自然空格的字符串。"""
        if c_start >= c_end or c_start < 0 or c_end > len(self.positions):
            return ''
        raw_slice = self.raw[self.positions[c_start]:self.positions[c_end - 1] + 1]
        return re.sub(r'\s+', ' ', raw_slice).strip()

    def raw_substring(self, c_start: int, c_end: int) -> str:
        """取紧凑串区间对应在原 PDF 文本中的原始未压缩子串（含原始换行符）。"""
        if c_start >= c_end or c_start < 0 or c_end > len(self.positions):
            return ''
        return self.raw[self.positions[c_start]:self.positions[c_end - 1] + 1]

    def has_space_between(self, c_left: int, c_right: int) -> bool:
        """判断紧凑串中两个位置在原 PDF 底层文本之间是否隔有空白字符。"""
        if c_left < 0 or c_right >= len(self.positions) or c_left >= c_right:
            return False
        return (self.positions[c_right] - self.positions[c_left]) > 1

    def is_standalone_line(self, c_start: int, c_end: int) -> bool:
        """判断区间 `[c_start, c_end)` 在原 PDF 中是否独占一整行（页码、页眉、页脚的典型版面特征）。"""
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
        """判断数字区间是否隶属于某行独占页码的一部分（防止跨页对齐时把独立页码的尾数拼入正文图号）。"""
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


def build_skip_mask(text: str) -> bytearray:
    """生成与 `text` 等长的掩码数组：值为 1 的字符位置属于公式、HTML 标签或标题前缀，不参与 Diff。"""
    mask = bytearray(len(text))
    for pattern in (_LINE_HEADING_RE, _HTML_TAG_RE, _BLOCK_MATH_RE, _INLINE_MATH_RE):
        for match in pattern.finditer(text):
            for pos in range(match.start(), match.end()):
                mask[pos] = 1
    return mask


class TextView:
    """MinerU 文本块的归一化对齐视图：剥离空白与保护区间后保留回溯到原字符串的下标映射。"""

    def __init__(self, text: str):
        self.raw = text
        self.skip_mask = build_skip_mask(text)
        norm_chars: List[str] = []
        orig_positions: List[int] = []
        for idx, ch in enumerate(text):
            if ch.isspace() or self.skip_mask[idx]:
                continue
            norm_chars.append(ch.translate(PUNCTUATION_NORMALIZER))
            orig_positions.append(idx)
        self.norm = ''.join(norm_chars)
        self.positions = orig_positions


def build_pdf_page_indices(pdf_path: Path) -> Dict[int, PageTextIndex]:
    """提取原版 PDF 所有具备有效原生文字层的页面（过滤低于 20 字符的纯扫描页），构建页码到 `PageTextIndex` 的映射。"""
    raw_pages = extract_native_page_texts(pdf_path)
    indices: Dict[int, PageTextIndex] = {}
    for page_num, raw_text in raw_pages.items():
        idx = PageTextIndex(raw_text)
        if len(idx.compact) >= 20:
            indices[page_num] = idx
    return indices
