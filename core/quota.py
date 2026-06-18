"""配额解析（覆盖优先）、拦截判定与拦截文案格式化。"""

from __future__ import annotations

from collections.abc import Sequence

from .models import METRIC_LABELS, SCOPE_LABELS, Decision, Override, Quota
from .windows import format_duration, reset_in_seconds

# decide_scopes 的输入项：(scope, quota, used_calls, used_tokens, oldest_ts)
ScopeUsage = tuple[str, Quota, int, int, "float | None"]


def resolve_quota(defaults: Quota, override: Override | None) -> Quota:
    """把单实体覆盖合并到默认配额之上，逐字段生效。"""
    if override is None:
        return defaults
    return Quota(
        call_limit=defaults.call_limit
        if override.call_limit is None
        else override.call_limit,
        token_limit=defaults.token_limit
        if override.token_limit is None
        else override.token_limit,
        window_hours=defaults.window_hours
        if override.window_hours is None
        else override.window_hours,
        enabled=override.enabled,
    )


def evaluate_scope(
    quota: Quota, used_calls: int, used_tokens: int
) -> tuple[bool, str | None, int, int]:
    """判断「再来一次请求」是否会超限。

    Returns:
        ``(blocked, metric, used, limit)``。``metric`` 为 ``"calls"`` 或 ``"tokens"``。

    规则：调用数为硬限（``used + 1 > limit``）；Token 为软限（窗口内累计 ``>= limit``，
    因为请求前无法预知本次消耗）。``-1`` 表示该指标不限，调用数先于 Token 检查。
    """
    if not quota.enabled:
        return (False, None, 0, 0)
    if quota.call_limit >= 0 and used_calls + 1 > quota.call_limit:
        return (True, "calls", used_calls, quota.call_limit)
    if quota.token_limit >= 0 and used_tokens >= quota.token_limit:
        return (True, "tokens", used_tokens, quota.token_limit)
    return (False, None, 0, 0)


def decide_scopes(items: Sequence[ScopeUsage], now: float) -> Decision:
    """对多个作用域依次判定，任一超限即返回拦截（其余跳过）。

    用于群聊「全群 + 群内成员」双作用域同时生效：只要其一超限即拦截。
    ``items`` 由调用方用聚合器用量 + 已解析配额组装，本函数保持纯粹便于测试。
    """
    for scope, quota, used_calls, used_tokens, oldest in items:
        if not quota.enabled:
            continue
        blocked, metric, used, limit = evaluate_scope(quota, used_calls, used_tokens)
        if blocked:
            return Decision(
                blocked=True,
                scope=scope,
                metric=metric,
                used=used,
                limit=limit,
                window_hours=quota.window_hours,
                reset_in=reset_in_seconds(oldest, now, quota.window_hours),
            )
    return Decision(blocked=False)


def _format_hours(window_hours: float) -> str:
    return str(int(window_hours)) if float(window_hours).is_integer() else str(window_hours)


def format_block_message(template: str, decision: Decision) -> str:
    """用判定结果渲染拦截提示模板，遇到未知变量时退回安全文案。"""
    scope_label = SCOPE_LABELS.get(decision.scope or "", decision.scope or "")
    metric_label = METRIC_LABELS.get(decision.metric or "", decision.metric or "")
    values = {
        "scope": decision.scope or "",
        "scope_label": scope_label,
        "metric": decision.metric or "",
        "metric_label": metric_label,
        "used": decision.used,
        "limit": decision.limit,
        "window_hours": _format_hours(decision.window_hours),
        "reset_in": format_duration(decision.reset_in),
    }
    try:
        return template.format(**values)
    except (KeyError, IndexError, ValueError):
        return (
            f"已达使用上限（{scope_label}{metric_label}："
            f"{decision.used}/{decision.limit}），约 "
            f"{format_duration(decision.reset_in)} 后恢复。"
        )
