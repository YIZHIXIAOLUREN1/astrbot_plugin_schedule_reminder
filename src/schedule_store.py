# -*- coding: utf-8 -*-
"""日程存储：基于 AstrBot Star 实例的 KV 接口进行 CRUD 操作

AstrBot v4.9.2+ 中，KV 存储方法 (get_kv_data / put_kv_data / delete_kv_data)
挂载在 Star（插件）实例上，而非 Context 对象。
"""

from datetime import datetime
from typing import Optional, Any

from astrbot.api import logger

from .models import Schedule, ScheduleStatus


class ScheduleStore:
    """日程持久化存储。
    KV 接口由插件 Star 实例提供，按用户隔离，key 格式: schedules_{user_id}
    """

    def __init__(self, star_instance: Any):
        """
        Args:
            star_instance: 插件 Star 实例，其上挂载 get_kv_data / put_kv_data / delete_kv_data
        """
        # 启动时验证 KV 方法可用性
        if not hasattr(star_instance, 'get_kv_data') or not hasattr(star_instance, 'put_kv_data'):
            logger.error(
                f"[ScheduleStore] 传入对象类型={type(star_instance).__name__}，"
                f"缺少 get_kv_data/put_kv_data 方法！"
                f"请确保传入的是 Star 实例 (self) 而非 Context 对象。"
            )
        self._star = star_instance
        # 内存缓存：user_id → list[Schedule]，减少 KV 读写
        self._cache: dict[str, list[Schedule]] = {}
        self._cache_dirty: set[str] = set()

    # ── KV 读写 (通过 Star 实例) ────────────────────

    async def _load_user(self, user_id: str) -> list:
        """从 KV 存储加载用户日程列表"""
        if user_id in self._cache and user_id not in self._cache_dirty:
            logger.debug(f"[ScheduleStore] 缓存命中 user={user_id}")
            return self._cache[user_id]

        logger.debug(f"[ScheduleStore] 从 KV 加载 user={user_id}")
        try:
            raw = await self._star.get_kv_data(f"schedules_{user_id}", default=None)
            if raw is None:
                logger.debug(f"[ScheduleStore] user={user_id} 无数据，返回空列表")
                schedules = []
            elif isinstance(raw, list):
                schedules = [Schedule.from_dict(item) for item in raw]
                logger.debug(f"[ScheduleStore] 加载 {len(schedules)} 条日程 (list 格式)")
            elif isinstance(raw, dict):
                # 兼容旧格式
                items = raw.get("items", raw.get("schedules", []))
                schedules = [Schedule.from_dict(item) for item in items]
                logger.debug(f"[ScheduleStore] 加载 {len(schedules)} 条日程 (dict 格式)")
            else:
                schedules = []
        except Exception as e:
            logger.warning(f"[ScheduleStore] 加载用户 {user_id} 数据失败: {e}")
            schedules = []

        self._cache[user_id] = schedules
        self._cache_dirty.discard(user_id)
        return schedules

    async def _save_user(self, user_id: str, schedules: list):
        """保存用户日程列表到 KV 存储"""
        data = [s.to_dict() for s in schedules]
        logger.debug(f"[ScheduleStore] 保存 user={user_id}，共 {len(data)} 条")
        try:
            await self._star.put_kv_data(f"schedules_{user_id}", data)
            self._cache[user_id] = schedules
            self._cache_dirty.discard(user_id)
            logger.debug(f"[ScheduleStore] user={user_id} 保存成功")
        except Exception as e:
            logger.error(f"[ScheduleStore] 保存用户 {user_id} 数据失败: {e}")
            self._cache_dirty.add(user_id)

    # ── CRUD ────────────────────────────────────────

    async def save(self, schedule: Schedule):
        """保存或更新单个日程"""
        user_id = schedule.user_id
        logger.debug(f"[ScheduleStore] 保存日程 [{schedule.id}] {schedule.title} -> user={user_id}")
        schedules = await self._load_user(user_id)

        schedule.updated_at = datetime.now().isoformat()

        found = False
        for i, existing in enumerate(schedules):
            if existing.id == schedule.id:
                schedules[i] = schedule
                found = True
                logger.debug(f"[ScheduleStore] 更新已有日程 [{schedule.id}]")
                break

        if not found:
            schedules.append(schedule)
            logger.debug(f"[ScheduleStore] 新增日程 [{schedule.id}]")

        await self._save_user(user_id, schedules)

    async def get_user_schedules(self, user_id: str) -> list:
        """获取用户的所有日程（异步）"""
        return await self._load_user(user_id)

    def get_user_schedules_sync(self, user_id: str) -> list:
        """同步获取缓存中的日程（非阻塞，用于命令响应）"""
        if user_id in self._cache and user_id not in self._cache_dirty:
            logger.debug(f"[ScheduleStore] 同步缓存命中 user={user_id}: {len(self._cache[user_id])} 条")
            return self._cache[user_id]
        logger.debug(f"[ScheduleStore] 同步缓存未命中 user={user_id}")
        return []

    async def get_schedule_by_id(self, user_id: str, schedule_id: str) -> Optional[Schedule]:
        """按 ID 获取单个日程"""
        schedules = await self._load_user(user_id)
        for s in schedules:
            if s.id == schedule_id:
                return s
        return None

    async def delete_schedule(self, user_id: str, schedule_id: str) -> bool:
        """删除日程"""
        logger.debug(f"[ScheduleStore] 删除日程 [{schedule_id}] user={user_id}")
        schedules = await self._load_user(user_id)
        for i, s in enumerate(schedules):
            if s.id == schedule_id:
                schedules.pop(i)
                await self._save_user(user_id, schedules)
                return True
        return False

    async def get_all_pending(self) -> list:
        """获取所有用户的待办日程（用于定时扫描）"""
        all_pending = []
        for user_id in list(self._cache.keys()):
            schedules = self._cache.get(user_id, [])
            for s in schedules:
                if s.status == ScheduleStatus.PENDING:
                    all_pending.append(s)
        logger.debug(f"[ScheduleStore] get_all_pending: {len(all_pending)} 条")
        return all_pending

    async def get_pending_with_reminder_before(self, before_dt: datetime) -> list:
        """只返回有提醒时间点 <= before_dt 的待办日程"""
        pending = await self.get_all_pending()
        result = []
        for s in pending:
            for rt in s.reminder_times:
                rt_dt = rt if isinstance(rt, datetime) else datetime.fromisoformat(str(rt))
                if rt_dt <= before_dt:
                    reminded_set = set()
                    for ra in s.reminded_at:
                        ra_dt = ra if isinstance(ra, datetime) else datetime.fromisoformat(str(ra))
                        reminded_set.add(ra_dt)
                    if rt_dt not in reminded_set:
                        result.append(s)
                        break
        logger.debug(
            f"[ScheduleStore] get_pending_with_reminder_before "
            f"({before_dt.strftime('%m/%d %H:%M')}): {len(result)} 条"
        )
        return result

    async def cleanup_expired(self, hours: int = 24):
        """清理已完成/已取消超过指定小时的日程"""
        now = datetime.now()
        cleaned = 0
        for user_id in list(self._cache.keys()):
            schedules = self._cache.get(user_id, [])
            new_list = []
            for s in schedules:
                if s.status in (ScheduleStatus.COMPLETED, ScheduleStatus.CANCELLED):
                    if s.updated_at:
                        try:
                            updated = datetime.fromisoformat(s.updated_at)
                            if (now - updated).total_seconds() > hours * 3600:
                                cleaned += 1
                                continue
                        except (ValueError, TypeError):
                            pass
                new_list.append(s)
            if len(new_list) < len(schedules):
                await self._save_user(user_id, new_list)

        if cleaned > 0:
            logger.info(f"[ScheduleStore] 清理了 {cleaned} 条过期日程")

    async def refresh_cache(self, user_id: str):
        """强制刷新指定用户的缓存"""
        logger.debug(f"[ScheduleStore] 强制刷新缓存 user={user_id}")
        self._cache_dirty.add(user_id)
        await self._load_user(user_id)
