"""内存滚动窗口聚合器：限流判定的热路径，零数据库访问。

设计要点：
- 每个作用域键（ScopeKey）一个桶，桶内 ``deque`` 按时间戳记录用量，并缓存
  ``calls`` / ``tokens`` 运行和，判定即读运行和，O(1) 摊还。
- 一次群聊请求会同时落到 ``group`` 与 ``member`` 两个桶；``add_tokens`` 通过
  进程内自增 ``eid`` 把同一请求的 token 回填到它涉及的所有桶。
- 全部方法均为同步、无 ``await``，在事件循环上原子执行，无需加锁。
"""

from __future__ import annotations

from collections import deque
from collections.abc import Iterable, Sequence

from .models import ScopeKey, scopes_for
from .windows import window_cutoff

# 一次请求记调用后，等待 on_llm_response 回填 token 的最大保留时长（秒）。
# 超时仍未回填则丢弃 pending（响应早已不可能到达），避免内存泄漏。
PENDING_TTL = 600.0


class _Record:
    __slots__ = ("ts", "tokens", "evicted")

    def __init__(self, ts: float) -> None:
        self.ts = ts
        self.tokens = 0
        self.evicted = False


class _Bucket:
    __slots__ = ("records", "calls", "tokens")

    def __init__(self) -> None:
        self.records: deque[_Record] = deque()
        self.calls = 0
        self.tokens = 0


class Aggregator:
    def __init__(self, eid_base: int = 0) -> None:
        self._buckets: dict[ScopeKey, _Bucket] = {}
        self._pending: dict[int, tuple[float, list[tuple[_Bucket, _Record]]]] = {}
        # eid 用于关联「记调用」与「回填 token」。以 eid_base 作起点，使其跨进程重启
        # 全局唯一——否则重启后从 0 重新自增，token 回填的 UPDATE WHERE eid=? 会误伤
        # 保留期内上一进程写入的同 eid 历史行。主插件用 time.time_ns() 作 base。
        self._eid = eid_base

    # --- 内部 -----------------------------------------------------------

    @staticmethod
    def _evict(bucket: _Bucket, cutoff: float) -> None:
        records = bucket.records
        while records and records[0].ts < cutoff:
            old = records.popleft()
            old.evicted = True
            bucket.calls -= 1
            bucket.tokens -= old.tokens

    def _get_or_create(self, key: ScopeKey) -> _Bucket:
        bucket = self._buckets.get(key)
        if bucket is None:
            bucket = _Bucket()
            self._buckets[key] = bucket
        return bucket

    # --- 读 -------------------------------------------------------------

    def usage(
        self, key: ScopeKey, now: float, window_hours: float
    ) -> tuple[int, int, float | None]:
        """返回 ``(calls, tokens, oldest_ts)``；未知键返回 ``(0, 0, None)``，不创建桶。"""
        bucket = self._buckets.get(key)
        if bucket is None:
            return (0, 0, None)
        self._evict(bucket, window_cutoff(now, window_hours))
        if not bucket.records:
            return (0, 0, None)
        return (bucket.calls, bucket.tokens, bucket.records[0].ts)

    # --- 写 -------------------------------------------------------------

    def record_call(self, keys: Sequence[ScopeKey], now: float) -> int:
        """在给定的所有作用域桶各记一次调用，返回用于回填 token 的进程内 ``eid``。"""
        self._eid += 1
        eid = self._eid
        pairs: list[tuple[_Bucket, _Record]] = []
        for key in keys:
            bucket = self._get_or_create(key)
            record = _Record(now)
            bucket.records.append(record)
            bucket.calls += 1
            pairs.append((bucket, record))
        self._pending[eid] = (now, pairs)
        return eid

    def add_tokens(self, eid: int, tokens: int) -> None:
        """把本次请求的 token 回填到它涉及的所有桶（按 eid 关联）。未知/超时 eid 为空操作。"""
        entry = self._pending.pop(eid, None)
        if entry is None:
            return
        _created, pairs = entry
        for bucket, record in pairs:
            record.tokens += tokens
            if not record.evicted:
                bucket.tokens += tokens

    # --- 重置 / 重建 ----------------------------------------------------

    def reset_key(self, key: ScopeKey) -> None:
        self._buckets.pop(key, None)

    def drop_private(self, user_id: str) -> None:
        self._buckets.pop(ScopeKey("private", "", user_id), None)

    def drop_group(self, group_id: str) -> None:
        """删除某群的 ``group`` 桶与其下所有 ``member`` 桶。"""
        to_delete = [
            key
            for key in self._buckets
            if key.group_id == group_id and key.scope in ("group", "member")
        ]
        for key in to_delete:
            del self._buckets[key]

    def add_events(self, events: Iterable[tuple[str, str, float, int]]) -> None:
        """从持久化事件重建内存状态（启动恢复 / reset 后重建）。

        ``events`` 为 ``(group_id, user_id, ts, tokens)`` 序列，按 ts 升序插入。
        """
        for group_id, user_id, ts, tokens in sorted(events, key=lambda e: e[2]):
            for key in scopes_for(group_id, user_id):
                bucket = self._get_or_create(key)
                record = _Record(ts)
                record.tokens = tokens
                bucket.records.append(record)
                bucket.calls += 1
                bucket.tokens += tokens

    def rebuild(self, events: Iterable[tuple[str, str, float, int]]) -> None:
        """清空全部桶并从持久化事件重建（窗口调大后回填已被驱逐的历史用量）。

        保留 ``_pending``：在途请求的 token 回填会落到旧桶对象上（已成孤儿，
        不影响新状态），对应的 DB 侧回填不受影响。
        """
        self._buckets.clear()
        self.add_events(events)

    # --- 维护 -----------------------------------------------------------

    def sweep(self, now: float, max_window_hours: float) -> None:
        """驱逐空闲桶里的过期记录、删除空桶、清理超时未回填的 pending。"""
        cutoff = window_cutoff(now, max_window_hours)
        empty: list[ScopeKey] = []
        for key, bucket in self._buckets.items():
            self._evict(bucket, cutoff)
            if not bucket.records:
                empty.append(key)
        for key in empty:
            del self._buckets[key]
        stale = [
            eid
            for eid, (created, _pairs) in self._pending.items()
            if created < now - PENDING_TTL
        ]
        for eid in stale:
            self._pending.pop(eid, None)

    # --- 调试 / 测试 ----------------------------------------------------

    def bucket_count(self) -> int:
        return len(self._buckets)

    def pending_count(self) -> int:
        return len(self._pending)
