"""Step 3b · 原版 PDF 原排版整图裁切与多模态请求体积预算编码模块。

设计用意：
- 在 `block_cleaner.normalize_blocks` 中，同一页内连续的多子图已被合并为单个图表块并记录了外接并集 `bbox`；
- 本模块直接从原版 PDF 对应页按该并集 `bbox` 一次性裁出“完整原排版大图”（完整保留共享图例、色标轴与子图标号），
  并对带有内嵌图片提示的特殊表格同步裁出原表图像，保存至 `parses/<sha>/figures/`；
- 在送入多模态大模型前，`prepare_block_figure_urls` 按图表重要度优先级与总 MB 上限阶梯压缩编码，防止超大论文请求体超限。
"""
import base64
import io
import logging
from collections import defaultdict
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from ..common.pdf_engine import PDFIUM_LOCK
from .constants import EMBEDDED_IMAGE_TABLE_NOTE

log = logging.getLogger('review.figures')

# 归一化坐标（0~1000）裁切外扩安全边距：留出贴边的坐标轴刻度，同时避免切入下方正文段落。
_PAD_X = 10
_PAD_TOP = 10
_PAD_BOTTOM = 12

# 单张裁切整图的最长边像素上限（兼顾文字清晰度与传输体积）。
_MAX_IMAGE_EDGE = 1400


def _block_needs_figure(block: Dict[str, Any]) -> bool:
    """判断清洗后的文本块是否需要从原 PDF 裁切附带图片。"""
    if not block.get('bbox') or not block.get('page'):
        return False
    btype = block.get('type')
    if btype in ('image', 'chart'):
        return True
    if btype == 'table':
        txt = block.get('text') or ''
        # 仅对单元格含内嵌图片导致文字被抽空的特殊表格补截原表图，常规 HTML 数值表无需重复截图。
        if EMBEDDED_IMAGE_TABLE_NOTE in txt or '可能为内嵌图片' in txt or '[图片]' in txt or '<img' in txt.lower():
            return True
    return False


def _crop_box_from_pil(page_img, bbox: List[float], max_edge: int = _MAX_IMAGE_EDGE):
    """按 0~1000 归一化坐标从整页 PIL 图像中裁切目标区域并限制最长边像素。"""
    from PIL import Image

    width, height = page_img.size
    x0 = max(0, int((bbox[0] - _PAD_X) / 1000.0 * width))
    y0 = max(0, int((bbox[1] - _PAD_TOP) / 1000.0 * height))
    x1 = min(width, int((bbox[2] + _PAD_X) / 1000.0 * width))
    y1 = min(height, int((bbox[3] + _PAD_BOTTOM) / 1000.0 * height))
    if x1 - x0 < 16 or y1 - y0 < 16:
        return None

    crop = page_img.crop((x0, y0, x1, y1))
    if crop.mode != 'RGB':
        crop = crop.convert('RGB')
    cw, ch = crop.size
    longest = max(cw, ch)
    if longest > max_edge:
        scale = max_edge / float(longest)
        crop = crop.resize((max(1, int(cw * scale)), max(1, int(ch * scale))), Image.Resampling.LANCZOS)
    return crop


def extract_whole_figures(
    blocks: List[Dict[str, Any]],
    pdf_path: Path,
    parse_dir: Path,
    dpi: int = 130,
) -> List[Dict[str, Any]]:
    """按页批量从原 PDF 裁切整图与内嵌图片表存入 `parse_dir/figures/`，返回补充了 `figure_path` 字段的新列表。"""
    if not pdf_path or not pdf_path.is_file():
        return blocks
    try:
        import pypdfium2 as pdfium
    except ImportError:
        return blocks

    by_page: Dict[int, List[int]] = defaultdict(list)
    for idx, block in enumerate(blocks):
        if _block_needs_figure(block):
            by_page[int(block['page'])].append(idx)
    if not by_page:
        return blocks

    fig_dir = parse_dir / 'figures'
    fig_dir.mkdir(parents=True, exist_ok=True)

    updated = [dict(b) for b in blocks]
    saved = 0
    doc = None
    with PDFIUM_LOCK:
        try:
            doc = pdfium.PdfDocument(str(pdf_path))
            total_pages = len(doc)
            scale = dpi / 72.0
            for page_num, block_indices in sorted(by_page.items()):
                if page_num < 1 or page_num > total_pages:
                    continue
                page = doc[page_num - 1]
                bitmap = None
                try:
                    bitmap = page.render(scale=scale)
                    page_img = bitmap.to_pil()
                    for idx in block_indices:
                        b = updated[idx]
                        crop = _crop_box_from_pil(page_img, b['bbox'])
                        if crop is None:
                            continue
                        rel = f"figures/{b['id']}_p{page_num}.jpg"
                        crop.save(parse_dir / rel, format='JPEG', quality=84, optimize=True)
                        b['figure_path'] = rel
                        saved += 1
                finally:
                    if bitmap is not None:
                        bitmap.close()
                    page.close()
        except Exception as exc:  # noqa: BLE001
            log.warning('原 PDF 整图裁切异常（%s），保留已裁切的 %d 张图：%s', pdf_path.name, saved, exc)
        finally:
            if doc is not None:
                doc.close()

    if saved:
        log.info('原 PDF 整图裁切完成（%s）：共生成 %d 张原排版整图', pdf_path.name, saved)
    return updated


def _select_figure_blocks(blocks: List[Dict[str, Any]], parse_dir: Path, max_images: int) -> List[Tuple[str, Path]]:
    """在不超过 `max_images` 上限的前提下按重要度挑选图片（优先内嵌图片表与统计图，超限时均匀抽样普通图片）。"""
    available: List[Tuple[int, str, Path, int]] = []
    for idx, block in enumerate(blocks):
        rel = block.get('figure_path')
        if not rel:
            continue
        path = parse_dir / rel
        if not path.is_file():
            continue
        btype = block.get('type')
        priority = 0 if btype == 'table' else (1 if btype == 'chart' else 2)
        available.append((idx, block['id'], path, priority))

    if len(available) <= max_images:
        return [(bid, p) for _, bid, p, _ in available]

    selected_indices = set()
    for prio_level in (0, 1, 2):
        tier = [item for item in available if item[3] == prio_level]
        rem = max_images - len(selected_indices)
        if rem <= 0:
            break
        if len(tier) <= rem:
            selected_indices.update(item[0] for item in tier)
        else:
            step = len(tier) / float(rem)
            for k in range(rem):
                selected_indices.add(tier[int(k * step)][0])
    return [(bid, p) for idx, bid, p, _ in available if idx in selected_indices]


def _encode_jpeg_with_cap(path: Path, max_edge: Optional[int], quality: int) -> str:
    """读取本地 JPEG（必要时按给定边长与质量重采样压缩），编码为标准 Base64 Data URL。"""
    if max_edge is None:
        raw = path.read_bytes()
    else:
        from PIL import Image

        with Image.open(path) as img:
            if img.mode != 'RGB':
                img = img.convert('RGB')
            w, h = img.size
            longest = max(w, h)
            if longest > max_edge:
                scale = max_edge / float(longest)
                img = img.resize((max(1, int(w * scale)), max(1, int(h * scale))), Image.Resampling.LANCZOS)
            buf = io.BytesIO()
            img.save(buf, format='JPEG', quality=quality, optimize=True)
            raw = buf.getvalue()
    return f"data:image/jpeg;base64,{base64.b64encode(raw).decode('ascii')}"


def prepare_block_figure_urls(
    blocks: List[Dict[str, Any]],
    parse_dir: Optional[Path],
    *,
    max_images: int = 180,
    max_total_mb: float = 30.0,
) -> Dict[str, Dict[str, Any]]:
    """将文本块关联的整图编码为受体积预算约束的映射：`block_id -> {'url', 'rel_path', 'bytes'}`。"""
    if not parse_dir or max_images <= 0:
        return {}
    chosen = _select_figure_blocks(blocks, parse_dir, max_images)
    if not chosen:
        return {}

    budget_bytes = int(max_total_mb * 1024 * 1024)
    raw_total = sum(p.stat().st_size for _, p in chosen)
    est_b64 = int(raw_total * 1.35)
    tiers: List[Tuple[Optional[int], int]] = (
        [(None, 84)] if est_b64 <= budget_bytes else [(1024, 72), (800, 62), (640, 52)]
    )

    result: Dict[str, Dict[str, Any]] = {}
    for max_edge, quality in tiers:
        result = {}
        total_b64 = 0
        for bid, path in chosen:
            url = _encode_jpeg_with_cap(path, max_edge, quality)
            size = len(url)
            if total_b64 + size > budget_bytes and max_edge == tiers[-1][0]:
                break
            total_b64 += size
            result[bid] = {
                'url': url,
                'rel_path': str(path.relative_to(parse_dir)),
                'bytes': size,
            }
        if total_b64 <= budget_bytes:
            break
    return result
