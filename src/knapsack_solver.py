# -*- coding: utf-8 -*-
"""0/1 背包调度求解器 — GCD 缩放优化"""

import math
from datetime import datetime

from astrbot.api import logger

from .models import Schedule


def solve_knapsack(
    tasks: list[Schedule],
    capacity_minutes: int,
) -> dict:
    """
    0/1 背包 DP，GCD 缩放优化。

    Returns:
        {"selected": [...], "rejected": [...], "total_value": float,
         "total_time": int, "remaining_time": int, "gcd": int}
    """
    if not tasks or capacity_minutes <= 0:
        return {
            "selected": [],
            "rejected": list(tasks),
            "total_value": 0.0,
            "total_time": 0,
            "remaining_time": capacity_minutes,
            "gcd": 1,
        }

    n = len(tasks)
    weights = [t.weight for t in tasks]
    values = [t.dynamic_value for t in tasks]

    # ── 日志：每个任务的背包参数 ──
    for t in tasks:
        t.log_dynamic_value("[Knapsack] ")

    # ── GCD 缩放 ──
    all_w = weights + [capacity_minutes]
    g = all_w[0]
    for w in all_w[1:]:
        g = math.gcd(g, w)
    g = max(g, 1)

    scaled_cap = capacity_minutes // g
    scaled_w = [w // g for w in weights]

    logger.debug(
        f"[Knapsack] n={n}, capacity={capacity_minutes}min, gcd={g}, "
        f"scaled_cap={scaled_cap}"
    )

    # ── DP ──
    dp = [[0.0] * (scaled_cap + 1) for _ in range(n + 1)]

    for i in range(1, n + 1):
        w_i = scaled_w[i - 1]
        v_i = values[i - 1]
        for j in range(scaled_cap + 1):
            dp[i][j] = dp[i - 1][j]
            if w_i <= j:
                candidate = dp[i - 1][j - w_i] + v_i
                if candidate > dp[i][j]:
                    dp[i][j] = candidate

    total_value = dp[n][scaled_cap]

    # ── 回溯（用容差比较 float，避免精度问题）──
    EPS = 1e-9
    selected = []
    j = scaled_cap
    for i in range(n, 0, -1):
        if abs(dp[i][j] - dp[i - 1][j]) > EPS:
            selected.append(tasks[i - 1])
            j -= scaled_w[i - 1]
    selected.reverse()

    rejected = [t for t in tasks if t not in selected]
    total_time = sum(t.weight for t in selected)

    # ── 排序（性价比降序 → 紧急优先 → 先开始优先）──
    def sort_key(t: Schedule) -> tuple:
        ratio = t.dynamic_value / max(t.weight, 1)
        return (-ratio, -t.weights.urgency, t.start_time or datetime.max)

    selected.sort(key=sort_key)

    logger.debug(
        f"[Knapsack] result: selected={len(selected)}, rejected={len(rejected)}, "
        f"total_value={total_value:.1f}, total_time={total_time}min, "
        f"gcd={g}({capacity_minutes//g}→{scaled_cap}cols)"
    )

    return {
        "selected": selected,
        "rejected": rejected,
        "total_value": total_value,
        "total_time": total_time,
        "remaining_time": max(capacity_minutes - total_time, 0),
        "gcd": g,
    }
