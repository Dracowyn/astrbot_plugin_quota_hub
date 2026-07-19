"""配额解析（覆盖优先）、拦截判定与拦截文案格式化。"""

from __future__ import annotations

from collections.abc import Sequence

from .models import (
    METRIC_LABELS,
    OUTCOME_BLOCK,
    OUTCOME_FALLBACK,
    OUTCOME_NORMAL,
    SCOPE_LABELS,
    Decision,
    Override,
    Quota,
)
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
        fallback_provider_id=defaults.fallback_provider_id
        if override.fallback_provider_id is None
        else override.fallback_provider_id,
        fallback_call_limit=defaults.fallback_call_limit
        if override.fallback_call_limit is None
        else override.fallback_call_limit,
        fallback_token_limit=defaults.fallback_token_limit
        if override.fallback_token_limit is None
        else override.fallback_token_limit,
    )


def merge_override(existing: Override | None, new: Override) -> Override:
    """把指令显式给出的字段并入既有覆盖，未给出的字段保留原值。

    ``/quota set`` 只显式提供次数 / Token /（可选）窗口；覆盖表是整行 upsert，
    直接写入会把中台配置的回退字段与停用状态清成默认，故写入前须合并。
    """
    if existing is None:
        return new
    return Override(
        scope=new.scope,
        group_id=new.group_id,
        user_id=new.user_id,
        call_limit=new.call_limit,
        token_limit=new.token_limit,
        window_hours=new.window_hours
        if new.window_hours is not None
        else existing.window_hours,
        enabled=existing.enabled,
        fallback_provider_id=existing.fallback_provider_id,
        fallback_call_limit=existing.fallback_call_limit,
        fallback_token_limit=existing.fallback_token_limit,
    )


def _add_budget(limit: int, budget: int) -> int:
    """常规上限叠加回退额度得到硬上限；``-1``（不限）或额度 <=0 时保持常规上限。"""
    if limit < 0 or budget <= 0:
        return limit
    return limit + budget


def hard_quota(quota: Quota) -> Quota:
    """把回退额度叠加进上限，得到「硬上限」配额，用于区分回退区间与真正拦截。"""
    return Quota(
        call_limit=_add_budget(quota.call_limit, quota.fallback_call_limit),
        token_limit=_add_budget(quota.token_limit, quota.fallback_token_limit),
        window_hours=quota.window_hours,
        enabled=quota.enabled,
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
    """对多个作用域依次判定，返回三态结果（正常 / 回退 / 拦截）。

    用于群聊「全群 + 群内成员」双作用域同时生效。优先级：任一作用域达到硬上限即
    **拦截**（立即返回）；否则若有作用域处于「常规上限 < 用量 <= 硬上限」的**回退**
    区间，则返回第一个回退判定（携带该作用域的备用供应商）；都未超限则**正常**。

    调用方须保证：仅当全局开启回退、且某实体备用供应商有效时，传入 quota 的
    ``fallback_*_limit`` 才为正；否则应清零，使硬上限=常规上限，从而超限即拦截。
    """
    fallback: Decision | None = None
    for scope, quota, used_calls, used_tokens, oldest in items:
        if not quota.enabled:
            continue
        blocked, metric, used, limit = evaluate_scope(quota, used_calls, used_tokens)
        if not blocked:
            continue
        # 已超常规上限：用「硬上限」配额再判一次，区分回退区间与真正拦截。
        hard_blocked, h_metric, h_used, h_limit = evaluate_scope(
            hard_quota(quota), used_calls, used_tokens
        )
        if hard_blocked or not quota.fallback_provider_id:
            return Decision(
                blocked=True,
                outcome=OUTCOME_BLOCK,
                scope=scope,
                metric=h_metric if hard_blocked else metric,
                used=h_used if hard_blocked else used,
                limit=h_limit if hard_blocked else limit,
                window_hours=quota.window_hours,
                reset_in=reset_in_seconds(oldest, now, quota.window_hours),
            )
        if fallback is None:
            fallback = Decision(
                blocked=False,
                outcome=OUTCOME_FALLBACK,
                scope=scope,
                metric=metric,
                used=used,
                limit=limit,
                window_hours=quota.window_hours,
                reset_in=reset_in_seconds(oldest, now, quota.window_hours),
                fallback_provider_id=quota.fallback_provider_id,
            )
    if fallback is not None:
        return fallback
    return Decision(blocked=False, outcome=OUTCOME_NORMAL)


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
