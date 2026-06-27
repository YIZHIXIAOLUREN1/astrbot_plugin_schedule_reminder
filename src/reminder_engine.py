# -*- coding: utf-8 -*-
"""提醒引擎：定时扫描到期提醒 → 按优先级排序 → 全量推送"""

from datetime import datetime

from astrbot.api import logger
from astrbot.api.event import MessageChain

from .models import Schedule, ScheduleStatus, TaskType
from .schedule_store import ScheduleStore


class ReminderEngine:
    """提醒引擎"""

    def __init__(self, context, store: ScheduleStore, config: dict):
        self.context = context
        self.store = store
        self.config = config

    async def scan_and_remind(self):
        """
        定时扫描：
        1. 收集所有到期提醒
        2. 按 composite_score 降序排列
        3. 全量推送（不限数量）
        """
        now = datetime.now()

        # 静默时段跳过
        if self._is_quiet_hours(now):
            logger.debug(f"[ReminderEngine] 静默时段 ({now.hour}:00)，跳过扫描")
            return

        # 1. 收集到期提醒
        due_reminders: list[tuple[Schedule, datetime]] = []
        try:
            pending_list = await self.store.get_pending_with_reminder_before(now)
        except Exception as e:
            logger.error(f"[ReminderEngine] 获取待推送日程失败: {e}")
            return

        for schedule in pending_list:
            # 仅处理 reminder 类型
            if schedule.task_type != TaskType.REMINDER:
                continue
            if not schedule.start_time:
                continue

            # 如果事件已经开始，标记并跳过
            if schedule.start_time < now:
                # 最后一次提醒机会：事件开始后 10 分钟内
                if (now - schedule.start_time).total_seconds() > 600:
                    continue

            # 找所有到期且未推送的提醒时间点
            for rt in schedule.reminder_times:
                rt_dt = rt if isinstance(rt, datetime) else datetime.fromisoformat(str(rt))
                reminded_set = set()
                for ra in schedule.reminded_at:
                    ra_dt = ra if isinstance(ra, datetime) else datetime.fromisoformat(str(ra))
                    reminded_set.add(ra_dt)
                if rt_dt <= now and rt_dt not in reminded_set:
                    due_reminders.append((schedule, rt_dt))

        if not due_reminders:
            return

        # 2. 排序：composite_score 降序 → reminder_time 升序
        due_reminders.sort(key=lambda x: (-x[0].composite_score, x[1]))

        # 3. 全量推送
        logger.debug(
            f"[ReminderEngine] 准备推送 {len(due_reminders)} 条提醒，"
            f"首条: [{due_reminders[0][0].priority_level}] {due_reminders[0][0].title}"
        )
        pushed = 0
        failed = 0
        for schedule, rt in due_reminders:
            try:
                msg = self._build_reminder_msg(schedule, rt, now)
                await self.context.send_message(
                    schedule.umo,
                    MessageChain().message(msg),
                )
                # 标记已推送
                schedule.reminded_at.append(rt)

                # 如果是最后一次提醒时间点，标记为已提醒
                # 检查是否所有提醒时间点都已推送
                all_done = True
                for t in schedule.reminder_times:
                    t_dt = t if isinstance(t, datetime) else datetime.fromisoformat(str(t))
                    reminded_set = set()
                    for ra in schedule.reminded_at:
                        ra_dt = ra if isinstance(ra, datetime) else datetime.fromisoformat(str(ra))
                        reminded_set.add(ra_dt)
                    if t_dt <= now and t_dt not in reminded_set:
                        all_done = False
                        break
                if all_done:
                    schedule.status = ScheduleStatus.REMINDED

                schedule.updated_at = now.isoformat()
                await self.store.save(schedule)
                pushed += 1

            except Exception as e:
                logger.error(f"[ReminderEngine] 推送失败 [{schedule.id}] {schedule.title}: {e}")
                failed += 1

        if pushed > 0 or failed > 0:
            logger.info(
                f"[ReminderEngine] 本轮推送: 成功 {pushed} 条, 失败 {failed} 条"
            )

    async def on_schedule_scan(self):
        """供 @on_schedule 调用的入口"""
        await self.scan_and_remind()

    # ── 内部方法 ──────────────────────────────────

    def _is_quiet_hours(self, now: datetime) -> bool:
        """检查是否在静默时段"""
        qs = self.config.get("quiet_hours_start", 23)
        qe = self.config.get("quiet_hours_end", 7)
        return now.hour >= qs or now.hour < qe

    def _build_reminder_msg(self, s: Schedule, rt: datetime, now: datetime) -> str:
        """构造提醒消息"""
        delta = s.start_time - now
        total_seconds = delta.total_seconds()

        if total_seconds < 0:
            time_str = "⚠️ 已开始/已过期"
        elif delta.days > 0:
            h = delta.seconds // 3600
            time_str = f"{delta.days} 天 {h} 小时后开始"
        else:
            h = int(total_seconds) // 3600
            m = (int(total_seconds) % 3600) // 60
            if h > 0:
                time_str = f"{h} 小时 {m} 分钟后开始"
            else:
                time_str = f"{m} 分钟后开始"

        lines = [
            f"⏰ {s.priority_level}优先级提醒",
            f"",
            f"📌 **{s.title}**",
            f"⏱ {time_str}",
            f"🕐 开始时间: {s.start_time.strftime('%Y-%m-%d %H:%M')}",
            f"⏳ 预估耗时: {s.duration_minutes} 分钟",
            f"📊 综合评分: {s.composite_score:.1f} / 10",
        ]
        if s.description:
            lines.insert(3, f"📝 {s.description}")

        return "\n".join(lines)
