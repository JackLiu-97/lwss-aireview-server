"""单个评审任务的执行流程：下载 PDF → MinerU 解析 → 六维度详细评审 → 综合评议。

与原项目 review-engine.mjs 的做法一致：
- 每个阶段完成后写检查点，任务中断后续跑时跳过已完成的阶段；
- 模型输出没通过结构校验时，把错误回传给模型让它纠正一次；
- 网络抖动、限流等临时故障自动退避重试；
- 每次模型调用的完整提示词与原始输出都保存在任务目录，便于审计和排查。
"""
from .reports import generate_report

import asyncio
import json
import threading
import uuid
from pathlib import Path
from typing import Any, Callable, Dict, List, Union

from .config import settings
from .db import Lost, Store, now
from .download import download_pdf
from .figures import prepare_block_figure_urls
from .mineru import load_cached, parse_pdf
from .models import ContextTooLarge, check_context, call_model, is_transient, safe_error
from .progress import stage_progress
from .prompts import build_detailed_content, build_detailed_prompt, build_synthesis_prompt, format_prompt_for_audit
from .standards import STANDARD
from .validation import ValidationFailed, validate_detailed, validate_synthesis
from .verifier import verify_detailed_issues

# 解析锁：同一份 PDF（按 SHA-256 区分）同时被多个任务提交时，只让一个任务调用 MinerU，
# 其余任务等它解析完后直接复用结果，避免重复解析浪费额度。
_parse_locks: Dict[str, threading.Lock] = {}
_parse_locks_guard = threading.Lock()


def _parse_lock(sha: str) -> threading.Lock:
    """取某份 PDF 对应的解析锁，没有则创建。"""
    with _parse_locks_guard:
        return _parse_locks.setdefault(sha, threading.Lock())


def task_dir(task_id: str) -> Path:
    """任务目录：存放下载的 PDF、模型提示词与输出、最终结果。"""
    return settings.data_dir / 'tasks' / task_id


def parse_dir(sha: str) -> Path:
    """解析结果目录：按 PDF 内容哈希存放，相同 PDF 共用一份。"""
    return settings.data_dir / 'parses' / sha


class Task:
    """执行中的任务：封装任务数据与状态更新操作。"""

    def __init__(self, store: Store, row, worker_id: str):
        self.store, self.row, self.worker_id = store, row, worker_id
        self.id = row['id']
        self.request = json.loads(row['request_json'])                         # 提交时的参数快照
        self.checkpoint: Dict[str, Any] = json.loads(row['checkpoint_json'] or '{}')  # 已完成阶段
        self.usage: Dict[str, Any] = json.loads(row['usage_json'] or '{}')     # 累计 token 用量
        self.dir = task_dir(self.id)
        self._last_progress = ''

    def update(self, **changes):
        """更新任务字段（带 worker_id 校验，任务被重新分配时抛出 Lost）。"""
        self.store.update(self.id, self.worker_id, **changes)

    def stage(self, stage: str, message: str, fraction: float = 0.0):
        """进入新阶段：记录阶段名、说明、进度与阶段开始时间。"""
        self.update(stage=stage, message=message, progress=stage_progress(stage, fraction), stage_started_at=now())

    def progress(self, message: str, fraction: float):
        """解析阶段的细分进度（MinerU 页数等）；内容和进度都没变化时不重复写日志。"""
        progress = stage_progress('parsing', fraction)
        key = f'{message}|{progress}'
        if key != self._last_progress:
            self._last_progress = key
            self.update(message=message, progress=progress)

    def save_checkpoint(self, **values):
        """保存检查点；续跑时据此跳过已完成的阶段。"""
        self.checkpoint.update(values)
        self.update(checkpoint_json=json.dumps(self.checkpoint, ensure_ascii=False), **{k: v for k, v in values.items() if k in ('parse_dir',)})

    def add_usage(self, stage: str, usage: Dict[str, Any]):
        """累计某个阶段的模型 token 用量（DeepSeek 返回的 usage 中所有数值字段相加）。"""
        bucket = self.usage.setdefault(stage, {'calls': 0})
        bucket['calls'] += 1
        for k, v in usage.items():
            if isinstance(v, (int, float)) and not isinstance(v, bool):
                bucket[k] = bucket.get(k, 0) + v
        self.update(usage_json=json.dumps(self.usage, ensure_ascii=False))


async def _with_retry(task: Task, label: str, fn: Callable):
    """执行 fn，遇到临时故障（网络错误、429、5xx 等）时按 2s、4s…退避重试，最多 TRANSIENT_RETRIES 次。"""
    for attempt in range(settings.transient_retries + 1):
        try:
            return await fn()
        except Exception as error:  # noqa: BLE001
            # 非临时故障（如 PDF 无效）或重试次数用完：直接抛出，任务失败。
            if not is_transient(error) or attempt >= settings.transient_retries:
                raise
            task.store.log(task.id, f'{label}暂时失败（{safe_error(error)}），第 {attempt + 1} 次自动重试', 'warning')
            await asyncio.sleep(2 ** attempt * 2)


async def _stage_call(
    task: Task,
    stage: str,
    label: str,
    prompt: Union[str, List[Dict[str, Any]]],
    validate: Callable[[Any], Any],
):
    """调用一次模型并校验输出。

    - 支持纯文本 prompt 或图文混排 content 数组；
    - 输出不是合法 JSON 或没通过结构校验：把错误原因和上次输出附在提示词后，让模型纠正一次；
    - 临时故障：退避重试；
    - 其他错误：直接抛出，任务失败。
    """
    config = task.request['model_config']
    audit = task.dir / 'model'  # 审计目录：保存每次调用的提示词与原始输出
    audit.mkdir(parents=True, exist_ok=True)
    current: Union[str, List[Dict[str, Any]]] = prompt
    corrected, transient_count = False, 0
    while True:
        check_context(current, config)  # 论文过长、超出上下文预算时直接报错，不截断原文
        stem = audit / f'{stage}-{uuid.uuid4().hex[:8]}'
        stem.with_suffix('.prompt.txt').write_text(format_prompt_for_audit(current), encoding='utf-8')
        raw = ''
        try:
            raw = await call_model(current, config, on_usage=lambda u: task.add_usage(stage, u))
            stem.with_suffix('.result.json').write_text(raw, encoding='utf-8')
            try:
                value = json.loads(raw)
            except json.JSONDecodeError as e:
                raise ValidationFailed('模型未输出有效 JSON') from e
            return validate(value)
        except (Lost, ContextTooLarge):
            # 任务已被重新分配，或论文超长：重试没有意义，直接抛出。
            raise
        except Exception as error:  # noqa: BLE001
            is_validation = isinstance(error, ValidationFailed) or getattr(error, 'validation', False)
            if is_validation and not corrected:
                # 只纠错一次：提示词 = 原提示词 + 校验错误 + 上次输出（图文模式下追加尾部文本块，保持前缀缓存命中）。
                corrected = True
                task.store.log(task.id, f'{label}输出未通过校验（{safe_error(error)}），正在让模型纠正', 'warning')
                correction_text = ('\n\n上一次输出未通过校验：' + safe_error(error)
                                   + '\n请完整重新输出，修正结构和引用，不改变原有证据规则。上一次输出仅用于纠错：\n' + raw)
                if isinstance(prompt, list):
                    current = [*prompt, {'type': 'text', 'text': correction_text}]
                else:
                    current = prompt + correction_text
                continue
            if is_transient(error) and transient_count < settings.transient_retries:
                transient_count += 1
                task.store.log(task.id, f'模型服务暂时不可用（{safe_error(error)}），第 {transient_count} 次自动重试', 'warning')
                await asyncio.sleep(2 ** transient_count * 2)
                continue
            raise


async def _prepare_paper(task: Task) -> Dict[str, Any]:
    """下载并解析论文，返回 {'blocks': 文本块列表, 'markdown_path': Markdown 路径}。"""
    # 检查点里已有解析结果（续跑场景）：直接读取。
    if task.checkpoint.get('parse_dir'):
        cached = load_cached(Path(task.checkpoint['parse_dir']))
        if cached:
            return cached

    # 第一步：下载 PDF（已下载过则跳过）。
    pdf = task.dir / 'source.pdf'
    sha = task.checkpoint.get('sha256')
    if not sha or not pdf.exists():
        task.stage('downloading', '正在下载论文 PDF')
        sha = await _with_retry(task, '论文下载', lambda: download_pdf(task.row['paper_url'], pdf))
        task.update(paper_sha256=sha, message=f'论文下载完成（{pdf.stat().st_size / 1024 / 1024:.1f} MB）')
        task.save_checkpoint(sha256=sha)

    # 第二步：MinerU 解析。加锁保证同一份 PDF 只解析一次。
    target = parse_dir(sha)
    lock = _parse_lock(sha)
    # 在线程池里等锁，避免阻塞本线程的事件循环（心跳协程还要继续运行）。
    await asyncio.to_thread(lock.acquire)
    try:
        cached = load_cached(target)
        if cached:
            task.stage('parsing', '检测到相同 PDF，已复用此前的解析结果', 1)
            result = cached
        else:
            task.stage('parsing', '正在解析论文')
            result = await _with_retry(task, '论文解析', lambda: parse_pdf(pdf, target, task.progress))
    finally:
        lock.release()
    pages = max((b['page'] for b in result['blocks']), default=0)
    if result.get('repairs'):
        task.store.log(task.id, f"已通过原 PDF 原生文字层自动校准 {len(result['repairs'])} 处解析失真", 'info')
    task.update(message=f"论文解析完成：{len(result['blocks'])} 个文本块，{pages} 页", progress=stage_progress('parsing', 1))
    task.save_checkpoint(parse_dir=str(target))
    return result


async def run(task: Task) -> None:
    """按阶段执行整个评审流程，成功后把结果写入数据库和任务目录。"""
    metadata = task.request['metadata']
    config = task.request['model_config']
    paper = await _prepare_paper(task)
    blocks = paper['blocks']
    parse_path = Path(paper['parse_dir']) if paper.get('parse_dir') else (Path(task.checkpoint['parse_dir']) if task.checkpoint.get('parse_dir') else None)

    # 第三步：六维度详细评审（含专项审查）。检查点里已有结果则跳过。
    detailed = task.checkpoint.get('detailed')
    attached_figures = task.checkpoint.get('attached_figures', 0)
    if not detailed:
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
        task.stage('reviewing', '模型正在进行六维度详细评审' + (f'（含 {attached_figures} 张整图）' if attached_figures else ''))
        prompt = build_detailed_content(
            blocks,
            metadata,
            figure_urls,
            image_detail=settings.review_image_detail or None,
        )
        # 校验通过后，由程序计算维度分、加权总分、等级与答辩建议（不让模型自己给）。
        detailed = await _stage_call(task, 'reviewing', '六维度评审', prompt,
                                     lambda v: validate_detailed(v, blocks, metadata, task.id))
        for warning in detailed.get('validation_warnings', []):
            task.store.log(task.id, warning, 'warning')
        task.save_checkpoint(detailed=detailed, attached_figures=attached_figures)
        score = detailed['total_score'] if detailed['total_score'] is not None else '材料不足'
        task.update(message=f"六维度评审完成：总分 {score}，{detailed['grade'] or ''}，建议「{detailed['recommendation']}」", progress=stage_progress('reviewing', 1))

    # 第三点五步：原 PDF 整页截图事实核验（仅核验带定位的负面意见，有确凿事实错误则丢弃并重算答辩建议）。
    verification = task.checkpoint.get('verification')
    if settings.review_enable_verifier and not task.checkpoint.get('verified'):
        pdf_for_verify = task.dir / 'source.pdf'
        if not pdf_for_verify.is_file() and parse_path and (parse_path / 'mineru').is_dir():
            pdf_for_verify = next((parse_path / 'mineru').rglob('*_origin.pdf'), pdf_for_verify)
        located_neg = sum(
            1 for r in detailed.get('reviews', []) for iss in r.get('issues', [])
            if iss.get('severity') in ('major', 'minor') and iss.get('evidence')
        )
        if located_neg and pdf_for_verify.is_file():
            task.stage('verifying', f'正在结合原 PDF 页面截图核验 {located_neg} 条评审意见')
            detailed, verification = await verify_detailed_issues(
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
                    progress=stage_progress('verifying', 1),
                )
            task.save_checkpoint(detailed=detailed, verified=True, verification=verification)

    # 第四步：综合评议与修改清单（只基于核验过滤后的结果，不再传整篇论文）。
    task.stage('synthesizing', '模型正在生成综合评议与修改清单')
    synthesis = await _stage_call(task, 'synthesizing', '综合评议', build_synthesis_prompt(detailed, metadata),
                                  lambda v: validate_synthesis(v, detailed))

    # 汇总最终结果。
    result = {
        'task_id': task.id,
        'metadata': metadata,
        'model': {'id': config['selection_id'], 'model': config['model']},
        'standard': {'id': STANDARD['id'], 'name': STANDARD['name'], 'version': STANDARD['version']},
        'prompt_template_version': task.request['prompt_template_version'],
        'compliance_version': task.request['compliance_version'],
        **detailed, **synthesis,  # 分数、等级、建议、各维度意见、专项审查 + 综合评议、修改清单
        'paper': {
            'filename': task.row['filename'], 'sha256': task.checkpoint.get('sha256'),
            'pdf_path': str(task.dir / 'source.pdf'), 'parse_dir': task.checkpoint.get('parse_dir'),
            'markdown_path': paper.get('markdown_path'), 'block_count': len(blocks),
            'page_count': max((b['page'] for b in blocks), default=0),
            'attached_figures': attached_figures,
        },
        'verification': verification,
        'usage': task.usage,
    }
    text = json.dumps(result, ensure_ascii=False)
    (task.dir / 'result.json').write_text(text, encoding='utf-8')
    task.update(message='正在生成 PDF 评审报告', progress=99)
    await asyncio.to_thread(generate_report, result, task.dir / 'report.pdf')
    task.update(status='succeeded', stage='completed', progress=100, message='评审完成', result_json=text, finished_at=now(), stage_started_at=now())


async def execute(store: Store, row, worker_id: str) -> None:
    """Worker 线程的入口：执行任务并维持心跳。

    - 正常完成：任务状态为 succeeded；
    - 业务异常：任务状态为 failed，错误原因写入 error 和日志；
    - 任务被重新分配（Lost）或心跳发现任务已不属于自己：安静退出，不写任何状态。
    """
    task = Task(store, row, worker_id)
    task.dir.mkdir(parents=True, exist_ok=True)
    if row['attempts'] > 1:
        store.log(task.id, f"第 {row['attempts']} 次执行，从已完成的阶段继续", 'info')
    main = asyncio.current_task()

    async def beat():
        """心跳协程：每隔 HEARTBEAT_SECONDS 刷新一次心跳；发现任务已不归自己时取消主流程。"""
        while True:
            await asyncio.sleep(settings.heartbeat_seconds)
            if not await asyncio.to_thread(store.heartbeat, task.id, worker_id):
                main.cancel()
                return

    beater = asyncio.create_task(beat())
    try:
        await run(task)
    except (Lost, asyncio.CancelledError):
        return
    except Exception as error:  # noqa: BLE001
        try:
            # 失败时保留失败所在的阶段（stage 不变），便于定位问题；错误信息会脱敏密钥。
            task.update(status='failed', message='评审失败', error=safe_error(error), finished_at=now())
        except Lost:
            pass
    finally:
        beater.cancel()
