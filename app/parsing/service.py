"""Step 2 & Step 3 统一解析门面服务：串联云端解析、本地块清洗、原 PDF 校准、整图裁切与跨任务缓存去重。

数据目录契约（`DATA_DIR/parses/<PDF_SHA256>/`）：
- `mineru.zip`   MinerU 云端原始返回压缩包
- `mineru/`      解压后的原始产物（含 `*_content_list.json`、Markdown 等）
- `paper.md`     整理导出的论文 Markdown
- `figures/`     从原版 PDF 按并集坐标裁切出的完整原排版大图与图片表
- `blocks.json`  经清洗、Diff 校准并挂载 `figure_path` 后的最终结构化文本块（原子写入：该文件存在即代表缓存完整可用）
"""
import asyncio
import json
import shutil
import threading
from pathlib import Path
from typing import Any, Dict, List, Optional

from ..config import settings
from .block_cleaner import normalize_blocks
from .constants import ParseError, ProgressCallback
from .figure_cropper import extract_whole_figures
from .mineru_client import fetch_mineru_archive, unpack_mineru_zip
from .symbol_calibrator import repair_blocks_with_pdf

# 按论文 SHA-256 隔离的进程内互斥锁：多任务同时提交同一篇论文时，仅首个任务触发 MinerU 解析，其余等待直接复用结果。
_parse_locks: Dict[str, threading.Lock] = {}
_parse_locks_guard = threading.Lock()


def parse_lock_for_sha(sha256: str) -> threading.Lock:
    """获取某篇论文内容哈希对应的互斥锁。"""
    with _parse_locks_guard:
        return _parse_locks.setdefault(sha256, threading.Lock())


def parse_dir_for_sha(sha256: str) -> Path:
    """返回某篇论文内容哈希对应的解析结果共享目录。"""
    return settings.data_dir / 'parses' / sha256


def load_cached(target: Path) -> Optional[Dict[str, Any]]:
    """读取 `target` 目录中已完整落盘的解析缓存；若 `blocks.json` 尚不存在则返回 `None`。"""
    blocks_file = target / 'blocks.json'
    if not blocks_file.exists():
        return None
    paper_md = target / 'paper.md'
    return {
        'blocks': json.loads(blocks_file.read_text(encoding='utf-8')),
        'markdown_path': str(paper_md) if paper_md.exists() else None,
        'parse_dir': str(target),
    }


def reprocess_parse_dir(target: Path, pdf_path: Optional[Path] = None) -> Dict[str, Any]:
    """基于已解压的 `target/mineru/` 目录在本地重新执行“块清洗 → 原 PDF 文字校准 → 整图裁切”，无需重调云端。"""
    unpack_dir = target / 'mineru'
    files = sorted(p for p in unpack_dir.rglob('*') if p.is_file())
    content_list = next((p for p in files if p.name.endswith('_content_list.json') or p.name == 'content_list.json'), None)
    markdown = next((p for p in files if p.suffix == '.md'), None)

    if not content_list:
        raise ParseError('MinerU 未返回可定位的 content_list.json，不能把无页码 Markdown 冒充原文证据')

    blocks = normalize_blocks(json.loads(content_list.read_text(encoding='utf-8')))
    if not blocks:
        raise ParseError('解析未得到可评审的文本块，请检查 PDF 是否为扫描件或已加密')

    # 优先使用刚下载的原版 PDF，其次回退查找 MinerU 包内附带的 *_origin.pdf。
    source_pdf = (
        pdf_path if (pdf_path and pdf_path.is_file())
        else next((p for p in files if p.name.endswith('_origin.pdf')), None)
    )
    repairs: List[Dict[str, Any]] = []
    if source_pdf and source_pdf.is_file():
        blocks, repairs = repair_blocks_with_pdf(blocks, source_pdf)
        blocks = extract_whole_figures(blocks, source_pdf, target, dpi=settings.review_figure_dpi)

    if markdown:
        shutil.copyfile(markdown, target / 'paper.md')

    # 最后一步原子替换生成 blocks.json，杜绝崩溃留下半成品被后续任务误当成有效缓存。
    tmp_blocks = target / 'blocks.json.part'
    tmp_blocks.write_text(json.dumps(blocks, ensure_ascii=False, indent=2), encoding='utf-8')
    tmp_blocks.replace(target / 'blocks.json')

    figures_count = sum(1 for b in blocks if b.get('figure_path'))
    return {
        'blocks': blocks,
        'markdown_path': str(target / 'paper.md') if markdown else None,
        'parse_dir': str(target),
        'repairs': repairs,
        'figures_count': figures_count,
    }


def _unpack_and_process(zip_bytes: bytes, target: Path, pdf_path: Optional[Path]) -> Dict[str, Any]:
    """同步执行解压、文本块规整、原 PDF Diff 校准与整图裁切（在后台线程池中运行，不阻塞事件循环心跳）。"""
    unpack_mineru_zip(zip_bytes, target)
    return reprocess_parse_dir(target, pdf_path=pdf_path)


async def parse_pdf(pdf: Path, target: Path, progress: ProgressCallback) -> Dict[str, Any]:
    """完整执行云端 MinerU 解析与本地校准裁图流程，结果持久化到 `target` 目录。"""
    zip_bytes = await fetch_mineru_archive(pdf, target, progress)
    progress('正在整理 Markdown、校准原文与裁切图表', 0.95)
    return await asyncio.to_thread(_unpack_and_process, zip_bytes, target, pdf)
