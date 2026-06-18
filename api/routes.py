"""数据中台 Web API 处理器（以 Mixin 形式注入主插件类）。

统一返回信封：``{"success": bool, "data": ..., "error": str | None}``。
所有读取走 SQLite（落盘延迟 ≤1s，对统计可接受）；动态调整写 SQLite/配置并同步内存。
"""

from __future__ import annotations

from typing import Any

from quart import request

from astrbot.api import logger

try:  # 部署时作为 data.plugins.<name>.api.routes 加载
    from ..core.models import (
        SCOPE_GROUP,
        SCOPE_MEMBER,
        SCOPE_PRIVATE,
        VALID_SCOPES,
        Override,
        Quota,
        ScopeKey,
        normalize_id,
    )
except ImportError:  # 插件根目录在 sys.path 时的兜底
    from core.models import (
        SCOPE_GROUP,
        SCOPE_MEMBER,
        SCOPE_PRIVATE,
        VALID_SCOPES,
        Override,
        Quota,
        ScopeKey,
        normalize_id,
    )

TOP_N = 20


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
    }


class QuotaApiMixin:
    """Web API 处理器集合。依赖主类提供的属性/方法见各处 ``self.*`` 调用。"""

    # 由主类在 __init__ 中调用，集中注册所有 Web API。
    def _register_web_apis(self, plugin_name: str) -> None:
        api = (
            ("overview", self.api_overview, ["GET"], "概览统计"),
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

    async def api_groups(self) -> dict:
        try:
            await self._refresh_group_names()  # 节流：经协议批量刷新群名
            window_hours = self._window_hours()
            cutoff = self._now() - window_hours * 3600
            totals = {g: (c, t) for g, c, t in await self.storage.group_totals(cutoff)}
            # 并入仅有覆盖、暂无用量的群
            for key in self._overrides:
                if key.scope == SCOPE_GROUP and key.group_id not in totals:
                    totals[key.group_id] = (0, 0)
            rows = []
            for gid, (calls, tokens) in totals.items():
                key = ScopeKey(SCOPE_GROUP, gid, "")
                rows.append(
                    {
                        "group_id": gid,
                        "name": self._group_names.get(gid, ""),
                        "remark": self._group_remarks.get(gid, ""),
                        "calls": calls,
                        "tokens": tokens,
                        "quota": _serialize_quota(self._resolve_quota(key)),
                        "has_override": key in self._overrides,
                    }
                )
            rows.sort(key=lambda r: (r["tokens"], r["calls"]), reverse=True)
            return _ok({"window_hours": window_hours, "groups": rows})
        except Exception as exc:  # noqa: BLE001
            return _fail("获取群用量失败", exc)

    async def api_users(self) -> dict:
        try:
            window_hours = self._window_hours()
            cutoff = self._now() - window_hours * 3600
            totals = {u: (c, t) for u, c, t in await self.storage.user_totals(cutoff)}
            for key in self._overrides:
                if key.scope == SCOPE_PRIVATE and key.user_id not in totals:
                    totals[key.user_id] = (0, 0)
            rows = []
            for uid, (calls, tokens) in totals.items():
                key = ScopeKey(SCOPE_PRIVATE, "", uid)
                rows.append(
                    {
                        "user_id": uid,
                        "name": self._user_names.get(uid, ""),
                        "calls": calls,
                        "tokens": tokens,
                        "private_quota": _serialize_quota(self._resolve_quota(key)),
                        "has_override": key in self._overrides,
                    }
                )
            rows.sort(key=lambda r: (r["tokens"], r["calls"]), reverse=True)
            return _ok({"window_hours": window_hours, "users": rows})
        except Exception as exc:  # noqa: BLE001
            return _fail("获取用户用量失败", exc)

    async def api_members(self) -> dict:
        try:
            group_id = normalize_id(request.args.get("group_id"))
            if not group_id:
                return _err("缺少 group_id")
            window_hours = self._window_hours()
            cutoff = self._now() - window_hours * 3600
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
                name = member_names.get(uid) or self._user_names.get(uid, "")
                if member_names.get(uid):
                    self._remember_user_name(uid, member_names[uid])
                rows.append(
                    {
                        "user_id": uid,
                        "name": name,
                        "calls": calls,
                        "tokens": tokens,
                        "quota": _serialize_quota(self._resolve_quota(key)),
                        "has_override": key in self._overrides,
                    }
                )
            rows.sort(key=lambda r: (r["tokens"], r["calls"]), reverse=True)
            group_key = ScopeKey(SCOPE_GROUP, group_id, "")
            return _ok(
                {
                    "window_hours": window_hours,
                    "group_id": group_id,
                    "group_name": self._group_names.get(group_id, ""),
                    "group_remark": self._group_remarks.get(group_id, ""),
                    "group_quota": _serialize_quota(self._resolve_quota(group_key)),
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
        if scope not in VALID_SCOPES:
            return _err(f"scope 必须是 {VALID_SCOPES} 之一")
        group_id = normalize_id(data.get("group_id"))
        user_id = normalize_id(data.get("user_id"))
        if scope == SCOPE_PRIVATE and not user_id:
            return _err("private 覆盖需要 user_id")
        if scope == SCOPE_GROUP and not group_id:
            return _err("group 覆盖需要 group_id")
        if scope == SCOPE_MEMBER and not (group_id and user_id):
            return _err("member 覆盖需要 group_id 与 user_id")
        window_hours = _opt_float(data.get("window_hours"))
        if window_hours is not None and window_hours <= 0:
            return _err("window_hours 必须大于 0")
        ov = Override(
            scope=scope,
            group_id=group_id,
            user_id=user_id,
            call_limit=_opt_int(data.get("call_limit")),
            token_limit=_opt_int(data.get("token_limit")),
            window_hours=window_hours,
            enabled=bool(data.get("enabled", True)),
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
        if scope not in VALID_SCOPES:
            return _err("无效 scope")
        group_id = normalize_id(data.get("group_id"))
        user_id = normalize_id(data.get("user_id"))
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

    async def api_get_config(self) -> dict:
        return _ok({"config": self._serialize_config(), "schema": self._schema})

    async def api_save_config(self) -> dict:
        data = await request.get_json(silent=True)
        if not isinstance(data, dict):
            return _err("请求体必须是 JSON 对象")
        raw = data.get("config", data)
        if not isinstance(raw, dict):
            return _err("config 必须是 JSON 对象")
        try:
            self._apply_config(self._sanitize_config(raw))
        except ValueError as exc:
            return _err(str(exc))
        return _ok({"config": self._serialize_config(), "schema": self._schema})
