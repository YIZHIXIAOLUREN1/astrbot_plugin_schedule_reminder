# -*- coding: utf-8 -*-
"""数据模型定义"""

from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from typing import Optional
import uuid


class ScheduleCategory(Enum):
    STUDY = "study"
    SOCIAL = "social"
    LIFE = "life"
    OTHER = "other"


class ScheduleStatus(Enum):
    PENDING = "pending"
    REMINDED = "reminded"
    COMPLETED = "completed"
    CANCELLED = "cancelled"


class TaskType:
    REMINDER = "reminder"   # 固定时间事件，走提醒引擎
    SCHEDULE = "schedule"   # 需安排时间完成，走背包调度


@dataclass
class WeightBreakdown:
    """多维度权重细分 — 由 LLM 标定，每项 0-10"""
    importance: float = 5.0
    urgency: float = 5.0
    irreversibility: float = 5.0
    prep_cost: float = 5.0
    dependency: float = 5.0
    flexibility: float = 5.0

    def to_dict(self) -> dict:
        return {
            "importance": self.importance,
            "urgency": self.urgency,
            "irreversibility": self.irreversibility,
            "prep_cost": self.prep_cost,
            "dependency": self.dependency,
            "flexibility": self.flexibility,
        }

    @staticmethod
    def from_dict(d: dict) -> "WeightBreakdown":
        return WeightBreakdown(
            importance=float(d.get("importance", 5)),
            urgency=float(d.get("urgency", 5)),
            irreversibility=float(d.get("irreversibility", 5)),
            prep_cost=float(d.get("prep_cost", 5)),
            dependency=float(d.get("dependency", 5)),
            flexibility=float(d.get("flexibility", 5)),
        )


# ── 量化耗时配置 ──────────────────────────────────────

DURATION_TIERS = [
    ("5m",  5,    1, 12),
    ("30m", 30,   1, 6),
    ("1h",  60,   1, 12),
    ("6h",  360,  1, 12),
    ("1d",  1440, 1, 9999),
]

# 预计算候选值列表（避免每次 snap_to_tier 重复生成）
_SNAP_CANDIDATES: list[int] = []


def _init_snap_candidates() -> list[int]:
    global _SNAP_CANDIDATES
    if _SNAP_CANDIDATES:
        return _SNAP_CANDIDATES
    candidates = set()
    for label, base, n_min, n_max in DURATION_TIERS:
        cap = min(n_max, 24)  # 每个档次最多 24 个值
        for n in range(n_min, cap + 1):
            candidates.add(base * n)
    _SNAP_CANDIDATES = sorted(candidates)
    return _SNAP_CANDIDATES


def snap_to_tier(estimated_minutes: int) -> int:
    """将 LLM 估算的分钟数 snap 到最近的量化档次值"""
    if estimated_minutes <= 0:
        return 30
    candidates = _init_snap_candidates()
    return min(candidates, key=lambda v: abs(v - estimated_minutes))


@dataclass
class Schedule:
    """日程数据模型"""
    id: str = field(default_factory=lambda: uuid.uuid4().hex[:12])
    user_id: str = ""
    umo: str = ""
    raw_text: str = ""
    title: str = ""
    description: str = ""
    start_time: Optional[datetime] = None
    end_time: Optional[datetime] = None
    duration_minutes: int = 0
    category: ScheduleCategory = ScheduleCategory.OTHER
    weights: WeightBreakdown = field(default_factory=WeightBreakdown)
    manual_priority: int = 0

    # ── 背包调度字段 ──
    task_type: str = TaskType.SCHEDULE        # "reminder" | "schedule"
    reward: float = 5.0                       # 完成收益 (0-10)
    base_penalty: float = 5.0                 # 静态不完成惩罚 (0-10)
    progress_minutes: int = 0                 # 已花费时间
    deadline: Optional[datetime] = None       # schedule 类型的截止时间

    # ── 提醒相关 ──
    reminder_times: list = field(default_factory=list)
    reminded_at: list = field(default_factory=list)
    status: ScheduleStatus = ScheduleStatus.PENDING
    created_at: str = ""
    updated_at: str = ""

    # ── 权重系数（类级别，config 可覆盖）──
    WEIGHT_IMPORTANCE = 0.30
    WEIGHT_URGENCY = 0.25
    WEIGHT_IRREVERSIBILITY = 0.20
    WEIGHT_PREP_COST = 0.10
    WEIGHT_DEPENDENCY = 0.10
    WEIGHT_FLEXIBILITY = 0.05
    MANUAL_PRIORITY_BONUS = 1.0

    @property
    def composite_score(self) -> float:
        w = self.weights
        base = (
            w.importance       * self.WEIGHT_IMPORTANCE +
            w.urgency          * self.WEIGHT_URGENCY +
            w.irreversibility  * self.WEIGHT_IRREVERSIBILITY +
            w.prep_cost        * self.WEIGHT_PREP_COST +
            w.dependency       * self.WEIGHT_DEPENDENCY +
            w.flexibility      * self.WEIGHT_FLEXIBILITY
        )
        return min(base + self.manual_priority * self.MANUAL_PRIORITY_BONUS, 10.0)

    @property
    def priority_level(self) -> str:
        s = self.composite_score
        if s >= 8.5: return "🔴 极高"
        if s >= 7.0: return "🟠 高"
        if s >= 5.0: return "🟡 中"
        if s >= 3.0: return "🟢 低"
        return "⚪ 极低"

    @property
    def effective_duration(self) -> int:
        """有效耗时 = 原始预估 - 已完成进度"""
        return max(self.duration_minutes - self.progress_minutes, 1)

    @property
    def weight(self) -> int:
        """背包重量 = 有效耗时"""
        return self.effective_duration

    @property
    def dynamic_penalty(self) -> float:
        """时间敏感的惩罚值。距离 ddl 越近，penalty 越接近 base_penalty。"""
        if self.deadline is None:
            return self.base_penalty
        try:
            T_remain = (self.deadline - datetime.now()).total_seconds() / 60.0
        except (TypeError, AttributeError):
            return self.base_penalty
        if T_remain <= 0:
            return self.base_penalty
        slack = T_remain / max(self.effective_duration, 1)
        result = self.base_penalty / (1.0 + slack)
        return result

    @property
    def dynamic_value(self) -> float:
        """背包中使用的价值 = reward + dynamic_penalty"""
        return self.reward + self.dynamic_penalty

    def log_dynamic_value(self, label: str = ""):
        """记录动态价值计算过程（debug 用）"""
        from astrbot.api import logger as _logger
        if self.deadline:
            T_remain = (self.deadline - datetime.now()).total_seconds() / 60.0
            slack = T_remain / max(self.effective_duration, 1)
            _logger.debug(
                f"[Schedule] {label}{self.title}: "
                f"deadline={self.deadline.strftime('%m/%d %H:%M')}, "
                f"T_remain={T_remain:.0f}min, slack={slack:.1f}, "
                f"base_penalty={self.base_penalty:.1f}→dynamic={self.dynamic_penalty:.2f}, "
                f"reward={self.reward:.1f}→value={self.dynamic_value:.2f}"
            )
        else:
            _logger.debug(
                f"[Schedule] {label}{self.title}: "
                f"no deadline, static value={self.dynamic_value:.2f}"
            )

    def should_remind_now(self, now: datetime, quiet_start: int, quiet_end: int) -> bool:
        """判断当前是否应该推送提醒（仅对 reminder 类型有效）"""
        if self.status != ScheduleStatus.PENDING:
            return False
        if quiet_start <= now.hour or now.hour < quiet_end:
            return False
        for rt in self.reminder_times:
            rt_dt = rt if isinstance(rt, datetime) else datetime.fromisoformat(str(rt))
            reminded_set = set()
            for ra in self.reminded_at:
                ra_dt = ra if isinstance(ra, datetime) else datetime.fromisoformat(str(ra))
                reminded_set.add(ra_dt)
            if rt_dt <= now and rt_dt not in reminded_set:
                return True
        return False

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "user_id": self.user_id,
            "umo": self.umo,
            "raw_text": self.raw_text,
            "title": self.title,
            "description": self.description,
            "start_time": self.start_time.isoformat() if self.start_time else None,
            "end_time": self.end_time.isoformat() if self.end_time else None,
            "duration_minutes": self.duration_minutes,
            "category": self.category.value,
            "weights": self.weights.to_dict(),
            "manual_priority": self.manual_priority,
            "task_type": self.task_type,
            "reward": self.reward,
            "base_penalty": self.base_penalty,
            "progress_minutes": self.progress_minutes,
            "deadline": self.deadline.isoformat() if self.deadline else None,
            "reminder_times": [
                t.isoformat() if isinstance(t, datetime) else str(t)
                for t in self.reminder_times
            ],
            "reminded_at": [
                t.isoformat() if isinstance(t, datetime) else str(t)
                for t in self.reminded_at
            ],
            "status": self.status.value,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }

    @staticmethod
    def from_dict(d: dict) -> "Schedule":
        def _parse_dt(val):
            if val is None:
                return None
            try:
                return datetime.fromisoformat(str(val))
            except (ValueError, TypeError):
                return None

        return Schedule(
            id=d.get("id", ""),
            user_id=d.get("user_id", ""),
            umo=d.get("umo", ""),
            raw_text=d.get("raw_text", ""),
            title=d.get("title", ""),
            description=d.get("description", ""),
            start_time=_parse_dt(d.get("start_time")),
            end_time=_parse_dt(d.get("end_time")),
            duration_minutes=int(d.get("duration_minutes", 0)),
            category=ScheduleCategory(d.get("category", "other")),
            weights=WeightBreakdown.from_dict(d.get("weights", {})),
            manual_priority=int(d.get("manual_priority", 0)),
            task_type=str(d.get("task_type", TaskType.SCHEDULE)),
            reward=float(d.get("reward", 5)),
            base_penalty=float(d.get("base_penalty", 5)),
            progress_minutes=int(d.get("progress_minutes", 0)),
            deadline=_parse_dt(d.get("deadline")),
            reminder_times=[_parse_dt(t) for t in d.get("reminder_times", []) if _parse_dt(t)],
            reminded_at=[_parse_dt(t) for t in d.get("reminded_at", []) if _parse_dt(t)],
            status=ScheduleStatus(d.get("status", "pending")),
            created_at=str(d.get("created_at", "")),
            updated_at=str(d.get("updated_at", "")),
        )
