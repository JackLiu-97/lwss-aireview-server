"""原 PDF 整图裁切与多模态图片预算管理。

核心思路：
- MinerU 解析结果中，一张多子图（如含 (a)(b)(c)(d) 的“图 3-14”）在 normalize_blocks 阶段已经按同页连续子图
  合并成单个文本块，并记录了并集坐标框 bbox（0~1000 归一化坐标）；
- 本模块使用 pypdfium2 直接从原版 PDF 对应页按并集 bbox 一次性裁切出“原排版整图”（保留共享图例、色标与子图标号），
  同时对内嵌图片的异常表格（如含“[图片]”或“可能为内嵌图片”）也一并裁出原表截图；
- 内置体积/数量预算控制，自动压缩超大请求体，保证始终低于模型接口的请求体积与张数上限。
"""
import base64
import io
import logging
from collections import defaultdict
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from .models import PDFIUM_LOCK

log = logging.getLogger('review.figures')

# 裁切并集框时的外扩边距（0~1000 归一化坐标），避免切掉贴边的坐标轴刻度或子图标号，同时避免半截切入下方主图题。
_PAD_X = 10
_PAD_TOP = 10
_PAD_BOTTOM = 12
# 单张整图最长边像素上限（兼顾清晰度与体积；DeepSeek Flash 也会自动缩放至约 1300px 基准）。
_MAX_IMAGE_EDGE = 1400


def _block_needs_figure(block: Dict[str, Any]) -> bool:
    """判断一个清洗后的文本块是否需要从原 PDF 裁切整图。"""
    if not block.get('bbox') or not block.get('page'):
        return False
    btype = block.get('type')
    if btype in ('image', 'chart'):
        return True
    if btype == 'table':
        txt = block.get('text') or ''
        # 仅对“内嵌图片/抽空单元格”的异常表格截图，普通完整 HTML 表格无需额外截图片。
        if '可能为内嵌图片' in txt or '[图片]' in txt or '<img' in txt.lower():
            return True
    return False


def _crop_box_from_pil(page_img, bbox: List[float], max_edge: int = _MAX_IMAGE_EDGE):
    """按 0~1000 归一化 bbox 从已渲染的 PIL 整页图像中裁出原排版区域，并限制最大边长。"""
    from PIL import Image

    w, h = page_img.size
    x0 = max(0, int((bbox[0] - _PAD_X) / 1000.0 * w))
    y0 = max(0, int((bbox[1] - _PAD_TOP) / 1000.0 * h))
    x1 = min(w, int((bbox[2] + _PAD_X) / 1000.0 * w))
    y1 = min(h, int((bbox[3] + _PAD_BOTTOM) / 1000.0 * h))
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
    """按页批量从原 PDF 裁切所有整图与图片表格，保存到 parse_dir/figures/，并返回附加 figure_path 的新 blocks。"""
    if not pdf_path or not pdf_path.is_file():
        return blocks
    try:
        import pypdfium2 as pdfium
    except ImportError:
        return blocks

    by_page: Dict[int, List[int]] = defaultdict(list)
    for idx, b in enumerate(blocks):
        if _block_needs_figure(b):
            by_page[int(b['page'])].append(idx)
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
                        out_file = parse_dir / rel
                        crop.save(out_file, format='JPEG', quality=84, optimize=True)
                        b['figure_path'] = rel
                        saved += 1
                finally:
                    if bitmap is not None:
                        bitmap.close()
                    page.close()
        except Exception as e:  # noqa: BLE001
            log.warning('原 PDF 整图裁切异常（%s），将保留已成功裁切的 %d 张图：%s', pdf_path.name, saved, e)
        finally:
            if doc is not None:
                doc.close()

    if saved:
        log.info('原 PDF 整图裁切完成（%s）：共生成 %d 张原排版整图', pdf_path.name, saved)
    return updated


def _select_figure_blocks(blocks: List[Dict[str, Any]], parse_dir: Path, max_images: int) -> List[Tuple[str, Path]]:
    """按优先级选出不超过 max_images 的整图列表（保持原文出现顺序）。"""
    available: List[Tuple[int, str, Path, int]] = []  # (order, bid, path, priority)
    for idx, b in enumerate(blocks):
        rel = b.get('figure_path')
        if not rel:
            continue
        p = parse_dir / rel
        if not p.is_file():
            continue
        btype = b.get('type')
        # 优先级：0 = 内嵌图片表格（最关键），1 = 统计图表 chart，2 = 普通图片 image
        prio = 0 if btype == 'table' else (1 if btype == 'chart' else 2)
        available.append((idx, b['id'], p, prio))

    if len(available) <= max_images:
        return [(bid, p) for _, bid, p, _ in available]

    # 超出张数上限时优先保表格与统计图表，剩余额度按文档位置均匀抽样普通图片。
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
    """读取图片（必要时降采样压缩）并编码为 data:image/jpeg;base64,...。"""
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
    """把整图编码为 Base64 Data URL 映射（block_id -> {'url', 'rel_path', 'bytes'}），并严格控制总体积。"""
    if not parse_dir or max_images <= 0:
        return {}
    chosen = _select_figure_blocks(blocks, parse_dir, max_images)
    if not chosen:
        return {}

    budget_bytes = int(max_total_mb * 1024 * 1024)
    # 估算当前原图 Base64 总大小，若不超限直接零重压缩读取；超限则逐档轻量压缩。
    raw_total = sum(p.stat().st_size for _, p in chosen)
    est_b64 = int(raw_total * 1.35)
    tiers: List[Tuple[Optional[int], int]] = [(None, 84)] if est_b64 <= budget_bytes else [
        (1024, 72), (800, 62), (640, 52),
    ]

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
