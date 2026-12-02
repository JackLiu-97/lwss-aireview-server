"""单任务运行上下文封装、异步心跳守护与临时故障退避重试执行器。

职责边界：
- `Task`：封装正在执行任务的目录路径、请求快照、断点检查点（`checkpoint`）、Token 账单累加与带围栏的状态更新；
- `with_retry`：统一为异步 IO 操作提供指数退避自动重试（2s、4s……），非临时故障直接抛出；
- `execute_with_heartbeat`：在运行主业务协程的同时并发维持数据库心跳；一旦检测到任务所有权丢失（`Lost`），
  立即取消当前协程并安静退出，确保不会污染新 Worker 的执行状态。
"""
import asyncio
import json
from pathlib import Path
from typing import Any, Awaitable, Callable, Dict

from ..common.errors import is_transient, safe_error
from ..config import settings
from .progress import stage_progress
from .store import Lost, Store, now


def task_dir(task_id: str) -> Path:
    """返回单个评审任务的专属工作目录（存放原 PDF、模型提示词/输出审计日志、最终结果与报告）。"""
    return settings.data_dir / 'tasks' / task_id


class Task:
    """运行中评审任务的状态与持久化操作门面。"""

    def __init__(self, store: Store, row: Any, worker_id: str):
        self.store = store
        self.row = row
        self.worker_id = worker_id
        self.id: str = row['id']
        self.request: Dict[str, Any] = json.loads(row['request_json'])
        self.checkpoint: Dict[str, Any] = json.loads(row['checkpoint_json'] or '{}')
        self.usage: Dict[str, Any] = json.loads(row['usage_json'] or '{}')
        self.dir: Path = task_dir(self.id)
        self._last_progress_key = ''

    def update(self, **changes) -> None:
        """带 `worker_id` 乐观锁校验更新任务状态（所有权丢失时自动抛出 `Lost`）。"""
        self.store.update(self.id, self.worker_id, **changes)

    def stage(self, stage_name: str, message: str, fraction: float = 0.0) -> None:
        """切换任务进入新阶段，同步重置阶段开始时间并写入进度日志。"""
        self.update(
            stage=stage_name,
            message=message,
            progress=stage_progress(stage_name, fraction),
            stage_started_at=now(),
        )

    def progress(self, message: str, fraction: float) -> None:
        """上报解析阶段内的细粒度页数进度；文案与数值均未变化时自动去重，避免刷屏写库。"""
        pct = stage_progress('parsing', fraction)
        dedup_key = f'{message}|{pct}'
        if dedup_key != self._last_progress_key:
            self._last_progress_key = dedup_key
            self.update(message=message, progress=pct)

    def save_checkpoint(self, **values) -> None:
        """持久化阶段检查点数据；若进程重启续跑，流水线可据此直接跳过已完成的耗时阶段。"""
        self.checkpoint.update(values)
        extra_cols = {k: v for k, v in values.items() if k in ('parse_dir',)}
        self.update(checkpoint_json=json.dumps(self.checkpoint, ensure_ascii=False), **extra_cols)

    def add_usage(self, stage_name: str, usage: Dict[str, Any]) -> None:
        """按阶段累加模型调用次数与各项 Token 统计指标。"""
        bucket = self.usage.setdefault(stage_name, {'calls': 0})
        bucket['calls'] += 1
        for key, val in usage.items():
            if isinstance(val, (int, float)) and not isinstance(val, bool):
                bucket[key] = bucket.get(key, 0) + val
        self.update(usage_json=json.dumps(self.usage, ensure_ascii=False))


async def with_retry(task: Task, label: str, fn: Callable[[], Awaitable[Any]]) -> Any:
    """执行异步操作 `fn`，遇到网络/限流/5xx 等临时故障时按指数退避自动重试。"""
    for attempt in range(settings.transient_retries + 1):
        try:
            return await fn()
        except Exception as error:  # noqa: BLE001
            if not is_transient(error) or attempt >= settings.transient_retries:
                raise
            task.store.log(
                task.id,
                f'{label}暂时失败（{safe_error(error)}），第 {attempt + 1} 次自动重试',
                'warning',
            )
            await asyncio.sleep(2 ** attempt * 2)


async def execute_with_heartbeat(
    store: Store,
    row: Any,
    worker_id: str,
    run_fn: Callable[[Task], Awaitable[None]],
) -> None:
    """创建 `Task` 上下文，并发启动后台心跳守护协程，运行业务主流水线 `run_fn`。"""
    task = Task(store, row, worker_id)
    task.dir.mkdir(parents=True, exist_ok=True)
    if row['attempts'] > 1:
        store.log(task.id, f"第 {row['attempts']} 次执行，从已完成的阶段继续", 'info')

    main_coro = asyncio.current_task()

    async def _heartbeat_loop() -> None:
        """每隔固定秒数在线程池刷新 SQLite 心跳；一旦发现任务不归本 Worker 立即取消主流程。"""
        while True:
            await asyncio.sleep(settings.heartbeat_seconds)
            still_owned = await asyncio.to_thread(store.heartbeat, task.id, worker_id)
            if not still_owned:
                if main_coro is not None:
                    main_coro.cancel()
                return

    beater = asyncio.create_task(_heartbeat_loop())
    try:
        await run_fn(task)
    except (Lost, asyncio.CancelledError):
        # 任务所有权已转移，严禁再向数据库回写失败状态。
        return
    except Exception as error:  # noqa: BLE001
        try:
            # 业务异常：保留当前失败所在 stage 以便排障，并对错误信息做密钥脱敏。
            task.update(status='failed', message='评审失败', error=safe_error(error), finished_at=now())
        except Lost:
            pass
    finally:
        beater.cancel()
