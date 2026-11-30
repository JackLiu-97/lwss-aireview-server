"""MinerU 云端解析：PDF → Markdown + 带页码坐标的文本块（移植自原项目 src/parser.mjs，并增强清洗与原 PDF 校准）。

解析流程（MinerU v4 批量接口）：
1. 申请上传地址（file-urls/batch），得到 batch_id 和上传 URL；
2. 流式把 PDF PUT 到上传 URL，MinerU 自动开始解析；
3. 轮询 extract-results/batch/{batch_id} 查看进度（已解析页数），直到 done 或 failed；
4. 下载结果压缩包，解压，取出 Markdown 和 content_list.json（带页码与坐标的内容块）；
5. 清洗重组文本块（剔除页眉/页码、补齐代码块与脚注、合并跨页表、保留图片占位、连续编号），
   并结合原 PDF 原生文字层自动补回丢失的图/表编号、行内数值与易混希腊字母。

结果写入数据目录 parses/<PDF 的 sha256>/：
  mineru.zip      MinerU 原始压缩包
  mineru/         解压内容（Markdown、图片、content_list.json 等）
  paper.md        论文 Markdown（从解压内容中复制出来，方便直接取用）
  blocks.json     评审使用的文本块（id、类型、文本、页码、坐标）
相同 PDF 只解析一次，后续任务直接复用。
"""
import asyncio
import json
import re
import shutil
import zipfile
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

import httpx

from .config import settings
from .figures import extract_whole_figures
from .pdf_repair import repair_blocks_with_pdf

# 进度回调：progress(说明文字, 解析阶段内的完成比例 0–1)。
Progress = Callable[[str, float], None]

# 页眉、页脚、页码会打断跨页句子和跨页表格，清洗时统一过滤。
SKIP_TYPES = {'header', 'footer', 'page_number'}

_DIV_OPEN_RE = re.compile(r'^\s*<div\b[^>]*>\s*', re.I)
_DIV_CLOSE_RE = re.compile(r'\s*</div>\s*$', re.I)
_IMG_TAG_RE = re.compile(r'<img\b[^>]*>', re.I)
_TR_RE = re.compile(r'<tr\b[^>]*>(.*?)</tr>', re.I | re.S)
# 识别主图题/主表题（用于判断同页连续子图何时合并为一张完整大图、何时另起新图）。
_MAIN_FIG_CAP_RE = re.compile(
    r'(?:^|\n)\s*(?:图\s*(?:[\dA-Za-z]|[^\s(（]{2,})|表\s*(?:[\dA-Za-z]|[^\s(（]{2,})|(?:Fig\.?|Figure|Table)\s*[\dA-Za-z])',
    re.I,
)


def _union_bbox(a: Optional[List[float]], b: Optional[List[float]]) -> Optional[List[float]]:
    if not a:
        return b
    if not b:
        return a
    return [min(a[0], b[0]), min(a[1], b[1]), max(a[2], b[2]), max(a[3], b[3])]


def _has_main_caption(text: str) -> bool:
    return bool(text and _MAIN_FIG_CAP_RE.search(text))


def _same_figure_row(prev_box: Optional[List[float]], cur_box: Optional[List[float]]) -> bool:
    """判断当前子图是否与上一整图处于同一行或包含在其底行区域内（用于主图题挂在非末子图时的兜底合并）。"""
    if not prev_box or not cur_box:
        return False
    same_single_row = abs(prev_box[1] - cur_box[1]) <= 40 and abs(prev_box[3] - cur_box[3]) <= 60
    in_bottom_row = cur_box[1] >= prev_box[1] - 15 and cur_box[1] <= prev_box[3] + 10 and cur_box[3] <= prev_box[3] + 40
    return same_single_row or in_bottom_row
_TD_RE = re.compile(r'<(td|th)(\b[^>]*)>(.*?)</\1>', re.I | re.S)
_TABLE_CLOSE_RE = re.compile(r'</table>\s*$', re.I)
_TABLE_INNER_RE = re.compile(r'<table\b[^>]*>(.*?)</table>', re.I | re.S)


class ParseError(RuntimeError):
    """解析失败。transient=True 表示临时故障（网络错误、5xx、超时），可以重试。"""

    def __init__(self, message: str, transient: bool = False):
        super().__init__(message)
        self.transient = transient


def _to_text(value) -> str:
    """把 MinerU 字段（可能是字符串、字符串数组或嵌套列表）统一转成文本。"""
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        return '\n'.join(t for t in map(_to_text, value) if t)
    return ''


def _clean_code_body(value: str) -> str:
    """剥离 MinerU 算法块外层的 <div class="mineru-algorithm"> 包裹标签，保留正文与缩进。"""
    cleaned = _DIV_OPEN_RE.sub('', value)
    cleaned = _DIV_CLOSE_RE.sub('', cleaned)
    return cleaned.strip()


def _clean_table_html(html: str) -> str:
    """规整 MinerU 解析出的 HTML 表格：

    1. 将单元格内 <img ...> 替换为可读占位 [图片]；
    2. 对三线表中“同行居中单值”产生的空列（如 <td>Observations</td><td></td><td></td><td>2,631</td><td></td>）
       合并为 <td colspan="N">，防止评审模型误判为漏填；
    3. 若某行首列有标签而其余 3+ 单元格全为空（常见于图片对比表，原图被剥离），附加简短提示。
    """
    html = _IMG_TAG_RE.sub('[图片]', html)
    has_all_empty_data_row = False

    def _fix_row(match: re.Match) -> str:
        nonlocal has_all_empty_data_row
        inner = match.group(1)
        cells = list(_TD_RE.finditer(inner))
        if len(cells) < 4:
            return match.group(0)
        # 含既有合并属性的行不做猜测，原样保留。
        if any(re.search(r'\b(?:colspan|rowspan)\s*=', c.group(2), re.I) for c in cells):
            return match.group(0)
        tags = [c.group(1).lower() for c in cells]
        if any(t != 'td' for t in tags):
            return match.group(0)
        texts = [c.group(3).strip() for c in cells]
        label = texts[0]
        data = texts[1:]
        if not label:
            return match.group(0)
        non_empty_indices = [idx for idx, t in enumerate(data) if t]
        # 情况 A：首列有标签，其余 3+ 列全部为空（典型如表格单元格内全是图片）。
        if not non_empty_indices and len(data) >= 3:
            has_all_empty_data_row = True
            return match.group(0)
        # 情况 B：三线表居中汇总行——首列有标签，其余 3+ 列中仅中间某一列有值且左右均为空单元格。
        if len(non_empty_indices) == 1 and len(data) >= 3:
            pos = non_empty_indices[0]
            if pos > 0 and pos < len(data) - 1:
                return f'<tr><td>{label}</td><td colspan="{len(data)}">{data[pos]}</td></tr>'
        return match.group(0)

    fixed = _TR_RE.sub(_fix_row, html)
    if has_all_empty_data_row:
        fixed += '\n[注：上表空白单元格在原 PDF 中可能为内嵌图片，图内视觉细节未转写]'
    return fixed


def _merge_table_html(base_html: str, cont_html: str) -> Optional[str]:
    """把跨页续表的 <tr> 行拼接到前一张表的 </table> 之前。"""
    m_cont = _TABLE_INNER_RE.search(cont_html)
    if not m_cont or not _TABLE_CLOSE_RE.search(base_html):
        return None
    cont_rows = m_cont.group(1).strip()
    if not cont_rows:
        return None
    return _TABLE_CLOSE_RE.sub(cont_rows + '</table>', base_html)


def _valid_bbox(box: Any) -> Optional[List[float]]:
    """坐标必须是 [x0, y0, x1, y1] 且 x1≥x0、y1≥y0，否则置空。"""
    ok = (isinstance(box, list) and len(box) == 4
          and all(isinstance(n, (int, float)) and not isinstance(n, bool) for n in box)
          and box[2] >= box[0] and box[3] >= box[1])
    return box if ok else None


def _is_two_column_prose_page(entries: List[tuple]) -> bool:
    """判断本页是否存在双栏正文（两段 text 在垂直方向重叠且分居左右半页）。"""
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
    """校正单栏页面内 MinerU 偶发的上下阅读顺序颠倒（如把页底图 4-6 排到页顶图 4-5 前面）。"""
    if len(entries) < 2 or any(bb is None for _, _, bb, _ in entries):
        return entries
    if _is_two_column_prose_page(entries):
        return entries

    # 仅在确实出现明显纵向颠倒（靠前块起点严格位于靠后块终点下方，且水平交叠或宽块）时重排，其余页保持原序。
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

    # 按垂直重叠分带（从上到下），同一水平带内按左到右、上到下稳定排序。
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
    """校验页码、过滤页眉/页脚/页码，并按页校正单栏页面的上下顺序颠倒。"""
    filtered: List[tuple] = []
    for idx, x in enumerate(raw):
        page_idx = x.get('page_idx', x.get('page_number', 0))
        if isinstance(page_idx, bool) or not isinstance(page_idx, (int, float)) or float(page_idx) != int(page_idx) or page_idx < 0:
            raise ParseError('MinerU 返回了无效页码')
        page = int(page_idx) + 1
        btype = x.get('type') or 'text'
        if btype in SKIP_TYPES:
            continue
        bbox = _valid_bbox(x.get('bbox') or x.get('box'))
        filtered.append((idx, page, bbox, x))

    out: List[tuple] = []
    i = 0
    while i < len(filtered):
        pg = filtered[i][1]
        j = i + 1
        while j < len(filtered) and filtered[j][1] == pg:
            j += 1
        out.extend(_reorder_single_column_page(filtered[i:j]))
        i = j
    return out


def normalize_blocks(raw: Any) -> List[Dict[str, Any]]:
    """把 MinerU 的 content_list 转成清洗后的评审文本块。

    增强处理：
    - 过滤页眉、页脚、页码（SKIP_TYPES），并校正单栏页面内偶发的上下阅读顺序颠倒；
    - 补齐 code_body/code_caption（伪代码/算法框）、image_footnote、chart_footnote、list_items；
    - 按 text_level 给标题补齐 # / ## 层级前缀；
    - 合并跨页续表，并规整三线表居中空列与内嵌图片占位；
    - 同页连续子图按原排版合并为整图块，保留并集 bbox；
    - 全部过滤合并后再统一连续编号 b1, b2, ...，消除跳号空洞。
    字段说明：https://opendatalab.github.io/MinerU/reference/output_files/
    """
    if not isinstance(raw, list) or any(not isinstance(x, dict) for x in raw):
        raise ParseError('MinerU content_list 结构不是受支持的扁平文本块数组')

    items: List[Dict[str, Any]] = []
    for _, page, bbox, x in _prepare_ordered_raw(raw):
        btype = x.get('type') or 'text'

        # 提取主体文本与图注/表注/算法题注/脚注。
        if btype == 'code':
            caption = _to_text(x.get('code_caption')).strip()
            body = _clean_code_body(_to_text(x.get('code_body') or x.get('text') or x.get('content')))
            text = '\n'.join(p for p in [caption, body] if p)
        elif btype == 'table':
            table_body = _to_text(x.get('table_body') or x.get('html') or x.get('text') or x.get('content')).strip()
            if table_body:
                table_body = _clean_table_html(table_body)
            caption = _to_text(x.get('table_caption')).strip()
            footnote = _to_text(x.get('table_footnote')).strip()

            # 尝试与上一条同表跨页合并（连续页、无新表题或标注“续表”、且均含 <table>）。
            if (table_body and items and items[-1]['type'] == 'table'
                    and items[-1]['_last_page'] in (page, page - 1)
                    and (not caption or caption.startswith('续表'))
                    and '<table' in items[-1].get('_table_body', '').lower()
                    and '<table' in table_body.lower()):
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
                    'type': btype, 'text': text, 'page': page, 'bbox': bbox,
                    '_table_body': table_body, '_caption': caption,
                    '_footnotes': [footnote] if footnote else [], '_last_page': page,
                })
            continue
        else:
            main = _to_text(x.get('text') or x.get('content') or x.get('html') or x.get('list_items')).strip()
            if btype == 'text' and main:
                level = x.get('text_level')
                if isinstance(level, int) and not isinstance(level, bool) and 1 <= level <= 6 and not main.startswith('#'):
                    main = '#' * level + ' ' + main
            parts = [
                main,
                _to_text(x.get('image_caption')).strip(),
                _to_text(x.get('image_footnote')).strip(),
                _to_text(x.get('table_caption')).strip(),
                _to_text(x.get('table_footnote')).strip(),
                _to_text(x.get('chart_caption')).strip(),
                _to_text(x.get('chart_footnote')).strip(),
            ]
            text = '\n'.join(p for p in parts if p)

        # 同页连续的 image / chart 子图按原论文排版合并为同一张“完整大图”（合并题注与并集 bbox）。
        if btype in ('image', 'chart') and (text.strip() or x.get('img_path')):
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
                    # 合并去重子图题与主图题。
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
                    prev['text'] = f'[图片占位：原文第 {page} 页包含 {cnt} 张图片/图表，图内视觉细节未转写]'
            else:
                if has_text:
                    fig_lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
                    items.append({
                        'type': btype, 'text': '\n'.join(fig_lines), 'page': page, 'bbox': bbox,
                        '_is_figure': True, '_fig_count': 1, '_fig_lines': fig_lines,
                        '_img_placeholder': False, '_has_main_cap': has_main,
                    })
                else:
                    items.append({
                        'type': btype,
                        'text': f'[图片占位：原文第 {page} 页包含图片/图表，图内视觉细节未转写]',
                        'page': page, 'bbox': bbox,
                        '_is_figure': True, '_fig_count': 1, '_fig_lines': [],
                        '_img_placeholder': True, '_has_main_cap': False,
                    })
            continue

        if not text.strip():
            continue

        items.append({'type': btype, 'text': text, 'page': page, 'bbox': bbox})

    # 统一连续编号 b1, b2, ..., bN，剥离内部临时字段。
    return [
        {'id': f'b{idx}', 'type': it['type'], 'text': it['text'], 'page': it['page'], 'bbox': it['bbox']}
        for idx, it in enumerate(items, 1)
    ]


def load_cached(target: Path):
    """读取已有的解析结果；blocks.json 存在说明这份解析是完整的。没有则返回 None。"""
    blocks_file = target / 'blocks.json'
    if blocks_file.exists():
        return {
            'blocks': json.loads(blocks_file.read_text(encoding='utf-8')),
            'markdown_path': str(target / 'paper.md') if (target / 'paper.md').exists() else None,
            'parse_dir': str(target),
        }
    return None


async def _checked(client: httpx.AsyncClient, label: str, method: str, url: str, **kwargs) -> httpx.Response:
    """发请求并统一处理错误：网络错误与 408/429/5xx 标记为临时故障（可重试）。"""
    try:
        r = await client.request(method, url, **kwargs)
    except httpx.TransportError as e:
        raise ParseError(f'{label}：{e.__class__.__name__}', transient=True) from e
    if r.status_code >= 400:
        raise ParseError(f'{label}：HTTP {r.status_code}', transient=r.status_code in (408, 429, 500, 502, 503, 504))
    return r


async def _file_chunks(path: Path, chunk_size: int = 1024 * 1024):
    """按块流式读取本地 PDF，避免大文件并发上传时占满容器内存。"""
    with path.open('rb') as f:
        while True:
            chunk = f.read(chunk_size)
            if not chunk:
                break
            yield chunk


async def parse_pdf(pdf: Path, target: Path, progress: Progress) -> Dict[str, Any]:
    """调用 MinerU 解析 PDF，结果写入 target 目录，返回 {'blocks': 文本块, 'markdown_path': Markdown 路径}。"""
    if not settings.mineru_token:
        raise ParseError('MINERU_TOKEN 未配置')
    target.mkdir(parents=True, exist_ok=True)
    base = settings.mineru_api_base.rstrip('/')
    auth = {'Authorization': f'Bearer {settings.mineru_token}'}
    loop = asyncio.get_running_loop()
    async with httpx.AsyncClient(timeout=httpx.Timeout(connect=30.0, read=120.0, write=600.0, pool=60.0)) as client:
        # 1. 申请上传地址。data_id 用 PDF 的哈希（目录名），便于在 MinerU 后台对应。
        progress('正在申请解析服务上传地址', 0.02)
        r = await _checked(client, 'MinerU 申请上传地址失败', 'POST', f'{base}/file-urls/batch', headers=auth,
                           json={'files': [{'name': pdf.name, 'data_id': target.name[:64]}], 'model_version': settings.mineru_model_version})
        payload = r.json()
        data = payload.get('data') or {}
        if not data.get('batch_id') or not data.get('file_urls'):
            raise ParseError('MinerU 返回缺少 batch_id 或上传地址：' + str(payload.get('msg') or '')[:200])

        # 2. 流式上传 PDF。上传完成后 MinerU 会自动开始解析。
        progress('正在上传论文 PDF 到解析服务', 0.06)
        size = pdf.stat().st_size
        # 小文件直接 bytes（兼容测试 MockTransport 读取 request.content），大文件（>10MB）走流式上传省内存。
        if size <= 10 * 1024 * 1024:
            await _checked(client, 'MinerU 上传 PDF 失败', 'PUT', data['file_urls'][0], content=pdf.read_bytes())
        else:
            await _checked(client, 'MinerU 上传 PDF 失败', 'PUT', data['file_urls'][0],
                           content=_file_chunks(pdf), headers={'Content-Length': str(size)})

        # 3. 轮询解析进度，直到完成、失败或超时。
        deadline = loop.time() + settings.mineru_timeout_seconds
        result = None
        while loop.time() < deadline:
            await asyncio.sleep(settings.mineru_poll_seconds)
            q = await _checked(client, 'MinerU 查询失败', 'GET', f"{base}/extract-results/batch/{data['batch_id']}", headers=auth)
            result = ((q.json().get('data') or {}).get('extract_result') or [None])[0]
            state = (result or {}).get('state')
            if state == 'done':
                break
            if state == 'failed':
                raise ParseError('MinerU 解析失败：' + str(result.get('err_msg') or 'unknown'))
            # MinerU 状态：waiting-file 等待文件 / pending 排队 / running 解析中（带页数进度）/ converting 转换结果。
            # 解析阶段内的进度比例：排队 10%，解析中 15%–85%（按页数），转换 86%，下载 90%，整理 95%。
            ep = (result or {}).get('extract_progress') or {}
            done, total = int(ep.get('extracted_pages') or 0), int(ep.get('total_pages') or 0)
            if state == 'running' and total > 0:
                done = min(done, total)
                progress(f'MinerU 正在解析：已完成 {done} / {total} 页', 0.15 + 0.7 * done / total)
            elif state == 'running':
                progress('MinerU 正在解析论文', 0.2)
            elif state == 'converting':
                progress('MinerU 正在转换解析结果', 0.86)
            else:
                progress('论文已上传，等待解析服务排队', 0.1)
        if not result or result.get('state') != 'done' or not result.get('full_zip_url'):
            raise ParseError('MinerU 解析超时', transient=True)

        # 4. 下载结果压缩包。
        progress('正在下载解析结果', 0.9)
        z = await _checked(client, 'MinerU 结果下载失败', 'GET', result['full_zip_url'], timeout=300)

    progress('正在整理 Markdown 与文本块', 0.95)
    # 解压、清洗与原 PDF 校准是同步操作，放到线程池里执行，不阻塞事件循环（心跳协程还要运行）。
    return await asyncio.to_thread(_unpack, z.content, target, pdf)


def reprocess_parse_dir(target: Path, pdf_path: Optional[Path] = None) -> Dict[str, Any]:
    """基于已解压的 mineru/ 目录重新生成 blocks.json（含清洗与原 PDF 校准），不重新调用 MinerU 云端。"""
    unpack = target / 'mineru'
    files = sorted(p for p in unpack.rglob('*') if p.is_file())
    content_list = next((p for p in files if p.name.endswith('_content_list.json') or p.name == 'content_list.json'), None)
    markdown = next((p for p in files if p.suffix == '.md'), None)
    if not content_list:
        raise ParseError('MinerU 未返回可定位的 content_list.json，不能把无页码 Markdown 冒充原文证据')
    blocks = normalize_blocks(json.loads(content_list.read_text(encoding='utf-8')))
    if not blocks:
        raise ParseError('解析未得到可评审的文本块，请检查 PDF 是否为扫描件或已加密')
    # 优先使用传入的原 PDF，其次尝试 MinerU 解压包里的 *_origin.pdf。
    source_pdf = pdf_path if (pdf_path and pdf_path.is_file()) else next((p for p in files if p.name.endswith('_origin.pdf')), None)
    repairs: List[Dict[str, Any]] = []
    if source_pdf and source_pdf.is_file():
        blocks, repairs = repair_blocks_with_pdf(blocks, source_pdf)
        blocks = extract_whole_figures(blocks, source_pdf, target, dpi=settings.review_figure_dpi)
    if markdown:
        shutil.copyfile(markdown, target / 'paper.md')
    # blocks.json 最后写入（先写临时文件再改名）：它存在就代表这份解析结果完整、可复用。
    tmp = target / 'blocks.json.part'
    tmp.write_text(json.dumps(blocks, ensure_ascii=False, indent=2), encoding='utf-8')
    tmp.replace(target / 'blocks.json')
    figures_count = sum(1 for b in blocks if b.get('figure_path'))
    return {
        'blocks': blocks,
        'markdown_path': str(target / 'paper.md') if markdown else None,
        'parse_dir': str(target),
        'repairs': repairs,
        'figures_count': figures_count,
    }


def _unpack(content: bytes, target: Path, pdf_path: Optional[Path] = None) -> Dict[str, Any]:
    """保存并解压 MinerU 结果，生成 paper.md 与校准后的 blocks.json。"""
    zip_path, unpack = target / 'mineru.zip', target / 'mineru'
    zip_path.write_bytes(content)
    if unpack.exists():
        shutil.rmtree(unpack)  # 清掉上次失败留下的半成品
    unpack.mkdir()
    with zipfile.ZipFile(zip_path) as archive:
        root = unpack.resolve()
        for member in archive.infolist():
            # 防止压缩包中带 ../ 的路径把文件写到解压目录之外。
            if not (unpack / member.filename).resolve().is_relative_to(root):
                raise ParseError('MinerU 结果包含非法路径')
        archive.extractall(unpack)
    return reprocess_parse_dir(target, pdf_path=pdf_path)
