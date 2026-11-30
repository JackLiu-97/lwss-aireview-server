"""Worker 线程池：控制同时执行的评审任务数量。

工作方式：
- 服务启动时创建 MAX_WORKERS 个后台线程，数量固定，不随请求量增加；
- 每个线程循环执行：从数据库领取一个排队任务 → 在本线程自己的事件循环里执行完 → 再领取下一个；
- 没有任务时线程休眠，有新任务提交时被 notify() 唤醒（最多 5 秒也会自己醒来检查一次）；
- 另有一个回收线程，定期把心跳超时的任务（进程崩溃遗留）放回队列。

因此 1000 个请求同时到达时：接口只写 1000 条排队记录，任何时刻真正在下载 / 解析 / 调模型的最多 MAX_WORKERS 个。
"""
import asyncio
import logging
import os
import socket
import threading
import uuid

from .config import settings
from .db import Store
from .pipeline import execute

log = logging.getLogger('review.worker')


class WorkerPool:
    def __init__(self, store: Store, size: int):
        self.store, self.size = store, max(1, size)
        # 本进程实例的唯一标识：主机名 + 进程号 + 随机串。每个线程的 worker_id 为“实例标识:线程序号”。
        self.instance = f'{socket.gethostname()}:{os.getpid()}:{uuid.uuid4().hex[:6]}'
        self.wake = threading.Event()       # 有新任务时唤醒休眠的线程
        self.stopping = threading.Event()   # 服务停止信号
        self.threads = []

    def start(self):
        """启动 size 个 Worker 线程和 1 个回收线程（daemon 线程：主进程退出时自动结束）。"""
        for i in range(self.size):
            t = threading.Thread(target=self._loop, args=(f'{self.instance}:{i}',), name=f'review-worker-{i}', daemon=True)
            t.start()
            self.threads.append(t)
        t = threading.Thread(target=self._reaper, name='review-reaper', daemon=True)
        t.start()
        self.threads.append(t)

    def notify(self):
        """新任务入队后调用，唤醒空闲线程立即领取。"""
        self.wake.set()

    def stop(self):
        """通知所有线程停止领取新任务。"""
        self.stopping.set()
        self.wake.set()

    def _loop(self, worker_id: str):
        """单个 Worker 线程的主循环：一次只处理一个任务。"""
        while not self.stopping.is_set():
            try:
                row = self.store.claim(worker_id)
            except Exception:  # noqa: BLE001
                log.exception('领取任务失败')
                row = None
            if row is None:
                # 队列为空：等待唤醒，最多等 5 秒后再检查一次。
                self.wake.wait(timeout=5)
                self.wake.clear()
                continue
            try:
                # 每个任务在本线程内新建一个事件循环执行（下载、MinerU、DeepSeek 调用都是异步 HTTP），
                # 执行完才回到循环领取下一个，所以一个线程同一时刻只跑一个任务。
                asyncio.run(execute(self.store, row, worker_id))
            except Exception:  # noqa: BLE001
                # execute 内部已把业务异常记为任务失败；这里只兜底记录意料之外的错误，保证线程不退出。
                log.exception('任务 %s 执行异常', row['id'])

    def _reaper(self):
        """回收线程：定期检查心跳超时的 running 任务并放回队列。"""
        interval = min(30, settings.stale_task_seconds / 2)
        # stopping.wait 既是定时器（超时返回 False），也能在服务停止时立即返回 True 结束循环。
        while not self.stopping.wait(timeout=interval):
            try:
                if self.store.requeue_stale(settings.stale_task_seconds):
                    self.notify()
            except Exception:  # noqa: BLE001
                log.exception('回收中断任务失败')
