# -*- coding: utf-8 -*-
"""权重策略：提醒次数由优先级决定，提醒时间分布由耗时决定"""

from datetime import datetime, timedelta
from typing import TYPE_CHECKING

from astrbot.api import logger

if TYPE_CHECKING:
    from .models import Schedule


def _reminder_count(score: float) -> int:
    """优先级 → 提醒次数"""
    if score >= 8.5:
        return 5
    if score >= 7.0:
        return 4
    if score >= 5.0:
        return 3
    if score >= 3.0:
        return 2
    return 1


def _advance_window_hours(duration_minutes: int) -> float:
    """耗时 → 提前窗口（小时）。耗时越长，窗口越大。"""
    if duration_minutes >= 180:
        return 7 * 24       # ≥3h → 7 天
    if duration_minutes >= 60:
        return 3 * 24       # ≥1h → 3 天
    if duration_minutes >= 15:
        return 24           # ≥15min → 1 天
    return 4                # <15min → 4 小时


def calculate_reminder_times(schedule: "Schedule", now: datetime) -> list:
    """
    计算提醒时间点列表。

    策略：
    - N（次数）由 composite_score（优先级）决定
    - 窗口大小由 duration_minutes（耗时）决定
    - 分布使用 sub-linear spacing：越靠近事件越密集

    factor_i = 1 - (i/(N-1))^1.5
    N=5: [1.0, 0.80, 0.53, 0.21, 0.0]
    效果：最早在窗口边界，逐渐密集，最后一条贴近事件开始时间。
    """
    n = _reminder_count(schedule.composite_score)
    window_h = _advance_window_hours(schedule.duration_minutes)

    logger.debug(
        f"[WeightStrategy] {schedule.title}: score={schedule.composite_score:.1f} "
        f"→ N={n}, duration={schedule.duration_minutes}min → window={window_h}h"
    )

    times = []
    for i in range(n):
        if n == 1:
            factor = 0.1   # 只有 1 次 → 窗口的 10% 处
        else:
            factor = 1.0 - (i / (n - 1)) ** 1.5
        advance_minutes = window_h * 60.0 * factor
        remind_at = schedule.start_time - timedelta(minutes=advance_minutes)
        if remind_at > now:
            times.append(remind_at)

    # 兜底：如果所有提醒点都落在过去（事件太近），至少设一个最近的未来时间点
    if not times and schedule.start_time > now:
        fallback = schedule.start_time - timedelta(minutes=5)
        if fallback <= now:
            fallback = now + timedelta(minutes=1)  # 1分钟后提醒
        times.append(fallback)
        logger.debug(
            f"[WeightStrategy] {schedule.title}: 兜底提醒点 → {fallback.strftime('%m/%d %H:%M')}"
        )

    final_times = sorted(times)
    logger.debug(
        f"[WeightStrategy] {schedule.title}: 提醒点={len(final_times)}个 "
        f"[{', '.join(t.strftime('%m/%d %H:%M') for t in final_times)}]"
    )
    return final_times


def format_reminder_times_description(schedule: "Schedule") -> str:
    """格式化提醒时间点的人类可读描述（用于调试和日志）"""
    if not schedule.reminder_times:
        return "无提醒时间点"

    now = datetime.now()
    parts = []
    for rt in schedule.reminder_times:
        delta = rt - now
        if delta.total_seconds() < 0:
            parts.append("已过期")
        elif delta.days > 0:
            parts.append(f"{delta.days}天{delta.seconds // 3600}小时后")
        else:
            h = delta.seconds // 3600
            m = (delta.seconds % 3600) // 60
            if h:
                parts.append(f"{h}小时{m}分钟后")
            else:
                parts.append(f"{m}分钟后")
    return " | ".join(parts)
