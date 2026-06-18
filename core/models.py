"""不可变数据模型与作用域工具。

三种作用域（scope）：
- ``private``：私聊，键为 ``user_id``（``group_id`` 为空串）。
- ``group``：整个群共享，键为 ``group_id``（``user_id`` 为空串）。
- ``member``：群内单个成员，键为 ``group_id`` + ``user_id``。
"""

from __future__ import annotations

from dataclasses import dataclass

SCOPE_PRIVATE = "private"
SCOPE_GROUP = "group"
SCOPE_MEMBER = "member"

VALID_SCOPES = (SCOPE_PRIVATE, SCOPE_GROUP, SCOPE_MEMBER)

UNLIMITED = -1

SCOPE_LABELS = {
    SCOPE_PRIVATE: "个人",
    SCOPE_GROUP: "本群",
    SCOPE_MEMBER: "你在本群",
}

METRIC_LABELS = {
    "calls": "调用次数",
    "tokens": "Token",
}


@dataclass(frozen=True)
class ScopeKey:
    """聚合器/存储层中标识一个限额实体的不可变键。"""

    scope: str
    group_id: str = ""
    user_id: str = ""

    def label(self) -> str:
        return SCOPE_LABELS.get(self.scope, self.scope)


@dataclass(frozen=True)
class Quota:
    """某作用域解析后的有效配额。``-1`` 表示该指标不限。"""

    call_limit: int = UNLIMITED
    token_limit: int = UNLIMITED
    window_hours: float = 5.0
    enabled: bool = True


@dataclass(frozen=True)
class Override:
    """针对单个实体的配额覆盖。``None`` 字段表示回落到默认值。"""

    scope: str
    group_id: str = ""
    user_id: str = ""
    call_limit: int | None = None
    token_limit: int | None = None
    window_hours: float | None = None
    enabled: bool = True

    @property
    def key(self) -> ScopeKey:
        return ScopeKey(self.scope, self.group_id, self.user_id)


@dataclass(frozen=True)
class Decision:
    """一次拦截判定的结果。"""

    blocked: bool
    scope: str | None = None
    metric: str | None = None
    used: int = 0
    limit: int = 0
    window_hours: float = 0.0
    reset_in: float = 0.0


def normalize_id(value: object) -> str:
    """把可能为 int/float/str/None 的 ID 归一化为字符串。"""
    if value is None:
        return ""
    if isinstance(value, bool):  # 避免 True/False 被当成 1/0
        return ""
    if isinstance(value, float):
        return str(int(value)) if value.is_integer() else str(value)
    return str(value).strip()


def scopes_for(group_id: str, user_id: str) -> list[ScopeKey]:
    """根据消息来源推导需要检查/记录的作用域键。

    - 私聊（无 group_id）→ ``[private(user_id)]``
    - 群聊 → ``[group(group_id), member(group_id, user_id)]``
    """
    group_id = normalize_id(group_id)
    user_id = normalize_id(user_id)
    if group_id:
        return [
            ScopeKey(SCOPE_GROUP, group_id, ""),
            ScopeKey(SCOPE_MEMBER, group_id, user_id),
        ]
    return [ScopeKey(SCOPE_PRIVATE, "", user_id)]
