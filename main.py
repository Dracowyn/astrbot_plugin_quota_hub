"""配额中枢 —— AstrBot 插件入口。

对个人私聊 / 整个群共享 / 群内每个成员三种作用域，按滚动时间窗口做调用次数与
Token 双重限额。限流判定走内存聚合器（零数据库访问），用量异步批量落盘到 SQLite，
内置数据中台可视化与动态调参。
"""

from __future__ import annotations

import asyncio
import copy
import json
import time
from pathlib import Path
from typing import Any

from astrbot.api import logger
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.event.filter import PermissionType
from astrbot.core.message.message_event_result import MessageChain, MessageEventResult

try:
    from astrbot.api.star import Context, Star, StarTools
except ImportError:  # pragma: no cover - 兼容旧版本 AstrBot
    from astrbot.api.star import Context, Star

    StarTools = None  # type: ignore[assignment]

try:  # 部署时作为 data.plugins.<name>.main 加载
    from .api.routes import QuotaApiMixin
    from .core.aggregator import Aggregator
    from .core.models import (
        OUTCOME_BLOCK,
        OUTCOME_FALLBACK,
        SCOPE_GROUP,
        SCOPE_MEMBER,
        SCOPE_MEMBER_DEFAULT,
        SCOPE_PRIVATE,
        SCOPE_USER_DEFAULT,
        Decision,
        Override,
        Quota,
        ScopeKey,
        normalize_id,
        scopes_for,
    )
    from .core.quota import (
        decide_scopes,
        format_block_message,
        merge_override,
        resolve_quota,
    )
    from .core.storage import Storage
    from .core.windows import SECONDS_PER_DAY, window_cutoff
    from .core.writer import UsageWriter
except ImportError:  # pragma: no cover - 插件根目录在 sys.path 时的兜底
    from api.routes import QuotaApiMixin
    from core.aggregator import Aggregator
    from core.models import (
        OUTCOME_BLOCK,
        OUTCOME_FALLBACK,
        SCOPE_GROUP,
        SCOPE_MEMBER,
        SCOPE_MEMBER_DEFAULT,
        SCOPE_PRIVATE,
        SCOPE_USER_DEFAULT,
        Decision,
        Override,
        Quota,
        ScopeKey,
        normalize_id,
        scopes_for,
    )
    from core.quota import (
        decide_scopes,
        format_block_message,
        merge_override,
        resolve_quota,
    )
    from core.storage import Storage
    from core.windows import SECONDS_PER_DAY, window_cutoff
    from core.writer import UsageWriter

PLUGIN_NAME = "astrbot_plugin_quota_hub"
MAINTENANCE_INTERVAL = 300.0  # 后台扫描/清理周期（秒）
GROUP_NAME_REFRESH_INTERVAL = 600.0  # 经协议刷新群名的最小间隔（秒）
MEMBER_NAME_TTL = 300.0  # 群成员昵称缓存有效期（秒）
PROTOCOL_TIMEOUT = 10.0  # 协议调用超时（秒）

# 超限措施：直接拦截 / 回退到备用模型继续。
OVER_LIMIT_BLOCK = "block"
OVER_LIMIT_FALLBACK = "fallback"
VALID_OVER_LIMIT_ACTIONS = (OVER_LIMIT_BLOCK, OVER_LIMIT_FALLBACK)


def _on_waiting_llm_request(priority: int):
    """``on_waiting_llm_request`` 钩子装饰器；旧版 AstrBot 缺失时退化为普通方法。

    回退切换依赖该钩子（须在供应商选择前写入 ``selected_provider``）。缺失时不注册
    钩子、不在类定义期抛 ``AttributeError`` 拖垮整个插件加载，仅令回退切换失效。
    """
    deco = getattr(filter, "on_waiting_llm_request", None)
    if deco is None:
        return lambda fn: fn
    return deco(priority=priority)

HELP_TEXT = (
    "📊 配额中枢指令：\n"
    "/quota me —— 查询自己的用量与剩余\n"
    "（以下需管理员）\n"
    "/quota set user <用户ID> <次数> <Token> [小时]\n"
    "/quota set group <群号> <次数> <Token> [小时]\n"
    "/quota set member <群号> <用户ID> <次数> <Token> [小时]\n"
    "/quota set members <群号> <次数> <Token> [小时] —— 某群全体成员的默认配额\n"
    "/quota set userdef <用户ID> <次数> <Token> [小时] —— 该用户在所有群的成员默认\n"
    "  次数/Token 填 -1 表示不限，小时省略则用默认窗口\n"
    "/quota clear user|group|member|members|userdef <...> —— 删除覆盖\n"
    "/quota reset user|group|member <...> —— 清空当前窗口用量\n"
    "  （reset member 会连带扣减全群共享用量；已固化的历史统计不受影响）\n"
    "/quota remark <群号> [备注] —— 设置/清除群备注\n"
    "/quota monitor add|del group|user <ID> —— 维护监控名单\n"
    "/quota exempt add|del group|user <ID> —— 维护白名单\n"
    "/quota stats [天数] —— 用量概览；带天数（1-365）时查看历史统计"
)


def _load_schema() -> dict[str, Any]:
    schema_path = Path(__file__).parent / "_conf_schema.json"
    try:
        return json.loads(schema_path.read_text(encoding="utf-8"))
    except Exception as exc:  # noqa: BLE001
        logger.warning("quota_hub 读取 _conf_schema.json 失败: %s", exc)
        return {}


class QuotaHub(QuotaApiMixin, Star):
    def __init__(self, context: Context, config: Any = None) -> None:
        super().__init__(context)
        self.context = context
        self.config = config if config is not None else {}
        self._schema = _load_schema()

        data_dir = (
            StarTools.get_data_dir(PLUGIN_NAME)
            if StarTools is not None
            else Path(__file__).parent / "data"
        )
        self.storage = Storage(Path(data_dir) / "quota.db")
        # 用纳秒时戳作 eid 起点，保证 eid 跨重启全局唯一（见 Aggregator 注释）
        self.aggregator = Aggregator(eid_base=time.time_ns())
        self.writer = UsageWriter(self.storage, logger=logger)
        self._overrides: dict[ScopeKey, Override] = {}
        self._maintenance_task: asyncio.Task[None] | None = None
        # 名称/备注缓存（热路径只读写内存；名称定期落盘，备注写入即落盘）
        self._group_names: dict[str, str] = {}
        self._user_names: dict[str, str] = {}
        self._group_remarks: dict[str, str] = {}
        self._dirty_names: set[tuple[str, str]] = set()
        self._group_names_refreshed_at = 0.0
        self._member_name_cache: dict[str, tuple[float, dict[str, str]]] = {}
        # 会话 → 上次回退提示时戳，用于「同一会话一个窗口内只提示一次」
        self._fallback_notified: dict[str, float] = {}

        self._register_web_apis(PLUGIN_NAME)

    # --- 生命周期 -------------------------------------------------------

    async def initialize(self) -> None:
        await self.storage.initialize()
        self._overrides = {ov.key: ov for ov in await self.storage.list_overrides()}
        self._load_meta_cache(await self.storage.load_meta())
        cutoff = window_cutoff(self._now(), self._max_window_hours())
        self.aggregator.add_events(await self.storage.load_recent(cutoff))
        await self.writer.start()
        self._maintenance_task = asyncio.create_task(self._maintenance_loop())
        logger.info("quota_hub 已就绪：恢复 %d 个桶、%d 条覆盖。",
                    self.aggregator.bucket_count(), len(self._overrides))

    def _load_meta_cache(self, rows: list[tuple[str, str, str, str]]) -> None:
        for kind, entity_id, name, remark in rows:
            if kind == "group":
                if name:
                    self._group_names[entity_id] = name
                if remark:
                    self._group_remarks[entity_id] = remark
            elif kind == "user" and name:
                self._user_names[entity_id] = name

    async def _persist_names(self) -> None:
        """把脏掉的名称批量落盘（在维护周期与关闭时调用，不在热路径）。"""
        if not self._dirty_names:
            return
        dirty = self._dirty_names
        self._dirty_names = set()
        groups = [(eid, self._group_names.get(eid, "")) for k, eid in dirty if k == "group"]
        users = [(eid, self._user_names.get(eid, "")) for k, eid in dirty if k == "user"]
        # 两类独立落盘：失败时只把失败那一类重新标脏，避免重复落盘已成功的条目
        try:
            await self.storage.upsert_names("group", groups)
        except Exception as exc:  # noqa: BLE001 - 名称落盘失败仅影响重启后显示
            logger.warning("quota_hub 群名落盘失败: %s", exc)
            self._dirty_names |= {("group", eid) for eid, _ in groups}
        try:
            await self.storage.upsert_names("user", users)
        except Exception as exc:  # noqa: BLE001
            logger.warning("quota_hub 昵称落盘失败: %s", exc)
            self._dirty_names |= {("user", eid) for eid, _ in users}

    async def terminate(self) -> None:
        if self._maintenance_task is not None:
            self._maintenance_task.cancel()
            try:
                await self._maintenance_task
            except asyncio.CancelledError:
                pass
            self._maintenance_task = None
        await self._persist_names()
        await self.writer.stop()
        await self.storage.close()

    async def _maintenance_loop(self) -> None:
        while True:
            try:
                await asyncio.sleep(MAINTENANCE_INTERVAL)
                now = self._now()
                self.aggregator.sweep(now, self._max_window_hours())
                # 回退提示去重表：丢弃早于最大窗口的记录，避免无界增长
                notice_cutoff = now - self._max_window_hours() * 3600
                self._fallback_notified = {
                    k: v for k, v in self._fallback_notified.items() if v >= notice_cutoff
                }
                await self._refresh_group_names()
                await self._persist_names()
                # 先把已关账的小时固化进历史汇总，再清理明细；purge 以水位线为
                # 护栏，保证未固化的明细不会先于固化被清掉。
                horizon = await self.storage.rollup_hourly(now)
                retention = int(self.config.get("retention_days", 30) or 0)
                if retention > 0:
                    # 双护栏：不清仍在最大限流窗口内的明细（误配 retention < 窗口
                    # 时保护重启恢复），也不清尚未固化进历史汇总的明细
                    await self.storage.purge_old(
                        min(
                            now - retention * SECONDS_PER_DAY,
                            window_cutoff(now, self._max_window_hours()),
                            horizon,
                        )
                    )
                history_retention = self._config_int("history_retention_days", 0)
                if history_retention > 0:
                    await self.storage.purge_hourly(
                        now - history_retention * SECONDS_PER_DAY
                    )
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                logger.error("quota_hub 维护任务异常: %s", exc)

    # --- 配置助手 -------------------------------------------------------

    @staticmethod
    def _now() -> float:
        return time.time()

    def _window_hours(self) -> float:
        try:
            value = float(self.config.get("window_hours", 5) or 5)
        except (TypeError, ValueError):
            return 5.0
        return value if value > 0 else 5.0  # 窗口 <=0 会驱逐全部用量、变相停用限流

    def _max_window_hours(self) -> float:
        base = self._window_hours()
        for ov in self._overrides.values():
            if ov.window_hours:
                base = max(base, float(ov.window_hours))
        return base

    def _config_int(self, key: str, default: int) -> int:
        try:
            return int(self.config.get(key, default))
        except (TypeError, ValueError):
            return default

    def _id_set(self, key: str) -> set[str]:
        return {normalize_id(x) for x in (self.config.get(key) or []) if normalize_id(x)}

    def _defaults_for(self, scope: str) -> Quota:
        window = self._window_hours()
        # 回退默认对三作用域统一（可被逐实体覆盖），随 quota 一并参与解析。
        fb = dict(
            fallback_provider_id=self._fallback_provider_id(),
            fallback_call_limit=self._fallback_call_limit(),
            fallback_token_limit=self._fallback_token_limit(),
        )
        if scope == SCOPE_PRIVATE:
            return Quota(self._config_int("default_private_calls", 50),
                         self._config_int("default_private_tokens", -1), window, **fb)
        if scope == SCOPE_GROUP:
            return Quota(self._config_int("default_group_calls", 200),
                         self._config_int("default_group_tokens", 1000000), window, **fb)
        return Quota(self._config_int("default_member_calls", 30),
                     self._config_int("default_member_tokens", -1), window, **fb)

    # --- 回退（备用模型）配置 -------------------------------------------

    def _over_limit_action(self) -> str:
        action = str(self.config.get("over_limit_action", OVER_LIMIT_BLOCK) or "").strip()
        return action if action in VALID_OVER_LIMIT_ACTIONS else OVER_LIMIT_BLOCK

    def _fallback_provider_id(self) -> str:
        return str(self.config.get("fallback_provider_id", "") or "").strip()

    def _fallback_call_limit(self) -> int:
        return max(0, self._config_int("fallback_call_limit", 0))

    def _fallback_token_limit(self) -> int:
        return max(0, self._config_int("fallback_token_limit", 0))

    def _fallback_provider_exists(self, provider_id: str) -> bool:
        """供应商存在且支持对话（text_chat）才可作为备用模型。"""
        if not provider_id:
            return False
        getter = getattr(self.context, "get_provider_by_id", None)
        if not callable(getter):
            return False
        try:
            provider = getter(provider_id)
        except Exception:  # noqa: BLE001
            return False
        return provider is not None and hasattr(provider, "text_chat")

    def _provider_options(self) -> list[dict[str, str]]:
        """当前已加载、支持对话的供应商列表，供中台下拉选择备用模型。"""
        options: list[dict[str, str]] = []
        seen: set[str] = set()
        getter = getattr(self.context, "get_all_providers", None)
        providers = getter() if callable(getter) else []
        for provider in providers or []:
            if not hasattr(provider, "text_chat"):
                continue
            try:
                meta = provider.meta()
            except Exception:  # noqa: BLE001
                continue
            pid = str(getattr(meta, "id", "") or "").strip()
            if not pid or pid in seen:
                continue
            seen.add(pid)
            model = str(getattr(meta, "model", "") or "").strip()
            ptype = str(getattr(meta, "type", "") or "").strip()
            detail = " / ".join(x for x in (ptype, model) if x)
            options.append({"id": pid, "label": f"{pid} - {detail}" if detail else pid})
        return options

    def _config_schema_for_page(self) -> dict[str, Any]:
        """向页面 schema 注入备用供应商下拉选项（静态 schema 无法预知供应商）。"""
        schema = copy.deepcopy(self._schema)
        spec = schema.get("fallback_provider_id")
        if isinstance(spec, dict):
            options = self._provider_options()
            spec["options"] = [""] + [o["id"] for o in options]
            spec["option_labels"] = ["（不设置）"] + [o["label"] for o in options]
        return schema

    def _member_defaults_for_group(self, group_id: str) -> Quota:
        """某群的成员默认配额：全局成员默认之上叠加该群的 member_default 覆盖。"""
        md = self._overrides.get(ScopeKey(SCOPE_MEMBER_DEFAULT, group_id, ""))
        return resolve_quota(self._defaults_for(SCOPE_MEMBER), md)

    def _resolve_quota(self, key: ScopeKey) -> Quota:
        # member 走四层链（后者优先）：
        # 全局成员默认 → 群成员默认覆盖 → 用户级成员默认覆盖 → 具体成员覆盖
        if key.scope == SCOPE_MEMBER:
            defaults = self._member_defaults_for_group(key.group_id)
            ud = self._overrides.get(ScopeKey(SCOPE_USER_DEFAULT, "", key.user_id))
            defaults = resolve_quota(defaults, ud)
        else:
            defaults = self._defaults_for(key.scope)
        quota = resolve_quota(defaults, self._overrides.get(key))
        if quota.window_hours <= 0:  # 防御：窗口 <=0 会驱逐全部用量、变相停用限流
            quota = Quota(
                quota.call_limit, quota.token_limit, self._window_hours(), quota.enabled,
                quota.fallback_provider_id, quota.fallback_call_limit,
                quota.fallback_token_limit,
            )
        return quota

    @staticmethod
    def _strip_fallback(quota: Quota) -> Quota:
        """清零回退字段，使硬上限=常规上限（超限即拦截）。"""
        if not (
            quota.fallback_provider_id
            or quota.fallback_call_limit
            or quota.fallback_token_limit
        ):
            return quota
        return Quota(quota.call_limit, quota.token_limit, quota.window_hours, quota.enabled)

    def _save_config(self) -> None:
        save = getattr(self.config, "save_config", None)
        if callable(save):
            save()

    def _serialize_config(self) -> dict[str, Any]:
        return {
            key: self.config.get(key, spec.get("default"))
            for key, spec in self._schema.items()
        }

    @staticmethod
    def _coerce(value: Any, type_str: str) -> Any:
        """把提交值转换为 schema 声明类型；不合法时抛 ValueError/TypeError。

        快速失败而非静默降级：坏类型静默通过会把垃圾值存进配置，list 类型
        收到字符串若静默变 ``[]`` 甚至可能清空监控/白名单。
        """
        if type_str == "bool":
            if isinstance(value, str):
                return value.strip().lower() in ("1", "true", "yes", "on")
            return bool(value)
        if type_str == "int":
            return int(value)
        if type_str == "float":
            return float(value)
        if type_str == "list":
            if isinstance(value, (list, tuple)):
                return list(value)
            raise ValueError("必须是数组")
        return str(value)

    def _sanitize_config(self, raw: dict[str, Any]) -> dict[str, Any]:
        result: dict[str, Any] = {}
        for key, spec in self._schema.items():
            if key in raw:
                type_str = spec.get("type", "string")
                try:
                    result[key] = self._coerce(raw[key], type_str)
                except (TypeError, ValueError):
                    raise ValueError(
                        f"配置项「{key}」的值不合法（应为 {type_str} 类型）"
                    ) from None
        window = result.get("window_hours")
        if window is not None and window <= 0:
            raise ValueError("window_hours 必须大于 0")
        mode = result.get("enforcement_mode")
        if mode is not None and mode not in ("allowlist", "all"):
            raise ValueError("enforcement_mode 必须是 allowlist 或 all")
        action = result.get("over_limit_action")
        if action is not None and action not in VALID_OVER_LIMIT_ACTIONS:
            raise ValueError("over_limit_action 必须是 block 或 fallback")
        # 选择回退时校验备用供应商存在；部分更新时回落到已存配置值。
        effective_action = action if action is not None else self._over_limit_action()
        if effective_action == OVER_LIMIT_FALLBACK:
            pid = str(
                result.get("fallback_provider_id", self.config.get("fallback_provider_id", ""))
                or ""
            ).strip()
            if not pid:
                raise ValueError("选择「回退到备用模型」时必须指定备用模型供应商")
            if not self._fallback_provider_exists(pid):
                raise ValueError(f"未找到备用模型供应商：{pid}")
        return result

    def _apply_config(self, cfg: dict[str, Any]) -> None:
        for key, value in cfg.items():
            self.config[key] = value
        self._save_config()

    # --- 覆盖 / 重置 ----------------------------------------------------

    async def _set_override(self, ov: Override) -> None:
        old = self._overrides.get(ov.key)
        await self.storage.upsert_override(ov)
        self._overrides[ov.key] = ov
        # 专属窗口变更会改变该实体的有效窗口；内存驱逐不可逆，须从 DB 重建回填
        if (old.window_hours if old else None) != ov.window_hours:
            await self._rebuild_usage()

    async def _rebuild_usage(self) -> None:
        """从 DB 重建内存聚合器（窗口变更时调用，非热路径）。

        聚合器的驱逐是破坏性的：窗口调大后，已按旧小窗口逐出的记录只在 DB 里
        还有，不重建会导致限流偏松直到重启。先 flush 落盘队列避免漏掉在途事件。
        """
        await self.writer.flush()
        cutoff = window_cutoff(self._now(), self._max_window_hours())
        self.aggregator.rebuild(await self.storage.load_recent(cutoff))

    async def _set_remark(self, kind: str, entity_id: str, remark: str) -> None:
        await self.storage.set_remark(kind, entity_id, remark)
        if kind == "group":
            if remark:
                self._group_remarks[entity_id] = remark
            else:
                self._group_remarks.pop(entity_id, None)

    def _capture_names(self, event: AstrMessageEvent, group_id: str, user_id: str) -> None:
        """从消息对象捕获群名/昵称到内存缓存（零额外平台调用），变更才标脏。"""
        if group_id:
            group = getattr(getattr(event, "message_obj", None), "group", None)
            name = (getattr(group, "group_name", None) or "").strip()[:64]
            if name and self._group_names.get(group_id) != name:
                self._group_names[group_id] = name
                self._dirty_names.add(("group", group_id))
        if user_id:
            try:
                nick = (event.get_sender_name() or "").strip()[:64]
            except Exception:  # noqa: BLE001
                nick = ""
            if nick and self._user_names.get(user_id) != nick:
                self._user_names[user_id] = nick
                self._dirty_names.add(("user", user_id))

    # --- 经协议获取群名 / 成员昵称（aiocqhttp）-------------------------

    def _resolve_aiocqhttp_client(self) -> Any:
        try:
            instances = self.context.platform_manager.get_insts()
        except Exception:  # noqa: BLE001
            return None
        for platform in instances:
            try:
                if platform.meta().name == "aiocqhttp":
                    return platform.get_client()
            except Exception:  # noqa: BLE001
                continue
        return None

    async def _refresh_group_names(self, force: bool = False) -> None:
        """用一次 get_group_list 批量刷新所有群名（节流，best-effort）。"""
        now = self._now()
        if not force and now - self._group_names_refreshed_at < GROUP_NAME_REFRESH_INTERVAL:
            return
        client = self._resolve_aiocqhttp_client()
        if client is None:
            return  # 非 aiocqhttp / 未就绪：不消耗节流，下次再试
        self._group_names_refreshed_at = now
        try:
            groups = await asyncio.wait_for(
                client.call_action("get_group_list"), timeout=PROTOCOL_TIMEOUT
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("quota_hub 获取群列表失败: %s", exc)
            return
        if not isinstance(groups, list):
            return
        for g in groups:
            if not isinstance(g, dict):
                continue
            gid = str(g.get("group_id") or "")
            name = str(g.get("group_name") or "").strip()[:64]
            if gid and name and self._group_names.get(gid) != name:
                self._group_names[gid] = name
                self._dirty_names.add(("group", gid))

    async def _fetch_member_names(self, group_id: str) -> dict[str, str]:
        """获取某群成员 user_id→显示名（群名片优先）。按群 TTL 缓存，保护协议端。"""
        now = self._now()
        cached = self._member_name_cache.get(group_id)
        if cached and now - cached[0] < MEMBER_NAME_TTL:
            return cached[1]
        if not group_id.isdigit():  # 非数字群号（如 qq_official openid）走不了 OneBot
            return cached[1] if cached else {}
        client = self._resolve_aiocqhttp_client()
        if client is None:
            return cached[1] if cached else {}
        try:
            raw = await asyncio.wait_for(
                client.call_action("get_group_member_list", group_id=int(group_id)),
                timeout=PROTOCOL_TIMEOUT,
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("quota_hub 获取群 %s 成员失败: %s", group_id, exc)
            return cached[1] if cached else {}
        names: dict[str, str] = {}
        if isinstance(raw, list):
            for m in raw:
                if not isinstance(m, dict):
                    continue
                uid = str(m.get("user_id") or "")
                nm = str(m.get("card") or m.get("nickname") or "").strip()[:64]
                if uid and nm:
                    names[uid] = nm
        self._member_name_cache[group_id] = (now, names)
        return names

    def _remember_user_name(self, user_id: str, name: str) -> None:
        """把显示名写入持久昵称缓存（供「按人」表显示），变更才标脏。"""
        if name and self._user_names.get(user_id) != name:
            self._user_names[user_id] = name
            self._dirty_names.add(("user", user_id))

    async def _clear_override(self, scope: str, group_id: str, user_id: str) -> bool:
        deleted = await self.storage.delete_override(scope, group_id, user_id)
        removed = self._overrides.pop(ScopeKey(scope, group_id, user_id), None)
        # 删除带专属窗口的覆盖后该实体回落默认窗口，重建以对齐内存用量
        if removed is not None and removed.window_hours is not None:
            await self._rebuild_usage()
        return deleted

    async def _reset_entity(self, scope: str, group_id: str, user_id: str) -> None:
        await self.writer.flush()  # 确保已入队的 INSERT 先落盘，避免重建时漏掉
        await self.storage.delete_events(scope, group_id, user_id)
        if scope == SCOPE_PRIVATE:
            self.aggregator.drop_private(user_id)
            return
        # group / member 均落在某个群上：先从剩余行查好，再「drop + add」同步原子替换，
        # 避免在 await 间隙出现该群短暂零用量（被绕过限流）。
        cutoff = window_cutoff(self._now(), self._max_window_hours())
        rows = await self.storage.load_events_for_group(group_id, cutoff)
        self.aggregator.drop_group(group_id)
        self.aggregator.add_events(rows)

    # --- 生效范围判定 ---------------------------------------------------

    def _is_subject_to_limit(self, group_id: str, user_id: str) -> bool:
        mode = str(self.config.get("enforcement_mode", "allowlist"))
        if group_id:
            if mode == "all":
                return not (
                    group_id in self._id_set("exempt_groups")
                    or user_id in self._id_set("exempt_users")
                )
            return group_id in self._id_set("monitored_groups")
        if mode == "all":
            return user_id not in self._id_set("exempt_users")
        return user_id in self._id_set("monitored_users")

    def _is_skipped(self, event: AstrMessageEvent) -> bool:
        text = (event.get_message_str() or "").strip()
        if not text:
            return False
        prefixes = [str(p) for p in (self.config.get("skip_prefixes") or [])]
        return any(prefix and text.startswith(prefix) for prefix in prefixes)

    def _decide(self, keys: list[ScopeKey], now: float) -> Decision:
        action_fallback = self._over_limit_action() == OVER_LIMIT_FALLBACK
        provider_ok: dict[str, bool] = {}  # 单次判定内缓存供应商有效性
        items = []
        for key in keys:
            quota = self._resolve_quota(key)
            # 回退额度仅在「全局开启回退 + 该实体备用供应商有效」时生效；否则清零→超限即拦截。
            usable = action_fallback and bool(quota.fallback_provider_id)
            if usable:
                pid = quota.fallback_provider_id
                if pid not in provider_ok:
                    provider_ok[pid] = self._fallback_provider_exists(pid)
                usable = provider_ok[pid]
            if not usable:
                quota = self._strip_fallback(quota)
            calls, tokens, oldest = self.aggregator.usage(key, now, quota.window_hours)
            items.append((key.scope, quota, calls, tokens, oldest))
        return decide_scopes(items, now)

    @staticmethod
    def _platform_of(event: AstrMessageEvent) -> str:
        origin = getattr(event, "unified_msg_origin", "") or ""
        return origin.split(":", 1)[0] if ":" in origin else origin

    # --- 运行期拦截 -----------------------------------------------------

    @_on_waiting_llm_request(priority=900)
    async def _preselect_fallback(self, event: AstrMessageEvent) -> None:
        """在 AstrBot 选择供应商之前预切换备用模型。

        该钩子早于供应商选择触发（见 pipeline），是写入 ``selected_provider`` 唯一
        生效的时机；``on_llm_request`` 时供应商已选定，改写已无效。
        """
        if not bool(self.config.get("enabled", True)):
            return
        if self._over_limit_action() != OVER_LIMIT_FALLBACK:
            return
        if self._is_skipped(event):
            return
        group_id = normalize_id(event.get_group_id())
        user_id = normalize_id(event.get_sender_id())
        if not user_id or not self._is_subject_to_limit(group_id, user_id):
            return
        decision = self._decide(scopes_for(group_id, user_id), self._now())
        if decision.outcome == OUTCOME_FALLBACK and decision.fallback_provider_id:
            event.set_extra("selected_provider", decision.fallback_provider_id)
            # 记录预选结果，供 _enforce 对账：只有真正切换了供应商才发回退提示
            event.set_extra("_quota_hub_preselected", decision.fallback_provider_id)

    @filter.on_llm_request(priority=900)
    async def _enforce(self, event: AstrMessageEvent, req: Any) -> None:
        if not bool(self.config.get("enabled", True)):
            return
        if self._is_skipped(event):
            return
        group_id = normalize_id(event.get_group_id())
        user_id = normalize_id(event.get_sender_id())
        if not user_id:
            return
        if not self._is_subject_to_limit(group_id, user_id):
            return

        # 在判定之前捕获名称：被拦截的实体也应能在中台显示群名/昵称
        self._capture_names(event, group_id, user_id)
        keys = scopes_for(group_id, user_id)
        now = self._now()
        # 此处重新判定（而非复用 _preselect_fallback 的结果）：本钩子是放行/拦截/记账的
        # 权威判定点，以判定时刻的最新用量为准；预选钩子仅负责更早地切换供应商。
        decision = self._decide(keys, now)
        if decision.outcome == OUTCOME_BLOCK:
            if bool(self.config.get("send_block_message", True)):
                template = str(self.config.get("block_message", "") or "")
                try:
                    await event.send(
                        MessageChain().message(format_block_message(template, decision))
                    )
                except Exception as exc:  # noqa: BLE001
                    logger.warning("quota_hub 发送拦截提示失败: %s", exc)
            event.stop_event()
            logger.info(
                "quota_hub 拦截 scope=%s metric=%s used=%s/%s group=%s user=%s",
                decision.scope, decision.metric, decision.used, decision.limit,
                group_id, user_id,
            )
            return

        # 回退区间：供应商已在 on_waiting_llm_request 预切换，此处仅按需提示一次并照常记账。
        if decision.outcome == OUTCOME_FALLBACK and decision.fallback_provider_id:
            preselected = str(event.get_extra("_quota_hub_preselected") or "")
            if preselected == decision.fallback_provider_id:
                await self._maybe_send_fallback_notice(event, decision)
            else:
                # 预选未切换（旧版 AstrBot 缺钩子，或并发下两次判定间越过边界）：
                # 本次实际仍用原供应商，不发「已切换」提示以免误导
                logger.info(
                    "quota_hub 回退判定未经预选生效 preselected=%s expected=%s"
                    " group=%s user=%s",
                    preselected or "-", decision.fallback_provider_id,
                    group_id, user_id,
                )
            logger.info(
                "quota_hub 超限回退 scope=%s metric=%s used=%s/%s provider=%s group=%s user=%s",
                decision.scope, decision.metric, decision.used, decision.limit,
                decision.fallback_provider_id, group_id, user_id,
            )

        eid = self.aggregator.record_call(keys, now)
        model = str(getattr(req, "model", "") or "")
        self.writer.enqueue_insert(
            (eid, int(now), self._platform_of(event), group_id, user_id, 1, 0, model)
        )
        setattr(event, "_quota_hub_eid", eid)

    async def _maybe_send_fallback_notice(
        self, event: AstrMessageEvent, decision: Decision
    ) -> None:
        """切换到备用模型时在会话内提示——同一会话一个窗口内只提示一次。"""
        if not bool(self.config.get("send_fallback_message", True)):
            return
        template = str(self.config.get("fallback_message", "") or "")
        if not template:
            return
        origin = str(getattr(event, "unified_msg_origin", "") or "")
        now = self._now()
        # 冷却用触发作用域的实际窗口（可能被实体覆盖），而非全局默认窗口
        window = (decision.window_hours or self._window_hours()) * 3600
        if origin and now - self._fallback_notified.get(origin, 0.0) < window:
            return
        if origin:
            self._fallback_notified[origin] = now
        try:
            await event.send(
                MessageChain().message(format_block_message(template, decision))
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("quota_hub 发送回退提示失败: %s", exc)

    @filter.on_llm_response()
    async def _record_tokens(self, event: AstrMessageEvent, response: Any) -> None:
        eid = getattr(event, "_quota_hub_eid", None)
        if eid is None:
            return
        usage = getattr(response, "usage", None)
        if usage is None:
            return
        total = getattr(usage, "total", None)
        if total is None:
            total = (getattr(usage, "input", 0) or 0) + (getattr(usage, "output", 0) or 0)
        total = int(total or 0)
        if total <= 0:
            return
        self.aggregator.add_tokens(int(eid), total)
        self.writer.enqueue_token_update(int(eid), total)

    # --- 指令 -----------------------------------------------------------

    @filter.command_group("quota")
    def quota_root(self):  # noqa: ANN201 - 命令组容器
        """配额中枢指令组。"""

    @quota_root.command("help")
    async def quota_help(self, event: AstrMessageEvent):
        yield event.plain_result(HELP_TEXT)

    @quota_root.command("me")
    async def quota_me(self, event: AstrMessageEvent):
        group_id = normalize_id(event.get_group_id())
        user_id = normalize_id(event.get_sender_id())
        lines = ["📊 你的配额用量："]
        for key in scopes_for(group_id, user_id):
            lines.append(self._status_line(key))
        yield event.plain_result("\n".join(lines))

    def _status_line(self, key: ScopeKey) -> str:
        quota = self._resolve_quota(key)
        now = self._now()
        calls, tokens, oldest = self.aggregator.usage(key, now, quota.window_hours)
        if not quota.enabled:
            return f"· {key.label()}：不限"
        call_part = "不限" if quota.call_limit < 0 else f"{calls}/{quota.call_limit}"
        token_part = "不限" if quota.token_limit < 0 else f"{tokens}/{quota.token_limit}"
        return (
            f"· {key.label()}：调用 {call_part}，Token {token_part}"
            f"（窗口 {self._fmt_hours(quota.window_hours)}h）"
        )

    @staticmethod
    def _fmt_hours(hours: float) -> str:
        return str(int(hours)) if float(hours).is_integer() else str(hours)

    @staticmethod
    def _parse_limit(value: str | None) -> int | None:
        if value is None or value == "":
            return None
        return int(value)

    @filter.permission_type(PermissionType.ADMIN)
    @quota_root.command("set")
    async def quota_set(
        self,
        event: AstrMessageEvent,
        scope: str | None = None,
        a: str | None = None,
        b: str | None = None,
        c: str | None = None,
        d: str | None = None,
        e: str | None = None,
    ):
        scope = (scope or "").lower()
        try:
            if scope == "user":
                if a is None or b is None or c is None:
                    raise ValueError
                ov = Override(SCOPE_PRIVATE, "", normalize_id(a),
                              self._parse_limit(b), self._parse_limit(c),
                              float(d) if d else None, True)
            elif scope == "group":
                if a is None or b is None or c is None:
                    raise ValueError
                ov = Override(SCOPE_GROUP, normalize_id(a), "",
                              self._parse_limit(b), self._parse_limit(c),
                              float(d) if d else None, True)
            elif scope == "members":  # 某群「群内每个成员」的默认配额
                if a is None or b is None or c is None:
                    raise ValueError
                ov = Override(SCOPE_MEMBER_DEFAULT, normalize_id(a), "",
                              self._parse_limit(b), self._parse_limit(c),
                              float(d) if d else None, True)
            elif scope == "userdef":  # 该用户在所有群的成员默认配额
                if a is None or b is None or c is None:
                    raise ValueError
                ov = Override(SCOPE_USER_DEFAULT, "", normalize_id(a),
                              self._parse_limit(b), self._parse_limit(c),
                              float(d) if d else None, True)
            elif scope == "member":
                if a is None or b is None or c is None or d is None:
                    raise ValueError
                ov = Override(SCOPE_MEMBER, normalize_id(a), normalize_id(b),
                              self._parse_limit(c), self._parse_limit(d),
                              float(e) if e else None, True)
            else:
                raise ValueError
        except ValueError:
            yield event.plain_result(
                "用法：/quota set user|group|member|members|userdef <...>"
                " <次数> <Token> [小时]\n详见 /quota help"
            )
            return
        if ov.window_hours is not None and ov.window_hours <= 0:
            yield event.plain_result("小时必须大于 0")
            return
        # 合并既有覆盖：只更新指令显式给出的字段，保留中台配置的回退与停用状态
        ov = merge_override(self._overrides.get(ov.key), ov)
        await self._set_override(ov)
        note = "" if ov.enabled else "\n⚠️ 该实体当前为「停用限制」状态（不限流），可在中台恢复"
        yield event.plain_result(
            f"✅ 已设置 {ov.scope} 覆盖：次数={ov.call_limit} Token={ov.token_limit}"
            f" 窗口={ov.window_hours or '默认'}{note}"
        )

    @filter.permission_type(PermissionType.ADMIN)
    @quota_root.command("clear")
    async def quota_clear(
        self,
        event: AstrMessageEvent,
        scope: str | None = None,
        a: str | None = None,
        b: str | None = None,
    ):
        target = self._scope_target(scope, a, b, allow_defaults=True)
        if target is None:
            yield event.plain_result(
                "用法：/quota clear user|group|member|members|userdef <...>"
            )
            return
        deleted = await self._clear_override(*target)
        yield event.plain_result("✅ 已删除覆盖" if deleted else "⚠️ 未找到对应覆盖")

    @filter.permission_type(PermissionType.ADMIN)
    @quota_root.command("reset")
    async def quota_reset(
        self,
        event: AstrMessageEvent,
        scope: str | None = None,
        a: str | None = None,
        b: str | None = None,
    ):
        target = self._scope_target(scope, a, b)
        if target is None:
            yield event.plain_result("用法：/quota reset user|group|member <...>")
            return
        await self._reset_entity(*target)
        yield event.plain_result("✅ 已重置该实体的当前窗口用量")

    @staticmethod
    def _scope_target(
        scope: str | None,
        a: str | None,
        b: str | None,
        *,
        allow_defaults: bool = False,
    ) -> tuple[str, str, str] | None:
        """把指令作用域词解析为覆盖键。

        ``members``（群内成员默认）与 ``userdef``（用户级成员默认）只是覆盖层、
        没有自己的用量事件，故仅 clear（``allow_defaults=True``）接受，reset 不接受。
        """
        scope = (scope or "").lower()
        if scope == "user" and a:
            return (SCOPE_PRIVATE, "", normalize_id(a))
        if scope == "group" and a:
            return (SCOPE_GROUP, normalize_id(a), "")
        if scope == "member" and a and b:
            return (SCOPE_MEMBER, normalize_id(a), normalize_id(b))
        if allow_defaults and scope == "members" and a:
            return (SCOPE_MEMBER_DEFAULT, normalize_id(a), "")
        if allow_defaults and scope == "userdef" and a:
            return (SCOPE_USER_DEFAULT, "", normalize_id(a))
        return None

    @filter.permission_type(PermissionType.ADMIN)
    @quota_root.command("remark")
    async def quota_remark(
        self,
        event: AstrMessageEvent,
        group_id: str | None = None,
        remark: str | None = None,
    ):
        if not group_id:
            yield event.plain_result(
                "用法：/quota remark <群号> [备注]\n"
                "备注留空则清除；含空格的备注请在数据中台设置。"
            )
            return
        text = "" if remark is None else str(remark).strip()[:64]
        await self._set_remark("group", normalize_id(group_id), text)
        action = "设置" if text else "清除"
        suffix = f"：{text}" if text else ""
        yield event.plain_result(f"✅ 已{action}群 {group_id} 的备注{suffix}")

    @filter.permission_type(PermissionType.ADMIN)
    @quota_root.command("monitor")
    async def quota_monitor(
        self,
        event: AstrMessageEvent,
        action: str | None = None,
        kind: str | None = None,
        ident: str | None = None,
    ):
        async for result in self._mutate_list(
            event, action, kind, ident, "monitored_groups", "monitored_users"
        ):
            yield result

    @filter.permission_type(PermissionType.ADMIN)
    @quota_root.command("exempt")
    async def quota_exempt(
        self,
        event: AstrMessageEvent,
        action: str | None = None,
        kind: str | None = None,
        ident: str | None = None,
    ):
        async for result in self._mutate_list(
            event, action, kind, ident, "exempt_groups", "exempt_users"
        ):
            yield result

    async def _mutate_list(
        self,
        event: AstrMessageEvent,
        action: str | None,
        kind: str | None,
        ident: str | None,
        group_key: str,
        user_key: str,
    ):
        action = (action or "").lower()
        kind = (kind or "").lower()
        ident = normalize_id(ident)
        if action not in ("add", "del") or kind not in ("group", "user") or not ident:
            yield event.plain_result("用法：add|del group|user <ID>")
            return
        key = group_key if kind == "group" else user_key
        items = self._id_set(key)
        if action == "add":
            items.add(ident)
        else:
            items.discard(ident)
        self.config[key] = sorted(items)
        self._save_config()
        yield event.plain_result(f"✅ 已更新 {key}：{sorted(items)}")

    @filter.permission_type(PermissionType.ADMIN)
    @quota_root.command("stats")
    async def quota_stats(self, event: AstrMessageEvent, days: str | None = None):
        if days is not None:
            yield await self._history_stats_result(event, days)
            return
        window_hours = self._window_hours()
        cutoff = self._now() - window_hours * 3600
        overview = await self.storage.overview(cutoff)
        top_groups = (await self.storage.group_totals(cutoff))[:5]
        lines = [
            f"📊 最近 {self._fmt_hours(window_hours)} 小时概览：",
            f"· 总调用 {overview['total_calls']}，总 Token {overview['total_tokens']}",
            f"· 活跃群 {overview['active_groups']}，活跃用户 {overview['active_users']}",
        ]
        if top_groups:
            lines.append("· Top 群（Token）：")
            for gid, calls, tokens in top_groups:
                lines.append(f"   - {gid}: {calls} 次 / {tokens} token")
        yield event.plain_result("\n".join(lines))

    async def _history_stats_result(
        self, event: AstrMessageEvent, days: str
    ) -> MessageEventResult:
        """``/quota stats <天数>`` 的历史统计文本（数据来自小时级汇总+未固化明细）。"""
        try:
            n = int(days)
        except (TypeError, ValueError):
            n = 0
        if not 1 <= n <= 365:
            return event.plain_result("用法：/quota stats [天数]，天数为 1-365 的整数")
        now = self._now()
        stats = await self.storage.history_stats(now - n * SECONDS_PER_DAY, now)
        totals = stats["totals"]
        active_days = max(1, totals["active_days"])
        lines = [
            f"📊 近 {n} 天历史统计：",
            f"· 总调用 {totals['calls']}，总 Token {totals['tokens']}",
            f"· 日均调用 {totals['calls'] // active_days}，"
            f"日均 Token {totals['tokens'] // active_days}"
            f"（按 {totals['active_days']} 个活跃日计）",
            f"· 活跃群 {totals['active_groups']}，活跃用户 {totals['active_users']}",
        ]
        top_groups = stats["top_groups"][:5]
        if top_groups:
            lines.append("· Top 群（Token）：")
            for gid, calls, tokens in top_groups:
                label = self._group_remarks.get(gid) or self._group_names.get(gid)
                shown = f"{label}({gid})" if label else gid
                lines.append(f"   - {shown}: {calls} 次 / {tokens} token")
        top_models = [m for m in stats["models"] if m[0]][:3]
        if top_models:
            lines.append("· Top 模型（Token）：")
            for model, calls, tokens in top_models:
                lines.append(f"   - {model}: {calls} 次 / {tokens} token")
        return event.plain_result("\n".join(lines))
