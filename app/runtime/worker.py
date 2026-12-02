"""固定大小后台 Worker 线程池与超时失联任务回收器。

运行模型：
- 服务启动时固定拉起 `MAX_WORKERS` 个工作线程与 1 个失联回收线程，线程数恒定，不随并发请求暴涨而膨胀；
- 每个 Worker 线程循环执行：原子领取一条 `queued` 任务 → 在独立事件循环中跑完整个异步评审流水线 → 再领下一条；
- 队列空闲时线程阻塞等待唤醒信号（或每 5 秒兜底轮询一次），新任务入队时通过 `notify()` 毫秒级唤醒；
- 通过构造函数注入任务执行回调 `executor`，使运行层与上层业务流水线彻底解耦，无反向导入。
"""
import asyncio
import logging
import os
import socket
import threading
import uuid
from typing import Any, Callable, Coroutine, List

from ..config import settings
from .store import Store

log = logging.getLogger('review.worker')

# 任务执行协程签名：async def execute(store: Store, row: sqlite3.Row, worker_id: str) -> None
TaskExecutor = Callable[[Store, Any, str], Coroutine[Any, Any, None]]


class WorkerPool:
    """后台任务消费线程池。"""

    def __init__(self, store: Store, size: int, executor: TaskExecutor):
        self.store = store
        self.size = max(1, size)
        self.executor = executor
        # 当前进程实例唯一前缀（主机名:PID:随机短码），停机时据此精准释放本进程持有的任务。
        self.instance = f'{socket.gethostname()}:{os.getpid()}:{uuid.uuid4().hex[:6]}'
        self.wake = threading.Event()      # 新任务入队唤醒事件
        self.stopping = threading.Event()  # 优雅停机信号
        self.threads: List[threading.Thread] = []

    def start(self) -> None:
        """启动全部 Worker 线程与失联任务回收线程（均为守护线程）。"""
        for idx in range(self.size):
            worker_id = f'{self.instance}:{idx}'
            thread = threading.Thread(target=self._loop, args=(worker_id,), name=f'review-worker-{idx}', daemon=True)
            thread.start()
            self.threads.append(thread)
        reaper = threading.Thread(target=self._reaper, name='review-reaper', daemon=True)
        reaper.start()
        self.threads.append(reaper)

    def notify(self) -> None:
        """通知空闲休眠中的 Worker 线程立即醒来领取新入队任务。"""
        self.wake.set()

    def stop(self) -> None:
        """发出停机信号，阻止线程继续领取新任务并唤醒阻塞等待。"""
        self.stopping.set()
        self.wake.set()

    def _loop(self, worker_id: str) -> None:
        """单个 Worker 线程的主消费循环：同一时刻严格只执行一个评审任务。"""
        while not self.stopping.is_set():
            try:
                row = self.store.claim(worker_id)
            except Exception:  # noqa: BLE001
                log.exception('Worker %s 领取任务异常', worker_id)
                row = None
            if row is None:
                self.wake.wait(timeout=5)
                self.wake.clear()
                continue
            try:
                # 在当前 Worker 线程内创建独立 asyncio 事件循环执行该任务的所有异步 IO 与心跳协程。
                asyncio.run(self.executor(self.store, row, worker_id))
            except Exception:  # noqa: BLE001
                # 正常业务失败已在 executor 内落库标记 failed；此处兜底捕获极端未预期异常，确保工作线程永不意外退出。
                log.exception('任务 %s 执行期间发生未捕获异常', row['id'])

    def _reaper(self) -> None:
        """后台巡检线程：定期扫描心跳超时的僵尸 running 任务并重新排入队列。"""
        interval = min(30.0, settings.stale_task_seconds / 2.0)
        while not self.stopping.wait(timeout=interval):
            try:
                if self.store.requeue_stale(settings.stale_task_seconds):
                    self.notify()
            except Exception:  # noqa: BLE001
                log.exception('巡检回收超时任务失败')
