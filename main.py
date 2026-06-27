# -*- coding: utf-8 -*-
"""
AstrBot 智能日程提醒插件

在私聊中接收用户的日程描述，调用 LLM（DeepSeek）自动：
- 解析自然语言 → 结构化日程
- 标定 6 维度权重（重要性/紧急度/不可逆性/准备成本/他人依赖/弹性）
- 预估耗时
- 按优先级 + 耗时动态计算提醒时间点
- 定时扫描并主动推送提醒

命令：
  /schedules    查看全部待办日程（按优先级排序）
  /top [n]      查看优先级最高的前 N 条日程
  /schedule_help 显示帮助信息

命令：
  /sradd <描述>  添加日程（LLM 自动解析时间、标定权重、预估耗时）
  /schedules    查看全部待办日程（按优先级排序）
  /top [n]      查看优先级最高的前 N 条日程
  /schedule_help 显示帮助信息

自然语言查询：
  "这周有什么考试？"          → Agent 调用 query_schedules tool
  "取消明天的数学考试"         → Agent 调用 cancel_schedule tool
"""

import asyncio
import re
import sys
import os
from datetime import datetime, timedelta

from astrbot.api.event import filter, AstrMessageEvent, MessageChain
from astrbot.api.star import Context, Star
from astrbot.api import logger, AstrBotConfig

# 兼容两种加载方式
try:
    from .src.models import Schedule, WeightBreakdown, ScheduleStatus, ScheduleCategory, TaskType
    from .src.llm_parser import LLMScheduleParser
    from .src.schedule_store import ScheduleStore
    from .src.reminder_engine import ReminderEngine
    from .src.weight_strategy import calculate_reminder_times
    from .src.knapsack_solver import solve_knapsack
except ImportError:
    _plugin_dir = os.path.dirname(os.path.abspath(__file__))
    if _plugin_dir not in sys.path:
        sys.path.insert(0, _plugin_dir)
    from src.models import Schedule, WeightBreakdown, ScheduleStatus, ScheduleCategory, TaskType
    from src.llm_parser import LLMScheduleParser
    from src.schedule_store import ScheduleStore
    from src.reminder_engine import ReminderEngine
    from src.weight_strategy import calculate_reminder_times
    from src.knapsack_solver import solve_knapsack


class ScheduleReminder(Star):
    """智能日程提醒插件"""

    def __init__(self, context: Context, config: AstrBotConfig = None):
        super().__init__(context)
        self.config = config or {}
        # Store 和 Parser 需要 Star 实例（用于 KV 和 LLM 调用）
        self.store = ScheduleStore(self)
        self.parser = LLMScheduleParser(context)
        self.engine = ReminderEngine(context, self.store, self.config)
        self._scan_task = None
        # 撤回栈：user_id -> {task_id, action, old_values}
        self._undo_stack: dict[str, dict] = {}

        # 将 config 中的权重系数注入到 Schedule 类
        self._apply_weight_config()

    def _apply_weight_config(self):
        """将 WebUI 配置的权重系数注入 Schedule 类"""
        Schedule.WEIGHT_IMPORTANCE = float(self.config.get("weight_importance", 0.30))
        Schedule.WEIGHT_URGENCY = float(self.config.get("weight_urgency", 0.25))
        Schedule.WEIGHT_IRREVERSIBILITY = float(self.config.get("weight_irreversibility", 0.20))
        Schedule.WEIGHT_PREP_COST = float(self.config.get("weight_prep_cost", 0.10))
        Schedule.WEIGHT_DEPENDENCY = float(self.config.get("weight_dependency", 0.10))
        Schedule.WEIGHT_FLEXIBILITY = float(self.config.get("weight_flexibility", 0.05))

    # ── 生命周期 ──────────────────────────────────────

    async def initialize(self):
        """插件加载时调用：启动后台异步扫描任务"""
        interval_seconds = int(self.config.get("reminder_check_interval_seconds", 60))
        self._scan_task = asyncio.create_task(self._scan_loop(interval_seconds))
        logger.info(
            f"[ScheduleReminder] 后台扫描已启动，间隔 {interval_seconds}s"
        )

        # 启动后立即执行一次扫描
        asyncio.create_task(self._initial_scan())

        logger.info("[ScheduleReminder] 插件初始化完成 ✅")

    async def _initial_scan(self):
        """初始化后延迟 3 秒执行首次扫描（等框架就绪）"""
        await asyncio.sleep(3)
        try:
            await self.engine.scan_and_remind()
        except Exception as e:
            logger.error(f"[ScheduleReminder] 首次扫描异常: {e}")

    async def _scan_loop(self, interval_seconds: int):
        """后台扫描循环，使用 asyncio.sleep 实现，兼容所有 async 环境"""
        while True:
            try:
                await asyncio.sleep(interval_seconds)
                await self.engine.scan_and_remind()
            except asyncio.CancelledError:
                logger.info("[ScheduleReminder] 扫描循环已取消")
                break
            except Exception as e:
                logger.error(f"[ScheduleReminder] 定时扫描异常: {e}", exc_info=True)
                await asyncio.sleep(5)  # 出错后短暂等待再继续

    async def terminate(self):
        """插件卸载时调用：取消后台定时任务"""
        if self._scan_task:
            self._scan_task.cancel()
            try:
                await self._scan_task
            except asyncio.CancelledError:
                pass
            logger.info("[ScheduleReminder] 后台扫描任务已取消")

        logger.info("[ScheduleReminder] 插件已卸载")

    # ── 1. /sradd 写入日程 ────────────────────────────

    @filter.command("sradd")
    @filter.event_message_type(filter.EventMessageType.PRIVATE_MESSAGE)
    async def sradd_cmd(self, event: AstrMessageEvent):
        """
        /sradd <事件描述> — 添加日程。
        LLM 自动解析描述文本，提取时间、标定权重、预估耗时。
        """
        msg = event.message_str.strip()
        user_id = event.get_sender_id()
        logger.debug(f"[ScheduleReminder] #sradd 触发: user={user_id} msg={msg[:100]}")

        description = self._extract_cmd_arg(msg, "sradd")
        logger.debug(f"[ScheduleReminder] #sradd 参数: user={user_id} desc={description[:100]}")

        if not description:
            yield event.plain_result(
                "❌ 请在指令后写上日程描述。\n"
                "例如：#sradd 明天下午3点数学考试"
            )
            return

        umo = event.unified_msg_origin

        # 调用 LLM 解析
        yield event.plain_result("🔍 正在分析你的日程...")
        try:
            now = datetime.now()
            schedules = await self.parser.parse(description, umo, current_time=now)
            logger.debug(f"[ScheduleReminder] LLM 解析完成: {len(schedules)} 条日程")
        except Exception as e:
            logger.error(f"[ScheduleReminder] LLM 解析失败 [{user_id}]: {e}")
            yield event.plain_result(
                "❌ 日程解析失败，请重试或使用更明确的描述。\n"
                "例如：/sradd 明天下午3点数学考试"
            )
            return

        if not schedules:
            yield event.plain_result(
                "🤔 没有识别到明确的日程信息。\n"
                "请告诉我具体的时间和事项，例如：\n"
                "/sradd 明天下午3点到5点 数学期末考试"
            )
            return

        # 设置用户信息 + 分类处理
        for s in schedules:
            s.user_id = user_id
            s.umo = umo
            if s.duration_minutes <= 0:
                s.duration_minutes = int(self.config.get("default_advance_minutes", 30))
            # 仅 reminder 计算提醒时间点
            if s.task_type == TaskType.REMINDER and s.start_time:
                s.reminder_times = calculate_reminder_times(s, now)
            # schedule 若无 deadline，用 start_time 兜底
            if s.task_type == TaskType.SCHEDULE and s.deadline is None and s.start_time:
                s.deadline = s.start_time

        # 存储
        for s in schedules:
            await self.store.save(s)

        # 构造确认消息（按优先级排序）
        schedules.sort(key=lambda x: x.composite_score, reverse=True)
        lines = ["✅ 已记录以下日程（按优先级排序）：", ""]
        for i, s in enumerate(schedules, 1):
            type_icon = "🔔" if s.task_type == TaskType.REMINDER else "📋"
            if s.task_type == TaskType.REMINDER:
                time_str = s.start_time.strftime('%m/%d %H:%M') if s.start_time else "待定"
                time_label = f"🕐 {time_str}"
            else:
                ddl_str = s.deadline.strftime('%m/%d %H:%M') if s.deadline else "?"
                time_label = f"⏰ ddl={ddl_str}"
            lines.append(
                f"  {i}. {s.priority_level} {type_icon} **{s.title}**"
            )
            lines.append(f"     {time_label} | ⏳ 约{s.duration_minutes}min | 📊 {s.composite_score:.1f}分 | 💰 value={s.dynamic_value:.1f}")
            if s.description:
                lines.append(f"     📝 {s.description}")
        lines.append("")
        lines.append("💡 /schedules 查看全部 | /top N 只看前N条 | 也可自然语言问我")

        yield event.plain_result("\n".join(lines))

    # ── 2. 命令：查看日程 ────────────────────────────

    @filter.command("schedules")
    @filter.event_message_type(filter.EventMessageType.PRIVATE_MESSAGE)
    async def schedules_cmd(self, event: AstrMessageEvent):
        """显示所有待办日程（按优先级排序）"""
        user_id = event.get_sender_id()
        logger.debug(f"[ScheduleReminder] /schedules 触发: user={user_id}")
        await self.store.refresh_cache(user_id)
        schedules = self.store.get_user_schedules_sync(user_id)
        pending = [s for s in schedules if s.status == ScheduleStatus.PENDING]

        if not pending:
            yield event.plain_result("📭 暂无待办日程。试着告诉我你的安排吧！")
            return

        pending.sort(key=lambda x: x.composite_score, reverse=True)
        reminder_count = sum(1 for s in pending if s.task_type == TaskType.REMINDER)
        schedule_count = sum(1 for s in pending if s.task_type == TaskType.SCHEDULE)
        lines = [f"📋 待办日程（共 {len(pending)} 条：🔔{reminder_count}提醒 📋{schedule_count}规划）：", ""]
        for i, s in enumerate(pending, 1):
            type_icon = "🔔" if s.task_type == TaskType.REMINDER else "📋"
            if s.task_type == TaskType.REMINDER:
                time_str = s.start_time.strftime('%m/%d %H:%M') if s.start_time else "?"
            else:
                time_str = s.deadline.strftime('ddl=%m/%d %H:%M') if s.deadline else "?"
            if s.task_type == TaskType.REMINDER and s.start_time:
                delta = s.start_time - datetime.now()
                if delta.total_seconds() < 0:
                    remain = "已过期"
                elif delta.days > 0:
                    remain = f"{delta.days}天后"
                else:
                    h = delta.seconds // 3600
                    m = (delta.seconds % 3600) // 60
                    remain = f"{h}h{m}min后" if h else f"{m}min后"
            elif s.task_type == TaskType.SCHEDULE and s.deadline:
                delta = s.deadline - datetime.now()
                if delta.total_seconds() < 0:
                    remain = "已过期"
                elif delta.days > 0:
                    remain = f"{delta.days}天后截止"
                else:
                    h = delta.seconds // 3600
                    m = (delta.seconds % 3600) // 60
                    remain = f"{h}h{m}min后截止" if h else f"{m}min后截止"
            else:
                remain = ""

            lines.append(
                f"  {i}. {s.priority_level} {type_icon} **{s.title}**"
            )
            if s.task_type == TaskType.REMINDER:
                lines.append(
                    f"     🕐 {time_str} ({remain}) | ⏳{s.duration_minutes}min | 📊{s.composite_score:.1f}分 | 💰{s.dynamic_value:.1f}"
                )
            else:
                lines.append(
                    f"     ⏰ {time_str} ({remain}) | ⏳{s.duration_minutes}min | 📊{s.composite_score:.1f}分 | 💰{s.dynamic_value:.1f}"
                )
        yield event.plain_result("\n".join(lines))

    @filter.command("top")
    @filter.event_message_type(filter.EventMessageType.PRIVATE_MESSAGE)
    async def top_cmd(self, event: AstrMessageEvent):
        """
        /top [n] — 显示优先级最高的前 N 条日程。
        未指定 n 则取配置默认值。
        """
        user_id = event.get_sender_id()
        msg = event.message_str.strip()
        logger.debug(f"[ScheduleReminder] /top 触发: user={user_id} msg={msg}")
        parts = msg.split()

        # 解析 n
        default_n = int(self.config.get("default_query_top_n", 5))
        n = default_n
        if len(parts) > 1:
            try:
                n = int(parts[1])
                n = max(1, min(n, 50))
            except ValueError:
                pass

        await self.store.refresh_cache(user_id)
        schedules = self.store.get_user_schedules_sync(user_id)
        pending = [s for s in schedules if s.status == ScheduleStatus.PENDING]

        if not pending:
            yield event.plain_result("📭 暂无待办日程。")
            return

        pending.sort(key=lambda x: x.composite_score, reverse=True)
        pending = pending[:n]

        lines = [f"📋 优先级 Top {len(pending)}：", ""]
        for i, s in enumerate(pending, 1):
            type_icon = "🔔" if s.task_type == TaskType.REMINDER else "📋"
            if s.task_type == TaskType.REMINDER:
                time_str = s.start_time.strftime('%m/%d %H:%M') if s.start_time else "?"
                time_label = f"🕐{time_str}"
            else:
                ddl_str = s.deadline.strftime('%m/%d %H:%M') if s.deadline else "?"
                time_label = f"⏰ddl={ddl_str}"
            lines.append(
                f"  {i}. {s.priority_level} {type_icon} **{s.title}** → {time_label}"
                f" ({s.composite_score:.1f}分 | 💰{s.dynamic_value:.1f} | ⏳{s.duration_minutes}min)"
            )
        yield event.plain_result("\n".join(lines))

    @filter.command("schedule_help")
    @filter.event_message_type(filter.EventMessageType.PRIVATE_MESSAGE)
    async def help_cmd(self, event: AstrMessageEvent):
        """显示帮助信息"""
        help_text = """📋 **智能日程提醒 — 使用指南**

**添加日程**：
  #sradd 明天下午3点数学考试          → 提醒型
  #sradd 第三天前复习数学              → 规划型
  #sradd 买算法导论                    → 自动推断ddl

**查询日程**：
  #schedules — 全部待办 | #top 3 — Top 3 | #schedule_help — 帮助

**背包调度**：
  #srplan 3h — 空闲时间背包规划 | #srvalue — 价值明细
  #srdone 复习数学 — LLM匹配并标记完成（可匹配提醒型）
  #srprogress 大作业 60 — 记录进度（仅规划型）
  #srundo — 撤回上一次 done/progress 操作

**测试工具**：
  #srclear confirm — 一键清除所有待办
  #srddl 1h — 所有任务时间线前移1h（deadline/start_time提前）

**自然语言**：
  "这周有考试吗？" → Agent 查询  |  "取消明天的聚餐"

**符号**：🔔提醒型 📋规划型  💰value=reward+动态penalty"""
        yield event.plain_result(help_text)

    # ── 3. 背包调度命令 ──────────────────────────────

    @filter.command("srplan")
    @filter.event_message_type(filter.EventMessageType.PRIVATE_MESSAGE)
    async def srplan_cmd(self, event: AstrMessageEvent):
        """
        #srplan [time] — 在可用时间内，用背包算法给出最优任务安排。
        time 格式: 1d2h3m / 3h / 45m / 2h30m / 纯数字(默认小时)
        """
        user_id = event.get_sender_id()
        msg = event.message_str.strip()
        logger.debug(f"[ScheduleReminder] #srplan 触发: user={user_id} msg={msg}")

        # 解析时间
        capacity = self._parse_duration(msg)
        if capacity <= 0:
            yield event.plain_result(
                "❓ 请指定可用时间。\n"
                "例如：#srplan 3h 或 #srplan 1h30m 或 #srplan 2"
            )
            return

        await self.store.refresh_cache(user_id)
        all_schedules = self.store.get_user_schedules_sync(user_id)
        pending = [s for s in all_schedules if s.status == ScheduleStatus.PENDING]

        # 只对 schedule 类型跑背包
        schedulable = [s for s in pending if s.task_type == TaskType.SCHEDULE]
        reminders = [s for s in pending if s.task_type == TaskType.REMINDER]

        if not schedulable:
            yield event.plain_result(
                "📋 没有可规划的任务。\n"
                "用 #sradd 添加需要安排时间的任务吧（如 #sradd 复习数学）"
            )
            return

        result = solve_knapsack(schedulable, capacity)

        # 构造输出
        lines = [f"📊 {self._format_minutes(capacity)}空闲最优安排（背包求解）：", ""]
        lines.append("✅ 建议完成（按性价比排序）：")
        if result["selected"]:
            for i, t in enumerate(result["selected"], 1):
                lines.append(
                    f"  {i}. {t.priority_level} {t.title} "
                    f"({self._format_minutes(t.weight)} | value={t.dynamic_value:.1f})"
                )
        else:
            lines.append("  （无任务可放入该时间窗口）")

        lines.append("")
        lines.append(
            f"⏱ 已安排: {self._format_minutes(result['total_time'])} / "
            f"{self._format_minutes(capacity)} | "
            f"剩余: {self._format_minutes(result['remaining_time'])}"
        )

        if result["rejected"]:
            lines.append("")
            lines.append("❌ 建议放弃：")
            for t in result["rejected"]:
                if t.weight > capacity:
                    reason = "单任务超时"
                else:
                    reason = "性价比低（背包最优解未选中）"
                ddl_info = ""
                if t.deadline:
                    d = t.deadline
                    ddl_info = f" | ddl={d.strftime('%m/%d %H:%M')}"
                logger.debug(
                    f"[ScheduleReminder] rejected: {t.title} weight={t.weight} "
                    f"value={t.dynamic_value:.1f} reason={reason}"
                )
                lines.append(
                    f"  • {t.title} ({self._format_minutes(t.weight)}{ddl_info}) — {reason}"
                )

        # 提醒类任务摘要
        if reminders:
            lines.append("")
            lines.append(f"🔔 固定时间提醒（{len(reminders)}条，不占规划时间）：")
            for t in sorted(reminders, key=lambda x: x.start_time or datetime.max)[:3]:
                ts = t.start_time.strftime('%m/%d %H:%M') if t.start_time else "待定"
                lines.append(f"  • {t.title} @ {ts}")

        lines.append("")
        lines.append("💡 完成后 #srdone <关键词> | 进度 #srprogress <关键词> <分钟> | 价值明细 #srvalue")

        yield event.plain_result("\n".join(lines))

    @filter.command("srvalue")
    @filter.event_message_type(filter.EventMessageType.PRIVATE_MESSAGE)
    async def srvalue_cmd(self, event: AstrMessageEvent):
        """查看所有任务的 reward/penalty/value 明细"""
        user_id = event.get_sender_id()
        await self.store.refresh_cache(user_id)
        all_schedules = self.store.get_user_schedules_sync(user_id)
        pending = [s for s in all_schedules if s.status == ScheduleStatus.PENDING]
        pending.sort(key=lambda x: x.dynamic_value, reverse=True)

        if not pending:
            yield event.plain_result("📭 暂无待办任务。")
            return

        lines = [f"📊 任务价值明细（按 dynamic_value 降序，共{len(pending)}条）：", ""]
        for i, t in enumerate(pending, 1):
            type_icon = "🔔" if t.task_type == TaskType.REMINDER else "📋"
            if t.task_type == TaskType.REMINDER:
                time_info = f"@ {t.start_time.strftime('%m/%d %H:%M')}" if t.start_time else ""
            else:
                time_info = f"ddl={t.deadline.strftime('%m/%d %H:%M')}" if t.deadline else ""
            lines.append(
                f"  {i}. {t.priority_level} {type_icon} {t.title} "
                f"→ value={t.dynamic_value:.1f} (reward={t.reward:.1f} + penalty={t.dynamic_penalty:.1f})"
                f" | {self._format_minutes(t.weight)} {time_info}"
            )
        yield event.plain_result("\n".join(lines))

    @filter.command("srdone")
    @filter.event_message_type(filter.EventMessageType.PRIVATE_MESSAGE)
    async def srdone_cmd(self, event: AstrMessageEvent):
        """#srdone <描述> — LLM 匹配并标记任务完成"""
        user_id = event.get_sender_id()
        msg = event.message_str.strip()
        desc = self._extract_cmd_arg(msg, "srdone")
        logger.debug(f"[ScheduleReminder] #srdone: user={user_id} desc={desc}")

        if not desc:
            yield event.plain_result("❌ 请指定要完成的任务。\n例如：#srdone 复习数学")
            return

        await self.store.refresh_cache(user_id)
        schedules = self.store.get_user_schedules_sync(user_id)
        pending = [s for s in schedules if s.status == ScheduleStatus.PENDING]
        if not pending:
            yield event.plain_result("📭 暂无待办任务。")
            return

        # LLM 匹配（含已完成任务供参考）
        all_tasks = self.store.get_user_schedules_sync(user_id)
        matched = await self._llm_match_task(desc, all_tasks, event)
        if matched is None:
            yield event.plain_result(
                f"🤔 不太确定你想完成哪个任务。\n"
                f"用 #schedules 查看当前任务列表，或描述得更具体些。"
            )
            return

        # 保存撤回信息
        self._undo_stack[user_id] = {
            "task_id": matched.id,
            "action": "srdone",
            "old_status": matched.status,
        }
        matched.status = ScheduleStatus.COMPLETED
        matched.updated_at = datetime.now().isoformat()
        await self.store.save(matched)
        yield event.plain_result(
            f"✅ 已标记完成：{matched.title}\n"
            f"   移除了 {self._format_minutes(matched.weight)} 的占用。\n"
            f"   💡 误操作？输入 #srundo 撤回"
        )

    @filter.command("srprogress")
    @filter.event_message_type(filter.EventMessageType.PRIVATE_MESSAGE)
    async def srprogress_cmd(self, event: AstrMessageEvent):
        """#srprogress <自然语言描述> — LLM 匹配任务 + 理解进度 + 估算耗时
        支持：'#srprogress 大作业 30' 或 '#srprogress 大作业规划好了大体思路和初步架构'
        后者由 LLM 自动估算相当于多少分钟的进度。
        """
        user_id = event.get_sender_id()
        msg = event.message_str.strip()
        body = self._extract_cmd_arg(msg, "srprogress")
        logger.debug(f"[ScheduleReminder] #srprogress: user={user_id} body={body}")

        if not body:
            yield event.plain_result(
                "❌ 格式：#srprogress <任务描述> [分钟数或进度描述]\n"
                "例如：#srprogress 复习数学 60\n"
                "      #srprogress 大作业规划好了大体思路和初步架构"
            )
            return

        # 尝试解析：最后一个词是否是纯分钟数
        parts = body.rsplit(maxsplit=1)
        explicit_minutes = None
        task_desc = body
        if len(parts) >= 2:
            try:
                explicit_minutes = int(parts[1])
                task_desc = parts[0].strip()
            except ValueError:
                dur = self._parse_duration(parts[1])
                if dur > 0:
                    explicit_minutes = dur
                    task_desc = parts[0].strip()

        await self.store.refresh_cache(user_id)
        schedules = self.store.get_user_schedules_sync(user_id)
        # #srprogress 只对 schedule 型待办任务有效（提醒任务不能部分完成）
        pending_schedule = [
            s for s in schedules
            if s.status == ScheduleStatus.PENDING and s.task_type == TaskType.SCHEDULE
        ]
        if not pending_schedule:
            yield event.plain_result(
                "📭 没有可记录进度的规划型任务。\n"
                "提醒型任务(🔔)使用 #srdone 标记完成。"
            )
            return

        # LLM 匹配：schedule pending 为主 + 已完成作参考
        matched = await self._llm_match_task(task_desc, schedules, event)
        if matched is None or matched.task_type != TaskType.SCHEDULE:
            yield event.plain_result(
                f"🤔 不太确定你说的是哪个规划任务。\n"
                f"提醒型任务(🔔)不支持进度，请用 #srdone 标记完成。\n"
                f"用 #schedules 查看任务列表。"
            )
            return

        # 确定分钟数
        if explicit_minutes is not None:
            minutes = explicit_minutes
        else:
            # 自然语言进度 → LLM 估算
            minutes = await self._llm_estimate_progress(body, matched, event)
            if minutes <= 0:
                yield event.plain_result(
                    "🤔 无法估算该进度描述的耗时，请手动指定分钟数。\n"
                    f"例如：#srprogress {task_desc} 30"
                )
                return

        # 保存撤回信息
        self._undo_stack[user_id] = {
            "task_id": matched.id,
            "action": "srprogress",
            "old_progress": matched.progress_minutes,
            "added_minutes": minutes,
        }
        matched.progress_minutes += minutes
        matched.updated_at = datetime.now().isoformat()
        await self.store.save(matched)

        yield event.plain_result(
            f"📝 已记录：{matched.title}\n"
            f"   投入 +{self._format_minutes(minutes)}"
            f"（累计 {self._format_minutes(matched.progress_minutes)}"
            f" / 预估 {self._format_minutes(matched.duration_minutes)}）\n"
            f"   剩余约 {self._format_minutes(matched.effective_duration)}\n"
            f"   💡 误操作？输入 #srundo 撤回"
        )

    @filter.command("srundo")
    @filter.event_message_type(filter.EventMessageType.PRIVATE_MESSAGE)
    async def srundo_cmd(self, event: AstrMessageEvent):
        """#srundo — 撤回上一次 #srdone 或 #srprogress 操作"""
        user_id = event.get_sender_id()
        logger.debug(f"[ScheduleReminder] #srundo: user={user_id}")

        undo = self._undo_stack.pop(user_id, None)
        if not undo:
            yield event.plain_result("🤷 没有可撤回的操作。")
            return

        await self.store.refresh_cache(user_id)
        task = await self.store.get_schedule_by_id(user_id, undo["task_id"])
        if not task:
            yield event.plain_result("⚠️ 原任务已不存在，无法撤回。")
            return

        action = undo["action"]
        if action == "srdone":
            task.status = undo["old_status"]
            msg = f"↩ 已撤回完成标记：{task.title}"
        elif action == "srprogress":
            task.progress_minutes = undo["old_progress"]
            msg = (
                f"↩ 已撤回到上次进度：{task.title}\n"
                f"   恢复了 {self._format_minutes(undo['added_minutes'])}"
                f"（当前 {self._format_minutes(task.progress_minutes)}"
                f" / 预估 {self._format_minutes(task.duration_minutes)}）"
            )
        else:
            yield event.plain_result("🤷 未知操作类型，无法撤回。")
            return

        task.updated_at = datetime.now().isoformat()
        await self.store.save(task)
        yield event.plain_result(msg)

    async def _llm_estimate_progress(self, desc: str, task: Schedule, event) -> int:
        """LLM 根据自然语言进度描述，估算相当于多少分钟"""
        prompt = f"""用户报告了以下任务的进度，请估算相当于多少分钟的工作量。

任务：{task.title}（总预估耗时 {task.duration_minutes} 分钟）
已投入：{task.progress_minutes} 分钟
进度描述：{desc}

规则：
- 根据描述判断完成了多少比例的工作，换算为分钟
- 例如："大体思路和初步架构" ≈ 总耗时的 20-30%
- 例如："做完了一半" ≈ 50%
- 例如："快做完了只剩收尾" ≈ 80-90%
- 只输出整数分钟数，不要其他文字"""

        try:
            provider_id = await self.context.get_current_chat_provider_id(umo=event.unified_msg_origin)
            if not provider_id:
                return 0
            resp = await self.context.llm_generate(
                chat_provider_id=provider_id,
                prompt=prompt,
            )
            text = resp.completion_text.strip()
            match = re.search(r'\d+', text)
            minutes = int(match.group()) if match else 0
            logger.debug(
                f"[ScheduleReminder] LLM progress estimate: desc={desc[:50]} → {minutes}min"
            )
            return min(minutes, task.duration_minutes)  # 不超过总耗时
        except Exception as e:
            logger.warning(f"[ScheduleReminder] LLM 进度估算失败: {e}")
            return 0

    @filter.command("srclear")
    @filter.event_message_type(filter.EventMessageType.PRIVATE_MESSAGE)
    async def srclear_cmd(self, event: AstrMessageEvent):
        """#srclear — 一键清理所有待办任务（仅用于测试）"""
        user_id = event.get_sender_id()
        msg = event.message_str.strip()
        logger.debug(f"[ScheduleReminder] #srclear: user={user_id}")

        await self.store.refresh_cache(user_id)
        schedules = self.store.get_user_schedules_sync(user_id)
        pending = [s for s in schedules if s.status == ScheduleStatus.PENDING]
        if not pending:
            yield event.plain_result("📭 暂无待办任务。")
            return

        # 二次确认
        confirm = self._extract_cmd_arg(msg, "srclear")
        if confirm.strip().lower() != "confirm":
            yield event.plain_result(
                f"⚠️ 将清除 {len(pending)} 条待办任务。\n"
                f"确认请输入：#srclear confirm"
            )
            return

        for s in pending:
            s.status = ScheduleStatus.CANCELLED
            s.updated_at = datetime.now().isoformat()
            await self.store.save(s)

        yield event.plain_result(f"✅ 已清除 {len(pending)} 条待办任务。")

    @filter.command("srddl")
    @filter.event_message_type(filter.EventMessageType.PRIVATE_MESSAGE)
    async def srddl_cmd(self, event: AstrMessageEvent):
        """#srddl <time> — 将全部待办任务的时间提前到指定时间后（测试用）
        schedule 类型→缩短 deadline；reminder 类型→提前 start_time
        """
        user_id = event.get_sender_id()
        msg = event.message_str.strip()
        body = self._extract_cmd_arg(msg, "srddl")
        logger.debug(f"[ScheduleReminder] #srddl: user={user_id} body={body}")

        if not body:
            yield event.plain_result(
                "❌ 请指定时间。\n"
                "例如：#srddl 1h (所有任务时间设为1小时后)\n"
                "      #srddl 30m (所有任务时间设为30分钟后)"
            )
            return

        offset_minutes = self._parse_duration(body)
        if offset_minutes <= 0:
            yield event.plain_result("❌ 时间格式无效。支持：1d2h3m / 3h / 45m 等")
            return

        await self.store.refresh_cache(user_id)
        schedules = self.store.get_user_schedules_sync(user_id)
        pending = [s for s in schedules if s.status == ScheduleStatus.PENDING]
        if not pending:
            yield event.plain_result("📭 暂无待办任务。")
            return

        # 将每个任务的时间线前移（缩短 deadline/start_time）
        now = datetime.now()
        schedule_count = 0
        reminder_count = 0
        for s in pending:
            if s.task_type == TaskType.SCHEDULE and s.deadline:
                s.deadline = s.deadline - timedelta(minutes=offset_minutes)
                schedule_count += 1
            elif s.task_type == TaskType.REMINDER and s.start_time:
                s.start_time = s.start_time - timedelta(minutes=offset_minutes)
                s.reminder_times = calculate_reminder_times(s, now)
                reminder_count += 1
            s.updated_at = now.isoformat()
            await self.store.save(s)

        yield event.plain_result(
            f"✅ 已前移 {len(pending)} 条任务时间线（-{self._format_minutes(offset_minutes)}）：\n"
            f"   📋 {schedule_count}条规划 → deadline 提前\n"
            f"   🔔 {reminder_count}条提醒 → start_time 提前 + 重算提醒点"
        )

    # ── LLM 任务匹配 ──────────────────────────────────

    async def _llm_match_task(self, desc: str, candidates: list[Schedule], event) -> Schedule | None:
        """用 LLM 从候选列表中匹配用户描述的任务。
        优先 pending 任务，辅以最近完成的任务作参考（用于识别"已完成"的情况）。
        """
        if not candidates:
            return None
        if len(candidates) == 1:
            return candidates[0]

        pending = [c for c in candidates if c.status == ScheduleStatus.PENDING]
        recently_done = [
            c for c in candidates
            if c.status in (ScheduleStatus.COMPLETED, ScheduleStatus.CANCELLED)
        ]
        # 按更新时间倒序，取最近3条
        recently_done.sort(key=lambda c: c.updated_at, reverse=True)
        recently_done = recently_done[:3]

        # pending 放前面，已完成附在后面供参考
        candidates_ordered = pending[:12]
        for ref in recently_done:
            if ref not in candidates_ordered:
                candidates_ordered.append(ref)

        if not candidates_ordered:
            return None

        candidate_list = "\n".join(
            f"{i}. {'[待办]' if c.status == ScheduleStatus.PENDING else '[已完成]'} "
            f"[{c.task_type}] {c.title} (耗时{c.duration_minutes}min, score={c.composite_score:.0f})"
            for i, c in enumerate(candidates_ordered)
        )
        prompt = f"""从以下任务列表中找出用户想操作的任务，只返回序号数字。

用户描述：{desc}

任务列表：
{candidate_list}

规则：
- 优先匹配"待办"任务
- 如果用户描述明显匹配某个"已完成"任务 → 返回 -2（表示该任务已完成）
- 如果待办都不匹配 → 返回 -1"""

        try:
            provider_id = await self.context.get_current_chat_provider_id(umo=event.unified_msg_origin)
            if not provider_id:
                # fallback: keyword match
                for c in candidates_ordered:
                    if c.status == ScheduleStatus.PENDING and desc.lower() in c.title.lower():
                        return c
                return None
            resp = await self.context.llm_generate(
                chat_provider_id=provider_id,
                prompt=prompt,
            )
            text = resp.completion_text.strip()
            match = re.search(r'-?\d+', text)
            idx = int(match.group()) if match else -1
            logger.debug(f"[ScheduleReminder] LLM match: desc={desc} → idx={idx}/{len(candidates_ordered)}")
            if idx == -2:
                # LLM 认为该任务已完成
                logger.debug(f"[ScheduleReminder] LLM match: task already completed")
                return None  # 返回 None 让上层提示
            if 0 <= idx < len(candidates_ordered):
                matched = candidates_ordered[idx]
                if matched.status != ScheduleStatus.PENDING:
                    logger.debug(f"[ScheduleReminder] LLM match: matched non-pending task")
                    return None  # 匹配到已完成任务，返回 None
                return matched
        except Exception as e:
            logger.warning(f"[ScheduleReminder] LLM 匹配失败: {e}，回退到关键词匹配")
            for c in candidates_ordered:
                if c.status == ScheduleStatus.PENDING and desc.lower() in c.title.lower():
                    return c

        try:
            provider_id = await self.context.get_current_chat_provider_id(umo=event.unified_msg_origin)
            if not provider_id:
                return candidates_ordered[0] if candidates_ordered else None
            resp = await self.context.llm_generate(
                chat_provider_id=provider_id,
                prompt=prompt,
            )
            text = resp.completion_text.strip()
            match = re.search(r'-?\d+', text)
            idx = int(match.group()) if match else -1
            logger.debug(f"[ScheduleReminder] LLM match: desc={desc} → idx={idx}/{len(candidates_ordered)}")
            if 0 <= idx < len(candidates_ordered):
                return candidates_ordered[idx]
        except Exception as e:
            logger.warning(f"[ScheduleReminder] LLM 匹配失败: {e}，回退到关键词匹配")
            for c in candidates_ordered:
                if desc.lower() in c.title.lower():
                    return c

        return None

    # ── 工具方法 ──────────────────────────────────

    @staticmethod
    def _parse_duration(text: str) -> int:
        """解析 '1d2h3m' / '3h' / '45m' / '2' → 总分钟数"""
        total = 0
        for match in re.finditer(r'(\d+)\s*([dhm])', text.lower()):
            num = int(match.group(1))
            unit = match.group(2)
            if unit == 'd':
                total += num * 24 * 60
            elif unit == 'h':
                total += num * 60
            elif unit == 'm':
                total += num
        if total == 0:
            try:
                # 纯数字，默认小时
                total = int(text.strip()) * 60
            except ValueError:
                pass
        return total

    @staticmethod
    def _format_minutes(minutes: int) -> str:
        """格式化分钟数为人类可读"""
        if minutes <= 0:
            return "0m"
        d = minutes // (24 * 60)
        h = (minutes % (24 * 60)) // 60
        m = minutes % 60
        parts = []
        if d: parts.append(f"{d}d")
        if h: parts.append(f"{h}h")
        if m: parts.append(f"{m}m")
        return "".join(parts) if parts else "0m"

    @staticmethod
    def _extract_cmd_arg(msg: str, cmd_name: str) -> str:
        """从消息中提取命令参数。
        AstrBot v4: @filter.command 触发时 message_str 已去除 #// 前缀，
        但命令名本身仍在。需同时兼容带前缀和不带前缀的情况。
        """
        # 先尝试带前缀匹配
        for prefix in ("#", "/"):
            full = f"{prefix}{cmd_name}"
            if msg.startswith(full):
                return msg[len(full):].strip()
        # 再尝试不带前缀：消息以命令名本身开头
        if msg.startswith(cmd_name):
            return msg[len(cmd_name):].strip()
        return msg.strip()

    # ── 4. LLM Tool：自然语言查询 ─────────────────────

    @filter.llm_tool(name="query_schedules")
    async def query_schedules(
        self,
        event: AstrMessageEvent,
        keyword: str = "",
        category: str = "",
        limit: int = 0,
    ) -> str:
        """查询用户的日程列表，按优先级排序。支持关键词过滤和数量限制。

        Args:
            keyword(string): 可选，按关键词过滤标题/描述。如 "考试"、"作业"、"聚餐"。不传则返回全部。
            category(string): 可选，按类别过滤。值为 study/social/life/other 之一。不传则不过滤类别。
            limit(int): 可选，返回前N条。不传或传0则返回全部。
        """
        user_id = event.get_sender_id()
        await self.store.refresh_cache(user_id)
        schedules = self.store.get_user_schedules_sync(user_id)
        pending = [s for s in schedules if s.status == ScheduleStatus.PENDING]

        # 过滤
        if keyword:
            kw = keyword.lower()
            pending = [s for s in pending
                       if kw in s.title.lower() or kw in s.description.lower()]
        if category:
            pending = [s for s in pending if s.category.value == category.lower()]

        # 排序
        pending.sort(key=lambda x: x.composite_score, reverse=True)
        total = len(pending)
        if limit > 0:
            pending = pending[:limit]

        if not pending:
            return "📭 没有符合条件的日程。"

        lines = [f"📋 日程 Top {len(pending)}/{total}（按优先级排序）："]
        for i, s in enumerate(pending, 1):
            type_icon = "🔔" if s.task_type == TaskType.REMINDER else "📋"
            if s.task_type == TaskType.REMINDER:
                time_str = s.start_time.strftime('%m/%d %H:%M') if s.start_time else "?"
            else:
                time_str = f"ddl={s.deadline.strftime('%m/%d %H:%M')}" if s.deadline else "?"
            lines.append(
                f"{i}. {s.priority_level} {type_icon} [{s.category.value}] {s.title} "
                f"→ {time_str} ({s.composite_score:.1f}分 | 💰{s.dynamic_value:.1f} | ⏳{s.duration_minutes}min)"
            )
        return "\n".join(lines)

    @filter.llm_tool(name="cancel_schedule")
    async def cancel_schedule(
        self,
        event: AstrMessageEvent,
        title_keyword: str,
    ) -> str:
        """按标题关键词取消日程。

        Args:
            title_keyword(string): 要取消的日程标题关键词（模糊匹配）
        """
        user_id = event.get_sender_id()
        await self.store.refresh_cache(user_id)
        schedules = self.store.get_user_schedules_sync(user_id)
        matched = [s for s in schedules
                   if s.status == ScheduleStatus.PENDING
                   and title_keyword.lower() in s.title.lower()]

        if not matched:
            return f"❌ 未找到包含「{title_keyword}」的待办日程。"
        elif len(matched) > 1:
            names = "\n".join(f"  • {s.title}" for s in matched[:5])
            return f"⚠️ 找到多个匹配日程，请更精确地指定：\n{names}"
        else:
            matched[0].status = ScheduleStatus.CANCELLED
            matched[0].updated_at = datetime.now().isoformat()
            await self.store.save(matched[0])
            return f"✅ 已取消：{matched[0].title}"
