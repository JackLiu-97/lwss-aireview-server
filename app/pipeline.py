"""单篇论文 AI 评审全流程总控编排模块（串联 Step 1 ～ Step 7）。

本模块相当于整个业务系统的“总目录”，本身不堆砌具体解析、校准、核验或排版细节，
只按清晰顺序编排以下七个业务阶段，并在每个关键阶段完成后写入断点检查点（支持服务重启后无缝续跑）：

- Step 1：安全下载论文 PDF 并计算 `SHA-256`（`app/parsing/downloader.py`）
- Step 2：调用 MinerU 云端解析并清洗规整文本块（`app/parsing/mineru_client.py` + `block_cleaner.py`）
- Step 3：结合原 PDF 原生文字层做局部 Diff 校准，并按排版裁切完整图表（`app/parsing/*_calibrator.py` + `figure_cropper.py`）
- Step 4：组装图文混排提示词，调用大模型完成六维度初审 + 专项审查并确定性计分（`app/review/*`）
- Step 5：渲染定位页原版 PDF 整页截图，并发执行客观事实核验，剔除误判并重算答辩建议（`app/review/fact_verifier.py`）
- Step 6：基于核验保留的意见与锁定分数建议，生成综合评议与优先级修改清单（`app/review/*`）
- Step 7：归档完整 JSON 结果并排版渲染最终中文 PDF 报告（`app/reporting/pdf_report.py`）
"""
import asyncio
import json
import uuid
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple, Union

from .common.errors import is_transient, safe_error
from .config import settings
from .parsing.downloader import download_pdf
from .parsing.figure_cropper import prepare_block_figure_urls
from .parsing.service import load_cached, parse_dir_for_sha, parse_lock_for_sha, parse_pdf
from .reporting.pdf_report import generate_report
from .review.fact_verifier import verify_detailed_issues
from .review.llm_client import ContextTooLarge, call_model, check_context
from .review.prompts import (
    build_correction_suffix,
    build_detailed_content,
    build_synthesis_prompt,
    format_prompt_for_audit,
)
from .review.standards import STANDARD
from .review.validator import ValidationFailed, validate_detailed, validate_synthesis
from .runtime.progress import stage_progress
from .runtime.store import Lost, Store, now
from .runtime.task_runner import Task, execute_with_heartbeat, with_retry


async def _call_model_stage(
    task: Task,
    stage: str,
    label: str,
    prompt: Union[str, List[Dict[str, Any]]],
    validate_fn: Callable[[Any], Any],
) -> Any:
    """统一执行“上下文检查 → 提示词审计落盘 → 调用大模型 → JSON 结构校验 → 失败单次自纠错 / 临时错误重试”。"""
    config = task.request['model_config']
    audit_dir = task.dir / 'model'
    audit_dir.mkdir(parents=True, exist_ok=True)

    current: Union[str, List[Dict[str, Any]]] = prompt
    corrected = False
    transient_count = 0

    while True:
        check_context(current, config)
        stem = audit_dir / f'{stage}-{uuid.uuid4().hex[:8]}'
        stem.with_suffix('.prompt.txt').write_text(format_prompt_for_audit(current), encoding='utf-8')
        raw = ''
        try:
            raw = await call_model(current, config, on_usage=lambda u: task.add_usage(stage, u))
            stem.with_suffix('.result.json').write_text(raw, encoding='utf-8')
            try:
                parsed_json = json.loads(raw)
            except json.JSONDecodeError as exc:
                raise ValidationFailed('模型未输出有效 JSON') from exc
            return validate_fn(parsed_json)
        except (Lost, ContextTooLarge):
            raise
        except Exception as error:  # noqa: BLE001
            is_val_err = isinstance(error, ValidationFailed) or getattr(error, 'validation', False)
            if is_val_err and not corrected:
                corrected = True
                task.store.log(task.id, f'{label}输出未通过校验（{safe_error(error)}），正在让模型纠正', 'warning')
                suffix = build_correction_suffix(safe_error(error), raw)
                if isinstance(prompt, list):
                    current = [*prompt, {'type': 'text', 'text': suffix}]
                else:
                    current = prompt + suffix
                continue

            if is_transient(error) and transient_count < settings.transient_retries:
                transient_count += 1
                task.store.log(task.id, f'模型服务暂时不可用（{safe_error(error)}），第 {transient_count} 次自动重试', 'warning')
                await asyncio.sleep(2 ** transient_count * 2)
                continue
            raise


async def _step1_to_3_prepare_paper(task: Task) -> Dict[str, Any]:
    """执行 Step 1（安全下载）与 Step 2~3（MinerU 云端解析、块规整、原 PDF 校准、整图裁切及跨任务缓存复用）。"""
    if task.checkpoint.get('parse_dir'):
        cached = load_cached(Path(task.checkpoint['parse_dir']))
        if cached:
            return cached

    # Step 1：下载原版论文 PDF（断点续跑若已下载则直接跳过）
    pdf_file = task.dir / 'source.pdf'
    sha = task.checkpoint.get('sha256')
    if not sha or not pdf_file.exists():
        task.stage('downloading', '正在下载论文 PDF')
        sha = await with_retry(task, '论文下载', lambda: download_pdf(task.row['paper_url'], pdf_file))
        size_mb = pdf_file.stat().st_size / 1024 / 1024
        task.update(paper_sha256=sha, message=f'论文下载完成（{size_mb:.1f} MB）')
        task.save_checkpoint(sha256=sha)

    # Step 2 & Step 3：按 SHA-256 加锁确保同一篇论文并发提交时仅解析一次
    target = parse_dir_for_sha(sha)
    lock = parse_lock_for_sha(sha)
    await asyncio.to_thread(lock.acquire)
    try:
        cached = load_cached(target)
        if cached:
            task.stage('parsing', '检测到相同 PDF，已复用此前的解析结果', 1.0)
            result = cached
        else:
            task.stage('parsing', '正在解析论文')
            result = await with_retry(task, '论文解析', lambda: parse_pdf(pdf_file, target, task.progress))
    finally:
        lock.release()

    pages = max((b['page'] for b in result['blocks']), default=0)
    if result.get('repairs'):
        task.store.log(task.id, f"已通过原 PDF 原生文字层自动校准 {len(result['repairs'])} 处解析失真", 'info')
    task.update(
        message=f"论文解析完成：{len(result['blocks'])} 个文本块，{pages} 页",
        progress=stage_progress('parsing', 1.0),
    )
    task.save_checkpoint(parse_dir=str(target))
    return result


async def _step4_detailed_review(
    task: Task,
    blocks: List[Dict[str, Any]],
    metadata: Dict[str, Any],
    config: Dict[str, Any],
    parse_path: Optional[Path],
) -> Tuple[Dict[str, Any], int]:
    """执行 Step 4：加载原排版整图（若模型支持视觉），调用模型完成六维度初审 + 专项审查并由程序确定性计分。"""
    if task.checkpoint.get('detailed'):
        return task.checkpoint['detailed'], task.checkpoint.get('attached_figures', 0)

    figure_urls: Dict[str, Dict[str, Any]] = {}
    if settings.review_enable_images and config.get('supports_vision') and parse_path:
        figure_urls = await asyncio.to_thread(
            prepare_block_figure_urls,
            blocks,
            parse_path,
            max_images=settings.review_max_images,
            max_total_mb=settings.review_max_images_mb,
        )

    attached_figures = len(figure_urls)
    if attached_figures:
        total_mb = sum(v['bytes'] for v in figure_urls.values()) / (1024 * 1024)
        task.store.log(task.id, f'已载入 {attached_figures} 张原排版整图（Base64 约 {total_mb:.1f} MB），启用图文混排评审', 'info')

    suffix_note = f'（含 {attached_figures} 张整图）' if attached_figures else ''
    task.stage('reviewing', '模型正在进行六维度详细评审' + suffix_note)
    prompt = build_detailed_content(
        blocks,
        metadata,
        figure_urls,
        image_detail=settings.review_image_detail or None,
    )
    detailed = await _call_model_stage(
        task,
        'reviewing',
        '六维度评审',
        prompt,
        lambda val: validate_detailed(val, blocks, metadata, task.id),
    )
    for warning in detailed.get('validation_warnings', []):
        task.store.log(task.id, warning, 'warning')

    task.save_checkpoint(detailed=detailed, attached_figures=attached_figures)
    score_label = detailed['total_score'] if detailed['total_score'] is not None else '材料不足'
    task.update(
        message=f"六维度评审完成：总分 {score_label}，{detailed['grade'] or ''}，建议「{detailed['recommendation']}」",
        progress=stage_progress('reviewing', 1.0),
    )
    return detailed, attached_figures


async def _step5_fact_verify(
    task: Task,
    detailed: Dict[str, Any],
    metadata: Dict[str, Any],
    parse_path: Optional[Path],
) -> Tuple[Dict[str, Any], Optional[Dict[str, Any]]]:
    """执行 Step 5：渲染定位页原版 PDF 整页截图，并发复核带定位的负面意见，剔除客观事实误判并重算答辩建议。"""
    if not settings.review_enable_verifier or task.checkpoint.get('verified'):
        return detailed, task.checkpoint.get('verification')

    pdf_for_verify = task.dir / 'source.pdf'
    if not pdf_for_verify.is_file() and parse_path and (parse_path / 'mineru').is_dir():
        pdf_for_verify = next((parse_path / 'mineru').rglob('*_origin.pdf'), pdf_for_verify)

    located_neg_count = sum(
        1
        for rev in detailed.get('reviews', [])
        for iss in rev.get('issues', [])
        if iss.get('severity') in ('major', 'minor') and iss.get('evidence')
    )
    if not located_neg_count or not pdf_for_verify.is_file():
        return detailed, None

    task.stage('verifying', f'正在结合原 PDF 页面截图核验 {located_neg_count} 条评审意见')
    updated_detailed, verification = await verify_detailed_issues(
        detailed,
        pdf_for_verify,
        metadata,
        on_usage=lambda u: task.add_usage('verifying', u),
        on_progress=lambda done, tot: task.update(
            message=f'事实核验进行中：已完成 {done} / {tot} 条意见',
            progress=stage_progress('verifying', done / max(1, tot)),
        ),
    )

    audit_dir = task.dir / 'model'
    audit_dir.mkdir(parents=True, exist_ok=True)
    (audit_dir / 'verifier.json').write_text(json.dumps(verification, ensure_ascii=False, indent=2), encoding='utf-8')

    for dropped in verification.get('dropped_issues', []):
        task.store.log(
            task.id,
            f"事实核验已丢弃误判：[{dropped.get('dimension')}/{dropped.get('severity')}] {dropped.get('title')}（原因：{dropped.get('reason')}）",
            'info',
        )
    if verification.get('checked_count'):
        task.update(
            message=f"事实核验完成：核验 {verification['checked_count']} 条，保留 {verification['kept_count']} 条，丢弃 {verification['dropped_count']} 条误判",
            progress=stage_progress('verifying', 1.0),
        )
    task.save_checkpoint(detailed=updated_detailed, verified=True, verification=verification)
    return updated_detailed, verification


async def _step6_synthesize(task: Task, detailed: Dict[str, Any], metadata: Dict[str, Any]) -> Dict[str, Any]:
    """执行 Step 6：基于经核验保留的评价与锁定分数建议，调用模型生成综合评议和优先级修改清单。"""
    task.stage('synthesizing', '模型正在生成综合评议与修改清单')
    prompt = build_synthesis_prompt(detailed, metadata)
    return await _call_model_stage(
        task,
        'synthesizing',
        '综合评议',
        prompt,
        lambda val: validate_synthesis(val, detailed),
    )


async def _step7_archive_and_report(
    task: Task,
    paper: Dict[str, Any],
    blocks: List[Dict[str, Any]],
    metadata: Dict[str, Any],
    config: Dict[str, Any],
    detailed: Dict[str, Any],
    synthesis: Dict[str, Any],
    verification: Optional[Dict[str, Any]],
    attached_figures: int,
) -> None:
    """执行 Step 7：汇总完整结构化结果写入 `result.json`，生成 `report.pdf` 并将任务标记为 `succeeded`。"""
    result = {
        'task_id': task.id,
        'metadata': metadata,
        'model': {'id': config['selection_id'], 'model': config['model']},
        'standard': {'id': STANDARD['id'], 'name': STANDARD['name'], 'version': STANDARD['version']},
        'prompt_template_version': task.request['prompt_template_version'],
        'compliance_version': task.request['compliance_version'],
        **detailed,
        **synthesis,
        'paper': {
            'filename': task.row['filename'],
            'sha256': task.checkpoint.get('sha256'),
            'pdf_path': str(task.dir / 'source.pdf'),
            'parse_dir': task.checkpoint.get('parse_dir'),
            'markdown_path': paper.get('markdown_path'),
            'block_count': len(blocks),
            'page_count': max((b['page'] for b in blocks), default=0),
            'attached_figures': attached_figures,
        },
        'verification': verification,
        'usage': task.usage,
    }
    result_text = json.dumps(result, ensure_ascii=False)
    (task.dir / 'result.json').write_text(result_text, encoding='utf-8')

    task.update(message='正在生成 PDF 评审报告', progress=99)
    await asyncio.to_thread(generate_report, result, task.dir / 'report.pdf')

    task.update(
        status='succeeded',
        stage='completed',
        progress=100,
        message='评审完成',
        result_json=result_text,
        finished_at=now(),
        stage_started_at=now(),
    )


async def run(task: Task) -> None:
    """按 Step 1 → Step 7 顺序执行完整论文 AI 评审流水线。"""
    metadata = task.request['metadata']
    config = task.request['model_config']

    # Step 1 ~ Step 3：下载、解析、原 PDF 校准与整图裁切
    paper = await _step1_to_3_prepare_paper(task)
    blocks = paper['blocks']
    parse_dir_str = paper.get('parse_dir') or task.checkpoint.get('parse_dir')
    parse_path = Path(parse_dir_str) if parse_dir_str else None

    # Step 4：六维度多模态详细初审与确定性计分
    detailed, attached_figures = await _step4_detailed_review(task, blocks, metadata, config, parse_path)

    # Step 5：原版 PDF 整页截图客观事实核验
    detailed, verification = await _step5_fact_verify(task, detailed, metadata, parse_path)

    # Step 6：综合评议与可执行修改清单
    synthesis = await _step6_synthesize(task, detailed, metadata)

    # Step 7：结果归档与中文 PDF 报告输出
    await _step7_archive_and_report(
        task, paper, blocks, metadata, config, detailed, synthesis, verification, attached_figures,
    )


async def execute(store: Store, row: Any, worker_id: str) -> None:
    """供后台 `WorkerPool` 调用的任务入口：启动异步心跳守护并运行 `run(task)`。"""
    await execute_with_heartbeat(store, row, worker_id, run)
