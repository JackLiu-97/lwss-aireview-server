"""评审阶段进度区间映射与剩余时间（ETA）实时估算模块。

设计背景：
- 下载阶段很快，解析阶段有 MinerU 返回的已完成页数，可精确换算真实完成比例；
- 大模型推理阶段（初审、事实核验、综合评议）在整段 JSON 返回前没有流式中间进度，
  因此查询日志接口时根据“当前阶段已耗时 / 经验预计耗时”做平滑插值，让前端进度条自然推进且绝不倒退。
"""
import math
from datetime import datetime, timezone
from typing import Any, Dict, Optional

# 全流程各阶段在总进度条（0–100）上占据的起止区间：
# 排队 0–1 | 下载 1–3 | 解析与校准 3–34 | 六维度初审 35–68 | 事实核验 69–80 | 综合评议 81–98 | 完成 100
STAGE_RANGES = {
    'queued': (0, 1),
    'downloading': (1, 3),
    'parsing': (3, 34),
    'reviewing': (35, 68),
    'verifying': (69, 80),
    'synthesizing': (81, 98),
    'completed': (100, 100),
}

# 执行期有序阶段列表（用于累加后续尚未开始阶段的预计剩余时间）。
ORDER = ['downloading', 'parsing', 'reviewing', 'verifying', 'synthesizing']

# 各阶段经验平均耗时基准（秒），仅用于平滑进度插值与 ETA 参考估算，不构成超时限制。
EXPECTED_SECONDS = {
    'downloading': 10,
    'parsing': 150,
    'reviewing': 360,
    'verifying': 60,
    'synthesizing': 100,
}


def stage_progress(stage: str, fraction: float) -> int:
    """将阶段内部完成比例 `fraction`（0.0～1.0）线性换算为全局总进度百分比（0～100）。"""
    start, end = STAGE_RANGES.get(stage, (0, 0))
    clamped = max(0.0, min(1.0, fraction))
    return round(start + (end - start) * clamped)


def timed_fraction(elapsed: float, expected: float) -> float:
    """根据已用时间估算无中间回调阶段的内部完成比例。

    曲线特征：
    - 在预计耗时内：从 0% 线性推进至 90%；
    - 超出预计耗时后：按指数衰减缓慢逼近 98%，永远不会在真正完成前提前跳到 100%。
    """
    if expected <= 0:
        return 0.0
    if elapsed <= expected:
        return 0.9 * elapsed / expected
    return 0.9 + 0.08 * (1 - math.exp(-(elapsed - expected) / expected))


def _seconds(start: Optional[str], end: Optional[datetime] = None) -> Optional[int]:
    """计算两个 ISO 时间点之间的非负秒数（`end` 省略时默认取当前 UTC 时间）。"""
    if not start:
        return None
    start_dt = datetime.fromisoformat(start)
    end_dt = end or datetime.now(timezone.utc)
    return max(0, round((end_dt - start_dt).total_seconds()))


def live(row: Any) -> Dict[str, Any]:
    """根据数据库任务行计算实时展示指标：`progress`、`elapsed_seconds`、`stage_elapsed_seconds`、`eta_seconds`。"""
    out: Dict[str, Any] = {
        'progress': row['progress'],
        'elapsed_seconds': None,
        'stage_elapsed_seconds': None,
        'eta_seconds': None,
    }
    finished = datetime.fromisoformat(row['finished_at']) if row['finished_at'] else None
    out['elapsed_seconds'] = _seconds(row['started_at'], finished)

    # 非运行态任务（排队中、已成功、已失败）无需动态插值，直接返回落库值。
    if row['status'] != 'running' or row['stage'] not in ORDER:
        return out

    stage_elapsed = _seconds(row['stage_started_at']) or 0
    out['stage_elapsed_seconds'] = stage_elapsed
    expected = EXPECTED_SECONDS[row['stage']]

    if row['stage'] in ('reviewing', 'verifying', 'synthesizing'):
        # 模型阶段取“数据库已记录进度”与“耗时插值进度”的较大值，确保进度单调递增不回退。
        interpolated = stage_progress(row['stage'], timed_fraction(stage_elapsed, expected))
        out['progress'] = max(out['progress'], interpolated)

    start, end = STAGE_RANGES[row['stage']]
    done = max(0.0, min(1.0, (out['progress'] - start) / (end - start)))

    # 当前阶段剩余耗时估算：解析阶段有真实页数推进时按实际速率外推，其余阶段按经验基准扣减。
    if row['stage'] == 'parsing' and done > 0.05 and stage_elapsed > 0:
        remaining = stage_elapsed * (1 - done) / done
    else:
        remaining = max(0, expected - stage_elapsed)

    # 加上排在当前阶段之后所有尚未执行阶段的预计耗时。
    remaining += sum(EXPECTED_SECONDS[s] for s in ORDER[ORDER.index(row['stage']) + 1:])
    out['eta_seconds'] = round(remaining)
    return out
