"""SQLite 任务状态机与进度日志存储模块（同时承担持久化任务队列角色）。

并发与容错核心机制：
1. 快速入队：新建评审接口只向 `tasks` 表插入一条 `status='queued'` 记录即刻返回，不阻塞 HTTP 请求；
2. 原子抢单：后台 Worker 线程通过 `BEGIN IMMEDIATE` 排他写事务执行“查询最早排队任务 + 改为 running”，
   数据库层面保证同一任务绝不会被多个线程重复领走；
3. 心跳与失联重排：运行中的任务每隔固定周期刷新 `heartbeat_at`；若进程崩溃或容器被强杀导致心跳超时，
   回收线程会将其重新放回 `queued` 队列，后续由新 Worker 依据 `checkpoint_json` 从已完成阶段继续执行；
4. 乐观锁围栏（Fencing）：所有执行期状态更新都携带 `WHERE worker_id=? AND status='running'`，
   一旦任务已被回收重排，旧线程残留的任何写入都会因影响行数为 0 而抛出 `Lost` 异常并安静退出，杜绝双写冲突。
"""
import json
import sqlite3
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional


def now() -> str:
    """返回当前 UTC 时间的 ISO-8601 字符串（精确到毫秒），全库时间字段统一采用此格式。"""
    return datetime.now(timezone.utc).isoformat(timespec='milliseconds')


def ago(seconds: float) -> str:
    """返回距今 `seconds` 秒之前的 UTC ISO-8601 时间字符串，用于比对心跳是否超时。"""
    return (datetime.now(timezone.utc) - timedelta(seconds=seconds)).isoformat(timespec='milliseconds')


# 数据库表结构定义（服务启动时自动幂等初始化）。
SCHEMA = '''
CREATE TABLE IF NOT EXISTS tasks(
  seq INTEGER PRIMARY KEY AUTOINCREMENT, -- 入队自增序号：严格决定先来先服务的排队顺序
  id TEXT NOT NULL UNIQUE,               -- 对外暴露的任务唯一标识 task_id（UUID）
  status TEXT NOT NULL,                  -- 任务状态：queued / running / succeeded / failed
  stage TEXT NOT NULL,                   -- 执行阶段：queued / downloading / parsing / reviewing / verifying / synthesizing / completed
  progress INTEGER NOT NULL DEFAULT 0,   -- 总进度百分比（0–100）
  message TEXT NOT NULL DEFAULT '',      -- 当前阶段可读状态说明
  error TEXT,                            -- 任务失败时的脱敏错误原因
  paper_url TEXT NOT NULL,               -- 提交的论文 PDF 下载地址
  filename TEXT,                         -- 从 URL 提取的原始文件名
  model_id TEXT NOT NULL,                -- 请求选择的模型标识（如 deepseek-flash）
  model TEXT NOT NULL,                   -- 实际调用的底层模型名称
  request_json TEXT NOT NULL,            -- 提交时刻的参数快照（元数据、模型配置、评审标准版本）
  paper_sha256 TEXT,                     -- 论文 PDF 的 SHA-256 哈希，用于跨任务复用解析缓存
  parse_dir TEXT,                        -- MinerU 解析与校准产物所在目录
  checkpoint_json TEXT,                  -- 阶段断点检查点 JSON（记录已完成阶段的数据以支持续跑）
  result_json TEXT,                      -- 评审成功后的完整结构化结果 JSON
  usage_json TEXT,                       -- 各阶段累计的模型 Token 消耗统计
  attempts INTEGER NOT NULL DEFAULT 0,   -- 任务被 Worker 领取的累计次数
  worker_id TEXT,                        -- 当前持有该任务所有权的 Worker 线程标识
  heartbeat_at TEXT,                     -- 最近一次有效心跳时间
  created_at TEXT NOT NULL,
  started_at TEXT,
  stage_started_at TEXT,                 -- 进入当前阶段的时间戳（用于模型阶段耗时插值与 ETA 估算）
  finished_at TEXT,
  updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS tasks_status ON tasks(status, seq);

CREATE TABLE IF NOT EXISTS events(
  id INTEGER PRIMARY KEY AUTOINCREMENT,  -- 日志全局自增序号（查询接口按此升序返回）
  task_id TEXT NOT NULL,
  created_at TEXT NOT NULL,
  stage TEXT,                            -- 产生该条日志时任务所处阶段
  level TEXT NOT NULL,                   -- 日志级别：info / warning / error / success
  progress INTEGER,                      -- 产生该条日志时的进度百分比
  message TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS events_task ON events(task_id, id);
'''

# 允许通过 Store.update() 动态更新的列名白名单，防止意外拼入非法 SQL 列名。
UPDATABLE = frozenset({
    'status', 'stage', 'progress', 'message', 'error', 'filename',
    'paper_sha256', 'parse_dir', 'checkpoint_json', 'result_json',
    'usage_json', 'started_at', 'stage_started_at', 'finished_at',
})


class Lost(RuntimeError):
    """任务所有权丢失异常：当前任务已因心跳超时或停机释放而脱离本 Worker，调用方应立即中止后续处理。"""


class Store:
    """基于 SQLite WAL 模式的线程安全任务与日志存储封装。"""

    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.path = str(path)
        # sqlite3 连接按线程隔离存放（threading.local），避免多线程共享同一连接引发内部状态竞争。
        self.local = threading.local()
        with self.conn() as c:
            c.executescript(SCHEMA)

    def conn(self) -> sqlite3.Connection:
        """获取当前线程专属的 SQLite 连接；首次访问时自动初始化 WAL 与锁等待配置。"""
        c = getattr(self.local, 'conn', None)
        if c is None:
            # isolation_level=None 关闭驱动隐式事务，统一由下方 _Tx 上下文显式执行 BEGIN IMMEDIATE。
            c = sqlite3.connect(self.path, timeout=30, isolation_level=None, check_same_thread=False)
            c.row_factory = sqlite3.Row
            # 开启 WAL 日志模式：读操作与写操作互不阻塞，高频轮询查询不会卡住后台 Worker 落库。
            c.execute('PRAGMA journal_mode=WAL')
            c.execute('PRAGMA synchronous=NORMAL')
            c.execute('PRAGMA busy_timeout=30000')
            self.local.conn = c
        return c

    def _tx(self) -> '_Tx':
        """开启一个立即获取写锁的原子事务上下文。"""
        return _Tx(self.conn())

    # ==================== 状态写入与队列流转 ====================

    def create(self, task: Dict[str, Any], max_queue: int) -> Optional[sqlite3.Row]:
        """创建新评审任务并入队；若当前排队数已达 `max_queue` 上限则返回 `None`。"""
        with self._tx() as c:
            queued = c.execute("SELECT COUNT(*) FROM tasks WHERE status='queued'").fetchone()[0]
            if queued >= max_queue:
                return None
            ts = now()
            c.execute(
                '''INSERT INTO tasks(id, status, stage, progress, message, paper_url, filename, model_id, model,
                   request_json, created_at, updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)''',
                (
                    task['id'], 'queued', 'queued', 0, '已加入评审队列',
                    task['paper_url'], task.get('filename'),
                    task['model_id'], task['model'],
                    json.dumps(task['request'], ensure_ascii=False), ts, ts,
                ),
            )
            self._event(c, task['id'], 'queued', 'info', 0, '已加入评审队列')
            return c.execute('SELECT * FROM tasks WHERE id=?', (task['id'],)).fetchone()

    def claim(self, worker_id: str) -> Optional[sqlite3.Row]:
        """原子领取队首等待最久的 `queued` 任务并标记为 `running`；队列为空时返回 `None`。"""
        with self._tx() as c:
            row = c.execute("SELECT id FROM tasks WHERE status='queued' ORDER BY seq LIMIT 1").fetchone()
            if not row:
                return None
            ts = now()
            # started_at 仅在首次开跑时记录，断点重跑时保留最初开始时间以便统计真实总耗时。
            c.execute(
                '''UPDATE tasks SET status='running', worker_id=?, heartbeat_at=?, attempts=attempts+1, error=NULL,
                   started_at=COALESCE(started_at, ?), updated_at=? WHERE id=?''',
                (worker_id, ts, ts, ts, row['id']),
            )
            return c.execute('SELECT * FROM tasks WHERE id=?', (row['id'],)).fetchone()

    def update(
        self,
        task_id: str,
        worker_id: Optional[str],
        *,
        level: Optional[str] = None,
        log: bool = True,
        **changes,
    ) -> None:
        """更新任务指定字段；当包含 `message` 或 `error` 变更时同步追加一条进度事件日志。

        若传入了 `worker_id` 且更新影响行数为 0，说明该任务已被回收或转交其他 Worker，立即抛出 `Lost`。
        """
        filtered = {k: v for k, v in changes.items() if k in UPDATABLE}
        if not filtered:
            return
        with self._tx() as c:
            sets = ','.join(f'{k}=?' for k in filtered) + ',updated_at=?'
            params = [*filtered.values(), now(), task_id]
            sql = f'UPDATE tasks SET {sets} WHERE id=?'
            if worker_id:
                sql += " AND worker_id=? AND status='running'"
                params.append(worker_id)
            if c.execute(sql, params).rowcount == 0:
                if worker_id:
                    raise Lost(task_id)
                return
            if log and ('message' in filtered or 'error' in filtered):
                row = c.execute('SELECT stage, progress, status FROM tasks WHERE id=?', (task_id,)).fetchone()
                lvl = level or ('error' if filtered.get('error') else 'success' if row['status'] == 'succeeded' else 'info')
                msg = (
                    filtered['message'] + ('：' + filtered['error'] if filtered.get('error') else '')
                    if 'message' in filtered
                    else filtered['error']
                )
                self._event(c, task_id, row['stage'], lvl, row['progress'], msg)

    def log(self, task_id: str, message: str, level: str = 'info') -> None:
        """仅追加一条任务事件日志而不改动任务主表状态（常用于记录重试、结构纠错、校准统计等）。"""
        with self._tx() as c:
            row = c.execute('SELECT stage, progress FROM tasks WHERE id=?', (task_id,)).fetchone()
            self._event(c, task_id, row['stage'] if row else None, level, row['progress'] if row else None, message)

    def heartbeat(self, task_id: str, worker_id: str) -> bool:
        """刷新运行中任务的心跳时间戳；返回 `False` 表示当前 Worker 已失去该任务所有权。"""
        with self._tx() as c:
            return c.execute(
                "UPDATE tasks SET heartbeat_at=? WHERE id=? AND worker_id=? AND status='running'",
                (now(), task_id, worker_id),
            ).rowcount > 0

    def requeue_stale(self, stale_seconds: float) -> List[str]:
        """扫描并回收心跳超过 `stale_seconds` 秒未刷新的失联任务，将其放回队列等待断点续跑。"""
        with self._tx() as c:
            rows = c.execute(
                "SELECT id FROM tasks WHERE status='running' AND (heartbeat_at IS NULL OR heartbeat_at<?)",
                (ago(stale_seconds),),
            ).fetchall()
            ids = [r['id'] for r in rows]
            for task_id in ids:
                c.execute(
                    "UPDATE tasks SET status='queued', worker_id=NULL, message='任务中断，已重新排队', updated_at=? WHERE id=?",
                    (now(), task_id),
                )
                self._event(c, task_id, None, 'warning', None, '执行中断（服务重启或 Worker 失联），已重新排队，将从已完成的阶段继续')
            return ids

    def release(self, worker_prefix: str) -> int:
        """服务优雅停机时，将本进程实例名下正在执行的任务立即放回队列，无需等待心跳超时。"""
        with self._tx() as c:
            rows = c.execute(
                "SELECT id FROM tasks WHERE status='running' AND worker_id LIKE ?",
                (worker_prefix + ':%',),
            ).fetchall()
            for r in rows:
                c.execute(
                    "UPDATE tasks SET status='queued', worker_id=NULL, message='服务停止，已重新排队', updated_at=? WHERE id=?",
                    (now(), r['id']),
                )
                self._event(c, r['id'], None, 'warning', None, '服务停止，任务已重新排队，将从已完成的阶段继续')
            return len(rows)

    @staticmethod
    def _event(c: sqlite3.Connection, task_id: str, stage: Optional[str], level: str, progress: Optional[int], message: str) -> None:
        """在当前写事务内写入一条事件记录。"""
        c.execute(
            'INSERT INTO events(task_id, created_at, stage, level, progress, message) VALUES(?,?,?,?,?,?)',
            (task_id, now(), stage, level, progress, message),
        )

    # ==================== 只读状态与日志查询 ====================

    def get(self, task_id: str) -> Optional[sqlite3.Row]:
        """根据 `task_id` 查询单条任务记录；不存在时返回 `None`。"""
        return self.conn().execute('SELECT * FROM tasks WHERE id=?', (task_id,)).fetchone()

    def queue_position(self, seq: int) -> int:
        """计算某条排队任务当前的队列名次（1 代表排在最前面，下一个即被领取）。"""
        return self.conn().execute("SELECT COUNT(*) FROM tasks WHERE status='queued' AND seq<=?", (seq,)).fetchone()[0]

    def events(self, task_id: str) -> List[sqlite3.Row]:
        """按发生先后顺序返回指定任务的全部进度与事件日志。"""
        return self.conn().execute(
            'SELECT id, created_at, stage, level, progress, message FROM events WHERE task_id=? ORDER BY id',
            (task_id,),
        ).fetchall()


class _Tx:
    """SQLite `BEGIN IMMEDIATE` 排他写事务上下文管理器。

    进入 `with` 块时立即获取写锁，正常退出自动 `COMMIT`，发生任何异常自动 `ROLLBACK`。
    """

    def __init__(self, conn: sqlite3.Connection):
        self.c = conn

    def __enter__(self) -> sqlite3.Connection:
        self.c.execute('BEGIN IMMEDIATE')
        return self.c

    def __exit__(self, exc_type, exc, tb) -> bool:
        self.c.execute('ROLLBACK' if exc_type else 'COMMIT')
        return False
