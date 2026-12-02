"""Step 5 · 出报告前的原版 PDF 整页截图事实核验 Agent（Fact-Check Verifier）。

位置与核心职责：
- 位于 Step 4（六维度初审）之后、Step 6（综合评议）与 Step 7（生成 PDF 报告）之前；
- 提取初审中所有【带有原文定位证据的负面意见（`major` / `minor`）】，根据证据所在页码（必要时自动扩展前/后相邻页），
  通过 `common.pdf_engine` 一次性将原版 PDF 对应页渲染为高清整页截图，并发调用原生视觉模型（`deepseek-flash`）核查客观事实；
- 判定策略严格遵循“默认保留（`keep`）、确凿反证才丢弃（`drop`）”：
  - 若证实意见系文档解析误差或模型看错原稿客观内容，直接剔除该误判意见，并调用 `standards` 重新计算答辩建议；
  - 若原稿确有该问题，或属于学术深度/全局性判断，一律保留；
  - 任何单条网络/解析异常或非真实 PDF 测试桩自动降级为保留（fail-open），绝不中断整篇评审任务。
"""
import asyncio
import json
import logging
import re
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from ..common.errors import is_transient, safe_error
from ..common.pdf_engine import inspect_and_render_pages_jpeg
from ..config import settings
from .llm_client import call_model, model_config
from .prompts import build_verifier_content
from .standards import STANDARD, apply_compliance, calculate_scores

log = logging.getLogger('review.verifier')

_VERIFIER_MAX_EDGE = 1650
_VERIFIER_JPEG_QUALITY = 88

# 提示正文中存在跨页指代前页或后页图表的通用方位词
_PREV_PAGE_HINT_RE = re.compile(r'(?:上图|上表|如上|前文|见上)')
_NEXT_PAGE_HINT_RE = re.compile(r'(?:下图|下表|如下|见下)')


def select_pages_for_issue(issue: Dict[str, Any], total_pages: int, max_pages: int) -> List[int]:
    """根据意见引用的定位证据块挑选需要渲染核验的原 PDF 页码（1-based 升序去重，必要时自动补齐跨页相邻页）。"""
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

    # 当剩余页数额度充裕时，若证据块贴近页顶/页底、段落较长跨页或出现“上图/下图”指代，自动补入前/后相邻页。
    neighbors: List[int] = []
    issue_text = f"{issue.get('title', '')} {issue.get('detail', '')}"
    for ev in ev_list:
        pg = ev.get('page')
        if not isinstance(pg, int) or pg not in selected:
            continue
        bbox = ev.get('bbox')
        txt = ev.get('text') or ''
        near_top = bool(bbox and bbox[1] < 240)
        near_bottom = bool(bbox and bbox[3] > 760)
        if pg > 1 and (near_top or _PREV_PAGE_HINT_RE.search(txt) or _PREV_PAGE_HINT_RE.search(issue_text)):
            neighbors.append(pg - 1)
        if pg < total_pages and (near_bottom or len(txt) > 160 or _NEXT_PAGE_HINT_RE.search(txt) or _NEXT_PAGE_HINT_RE.search(issue_text)):
            neighbors.append(pg + 1)

    for neighbor_pg in neighbors:
        if neighbor_pg not in selected and len(selected) < max_pages:
            selected.append(neighbor_pg)
    return sorted(selected)


def _parse_verdict(raw_text: str) -> Tuple[str, bool, str]:
    """解析事实核验模型的 JSON 输出；双重校验确保仅当 `verdict == 'drop'` 且 `factual_error == True` 时才丢弃。"""
    data = json.loads(raw_text)
    if not isinstance(data, dict):
        return 'keep', False, '核验输出格式非对象，默认保留'
    verdict = str(data.get('verdict') or 'keep').strip().lower()
    if verdict not in ('keep', 'drop'):
        verdict = 'keep'
    factual_error = bool(data.get('factual_error', verdict == 'drop'))
    default_reason = '原稿核实无明显事实错误' if verdict == 'keep' else '对照原 PDF 截图发现明显事实误判'
    reason = str(data.get('reason') or '').strip() or default_reason
    if verdict == 'drop' and not factual_error:
        verdict = 'keep'
    return verdict, factual_error, reason


def _prepare_issue_page_screenshots(
    pdf_path: Path,
    issues: List[Dict[str, Any]],
    dpi: int,
    max_pages_per_issue: int,
) -> Tuple[Dict[int, bytes], Dict[str, List[int]]]:
    """调用底层 PDF 引擎一次性规划并渲染全部待核验意见涉及的原版 PDF 页面截图。"""
    def _plan(total_pages: int):
        mapping: Dict[str, List[int]] = {}
        needed = set()
        for iss in issues:
            pages = select_pages_for_issue(iss, total_pages, max_pages_per_issue)
            if pages:
                mapping[iss['id']] = pages
                needed.update(pages)
        return needed, mapping

    page_images, issue_pages = inspect_and_render_pages_jpeg(
        pdf_path,
        _plan,
        dpi=dpi,
        max_edge=_VERIFIER_MAX_EDGE,
        quality=_VERIFIER_JPEG_QUALITY,
    )
    return page_images, issue_pages or {}


async def _verify_single_issue(
    issue: Dict[str, Any],
    pages: List[int],
    page_images: Dict[int, bytes],
    verifier_cfg: Dict[str, Any],
    semaphore: asyncio.Semaphore,
    on_usage: Optional[Callable[[Dict[str, Any]], None]],
) -> Dict[str, Any]:
    """核验单条定位负面意见（受并发信号量保护，支持临时错误重试与异常自动保留降级）。"""
    imgs = [(pg, page_images[pg]) for pg in pages if pg in page_images]
    if not imgs:
        return {
            'issue_id': issue['id'],
            'verdict': 'keep',
            'factual_error': False,
            'pages': pages,
            'reason': '未能渲染对应原 PDF 页面，默认保留',
        }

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
                log.warning('单条意见事实核验异常（%s），自动降级保留：%s', issue.get('id'), safe_error(err))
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
    """对六维度初审中所有带定位证据的负面意见（`major` / `minor`）执行原版 PDF 整页截图事实核验。

    返回值：`(剔除误判并重算答辩建议后的 detailed 结果字典, 完整核验审计报告字典)`。
    """
    candidates: List[Dict[str, Any]] = [
        iss
        for rev in detailed.get('reviews', [])
        for iss in rev.get('issues', [])
        if iss.get('severity') in ('major', 'minor') and iss.get('evidence')
    ]
    empty_report: Dict[str, Any] = {
        'enabled': True,
        'checked_count': 0,
        'kept_count': 0,
        'dropped_count': 0,
        'items': [],
        'dropped_issues': [],
    }
    if not candidates or not pdf_path or not pdf_path.is_file():
        return detailed, empty_report

    eff_dpi = dpi if dpi is not None else settings.verifier_dpi
    eff_conc = max(1, concurrency if concurrency is not None else settings.verifier_concurrency)
    eff_max_pages = max(1, max_pages_per_issue if max_pages_per_issue is not None else settings.verifier_max_pages_per_issue)

    page_images, issue_pages = await asyncio.to_thread(
        _prepare_issue_page_screenshots, pdf_path, candidates, eff_dpi, eff_max_pages,
    )
    if not page_images or not issue_pages:
        return detailed, empty_report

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
    dropped_items = [r for r in records if r['verdict'] == 'drop']
    dropped_ids = {r['issue_id'] for r in dropped_items}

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

    # 剔除经原版 PDF 证实为事实误判的意见，并严格按平台计分规则重算答辩建议。
    new_reviews = [
        {**rev, 'issues': [iss for iss in rev['issues'] if iss['id'] not in dropped_ids]}
        for rev in detailed['reviews']
    ]
    recomputed = apply_compliance(calculate_scores(new_reviews, metadata, policy), detailed.get('compliance'))
    if detailed.get('validation_warnings'):
        recomputed['validation_warnings'] = list(detailed['validation_warnings'])
    return recomputed, report
