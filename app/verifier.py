"""出报告前的原 PDF 整页截图事实核验 Agent（Fact-Check Verifier）。

设计目标：
- 在六维度初审完成之后、综合评议与生成 PDF 报告之前，对每一条【带原文定位的负面意见】（major / minor）
  单独调一次原生视觉模型（默认 deepseek-flash），输入：
  1) 该条评审意见的维度、级别、标题、详细论述；
  2) 初审引用的解析文本块（作为被核查的线索）；
  3) 原版 PDF 中对应定位页（及跨页/邻页时相邻页）的整页高清截图（作为最高事实依据）；
- 核验 Agent 只查【客观事实错误 / PDF 解析误判】，不干涉学术观点：
  - 遵循“默认保留（keep）、确凿反证才丢弃（drop）”原则，杜绝误杀真问题；
  - 核验完后剔除被判 drop 的误判意见，并用 standards.calculate_scores + apply_compliance 重新计算答辩建议，
    再交由下一阶段生成综合评议与修改清单；
- 任何单条核验异常或无法打开 PDF（如测试桩文件）自动降级为 keep（fail-open），绝不拖垮整篇评审。
"""
import asyncio
import base64
import io
import json
import logging
import re
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from .config import settings
from .models import PDFIUM_LOCK, call_model, is_transient, model_config, safe_error
from .standards import STANDARD, apply_compliance, calculate_scores

log = logging.getLogger('review.verifier')

_VERIFIER_MAX_EDGE = 1650
_VERIFIER_JPEG_QUALITY = 88

# 提示文本块可能引用上一页或下一页图表/接续内容的关键词。
_PREV_PAGE_HINT_RE = re.compile(r'(?:上图|上表|如上|前文|见上)')
_NEXT_PAGE_HINT_RE = re.compile(r'(?:下图|下表|如下|见下)')


def _render_pdf_page_jpeg(doc, page_num: int, dpi: int) -> Optional[bytes]:
    """从已打开的 pypdfium2 PdfDocument 渲染指定页（1-based）为高质量 JPEG 字节流。"""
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
        w, h = img.size
        longest = max(w, h)
        if longest > _VERIFIER_MAX_EDGE:
            scale = _VERIFIER_MAX_EDGE / float(longest)
            img = img.resize((max(1, int(w * scale)), max(1, int(h * scale))), Image.Resampling.LANCZOS)
        buf = io.BytesIO()
        img.save(buf, format='JPEG', quality=_VERIFIER_JPEG_QUALITY, optimize=True)
        return buf.getvalue()
    finally:
        if bitmap is not None:
            bitmap.close()
        page.close()


def _select_pages_for_issue(issue: Dict[str, Any], total_pages: int, max_pages: int) -> List[int]:
    """根据意见定位的证据块挑选需要截图核验的 PDF 页码（1-based，去重保序，必要时带相邻页）。"""
    ev_list = issue.get('evidence') or []
    cited_pages: List[int] = []
    for ev in ev_list:
        pg = ev.get('page')
        if isinstance(pg, int) and 1 <= pg <= total_pages and pg not in cited_pages:
            cited_pages.append(pg)
    if not cited_pages:
        return []

    selected = list(cited_pages[:max_pages])
    if len(selected) >= max_pages:
        return sorted(selected)

    # 定位页较少时，结合文本块在页内的上下位置及“上图/下图”提示，自动补齐相邻页（如跨页段落或“如上图 6-22”）。
    neighbors: List[int] = []
    issue_text = f"{issue.get('title', '')} {issue.get('detail', '')}"
    for ev in ev_list:
        pg = ev.get('page')
        if not isinstance(pg, int) or pg not in selected:
            continue
        bb = ev.get('bbox')
        txt = ev.get('text') or ''
        near_top = bool(bb and bb[1] < 240)
        near_bottom = bool(bb and bb[3] > 760)
        if pg > 1 and (near_top or _PREV_PAGE_HINT_RE.search(txt) or _PREV_PAGE_HINT_RE.search(issue_text)):
            neighbors.append(pg - 1)
        if pg < total_pages and (near_bottom or len(txt) > 160 or _NEXT_PAGE_HINT_RE.search(txt) or _NEXT_PAGE_HINT_RE.search(issue_text)):
            neighbors.append(pg + 1)

    for npg in neighbors:
        if npg not in selected and len(selected) < max_pages:
            selected.append(npg)
    return sorted(selected)


def build_verifier_content(issue: Dict[str, Any], page_images: List[Tuple[int, bytes]]) -> List[Dict[str, Any]]:
    """构造发给核验 Agent 的图文输入：单条待核验意见 + 定位文本块 + 原版 PDF 整页高清截图。"""
    cited_lines: List[str] = []
    for ev in issue.get('evidence') or []:
        txt = (ev.get('text') or '').strip()
        if len(txt) > 1200:
            txt = txt[:1200] + '…（后略）'
        quote = ev.get('quote')
        line = f"[{ev.get('id')}] PDF page={ev.get('page')}\n{txt}"
        if quote:
            line += f"\n（初审摘录：{quote}）"
        cited_lines.append(line)
    cited_text = '\n\n'.join(cited_lines)

    header = f"""你是一名极其严谨的学位论文评审“事实核验员”。你的唯一职责是：对照原版 PDF 整页截图，核查下面这条评审意见是否存在【明确的事实性错误】或【PDF 解析失真导致的误判】。

【核验铁律】
1. 只查客观事实，不评学术观点：对于方法学局限、创新深度、工作量是否充足、实验设计合理性、文献综述深度等学术评价类意见，只要其引用的原文事实没有明显看错，必须判 keep（保留）。
2. 默认保留，确凿反证才丢弃（drop）：只有当你在下方原版 PDF 页面截图中【亲眼看到明确、确凿的相反证据】，能够 100% 证明评审意见的核心事实陈述有误（例如：把原稿明明印有的数字/图号/表号/公式/表格内容说成缺失或空白；把图/表/公式的先后顺序看反；把图里的曲线趋势、坐标数值、标注文字读错；或把 PDF 解析/OCR 错误当成作者笔误），才判 drop。
3. 视野局限不得作为丢弃理由：你只看到了定位页附近的局部页面。如果意见涉及“全文未见某类实验”“跨章节数值矛盾”等超出当前截图范围的判断，只要当前截图里没有直接推翻它，必须判 keep，绝不能因为“当前几页没看到”就丢弃。
4. 原稿真写错了必须保留（keep）：核验时请先逐字看清【待核验的评审意见】究竟指控了什么（切勿把意见里提到的两个数字、图号或正反方向读反），再对照原版 PDF 截图核对；只要原稿确实存在该矛盾或错误（如公式条件写错、两张图贴反、图内标注与图题/正文不一致、错别字、单位错、交叉引用编号错），必须判 keep。
5. 多要点意见谨慎处理：如果一条意见同时指出多个具体问题，只要其中主要事实经截图核实成立，应判 keep；只有当该意见的核心主张或主要事实依据明显不实、会误导或冤枉作者时，才判 drop。

【待核验的评审意见】
- 维度：{issue.get('dimension', '')}
- 级别：{issue.get('severity', '')}
- 标题：{issue.get('title', '')}
- 详细说明：{issue.get('detail', '')}

【初审引用的解析文本块（可能含解析误差，仅供参考；一切以原版 PDF 截图为准）】
{cited_text}

【输出格式】
严格输出 JSON（不要输出 Markdown）：
{{
  "verdict": "keep 或 drop",
  "factual_error": true 或 false,
  "reason": "用 1-2 句简洁中文说明你在原版 PDF 截图中实际看到了什么，以及为何保留或丢弃"
}}"""

    parts: List[Dict[str, Any]] = [{'type': 'text', 'text': header}]
    for pg, img_bytes in page_images:
        parts.append({'type': 'text', 'text': f'以下为原版 PDF 第 {pg} 页整页高清截图（事实核验最高依据）：'})
        b64 = base64.b64encode(img_bytes).decode('ascii')
        parts.append({'type': 'image_url', 'image_url': {'url': f'data:image/jpeg;base64,{b64}'}})
    return parts


def _parse_verdict(raw_text: str) -> Tuple[str, bool, str]:
    """解析核验 Agent 的 JSON 输出；格式异常时保守降级为 keep。"""
    data = json.loads(raw_text)
    if not isinstance(data, dict):
        return 'keep', False, '核验输出格式非对象，默认保留'
    verdict = str(data.get('verdict') or 'keep').strip().lower()
    if verdict not in ('keep', 'drop'):
        verdict = 'keep'
    factual_error = bool(data.get('factual_error', verdict == 'drop'))
    reason = str(data.get('reason') or '').strip() or ('原稿核实无明显事实错误' if verdict == 'keep' else '对照原 PDF 截图发现明显事实误判')
    # 双重防线：只有 verdict=='drop' 且 factual_error=True 才真正丢弃。
    if verdict == 'drop' and not factual_error:
        verdict = 'keep'
    return verdict, factual_error, reason


def _render_needed_pages(pdf_path: Path, issues: List[Dict[str, Any]], dpi: int, max_pages_per_issue: int) -> Tuple[Dict[int, bytes], Dict[str, List[int]]]:
    """一次性打开原 PDF，集中渲染全部待核验意见所需的页面（同页只渲染一次）。"""
    import pypdfium2 as pdfium

    doc = None
    with PDFIUM_LOCK:
        try:
            doc = pdfium.PdfDocument(str(pdf_path))
            total_pages = len(doc)
            if total_pages <= 0:
                return {}, {}
            issue_pages: Dict[str, List[int]] = {}
            needed = set()
            for iss in issues:
                pages = _select_pages_for_issue(iss, total_pages, max_pages_per_issue)
                if pages:
                    issue_pages[iss['id']] = pages
                    needed.update(pages)
            page_images: Dict[int, bytes] = {}
            for pg in sorted(needed):
                img_bytes = _render_pdf_page_jpeg(doc, pg, dpi)
                if img_bytes:
                    page_images[pg] = img_bytes
            return page_images, issue_pages
        except Exception as e:  # noqa: BLE001
            log.debug('跳过原 PDF 截图事实核验（无法渲染 %s）：%s', pdf_path, e)
            return {}, {}
        finally:
            if doc is not None:
                doc.close()


async def _verify_single_issue(
    issue: Dict[str, Any],
    pages: List[int],
    page_images: Dict[int, bytes],
    verifier_cfg: Dict[str, Any],
    semaphore: asyncio.Semaphore,
    on_usage: Optional[Callable[[Dict[str, Any]], None]],
) -> Dict[str, Any]:
    """对单条定位意见执行事实核验（带并发限流、临时故障重试与 fail-open 保护）。"""
    imgs = [(pg, page_images[pg]) for pg in pages if pg in page_images]
    if not imgs:
        return {'issue_id': issue['id'], 'verdict': 'keep', 'factual_error': False, 'pages': pages, 'reason': '未能渲染对应原 PDF 页面，默认保留'}

    content = build_verifier_content(issue, imgs)
    async with semaphore:
        for attempt in range(settings.transient_retries + 1):
            try:
                raw = await call_model(content, verifier_cfg, on_usage=on_usage, json_mode=True)
                verdict, factual_error, reason = _parse_verdict(raw)
                return {
                    'issue_id': issue['id'],
                    'dimension': issue.get('dimension'),
                    'severity': issue.get('severity'),
                    'title': issue.get('title'),
                    'pages': pages,
                    'verdict': verdict,
                    'factual_error': factual_error,
                    'reason': reason,
                }
            except Exception as err:  # noqa: BLE001
                if is_transient(err) and attempt < settings.transient_retries:
                    await asyncio.sleep(2 ** attempt * 2)
                    continue
                log.warning('单条意见事实核验失败（%s），默认保留：%s', issue.get('id'), safe_error(err))
                return {
                    'issue_id': issue['id'],
                    'dimension': issue.get('dimension'),
                    'severity': issue.get('severity'),
                    'title': issue.get('title'),
                    'pages': pages,
                    'verdict': 'keep',
                    'factual_error': False,
                    'reason': f'核验调用异常已自动保留：{safe_error(err)[:160]}',
                }
    return {'issue_id': issue['id'], 'verdict': 'keep', 'factual_error': False, 'pages': pages, 'reason': '默认保留'}


async def verify_detailed_issues(
    detailed: Dict[str, Any],
    pdf_path: Path,
    metadata: Dict[str, Any],
    *,
    policy: Dict[str, Any] = STANDARD,
    verifier_config: Optional[Dict[str, Any]] = None,
    dpi: Optional[int] = None,
    concurrency: Optional[int] = None,
    max_pages_per_issue: Optional[int] = None,
    on_usage: Optional[Callable[[Dict[str, Any]], None]] = None,
    on_progress: Optional[Callable[[int, int], None]] = None,
) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    """对六维度初审结果中所有【带定位证据的负面意见（major / minor）】逐条进行原 PDF 截图事实核验。

    返回 (过滤并重算建议后的 detailed, 完整核验审计报告 dict)。
    """
    candidates: List[Dict[str, Any]] = [
        iss
        for rev in detailed.get('reviews', [])
        for iss in rev.get('issues', [])
        if iss.get('severity') in ('major', 'minor') and iss.get('evidence')
    ]
    empty_report = {'enabled': True, 'checked_count': 0, 'kept_count': 0, 'dropped_count': 0, 'items': [], 'dropped_issues': []}
    if not candidates or not pdf_path or not pdf_path.is_file():
        return detailed, empty_report

    eff_dpi = dpi if dpi is not None else settings.verifier_dpi
    eff_conc = max(1, concurrency if concurrency is not None else settings.verifier_concurrency)
    eff_max_pages = max(1, max_pages_per_issue if max_pages_per_issue is not None else settings.verifier_max_pages_per_issue)

    # 在线程池渲染原 PDF 整页截图，不阻塞事件循环心跳。
    page_images, issue_pages = await asyncio.to_thread(_render_needed_pages, pdf_path, candidates, eff_dpi, eff_max_pages)
    if not page_images or not issue_pages:
        return detailed, empty_report

    # 核验固定走原生支持看图的 deepseek-flash（即便主评审用的是纯文本 deepseek-v4-pro）。
    cfg = verifier_config or model_config('deepseek-flash')
    if cfg.get('supports_vision') is False:
        return detailed, empty_report

    active_candidates = [iss for iss in candidates if iss['id'] in issue_pages]
    sem = asyncio.Semaphore(eff_conc)
    total = len(active_candidates)
    completed = 0

    async def _run_tracked(iss: Dict[str, Any]) -> Dict[str, Any]:
        nonlocal completed
        res = await _verify_single_issue(iss, issue_pages[iss['id']], page_images, cfg, sem, on_usage)
        completed += 1
        if on_progress:
            on_progress(completed, total)
        return res

    records = list(await asyncio.gather(*(_run_tracked(iss) for iss in active_candidates)))
    dropped_ids = {r['issue_id'] for r in records if r['verdict'] == 'drop'}
    dropped_items = [r for r in records if r['verdict'] == 'drop']

    report = {
        'enabled': True,
        'checked_count': len(records),
        'kept_count': len(records) - len(dropped_items),
        'dropped_count': len(dropped_items),
        'rendered_pages': sorted(page_images.keys()),
        'items': records,
        'dropped_issues': dropped_items,
    }

    if not dropped_ids:
        return detailed, report

    # 剔除被证实为事实错误的意见，并用程序规则重算总分与答辩建议（保证与 standards.py 100% 一致）。
    new_reviews = [
        {**rev, 'issues': [iss for iss in rev['issues'] if iss['id'] not in dropped_ids]}
        for rev in detailed['reviews']
    ]
    recomputed = apply_compliance(calculate_scores(new_reviews, metadata, policy), detailed.get('compliance'))
    if detailed.get('validation_warnings'):
        recomputed['validation_warnings'] = list(detailed['validation_warnings'])
    return recomputed, report
