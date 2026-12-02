"""Step 2b · MinerU 原始解析结果（`content_list.json`）清洗与结构化规整模块。

核心处理流程：
1. 页码校验与噪声剔除：将 0-based `page_idx` 转为 1-based 页码，剔除页眉、页脚与独立页码块；
2. 单栏阅读顺序校正：针对单栏页面中偶发的上下块坐标颠倒（如页底图表排到了页顶图表之前），按纵向分带恢复从上到下阅读顺序；
3. 多类型内容补齐：提取伪代码/算法框、列表项、图题/图注、表题/表注，并为章节标题补齐 Markdown `#` 层级前缀；
4. 表格规整与跨页合并：合并三线表中居中单值行的冗余空列（转为 `colspan`），为全空图片行补充说明，并将跨页续表无缝拼接回主表；
5. 同页多子图整图合并：将同一页内连续的子图合并为单个完整图表块，计算并集坐标框 `bbox` 供后续一次性裁切原排版整图；
6. 连续编号：在全部过滤与合并完成后统一生成连续编号 `b1, b2, ...`，消除跳号空洞。
"""
import re
from typing import Any, Dict, List, Optional

from .constants import EMBEDDED_IMAGE_TABLE_NOTE, IMAGE_PLACEHOLDER_PREFIX, SKIP_BLOCK_TYPES, ParseError

_DIV_OPEN_RE = re.compile(r'^\s*<div\b[^>]*>\s*', re.I)
_DIV_CLOSE_RE = re.compile(r'\s*</div>\s*$', re.I)
_IMG_TAG_RE = re.compile(r'<img\b[^>]*>', re.I)
_TR_RE = re.compile(r'<tr\b[^>]*>(.*?)</tr>', re.I | re.S)
_TD_RE = re.compile(r'<(td|th)(\b[^>]*)>(.*?)</\1>', re.I | re.S)
_TABLE_CLOSE_RE = re.compile(r'</table>\s*$', re.I)
_TABLE_INNER_RE = re.compile(r'<table\b[^>]*>(.*?)</table>', re.I | re.S)

# 匹配正式主图题/主表题（如“图 1-1 …”“表 2.1 …”“Fig. 1 …”），用于判断连续子图何时收束为一张完整大图。
_MAIN_FIG_CAP_RE = re.compile(
    r'(?:^|\n)\s*(?:图\s*(?:[\dA-Za-z]|[^\s(（]{2,})|表\s*(?:[\dA-Za-z]|[^\s(（]{2,})|(?:Fig\.?|Figure|Table)\s*[\dA-Za-z])',
    re.I,
)


def _to_text(value: Any) -> str:
    """将 MinerU 字段（可能是字符串、字符串数组或嵌套数组）统一拍平为纯文本。"""
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        return '\n'.join(t for t in map(_to_text, value) if t)
    return ''


def _clean_code_body(value: str) -> str:
    """剥离算法块外层的 `<div class="mineru-algorithm">` 包装标签，保留内部伪代码正文与缩进。"""
    cleaned = _DIV_OPEN_RE.sub('', value)
    cleaned = _DIV_CLOSE_RE.sub('', cleaned)
    return cleaned.strip()


def _valid_bbox(box: Any) -> Optional[List[float]]:
    """校验并返回合法的 `[x0, y0, x1, y1]` 归一化坐标框；格式非法或宽高倒置时返回 `None`。"""
    ok = (
        isinstance(box, list)
        and len(box) == 4
        and all(isinstance(n, (int, float)) and not isinstance(n, bool) for n in box)
        and box[2] >= box[0]
        and box[3] >= box[1]
    )
    return box if ok else None


def _union_bbox(a: Optional[List[float]], b: Optional[List[float]]) -> Optional[List[float]]:
    """计算两个坐标框的外接并集矩形，用于圈出整组多子图的完整原排版区域。"""
    if not a:
        return b
    if not b:
        return a
    return [min(a[0], b[0]), min(a[1], b[1]), max(a[2], b[2]), max(a[3], b[3])]


def _has_main_caption(text: str) -> bool:
    """判断文本中是否已包含正式主图题或主表题。"""
    return bool(text and _MAIN_FIG_CAP_RE.search(text))


def _same_figure_row(prev_box: Optional[List[float]], cur_box: Optional[List[float]]) -> bool:
    """判断当前子图是否与前序整图处于同一水平行或落在其底行区域内（兜底主图题挂在非末子图的排版）。"""
    if not prev_box or not cur_box:
        return False
    same_single_row = abs(prev_box[1] - cur_box[1]) <= 40 and abs(prev_box[3] - cur_box[3]) <= 60
    in_bottom_row = cur_box[1] >= prev_box[1] - 15 and cur_box[1] <= prev_box[3] + 10 and cur_box[3] <= prev_box[3] + 40
    return same_single_row or in_bottom_row


def _clean_table_html(html: str) -> str:
    """规整 MinerU 解析出的 HTML 表格结构：

    1. 将单元格内的 `<img ...>` 替换为可读标记 `[图片]`；
    2. 对三线表底部常见的“居中单值汇总行”（首列有标签，右侧多列仅中间一列有值、其余为空）合并为 `colspan`，
       防止评审模型将排版空列误判为数据漏填；
    3. 若某数据行首列有行名而右侧 3 个及以上单元格全空（典型如图像对比表），在表尾追加内嵌图片提示。
    """
    html = _IMG_TAG_RE.sub('[图片]', html)
    has_all_empty_data_row = False

    def _fix_row(match: re.Match) -> str:
        nonlocal has_all_empty_data_row
        inner = match.group(1)
        cells = list(_TD_RE.finditer(inner))
        if len(cells) < 4:
            return match.group(0)
        # 已有显式行列合并属性或含表头 <th> 的行保持原样。
        if any(re.search(r'\b(?:colspan|rowspan)\s*=', c.group(2), re.I) for c in cells):
            return match.group(0)
        if any(c.group(1).lower() != 'td' for c in cells):
            return match.group(0)

        texts = [c.group(3).strip() for c in cells]
        label, data = texts[0], texts[1:]
        if not label:
            return match.group(0)

        non_empty = [idx for idx, val in enumerate(data) if val]
        if not non_empty and len(data) >= 3:
            has_all_empty_data_row = True
            return match.group(0)
        if len(non_empty) == 1 and len(data) >= 3:
            pos = non_empty[0]
            if 0 < pos < len(data) - 1:
                return f'<tr><td>{label}</td><td colspan="{len(data)}">{data[pos]}</td></tr>'
        return match.group(0)

    fixed = _TR_RE.sub(_fix_row, html)
    if has_all_empty_data_row:
        fixed += f'\n{EMBEDDED_IMAGE_TABLE_NOTE}'
    return fixed


def _merge_table_html(base_html: str, cont_html: str) -> Optional[str]:
    """将跨页续表的 `<tr>` 数据行无缝拼接到上一页主表的 `</table>` 闭合标签之前。"""
    cont_match = _TABLE_INNER_RE.search(cont_html)
    if not cont_match or not _TABLE_CLOSE_RE.search(base_html):
        return None
    cont_rows = cont_match.group(1).strip()
    if not cont_rows:
        return None
    return _TABLE_CLOSE_RE.sub(cont_rows + '</table>', base_html)


def _is_two_column_prose_page(entries: List[tuple]) -> bool:
    """检测当前页是否为双栏正文排版（存在两段正文在垂直方向明显重叠且分居页面左右两侧）。"""
    text_boxes = [bb for _, _, bb, x in entries if (x.get('type') or 'text') == 'text' and bb]
    for i in range(len(text_boxes)):
        ax0, ay0, ax1, ay1 = text_boxes[i]
        for j in range(i + 1, len(text_boxes)):
            bx0, by0, bx1, by1 = text_boxes[j]
            v_overlap = min(ay1, by1) - max(ay0, by0)
            if v_overlap > 25 and ((ax1 <= 520 and bx0 >= 480) or (bx1 <= 520 and ax0 >= 480)):
                return True
    return False


def _reorder_single_column_page(entries: List[tuple]) -> List[tuple]:
    """校正单栏页面内偶发的版面识别纵向乱序。

    保护策略：
    - 双栏正文页或缺少有效坐标的页面绝不重排，原样保留 MinerU 输出顺序；
    - 仅当检测到明确纵向颠倒（列表中排在前面的块，其顶部坐标严格位于排在后面的块底部之下，且存在水平重叠或为跨栏宽块）
      时才触发按水平带从上到下、同带从左到右稳定排序。
    """
    if len(entries) < 2 or any(bb is None for _, _, bb, _ in entries):
        return entries
    if _is_two_column_prose_page(entries):
        return entries

    has_inversion = False
    for i in range(len(entries)):
        ax0, ay0, ax1, _ = entries[i][2]
        for j in range(i + 1, len(entries)):
            bx0, _, bx1, by1 = entries[j][2]
            if ay0 > by1 + 15:
                h_overlap = min(ax1, bx1) - max(ax0, bx0)
                if h_overlap > 40 or (ax1 - ax0) > 420 or (bx1 - bx0) > 420:
                    has_inversion = True
                    break
        if has_inversion:
            break
    if not has_inversion:
        return entries

    by_top = sorted(entries, key=lambda e: (e[2][1], e[2][0], e[0]))
    bands: List[List[tuple]] = []
    band_bottom = -1.0
    for item in by_top:
        y0, y1 = item[2][1], item[2][3]
        if bands and y0 < band_bottom - 15:
            bands[-1].append(item)
            band_bottom = max(band_bottom, y1)
        else:
            bands.append([item])
            band_bottom = y1

    reordered: List[tuple] = []
    for band in bands:
        band.sort(key=lambda e: (e[2][0], e[2][1], e[0]))
        reordered.extend(band)
    return reordered


def _prepare_ordered_raw(raw: List[Dict[str, Any]]) -> List[tuple]:
    """校验页码合法性、剔除页眉页脚页码噪声块，并逐页校正单栏纵向阅读顺序。"""
    filtered: List[tuple] = []
    for idx, item in enumerate(raw):
        page_idx = item.get('page_idx', item.get('page_number', 0))
        if (
            isinstance(page_idx, bool)
            or not isinstance(page_idx, (int, float))
            or float(page_idx) != int(page_idx)
            or page_idx < 0
        ):
            raise ParseError('MinerU 返回了无效页码')
        page = int(page_idx) + 1
        btype = item.get('type') or 'text'
        if btype in SKIP_BLOCK_TYPES:
            continue
        bbox = _valid_bbox(item.get('bbox') or item.get('box'))
        filtered.append((idx, page, bbox, item))

    ordered: List[tuple] = []
    cursor = 0
    while cursor < len(filtered):
        pg = filtered[cursor][1]
        end = cursor + 1
        while end < len(filtered) and filtered[end][1] == pg:
            end += 1
        ordered.extend(_reorder_single_column_page(filtered[cursor:end]))
        cursor = end
    return ordered


def normalize_blocks(raw: Any) -> List[Dict[str, Any]]:
    """将 MinerU 的 `content_list.json` 数组转换为可供评审与校准的标准文本块列表。

    输出每项格式：`{'id': 'b1', 'type': 'text|table|image|chart|code|equation', 'text': '...', 'page': 1, 'bbox': [...]}`。
    """
    if not isinstance(raw, list) or any(not isinstance(x, dict) for x in raw):
        raise ParseError('MinerU content_list 结构不是受支持的扁平文本块数组')

    items: List[Dict[str, Any]] = []
    for _, page, bbox, entry in _prepare_ordered_raw(raw):
        btype = entry.get('type') or 'text'

        # 1. 算法/伪代码块
        if btype == 'code':
            caption = _to_text(entry.get('code_caption')).strip()
            body = _clean_code_body(_to_text(entry.get('code_body') or entry.get('text') or entry.get('content')))
            text = '\n'.join(p for p in [caption, body] if p)

        # 2. 表格块（含 HTML 规整与跨页续表自动合并）
        elif btype == 'table':
            table_body = _to_text(entry.get('table_body') or entry.get('html') or entry.get('text') or entry.get('content')).strip()
            if table_body:
                table_body = _clean_table_html(table_body)
            caption = _to_text(entry.get('table_caption')).strip()
            footnote = _to_text(entry.get('table_footnote')).strip()

            if (
                table_body
                and items
                and items[-1]['type'] == 'table'
                and items[-1]['_last_page'] in (page, page - 1)
                and (not caption or caption.startswith('续表'))
                and '<table' in items[-1].get('_table_body', '').lower()
                and '<table' in table_body.lower()
            ):
                merged_html = _merge_table_html(items[-1]['_table_body'], table_body)
                if merged_html:
                    items[-1]['_table_body'] = merged_html
                    items[-1]['_last_page'] = page
                    if footnote:
                        items[-1]['_footnotes'].append(footnote)
                    items[-1]['text'] = '\n'.join(p for p in [
                        items[-1]['_table_body'],
                        items[-1]['_caption'],
                        '\n'.join(items[-1]['_footnotes']),
                    ] if p)
                    continue

            text = '\n'.join(p for p in [table_body, caption, footnote] if p)
            if text.strip():
                items.append({
                    'type': btype,
                    'text': text,
                    'page': page,
                    'bbox': bbox,
                    '_table_body': table_body,
                    '_caption': caption,
                    '_footnotes': [footnote] if footnote else [],
                    '_last_page': page,
                })
            continue

        # 3. 正文、标题、公式与图表文本提取
        else:
            main = _to_text(entry.get('text') or entry.get('content') or entry.get('html') or entry.get('list_items')).strip()
            if btype == 'text' and main:
                level = entry.get('text_level')
                if isinstance(level, int) and not isinstance(level, bool) and 1 <= level <= 6 and not main.startswith('#'):
                    main = '#' * level + ' ' + main
            parts = [
                main,
                _to_text(entry.get('image_caption')).strip(),
                _to_text(entry.get('image_footnote')).strip(),
                _to_text(entry.get('table_caption')).strip(),
                _to_text(entry.get('table_footnote')).strip(),
                _to_text(entry.get('chart_caption')).strip(),
                _to_text(entry.get('chart_footnote')).strip(),
            ]
            text = '\n'.join(p for p in parts if p)

        # 4. 图片与统计图表块：同页连续子图合并为单个整图块并维护外接并集 bbox
        if btype in ('image', 'chart') and (text.strip() or entry.get('img_path')):
            has_text = bool(text.strip())
            has_main = _has_main_caption(text)
            prev = items[-1] if items else None
            can_merge = (
                prev is not None
                and prev.get('_is_figure')
                and prev['page'] == page
                and (
                    not prev.get('_has_main_cap')
                    or (not has_main and _same_figure_row(prev.get('bbox'), bbox))
                )
            )
            if can_merge:
                prev['bbox'] = _union_bbox(prev.get('bbox'), bbox)
                if btype == 'chart':
                    prev['type'] = 'chart'
                prev['_fig_count'] = prev.get('_fig_count', 1) + 1
                if has_text:
                    existing_lines = prev.get('_fig_lines', [])
                    for line in text.splitlines():
                        line_s = line.strip()
                        if line_s and line_s not in existing_lines:
                            existing_lines.append(line_s)
                    prev['_fig_lines'] = existing_lines
                    prev['text'] = '\n'.join(existing_lines)
                    prev['_img_placeholder'] = False
                    if has_main:
                        prev['_has_main_cap'] = True
                elif prev.get('_img_placeholder'):
                    cnt = prev['_fig_count']
                    prev['text'] = f'{IMAGE_PLACEHOLDER_PREFIX}原文第 {page} 页包含 {cnt} 张图片/图表，图内视觉细节未转写]'
            else:
                if has_text:
                    fig_lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
                    items.append({
                        'type': btype,
                        'text': '\n'.join(fig_lines),
                        'page': page,
                        'bbox': bbox,
                        '_is_figure': True,
                        '_fig_count': 1,
                        '_fig_lines': fig_lines,
                        '_img_placeholder': False,
                        '_has_main_cap': has_main,
                    })
                else:
                    items.append({
                        'type': btype,
                        'text': f'{IMAGE_PLACEHOLDER_PREFIX}原文第 {page} 页包含图片/图表，图内视觉细节未转写]',
                        'page': page,
                        'bbox': bbox,
                        '_is_figure': True,
                        '_fig_count': 1,
                        '_fig_lines': [],
                        '_img_placeholder': True,
                        '_has_main_cap': False,
                    })
            continue

        if not text.strip():
            continue

        items.append({'type': btype, 'text': text, 'page': page, 'bbox': bbox})

    # 5. 统一分配连续编号并剥离仅供清洗阶段使用的临时下划线字段
    return [
        {'id': f'b{idx}', 'type': it['type'], 'text': it['text'], 'page': it['page'], 'bbox': it['bbox']}
        for idx, it in enumerate(items, 1)
    ]
