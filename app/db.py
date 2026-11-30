"""SQLite 任务表 + 进度日志表，同时充当任务队列。

并发控制的核心就在这里：
1. 新建接口只往 tasks 表插入一行 status='queued' 的记录，这就是“入队”；
2. Worker 线程用 BEGIN IMMEDIATE 事务“领取”最早的一条 queued 记录并改成 running，
   同一时刻只有一个写事务，所以同一个任务不会被两个线程同时领走；
3. 运行中的任务定期写心跳；心跳超时（进程崩溃、容器被杀）的任务会被放回队列，从检查点继续；
4. 每次写任务时都带上 worker_id 条件，任务一旦被重新分配，旧线程的写入会失败（抛出 Lost），避免两个线程同时写一个任务。
"""
import json
import sqlite3
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional


def now() -> str:
    """当前 UTC 时间（ISO 字符串，精确到毫秒），所有时间字段统一用它。"""
    return datetime.now(timezone.utc).isoformat(timespec='milliseconds')


def ago(seconds: float) -> str:
    """seconds 秒之前的 UTC 时间，用于判断心跳是否超时。"""
    return (datetime.now(timezone.utc) - timedelta(seconds=seconds)).isoformat(timespec='milliseconds')


# 建表语句。服务启动时执行，表已存在则跳过。
SCHEMA = '''
CREATE TABLE IF NOT EXISTS tasks(
  seq INTEGER PRIMARY KEY AUTOINCREMENT, -- 自增序号：决定排队顺序（先提交先执行）
  id TEXT NOT NULL UNIQUE,               -- 任务 id（UUID），对外返回的 task_id
  status TEXT NOT NULL,                  -- queued 排队 / running 执行中 / succeeded 成功 / failed 失败
  stage TEXT NOT NULL,                   -- queued / downloading / parsing / reviewing / synthesizing / completed
  progress INTEGER NOT NULL DEFAULT 0,   -- 总进度 0–100
  message TEXT NOT NULL DEFAULT '',      -- 当前步骤说明
  error TEXT,                            -- 失败原因
  paper_url TEXT NOT NULL,               -- 论文地址
  filename TEXT,                         -- 从地址中取出的文件名
  model_id TEXT NOT NULL,                -- 请求的模型 id（deepseek-flash 等）
  model TEXT NOT NULL,                   -- 实际调用的模型名
  request_json TEXT NOT NULL,            -- 提交时的快照：论文参数、模型配置、标准版本
  paper_sha256 TEXT,                     -- PDF 内容哈希，用于复用解析结果
  parse_dir TEXT,                        -- 解析结果所在目录
  checkpoint_json TEXT,                  -- 检查点：已完成的阶段（下载、解析、六维度评审）
  result_json TEXT,                      -- 最终评审结果
  usage_json TEXT,                       -- 模型 token 用量
  attempts INTEGER NOT NULL DEFAULT 0,   -- 被领取执行的次数
  worker_id TEXT,                        -- 当前持有该任务的 Worker 线程
  heartbeat_at TEXT,                     -- 最近一次心跳时间
  created_at TEXT NOT NULL,
  started_at TEXT,
  stage_started_at TEXT,                 -- 当前阶段开始时间（用于估算进度与剩余时间）
  finished_at TEXT,
  updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS tasks_status ON tasks(status, seq);
CREATE TABLE IF NOT EXISTS events(
  id INTEGER PRIMARY KEY AUTOINCREMENT,  -- 日志序号，日志接口按它排序
  task_id TEXT NOT NULL,
  created_at TEXT NOT NULL,
  stage TEXT,                            -- 写日志时任务所处阶段
  level TEXT NOT NULL,                   -- info 普通 / warning 重试或纠错 / error 失败 / success 完成
  progress INTEGER,                      -- 写日志时的进度
  message TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS events_task ON events(task_id, id);
'''

# update() 允许修改的字段白名单，防止拼接 SQL 时混入其他列名。
UPDATABLE = {'status', 'stage', 'progress', 'message', 'error', 'filename', 'paper_sha256', 'parse_dir', 'checkpoint_json',
             'result_json', 'usage_json', 'started_at', 'stage_started_at', 'finished_at'}


class Lost(RuntimeError):
    """任务已不归当前 Worker 所有（心跳超时后被放回队列或被其他 Worker 领走），当前 Worker 应停止处理。"""


class Store:
    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.path = str(path)
        # 每个线程各用一个数据库连接（sqlite3 连接不适合多个线程同时使用）。
        self.local = threading.local()
        with self.conn() as c:
            c.executescript(SCHEMA)

    def conn(self) -> sqlite3.Connection:
        """取当前线程的数据库连接，没有则新建。"""
        c = getattr(self.local, 'conn', None)
        if c is None:
            # isolation_level=None：不让 sqlite3 模块自动开事务，事务由 _Tx 显式控制。
            c = sqlite3.connect(self.path, timeout=30, isolation_level=None, check_same_thread=False)
            c.row_factory = sqlite3.Row  # 查询结果可以按列名取值
            # WAL 模式：读和写互不阻塞，查询接口不会被 Worker 的写入卡住。
            c.execute('PRAGMA journal_mode=WAL')
            c.execute('PRAGMA synchronous=NORMAL')
            # 数据库被其他线程锁住时最多等待 30 秒，而不是立即报错。
            c.execute('PRAGMA busy_timeout=30000')
            self.local.conn = c
        return c

    def _tx(self):
        """开启一个写事务（with 块结束时提交，出错时回滚）。"""
        return _Tx(self.conn())

    # ==================== 写入 ====================

    def create(self, task: Dict[str, Any], max_queue: int) -> Optional[sqlite3.Row]:
        """新建任务并返回任务行；队列已满时返回 None。每次提交均创建新任务。"""
        with self._tx() as c:
            queued = c.execute("SELECT COUNT(*) FROM tasks WHERE status='queued'").fetchone()[0]
            if queued >= max_queue:
                return None
            ts = now()
            c.execute('''INSERT INTO tasks(id, status, stage, progress, message, paper_url, filename, model_id, model,
                         request_json, created_at, updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)''',
                      (task['id'], 'queued', 'queued', 0, '已加入评审队列', task['paper_url'], task.get('filename'),
                       task['model_id'], task['model'], json.dumps(task['request'], ensure_ascii=False), ts, ts))
            self._event(c, task['id'], 'queued', 'info', 0, '已加入评审队列')
            return c.execute('SELECT * FROM tasks WHERE id=?', (task['id'],)).fetchone()

    def claim(self, worker_id: str) -> Optional[sqlite3.Row]:
        """Worker 领取任务：取排队最久的一条，改为 running 并记下 worker_id。没有排队任务时返回 None。

        “查询 + 更新”在同一个 BEGIN IMMEDIATE 事务里完成，多个线程同时领取也不会拿到同一个任务。
        """
        with self._tx() as c:
            row = c.execute("SELECT id FROM tasks WHERE status='queued' ORDER BY seq LIMIT 1").fetchone()
            if not row:
                return None
            ts = now()
            # started_at 只在第一次执行时写入；续跑时保留原值。
            c.execute('''UPDATE tasks SET status='running', worker_id=?, heartbeat_at=?, attempts=attempts+1, error=NULL,
                         started_at=COALESCE(started_at, ?), updated_at=? WHERE id=?''', (worker_id, ts, ts, ts, row['id']))
            return c.execute('SELECT * FROM tasks WHERE id=?', (row['id'],)).fetchone()

    def update(self, task_id: str, worker_id: Optional[str], *, level: Optional[str] = None, log: bool = True, **changes) -> None:
        """更新任务字段；修改了 message 或 error 时顺带写一条进度日志。

        传入 worker_id 时只允许“仍持有该任务的 Worker”更新：如果任务已被放回队列或被别的 Worker 领走，
        更新影响 0 行，抛出 Lost，调用方据此停止处理。
        """
        changes = {k: v for k, v in changes.items() if k in UPDATABLE}
        if not changes:
            return
        with self._tx() as c:
            sets = ','.join(f'{k}=?' for k in changes) + ',updated_at=?'
            params = [*changes.values(), now(), task_id]
            sql = f'UPDATE tasks SET {sets} WHERE id=?'
            if worker_id:
                sql += " AND worker_id=? AND status='running'"
                params.append(worker_id)
            if c.execute(sql, params).rowcount == 0:
                if worker_id:
                    raise Lost(task_id)
                return
            if log and ('message' in changes or 'error' in changes):
                # 日志里记录更新后的阶段与进度。
                row = c.execute('SELECT stage, progress, status FROM tasks WHERE id=?', (task_id,)).fetchone()
                lvl = level or ('error' if changes.get('error') else 'success' if row['status'] == 'succeeded' else 'info')
                # 失败时把错误原因拼到日志后面，例如“评审失败：DeepSeek 请求失败：HTTP 401”。
                msg = changes['message'] + ('：' + changes['error'] if changes.get('error') else '') if 'message' in changes else changes['error']
                self._event(c, task_id, row['stage'], lvl, row['progress'], msg)

    def log(self, task_id: str, message: str, level: str = 'info') -> None:
        """只写一条日志、不改任务字段（用于自动重试、模型纠错等提示）。"""
        with self._tx() as c:
            row = c.execute('SELECT stage, progress FROM tasks WHERE id=?', (task_id,)).fetchone()
            self._event(c, task_id, row['stage'] if row else None, level, row['progress'] if row else None, message)

    def heartbeat(self, task_id: str, worker_id: str) -> bool:
        """刷新心跳时间。返回 False 表示任务已不归该 Worker（已被重新分配）。"""
        with self._tx() as c:
            return c.execute("UPDATE tasks SET heartbeat_at=? WHERE id=? AND worker_id=? AND status='running'",
                             (now(), task_id, worker_id)).rowcount > 0

    def requeue_stale(self, stale_seconds: float) -> List[str]:
        """把心跳超时的运行中任务放回队列，返回这些任务的 id。

        典型场景：进程崩溃或容器被强杀，任务停在 running 且不再有心跳。放回队列后会被重新领取，
        并依据检查点跳过已完成的阶段（已下载、已解析、已完成的六维度评审都不会重做）。
        """
        with self._tx() as c:
            rows = c.execute("SELECT id FROM tasks WHERE status='running' AND (heartbeat_at IS NULL OR heartbeat_at<?)",
                             (ago(stale_seconds),)).fetchall()
            ids = [r['id'] for r in rows]
            for task_id in ids:
                # worker_id 清空：原 Worker 若还活着，它之后的写入都会因 worker_id 不匹配而抛出 Lost。
                c.execute("UPDATE tasks SET status='queued', worker_id=NULL, message='任务中断，已重新排队', updated_at=? WHERE id=?", (now(), task_id))
                self._event(c, task_id, None, 'warning', None, '执行中断（服务重启或 Worker 失联），已重新排队，将从已完成的阶段继续')
            return ids

    def release(self, worker_prefix: str) -> int:
        """服务正常停止时，把本进程（worker_id 以 worker_prefix 开头）正在执行的任务立即放回队列。"""
        with self._tx() as c:
            rows = c.execute("SELECT id FROM tasks WHERE status='running' AND worker_id LIKE ?", (worker_prefix + ':%',)).fetchall()
            for r in rows:
                c.execute("UPDATE tasks SET status='queued', worker_id=NULL, message='服务停止，已重新排队', updated_at=? WHERE id=?", (now(), r['id']))
                self._event(c, r['id'], None, 'warning', None, '服务停止，任务已重新排队，将从已完成的阶段继续')
            return len(rows)

    @staticmethod
    def _event(c, task_id, stage, level, progress, message):
        """在当前事务中插入一条进度日志。"""
        c.execute('INSERT INTO events(task_id, created_at, stage, level, progress, message) VALUES(?,?,?,?,?,?)',
                  (task_id, now(), stage, level, progress, message))

    # ==================== 查询 ====================

    def get(self, task_id: str) -> Optional[sqlite3.Row]:
        """按 id 查询任务。"""
        return self.conn().execute('SELECT * FROM tasks WHERE id=?', (task_id,)).fetchone()

    def queue_position(self, seq: int) -> int:
        """排队位置：排在它前面（含它自己）的 queued 任务数，1 表示下一个就轮到它。"""
        return self.conn().execute("SELECT COUNT(*) FROM tasks WHERE status='queued' AND seq<=?", (seq,)).fetchone()[0]

    def events(self, task_id: str) -> List[sqlite3.Row]:
        """查询该任务全部日志，按时间顺序。"""
        return self.conn().execute('SELECT id, created_at, stage, level, progress, message FROM events WHERE task_id=? ORDER BY id',
                                   (task_id,)).fetchall()


class _Tx:
    """写事务的上下文管理器。

    BEGIN IMMEDIATE 会在事务开始时就拿到数据库写锁：同一时刻只有一个写事务，
    因此“领取任务”这种先查再改的操作是原子的（即使多个进程共用同一个数据库文件也安全）。
    """

    def __init__(self, conn):
        self.c = conn

    def __enter__(self):
        self.c.execute('BEGIN IMMEDIATE')
        return self.c

    def __exit__(self, exc_type, exc, tb):
        # 块内出错则回滚，否则提交；返回 False 让异常继续向上抛。
        self.c.execute('ROLLBACK' if exc_type else 'COMMIT')
        return False
