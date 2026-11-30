"""进度计算：各阶段在总进度条（0–100）上的区间，以及剩余时间估算。

解析阶段有 MinerU 的页数进度，可以精确推进；模型阶段调用期间没有中间输出，
查询时按“已用时间 / 预计耗时”插值，让进度条持续前进而不是长时间停在原地。
"""
import math
from datetime import datetime, timezone
from typing import Any, Dict, Optional

# 各阶段占总进度的区间：下载 1–3，解析 3–34，六维度评审 35–68，事实核验 69–80，综合评议 81–98，完成 100。
STAGE_RANGES = {'queued': (0, 1), 'downloading': (1, 3), 'parsing': (3, 34), 'reviewing': (35, 68), 'verifying': (69, 80), 'synthesizing': (81, 98), 'completed': (100, 100)}
ORDER = ['downloading', 'parsing', 'reviewing', 'verifying', 'synthesizing']
# 各阶段的预计耗时（秒），用于插值和估算剩余时间。
EXPECTED_SECONDS = {'downloading': 10, 'parsing': 150, 'reviewing': 360, 'verifying': 60, 'synthesizing': 100}


def stage_progress(stage: str, fraction: float) -> int:
    """把“阶段内完成比例（0–1）”换算成总进度。例如 parsing 完成一半 → 3 + (34-3)×0.5 ≈ 18。"""
    start, end = STAGE_RANGES.get(stage, (0, 0))
    return round(start + (end - start) * max(0.0, min(1.0, fraction)))


def timed_fraction(elapsed: float, expected: float) -> float:
    """按耗时估算模型阶段的完成比例。

    未超过预计耗时：线性增长到 90%；超过后缓慢逼近 98% 但永远不到 100%，
    避免进度条到顶后长时间不动，也避免显示“已完成”而实际还在跑。
    """
    if expected <= 0:
        return 0.0
    return 0.9 * elapsed / expected if elapsed <= expected else 0.9 + 0.08 * (1 - math.exp(-(elapsed - expected) / expected))


def _seconds(start: Optional[str], end: Optional[datetime] = None) -> Optional[int]:
    """start 到 end（默认现在）之间的秒数。"""
    if not start:
        return None
    a = datetime.fromisoformat(start)
    return max(0, round(((end or datetime.now(timezone.utc)) - a).total_seconds()))


def live(row: Any) -> Dict[str, Any]:
    """查询接口返回的实时进度字段：progress、elapsed_seconds（总耗时）、stage_elapsed_seconds（当前阶段耗时）、eta_seconds（预计剩余）。"""
    out: Dict[str, Any] = {'progress': row['progress'], 'elapsed_seconds': None, 'stage_elapsed_seconds': None, 'eta_seconds': None}
    finished = datetime.fromisoformat(row['finished_at']) if row['finished_at'] else None
    out['elapsed_seconds'] = _seconds(row['started_at'], finished)
    # 只有执行中的任务才需要插值和估算。
    if row['status'] != 'running' or row['stage'] not in ORDER:
        return out
    stage_elapsed = _seconds(row['stage_started_at']) or 0
    out['stage_elapsed_seconds'] = stage_elapsed
    expected = EXPECTED_SECONDS[row['stage']]
    if row['stage'] in ('reviewing', 'verifying', 'synthesizing'):
        # 模型阶段：取“已记录进度”与“按时间插值进度”中较大者，保证不倒退。
        out['progress'] = max(out['progress'], stage_progress(row['stage'], timed_fraction(stage_elapsed, expected)))
    start, end = STAGE_RANGES[row['stage']]
    done = max(0.0, min(1.0, (out['progress'] - start) / (end - start)))  # 当前阶段完成比例
    # 剩余时间：解析阶段按实际速度外推（已用时间 × 未完成 / 已完成）；其他阶段按预计耗时减已用时间。
    remaining = stage_elapsed * (1 - done) / done if row['stage'] == 'parsing' and done > 0.05 and stage_elapsed > 0 else max(0, expected - stage_elapsed)
    # 再加上后续各阶段的预计耗时。
    remaining += sum(EXPECTED_SECONDS[s] for s in ORDER[ORDER.index(row['stage']) + 1:])
    out['eta_seconds'] = round(remaining)
    return out
