"""数据中台 Web API 处理器（以 Mixin 形式注入主插件类）。

统一返回信封：``{"success": bool, "data": ..., "error": str | None}``。
所有读取走 SQLite（落盘延迟 ≤1s，对统计可接受）；动态调整写 SQLite/配置并同步内存。
"""

from __future__ import annotations

import time
from typing import Any

from quart import request

from astrbot.api import logger

try:  # 部署时作为 data.plugins.<name>.api.routes 加载
    from ..core.models import (
        OVERRIDE_SCOPES,
        SCOPE_GROUP,
        SCOPE_MEMBER,
        SCOPE_MEMBER_DEFAULT,
        SCOPE_PRIVATE,
        SCOPE_USER_DEFAULT,
        VALID_SCOPES,
        Override,
        Quota,
        ScopeKey,
        normalize_id,
    )
    from ..core.windows import SECONDS_PER_DAY, reset_in_seconds
except ImportError:  # 插件根目录在 sys.path 时的兜底
    from core.models import (
        OVERRIDE_SCOPES,
        SCOPE_GROUP,
        SCOPE_MEMBER,
        SCOPE_MEMBER_DEFAULT,
        SCOPE_PRIVATE,
        SCOPE_USER_DEFAULT,
        VALID_SCOPES,
        Override,
        Quota,
        ScopeKey,
        normalize_id,
    )
    from core.windows import SECONDS_PER_DAY, reset_in_seconds

# AstrBot 标准响应信封：{status, message, data}。Dashboard bridge 在 status==ok 时把
# data 字段直接 resolve 给前端，status==error 时以 message reject（见 plugin_page_bridge.js）。
def _ok(data: Any = None) -> dict:
    return {"status": "ok", "message": None, "data": data if data is not None else {}}


def _err(message: str) -> dict:
    return {"status": "error", "message": message, "data": None}


def _fail(message: str, exc: Exception) -> dict:
    """记录完整异常到服务端日志，仅向前端返回通用文案（避免泄露 db 路径等内部细节）。"""
    logger.error("quota_hub API 异常: %s", exc, exc_info=True)
    return _err(f"{message}，详情见服务端日志")


def _opt_int(value: Any) -> int | None:
    if value is None or value == "":
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _opt_float(value: Any) -> float | None:
    if value is None or value == "":
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _serialize_quota(q: Quota) -> dict:
    return {
        "call_limit": q.call_limit,
        "token_limit": q.token_limit,
        "window_hours": q.window_hours,
        "enabled": q.enabled,
        "fallback_provider_id": q.fallback_provider_id,
        "fallback_call_limit": q.fallback_call_limit,
        "fallback_token_limit": q.fallback_token_limit,
    }


def _serialize_override(ov: Override) -> dict:
    return {
        "scope": ov.scope,
        "group_id": ov.group_id,
        "user_id": ov.user_id,
        "call_limit": ov.call_limit,
        "token_limit": ov.token_limit,
        "window_hours": ov.window_hours,
        "enabled": ov.enabled,
        "fallback_provider_id": ov.fallback_provider_id,
        "fallback_call_limit": ov.fallback_call_limit,
        "fallback_token_limit": ov.fallback_token_limit,
    }


def _opt_str(value: Any) -> str | None:
    """空串视为「回落默认」(None)，否则取去空白后的字符串。"""
    if value is None:
        return None
    text = str(value).strip()
    return text or None


class QuotaApiMixin:
    """Web API 处理器集合。依赖主类提供的属性/方法见各处 ``self.*`` 调用。"""

    # 由主类在 __init__ 中调用，集中注册所有 Web API。
    def _register_web_apis(self, plugin_name: str) -> None:
        api = (
            ("overview", self.api_overview, ["GET"], "概览统计"),
            ("history", self.api_history, ["GET"], "历史统计"),
            ("groups", self.api_groups, ["GET"], "各群用量"),
            ("users", self.api_users, ["GET"], "各用户用量"),
            ("members", self.api_members, ["GET"], "群内成员用量"),
            ("overrides", self.api_overrides, ["GET"], "覆盖列表"),
            ("override", self.api_set_override, ["POST"], "设置覆盖"),
            ("override/delete", self.api_delete_override, ["POST"], "删除覆盖"),
            ("reset", self.api_reset, ["POST"], "重置用量"),
            ("remark", self.api_set_remark, ["POST"], "设置备注"),
            ("lists", self.api_get_lists, ["GET"], "监控/白名单"),
            ("lists", self.api_save_lists, ["POST"], "保存名单"),
            ("providers", self.api_providers, ["GET"], "可用模型供应商"),
            ("config", self.api_get_config, ["GET"], "获取配置"),
            ("config", self.api_save_config, ["POST"], "保存配置"),
        )
        for endpoint, handler, methods, desc in api:
            self.context.register_web_api(
                f"/{plugin_name}/{endpoint}", handler, methods, desc
            )

    # --- 中台读取 -------------------------------------------------------

    async def api_overview(self) -> dict:
        try:
            window_hours = self._window_hours()
            cutoff = self._now() - window_hours * 3600
            overview = await self.storage.overview(cutoff)
            bucket = max(60, int(window_hours * 3600 / 48))
            series = await self.storage.timeseries(cutoff, bucket)
            top_groups = (await self.storage.group_totals(cutoff))[:10]
            top_users = (await self.storage.user_totals(cutoff))[:10]
            return _ok(
                {
                    "window_hours": window_hours,
                    "enforcement_mode": str(self.config.get("enforcement_mode", "allowlist")),
                    "enabled": bool(self.config.get("enabled", True)),
                    "dropped": self.writer.dropped_count(),
                    "overview": overview,
                    "timeseries": [
                        {"ts": ts, "calls": c, "tokens": t} for ts, c, t in series
                    ],
                    "top_groups": [
                        {"group_id": g, "calls": c, "tokens": t}
                        for g, c, t in top_groups
                    ],
                    "top_users": [
                        {"user_id": u, "calls": c, "tokens": t}
                        for u, c, t in top_users
                    ],
                }
            )
        except Exception as exc:  # noqa: BLE001
            return _fail("获取概览失败", exc)

    async def api_history(self) -> dict:
        """长周期历史统计：小时级汇总（长期保留）+ 未固化明细合并口径。"""
        try:
            # 上限 3650 有意宽于 UI 暴露的 24h/7/30/90/365，供脚本直连取更长范围
            raw_days = _opt_int(request.args.get("days"))
            days = 30 if raw_days is None else raw_days
            days = min(max(days, 1), 3650)
            now = self._now()
            # 短范围（≤2 天）额外带按小时序列，供 24 小时视图画趋势
            stats = await self.storage.history_stats(
                now - days * SECONDS_PER_DAY, now, with_hourly=days <= 2
            )
            return _ok(
                {
                    "days": days,
                    # 服务端本地时区的「今天」与当前时刻：前端补零日历/小时轴的锚点
                    "end_day": time.strftime("%Y-%m-%d", time.localtime(now)),
                    "end_ts": int(now),
                    "totals": stats["totals"],
                    "daily": [
                        {"day": d, "calls": c, "tokens": t}
                        for d, c, t in stats["daily"]
                    ],
                    "hourly": [
                        {"ts": ts, "calls": c, "tokens": t}
                        for ts, c, t in stats["hourly"]
                    ],
                    "top_groups": [
                        {
                            "group_id": g,
                            "name": self._group_names.get(g, ""),
                            "remark": self._group_remarks.get(g, ""),
                            "calls": c,
                            "tokens": t,
                        }
                        for g, c, t in stats["top_groups"]
                    ],
                    "top_users": [
                        {
                            "user_id": u,
                            "name": self._user_names.get(u, ""),
                            "calls": c,
                            "tokens": t,
                        }
                        for u, c, t in stats["top_users"]
                    ],
                    "models": [
                        {"model": m, "calls": c, "tokens": t}
                        for m, c, t in stats["models"]
                    ],
                    "platforms": [
                        {"platform": p, "calls": c, "tokens": t}
                        for p, c, t in stats["platforms"]
                    ],
                    # weekday 为 SQLite %w 口径：0=周日 … 6=周六
                    "heatmap": [
                        {"weekday": w, "hour": h, "calls": c, "tokens": t}
                        for w, h, c, t in stats["heatmap"]
                    ],
                }
            )
        except Exception as exc:  # noqa: BLE001
            return _fail("获取历史统计失败", exc)

    async def api_groups(self) -> dict:
        try:
            await self._refresh_group_names()  # 节流：经协议批量刷新群名
            window_hours = self._window_hours()
            cutoff = self._now() - window_hours * 3600
            totals = {g: (c, t) for g, c, t in await self.storage.group_totals(cutoff)}
            # 并入仅有覆盖（含群成员默认覆盖）、暂无用量的群
            for key in self._overrides:
                if (
                    key.scope in (SCOPE_GROUP, SCOPE_MEMBER_DEFAULT)
                    and key.group_id not in totals
                ):
                    totals[key.group_id] = (0, 0)
            rows = []
            for gid, (calls, tokens) in totals.items():
                key = ScopeKey(SCOPE_GROUP, gid, "")
                ov = self._overrides.get(key)
                rows.append(
                    {
                        "group_id": gid,
                        "name": self._group_names.get(gid, ""),
                        "remark": self._group_remarks.get(gid, ""),
                        "calls": calls,
                        "tokens": tokens,
                        "quota": _serialize_quota(self._resolve_quota(key)),
                        "override": _serialize_override(ov) if ov else None,
                        "has_override": ov is not None,
                        "has_member_default": (
                            ScopeKey(SCOPE_MEMBER_DEFAULT, gid, "") in self._overrides
                        ),
                    }
                )
            rows.sort(key=lambda r: (r["tokens"], r["calls"]), reverse=True)
            return _ok(
                {
                    "window_hours": window_hours,
                    "defaults": _serialize_quota(self._defaults_for(SCOPE_GROUP)),
                    "groups": rows,
                }
            )
        except Exception as exc:  # noqa: BLE001
            return _fail("获取群用量失败", exc)

    async def api_users(self) -> dict:
        try:
            window_hours = self._window_hours()
            cutoff = self._now() - window_hours * 3600
            totals = {u: (c, t) for u, c, t in await self.storage.user_totals(cutoff)}
            # 并入仅有覆盖（含用户级成员默认覆盖）、暂无用量的用户
            for key in self._overrides:
                if (
                    key.scope in (SCOPE_PRIVATE, SCOPE_USER_DEFAULT)
                    and key.user_id not in totals
                ):
                    totals[key.user_id] = (0, 0)
            rows = []
            for uid, (calls, tokens) in totals.items():
                key = ScopeKey(SCOPE_PRIVATE, "", uid)
                ov = self._overrides.get(key)
                ud = self._overrides.get(ScopeKey(SCOPE_USER_DEFAULT, "", uid))
                rows.append(
                    {
                        "user_id": uid,
                        "name": self._user_names.get(uid, ""),
                        "calls": calls,
                        "tokens": tokens,
                        "private_quota": _serialize_quota(self._resolve_quota(key)),
                        "override": _serialize_override(ov) if ov else None,
                        "has_override": ov is not None,
                        # 用户级成员默认（该用户在所有群的成员配额默认值）
                        "user_default_override": (
                            _serialize_override(ud) if ud else None
                        ),
                        "has_user_default": ud is not None,
                    }
                )
            rows.sort(key=lambda r: (r["tokens"], r["calls"]), reverse=True)
            return _ok(
                {
                    "window_hours": window_hours,
                    "defaults": _serialize_quota(self._defaults_for(SCOPE_PRIVATE)),
                    # 「群内默认」编辑弹窗的占位提示（全局成员默认；具体群还可能
                    # 有 member_default 层，占位仅供参考）
                    "member_defaults": _serialize_quota(
                        self._defaults_for(SCOPE_MEMBER)
                    ),
                    "users": rows,
                }
            )
        except Exception as exc:  # noqa: BLE001
            return _fail("获取用户用量失败", exc)

    async def api_members(self) -> dict:
        try:
            group_id = normalize_id(request.args.get("group_id"))
            if not group_id:
                return _err("缺少 group_id")
            now = self._now()
            window_hours = self._window_hours()
            cutoff = now - window_hours * 3600
            totals = {
                u: (c, t)
                for u, c, t in await self.storage.member_totals(group_id, cutoff)
            }
            for key in self._overrides:
                if (
                    key.scope == SCOPE_MEMBER
                    and key.group_id == group_id
                    and key.user_id not in totals
                ):
                    totals[key.user_id] = (0, 0)
            # 经协议拉取群成员名片/昵称（TTL 缓存），优先于消息捕获的昵称
            member_names = await self._fetch_member_names(group_id)
            rows = []
            for uid, (calls, tokens) in totals.items():
                key = ScopeKey(SCOPE_MEMBER, group_id, uid)
                ov = self._overrides.get(key)
                quota = self._resolve_quota(key)
                # 重置时间取内存聚合器（限流真值）中最早一条用量离开窗口的剩余秒数，
                # 与拦截提示 / /quota me 中的「约 X 后恢复」口径一致。
                _c, _t, oldest = self.aggregator.usage(key, now, quota.window_hours)
                name = member_names.get(uid) or self._user_names.get(uid, "")
                if member_names.get(uid):
                    self._remember_user_name(uid, member_names[uid])
                rows.append(
                    {
                        "user_id": uid,
                        "name": name,
                        "calls": calls,
                        "tokens": tokens,
                        "quota": _serialize_quota(quota),
                        "override": _serialize_override(ov) if ov else None,
                        "has_override": ov is not None,
                        "reset_in": reset_in_seconds(oldest, now, quota.window_hours),
                    }
                )
            rows.sort(key=lambda r: (r["tokens"], r["calls"]), reverse=True)
            group_key = ScopeKey(SCOPE_GROUP, group_id, "")
            md_ov = self._overrides.get(ScopeKey(SCOPE_MEMBER_DEFAULT, group_id, ""))
            return _ok(
                {
                    "window_hours": window_hours,
                    "group_id": group_id,
                    "group_name": self._group_names.get(group_id, ""),
                    "group_remark": self._group_remarks.get(group_id, ""),
                    "group_quota": _serialize_quota(self._resolve_quota(group_key)),
                    # 成员编辑弹窗的占位默认：全局成员默认 + 本群成员默认覆盖
                    "defaults": _serialize_quota(
                        self._member_defaults_for_group(group_id)
                    ),
                    # 「成员默认配额」编辑弹窗用：现有覆盖 + 其占位（全局成员默认）
                    "member_default_override": (
                        _serialize_override(md_ov) if md_ov else None
                    ),
                    "global_member_defaults": _serialize_quota(
                        self._defaults_for(SCOPE_MEMBER)
                    ),
                    "members": rows,
                }
            )
        except Exception as exc:  # noqa: BLE001
            return _fail("获取群成员用量失败", exc)

    async def api_overrides(self) -> dict:
        try:
            return _ok(
                {"overrides": [_serialize_override(ov) for ov in self._overrides.values()]}
            )
        except Exception as exc:  # noqa: BLE001
            return _fail("获取覆盖失败", exc)

    # --- 动态调整 -------------------------------------------------------

    async def api_set_override(self) -> dict:
        data = await request.get_json(silent=True)
        if not isinstance(data, dict):
            return _err("请求体必须是 JSON 对象")
        scope = str(data.get("scope") or "").strip()
        if scope not in OVERRIDE_SCOPES:
            return _err(f"scope 必须是 {OVERRIDE_SCOPES} 之一")
        group_id = normalize_id(data.get("group_id"))
        user_id = normalize_id(data.get("user_id"))
        if scope in (SCOPE_PRIVATE, SCOPE_USER_DEFAULT) and not user_id:
            return _err(f"{scope} 覆盖需要 user_id")
        if scope in (SCOPE_GROUP, SCOPE_MEMBER_DEFAULT) and not group_id:
            return _err(f"{scope} 覆盖需要 group_id")
        if scope == SCOPE_MEMBER and not (group_id and user_id):
            return _err("member 覆盖需要 group_id 与 user_id")
        # 清掉与作用域无关的键分量，避免杂散 id 生成永远匹配不上的覆盖键
        if scope in (SCOPE_PRIVATE, SCOPE_USER_DEFAULT):
            group_id = ""
        if scope in (SCOPE_GROUP, SCOPE_MEMBER_DEFAULT):
            user_id = ""
        window_hours = _opt_float(data.get("window_hours"))
        if window_hours is not None and window_hours <= 0:
            return _err("window_hours 必须大于 0")
        fb_provider = _opt_str(data.get("fallback_provider_id"))
        if fb_provider and not self._fallback_provider_exists(fb_provider):
            return _err(f"未找到备用模型供应商：{fb_provider}")
        fb_calls = _opt_int(data.get("fallback_call_limit"))
        fb_tokens = _opt_int(data.get("fallback_token_limit"))
        if (fb_calls is not None and fb_calls < 0) or (
            fb_tokens is not None and fb_tokens < 0
        ):
            return _err("备用模型额外额度不能为负")
        ov = Override(
            scope=scope,
            group_id=group_id,
            user_id=user_id,
            call_limit=_opt_int(data.get("call_limit")),
            token_limit=_opt_int(data.get("token_limit")),
            window_hours=window_hours,
            enabled=bool(data.get("enabled", True)),
            fallback_provider_id=fb_provider,
            fallback_call_limit=fb_calls,
            fallback_token_limit=fb_tokens,
        )
        try:
            await self._set_override(ov)
        except Exception as exc:  # noqa: BLE001
            return _fail("保存覆盖失败", exc)
        return _ok(_serialize_override(ov))

    async def api_delete_override(self) -> dict:
        data = await request.get_json(silent=True)
        if not isinstance(data, dict):
            return _err("请求体必须是 JSON 对象")
        scope = str(data.get("scope") or "").strip()
        if scope not in OVERRIDE_SCOPES:
            return _err("无效 scope")
        group_id = normalize_id(data.get("group_id"))
        user_id = normalize_id(data.get("user_id"))
        if scope in (SCOPE_GROUP, SCOPE_MEMBER_DEFAULT):
            user_id = ""
        if scope in (SCOPE_PRIVATE, SCOPE_USER_DEFAULT):
            group_id = ""
        deleted = await self._clear_override(scope, group_id, user_id)
        return _ok({"deleted": deleted})

    async def api_reset(self) -> dict:
        data = await request.get_json(silent=True)
        if not isinstance(data, dict):
            return _err("请求体必须是 JSON 对象")
        scope = str(data.get("scope") or "").strip()
        if scope not in VALID_SCOPES:
            return _err("无效 scope")
        group_id = normalize_id(data.get("group_id"))
        user_id = normalize_id(data.get("user_id"))
        try:
            await self._reset_entity(scope, group_id, user_id)
        except Exception as exc:  # noqa: BLE001
            return _fail("重置失败", exc)
        return _ok({"reset": True})

    async def api_set_remark(self) -> dict:
        data = await request.get_json(silent=True)
        if not isinstance(data, dict):
            return _err("请求体必须是 JSON 对象")
        kind = str(data.get("kind") or "group").strip()
        if kind != "group":  # 目前仅支持群备注
            return _err("目前仅支持群备注（kind=group）")
        entity_id = normalize_id(data.get("entity_id"))
        if not entity_id:
            return _err("缺少 entity_id")
        remark = str(data.get("remark") or "").strip()[:64]
        try:
            await self._set_remark(kind, entity_id, remark)
        except Exception as exc:  # noqa: BLE001
            return _fail("保存备注失败", exc)
        return _ok({"kind": kind, "entity_id": entity_id, "remark": remark})

    # --- 名单 -----------------------------------------------------------

    _LIST_KEYS = (
        "monitored_groups",
        "monitored_users",
        "exempt_groups",
        "exempt_users",
    )

    async def api_get_lists(self) -> dict:
        return _ok(
            {
                "enforcement_mode": str(self.config.get("enforcement_mode", "allowlist")),
                **{
                    key: [normalize_id(x) for x in (self.config.get(key) or [])]
                    for key in self._LIST_KEYS
                },
            }
        )

    async def api_save_lists(self) -> dict:
        data = await request.get_json(silent=True)
        if not isinstance(data, dict):
            return _err("请求体必须是 JSON 对象")
        mode = str(data.get("enforcement_mode", "")).strip()
        if mode in ("allowlist", "all"):
            self.config["enforcement_mode"] = mode
        for key in self._LIST_KEYS:
            if key in data and isinstance(data[key], list):
                self.config[key] = [normalize_id(x) for x in data[key] if normalize_id(x)]
        self._save_config()
        return await self.api_get_lists()

    # --- 配置 -----------------------------------------------------------

    async def api_providers(self) -> dict:
        try:
            return _ok({"providers": self._provider_options()})
        except Exception as exc:  # noqa: BLE001
            return _fail("获取模型供应商失败", exc)

    async def api_get_config(self) -> dict:
        return _ok(
            {"config": self._serialize_config(), "schema": self._config_schema_for_page()}
        )

    async def api_save_config(self) -> dict:
        data = await request.get_json(silent=True)
        if not isinstance(data, dict):
            return _err("请求体必须是 JSON 对象")
        raw = data.get("config", data)
        if not isinstance(raw, dict):
            return _err("config 必须是 JSON 对象")
        try:
            cfg = self._sanitize_config(raw)
        except ValueError as exc:
            return _err(str(exc))
        old_window = self._window_hours()
        self._apply_config(cfg)
        # 全局窗口变更后从 DB 重建内存用量：内存驱逐不可逆，调大窗口须回填
        if self._window_hours() != old_window:
            await self._rebuild_usage()
        return _ok(
            {"config": self._serialize_config(), "schema": self._config_schema_for_page()}
        )
