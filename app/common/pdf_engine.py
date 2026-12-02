"""底层 PDF 引擎公共封装（基于 `pypdfium2` 与 `Pillow`）。

职责与设计约束：
- `pypdfium2` 底层的 PDFium C 库在同一进程内不支持多线程并发打开或渲染文档，
  因此全项目所有访问原版 PDF 的操作（提取原生文字层、裁切原排版图表、渲染核验整页截图）
  统一收敛到本模块或通过本模块暴露的 `PDFIUM_LOCK` 串行保护，彻底消除多线程崩溃风险与模块反向依赖；
- 单页文字提取或低/中 DPI 页面渲染耗时仅数毫秒至十余毫秒，进程内短临界区加锁几乎不影响整体吞吐。
"""
import io
import logging
import threading
from pathlib import Path
from typing import Any, Dict, Iterable, Optional, Tuple, Union

log = logging.getLogger('review.pdf_engine')

# 进程级 PDFium 互斥锁：保护所有 PdfDocument 打开、文字提取与位图渲染临界区。
PDFIUM_LOCK = threading.Lock()


class PdfEngineError(RuntimeError):
    """PDF 文件读取或页面渲染异常（例如文件不存在、页码越界或文件损坏）。"""

    def __init__(self, message: str, *, status: Optional[int] = None):
        super().__init__(message)
        self.status = status


def extract_native_page_texts(pdf_path: Path) -> Dict[int, str]:
    """提取原版 PDF 每一页（页码从 1 开始）的底层原生文字流。

    异常与边界处理：
    - 若运行环境未安装 pypdfium2 或 PDF 损坏/为加密桩文件，安静返回空字典，由调用方自动跳过校准；
    - 换行符统一归一化为 `\\n`。
    """
    if not pdf_path or not pdf_path.is_file():
        return {}
    try:
        import pypdfium2 as pdfium
    except ImportError:
        return {}

    pages: Dict[int, str] = {}
    doc = None
    with PDFIUM_LOCK:
        try:
            doc = pdfium.PdfDocument(str(pdf_path))
            for idx in range(len(doc)):
                page = doc[idx]
                textpage = None
                try:
                    textpage = page.get_textpage()
                    raw_text = (textpage.get_text_range() or '').replace('\r\n', '\n').replace('\r', '\n')
                    pages[idx + 1] = raw_text
                finally:
                    if textpage is not None:
                        textpage.close()
                    page.close()
        except Exception as exc:  # noqa: BLE001
            log.debug('跳过原生 PDF 文字提取（%s）：%s', pdf_path, exc)
            return {}
        finally:
            if doc is not None:
                doc.close()
    return pages


def render_pdf_page_png(pdf_path: Union[Path, str], page: int, dpi: int = 150) -> bytes:
    """将指定 PDF 页（1-based 页码）渲染为无损 PNG 字节流。"""
    import pypdfium2 as pdfium

    path = Path(pdf_path)
    if not path.is_file():
        raise PdfEngineError(f'PDF 文件不存在：{path}', status=400)
    if page < 1:
        raise PdfEngineError(f'PDF 页码必须从 1 开始，收到：{page}', status=400)

    doc = None
    with PDFIUM_LOCK:
        try:
            doc = pdfium.PdfDocument(str(path))
            if page > len(doc):
                raise PdfEngineError(f'PDF 页码越界：请求第 {page} 页，共 {len(doc)} 页', status=400)
            page_obj = doc[page - 1]
            bitmap = None
            try:
                bitmap = page_obj.render(scale=dpi / 72.0)
                pil_img = bitmap.to_pil()
                buf = io.BytesIO()
                pil_img.save(buf, format='PNG')
                return buf.getvalue()
            finally:
                if bitmap is not None:
                    bitmap.close()
                page_obj.close()
        finally:
            if doc is not None:
                doc.close()


def _render_single_page_jpeg_unlocked(doc, page_num: int, dpi: int, max_edge: int, quality: int) -> Optional[bytes]:
    """在已持有 `PDFIUM_LOCK` 的前提下，将打开文档中的指定页渲染为受最大边长约束的 JPEG 字节流。"""
    from PIL import Image

    if page_num < 1 or page_num > len(doc):
        return None
    page = doc[page_num - 1]
    bitmap = None
    try:
        bitmap = page.render(scale=dpi / 72.0)
        img = bitmap.to_pil()
        if img.mode != 'RGB':
            img = img.convert('RGB')
        width, height = img.size
        longest = max(width, height)
        if max_edge > 0 and longest > max_edge:
            ratio = max_edge / float(longest)
            img = img.resize((max(1, int(width * ratio)), max(1, int(height * ratio))), Image.Resampling.LANCZOS)
        buf = io.BytesIO()
        img.save(buf, format='JPEG', quality=quality, optimize=True)
        return buf.getvalue()
    finally:
        if bitmap is not None:
            bitmap.close()
        page.close()


def inspect_and_render_pages_jpeg(
    pdf_path: Path,
    select_pages_fn,
    *,
    dpi: int = 140,
    max_edge: int = 1650,
    quality: int = 88,
) -> Tuple[Dict[int, bytes], Any]:
    """一次性打开原 PDF，根据回调 `select_pages_fn(total_pages)` 计算所需页码并集中渲染为 JPEG。

    设计用意：
    - 避免先打开一次 PDF 读总页数、再反复打开 PDF 逐页渲染；
    - 多条评审意见引用同一页时，同一页仅渲染一次，显著降低 CPU 与内存开销；
    - 若文件无法作为合法 PDF 打开（如单元测试中的伪造字节桩），返回 `({}, None)` 由上层自动降级。

    参数：
    - `select_pages_fn`: 接收 `total_pages: int`，返回 `(needed_page_numbers: Iterable[int], extra_payload: Any)`。
    """
    if not pdf_path or not pdf_path.is_file():
        return {}, None
    try:
        import pypdfium2 as pdfium
    except ImportError:
        return {}, None

    doc = None
    with PDFIUM_LOCK:
        try:
            doc = pdfium.PdfDocument(str(pdf_path))
            total_pages = len(doc)
            if total_pages <= 0:
                return {}, None
            needed_pages, payload = select_pages_fn(total_pages)
            rendered: Dict[int, bytes] = {}
            for pg in sorted(set(needed_pages)):
                jpeg_bytes = _render_single_page_jpeg_unlocked(doc, pg, dpi=dpi, max_edge=max_edge, quality=quality)
                if jpeg_bytes:
                    rendered[pg] = jpeg_bytes
            return rendered, payload
        except Exception as exc:  # noqa: BLE001
            log.debug('跳过 PDF 页面批量渲染（%s）：%s', pdf_path, exc)
            return {}, None
        finally:
            if doc is not None:
                doc.close()
