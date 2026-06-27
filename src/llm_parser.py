# -*- coding: utf-8 -*-
"""LLM 调用封装：调用 DeepSeek 解析日程 + 标定 6 维度权重 + 预估耗时"""

import json
import re
from datetime import datetime
from typing import Optional

from astrbot.api import logger

from .models import Schedule, WeightBreakdown, ScheduleCategory, snap_to_tier, TaskType


# ── Prompt 模板 ─────────────────────────────────────────

SYSTEM_PROMPT = """你是一个日程管理助手。请分析用户的日程描述，提取结构化信息，按6个维度标定权重，并评估任务价值和类型。

## 六维度权重标定规则 (每项 0-10)

### 1. importance (重要性)
  10: 期末考试、升学考试、答辩、重要面试
  8-9: 期中考试、证书考试、正式面试、重要竞赛
  6-7: 作业截止日、小测验、课程项目提交
  4-5: 社团活动、小组讨论、班会
  2-3: 聚餐、运动、娱乐活动
  0-1: 可选琐事、无后果活动

### 2. urgency (紧急度) — 距离截止/开始时间的紧迫程度
  9-10: 1小时内 / 已过期
  7-8: 今天内
  5-6: 明天
  3-4: 本周内
  1-2: 下周及以后
  0: 无明确时间

### 3. irreversibility (不可逆性) — 错过后后果严重度
  9-10: 完全不可补救（挂科/重修）
  7-8: 难以补救（失去面试机会）
  5-6: 可补救但有代价（补交扣分）
  3-4: 轻微后果（需另约）
  0-2: 几乎无后果

### 4. prep_cost (准备成本)
  9-10: 需数天准备  7-8: 需数小时  5-6: 需1h左右  3-4: 少量准备  0-2: 无需准备

### 5. dependency (他人依赖)
  9-10: 你是关键角色  7-8: 出席影响他人  5-6: 对方依赖你  3-4: 非关键  0-2: 纯个人

### 6. flexibility (弹性) — 值越高越不可改
  9-10: 完全固定  7-8: 几乎不可改  5-6: 有窗口  3-4: 较灵活  0-2: 随时可做

## task_type 判断规则
- "reminder": 固定时间发生的"事件" → 考试、上课、面试、会议、聚餐、洗澡@指定时间、睡觉
- "schedule": 需要在期限内完成的"动作" → 复习、写作业、购买、准备、整理、做、阅读
- 边界："明天下午3点考试"→reminder；"明天下午3点前复习完"→schedule

## deadline 推断规则（schedule 类型必须输出具体 ISO datetime，绝对禁止 null/"待定"等）
1. 用户明确指定了截止时间 → 使用用户指定的精确时间
2. 学习类且存在关联考试 → deadline = 考试日 - 1天
3. 学习类无关联 → deadline = 本周日 23:59
4. 购买/事务类 → deadline = 本周日 23:59
5. "下周" → 下周日 23:59；"这几天"→3天后；"有空时"→本周日 23:59
6. 以上均无法匹配 → deadline = 当前时间 + 7天
7. ⚠️ 无论如何必须输出具体 ISO datetime，例如 "2026-06-29T23:59:00"，严禁 null/"待定"/"未知"
8. task_type="reminder" 且无法推断 start_time → 不创建此日程，从 schedules 中移除

## reward (完成收益, 0-10) — 做了能获得什么
  9-10: 决定性收益（通过考试、拿到学分）
  7-8: 显著收益（作业得分、项目推进）
  5-6: 中等收益（知识巩固、关系维护）
  3-4: 轻微收益（心情愉悦、小便利）
  0-2: 几乎无收益

## base_penalty (不完成惩罚, 0-10) — 不做会损失什么
  9-10: 严重后果（挂科、失去机会）
  7-8: 明显损失（扣分、被批评）
  5-6: 中等损失（需补做）
  3-4: 轻微损失
  0-2: 几乎无损失

## duration_minutes — 只能从以下5档中取值
  档次    基础倍率  N的范围      实际范围
  5m      5min     N∈[1,12]     5min~1h
  30m     30min    N∈[1,6]      30min~3h
  1h      60min    N∈[1,12]     1h~12h
  6h      360min   N∈[1,12]     6h~72h
  1d      1440min  N≥1          1d~∞

先选档次，再选N。如洗澡≈17min→5m×3=15min；复习≈70min→1h×1=60min；大作业≈3.5h→1h×4=240min

## 输出格式
严格按以下 JSON 格式输出（不要 markdown 代码块标记）：
{
  "schedules": [{
    "title": "日程标题",
    "description": "补充描述",
    "start_time": "YYYY-MM-DDTHH:MM:SS 或 null",
    "end_time": "YYYY-MM-DDTHH:MM:SS 或 null",
    "duration_minutes": 120,
    "importance": 8.0,
    "urgency": 7.0,
    "irreversibility": 8.5,
    "prep_cost": 6.0,
    "dependency": 3.0,
    "flexibility": 8.0,
    "category": "study",
    "task_type": "reminder",
    "reward": 9.5,
    "base_penalty": 10.0,
    "deadline": "YYYY-MM-DDTHH:MM:SS 或 null"
  }]
}

注意：
- category: study/social/life/other
- task_type: "reminder" 或 "schedule"
- deadline: schedule 类型必须输出具体 ISO datetime（如 "2026-06-29T23:59:00"），绝对禁止 null 或 "待定" 等文字；reminder 类型输出 null
- 用户可能一次描述多个日程，分别提取
- 不像日程安排则返回 {"schedules": []}"""


class LLMScheduleParser:
    """调用 LLM 解析用户日程输入"""

    def __init__(self, context):
        self.context = context

    async def parse(self, user_input: str, umo: str, current_time: Optional[datetime] = None) -> list:
        """
        调用 LLM 解析用户输入，返回 Schedule 列表。

        Args:
            user_input: 用户原始输入文本
            umo: unified_msg_origin，用于获取 provider
            current_time: 当前时间，用于 LLM 判断时间相对性

        Returns:
            解析出的 Schedule 列表
        """
        if current_time is None:
            current_time = datetime.now()

        # 1. 获取当前会话的 LLM provider ID
        try:
            provider_id = await self.context.get_current_chat_provider_id(umo=umo)
        except Exception as e:
            logger.warning(f"[ScheduleReminder] 获取 provider_id 失败: {e}，尝试使用默认 provider")
            provider_id = None

        if not provider_id:
            logger.error("[ScheduleReminder] 无法获取 LLM provider，请检查配置")
            raise RuntimeError("LLM provider 未配置，请在 AstrBot WebUI 中配置模型提供商")

        # 2. 构建 prompt
        prompt = self._build_prompt(user_input, current_time)

        # 3. 调用 LLM
        try:
            response = await self.context.llm_generate(
                chat_provider_id=provider_id,
                prompt=prompt,
            )
            text = response.completion_text
            logger.debug(f"[ScheduleReminder] LLM 原始响应: {text[:500]}")
        except Exception as e:
            logger.error(f"[ScheduleReminder] LLM 调用失败: {e}")
            raise RuntimeError(f"LLM 调用失败: {e}")

        # 4. 解析 JSON 响应
        schedules = self._parse_response(text, user_input, umo)

        # 5. 设置默认值
        now_str = current_time.isoformat()
        for s in schedules:
            s.raw_text = user_input
            s.umo = umo
            s.created_at = now_str
            s.updated_at = now_str

        return schedules

    def _build_prompt(self, user_input: str, current_time: datetime) -> str:
        return f"""{SYSTEM_PROMPT}

## 用户输入
{user_input}

## 当前时间
{current_time.strftime('%Y-%m-%dT%H:%M:%S')} ({current_time.strftime('%A')})"""

    def _parse_response(self, text: str, user_input: str, umo: str) -> list:
        """解析 LLM 返回的 JSON，含容错处理"""
        # 尝试提取 JSON（有时 LLM 会用 markdown 代码块包裹）
        json_text = text.strip()

        # 去掉 markdown 代码块标记
        code_block_match = re.search(r'```(?:json)?\s*\n?(.*?)\n?```', text, re.DOTALL)
        if code_block_match:
            json_text = code_block_match.group(1).strip()

        # 尝试找到 JSON 起始位置
        brace_start = json_text.find('{')
        if brace_start > 0:
            json_text = json_text[brace_start:]

        try:
            data = json.loads(json_text)
        except json.JSONDecodeError as e:
            logger.warning(f"[ScheduleReminder] JSON 解析失败: {e}，尝试修复...")
            # 尝试修复常见问题：尾部截断
            data = self._try_repair_json(json_text)
            if data is None:
                logger.error(f"[ScheduleReminder] JSON 修复失败，原始文本: {text[:500]}")
                return []

        schedules_data = data.get("schedules", [])
        if not schedules_data:
            logger.debug(f"[LLMParser] LLM 返回空日程列表, raw_text={user_input[:100]}")
            return []

        schedules = []
        for item in schedules_data:
            try:
                s = self._dict_to_schedule(item)
                schedules.append(s)
            except Exception as e:
                logger.warning(f"[ScheduleReminder] 单个日程解析失败: {e}, data={item}")
                continue

        return schedules

    def _dict_to_schedule(self, item: dict) -> Schedule:
        """将 LLM 返回的单个日程 dict 转为 Schedule 对象"""
        def _parse_dt(val):
            if val is None or val == "":
                return None
            try:
                val_str = str(val).strip()
                return datetime.fromisoformat(val_str)
            except (ValueError, TypeError):
                try:
                    return datetime.strptime(val_str, "%Y-%m-%d %H:%M")
                except ValueError:
                    return None

        raw_duration = int(item.get("duration_minutes", 0))
        # Snap 到最近的量化档次值
        quantized_duration = snap_to_tier(raw_duration)
        if quantized_duration != raw_duration:
            logger.debug(
                f"[LLMParser] duration snap: {raw_duration}min → {quantized_duration}min"
            )

        task_type = str(item.get("task_type", TaskType.SCHEDULE)).strip()
        if task_type not in (TaskType.REMINDER, TaskType.SCHEDULE):
            task_type = TaskType.SCHEDULE

        return Schedule(
            title=str(item.get("title", "")).strip(),
            description=str(item.get("description", "")).strip(),
            start_time=_parse_dt(item.get("start_time")),
            end_time=_parse_dt(item.get("end_time")),
            duration_minutes=quantized_duration,
            category=self._parse_category(item.get("category", "other")),
            weights=WeightBreakdown(
                importance=float(item.get("importance", 5)),
                urgency=float(item.get("urgency", 5)),
                irreversibility=float(item.get("irreversibility", 5)),
                prep_cost=float(item.get("prep_cost", 5)),
                dependency=float(item.get("dependency", 5)),
                flexibility=float(item.get("flexibility", 5)),
            ),
            task_type=task_type,
            reward=float(item.get("reward", 5)),
            base_penalty=float(item.get("base_penalty", 5)),
            deadline=_parse_dt(item.get("deadline")),
        )

    @staticmethod
    def _parse_category(raw: str) -> ScheduleCategory:
        raw = str(raw).strip().lower()
        mapping = {
            "study": ScheduleCategory.STUDY,
            "social": ScheduleCategory.SOCIAL,
            "life": ScheduleCategory.LIFE,
            "other": ScheduleCategory.OTHER,
        }
        return mapping.get(raw, ScheduleCategory.OTHER)

    @staticmethod
    def _try_repair_json(text: str) -> Optional[dict]:
        """尝试修复常见 JSON 错误"""
        # 去除尾部不完整的内容，找到最后一个完整的 }
        text = text.strip()
        # 计算大括号平衡
        depth = 0
        last_valid_pos = 0
        for i, ch in enumerate(text):
            if ch == '{':
                depth += 1
            elif ch == '}':
                depth -= 1
                if depth == 0:
                    last_valid_pos = i + 1
        if last_valid_pos > 0:
            try:
                return json.loads(text[:last_valid_pos])
            except json.JSONDecodeError:
                pass
        return None
