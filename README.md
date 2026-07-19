# 配额中枢 · astrbot_plugin_quota_hub

对 **个人私聊 / 整个群共享 / 群内每个成员** 三种作用域，按 **滚动时间窗口** 做
**调用次数** 与 **Token 额度** 双重限额。内置 **数据中台** 可视化与动态调参，
管理员可用指令实时调整配额。无需 Redis、无需额外端口——纯用 AstrBot 原生「插件
Pages」+ SQLite（Python 内置）。

> ⚠️ 与 `astrbot_plugin_daily_limit` 功能冲突：二者都挂 `on_llm_request`，同时启用会造成双重限流，请勿同时启用。

## 安装

- **方式一（推荐）**：AstrBot WebUI → 插件市场，搜索 `astrbot_plugin_quota_hub` 安装。
- **方式二**：克隆到 AstrBot 的 `data/plugins/` 目录后在 WebUI 重载插件：

  ```bash
  cd AstrBot/data/plugins
  git clone https://github.com/Dracowyn/astrbot_plugin_quota_hub.git
  ```

仅依赖 Python 标准库与 AstrBot 自带依赖（quart），无需额外安装。要求 AstrBot `>=4.24.2`。

## 特性

- **三作用域同时生效**：群聊消息会 **同时** 检查「全群共享额度」与「群内成员个人额度」，任一超限即拦截。
- **双指标**：调用次数为硬限；Token 为软限（窗口内累计达上限即拦截下一条）。`-1` 表示该指标不限。
- **滚动窗口**：统计「最近 N 小时」（默认 5，可配），随时间平滑滚动。可对单实体设置专属窗口。
- **逐实体覆盖**：可对具体某个人 / 某个群 / 某群内某人设置专属配额，覆盖默认值；还可对某群设置**群内成员默认配额**（对该群全体成员生效）、对某用户设置**用户级成员默认配额**（该用户在所有群生效）。成员生效配额的解析链（后者优先）：全局默认 → 群成员默认 → 用户级成员默认 → 具体成员专属覆盖，逐字段继承。
- **两种生效范围**：`allowlist`（默认，仅监控列表内生效）或 `all`（全员生效，白名单豁免）。
- **超限回退备用模型**：「超限时的措施」选 `fallback` 后，达到常规上限不再拦截，而是在「常规上限 + 回退额度」的硬上限内改用备用模型继续回复，超过硬上限才拦截；备用模型与回退额度（调用 / Token 分别设置）可逐实体覆盖，切换时可在会话内提示一次。
- **数据中台**：默认展示按群 / 按人用量、趋势图，可在页面上直接编辑配额、重置用量；顶部 TAB 可切到配置页。
- **历史统计**：明细定期清理之外，另有小时级汇总**长期保留**（`history_retention_days`，默认永久、开销极小）。「历史统计」页提供 24 小时 / 7 / 30 / 90 / 365 天的用量趋势（24 小时按整点、多日按自然日）、群 / 用户排行、模型 / 平台分布与 7×24 时段热力；`/quota stats [天数]` 可在会话内查看文字版。
- **高并发友好**：限流判定走 **内存滚动窗口聚合器**（零数据库访问），用量 **异步批量** 落盘到 SQLite，瓶颈始终是 LLM 而非数据库。

## 管理员指令

```
/quota me                                   查询自己的用量与剩余
/quota help                                 指令帮助
/quota set user   <用户ID> <次数> <Token> [小时]
/quota set group  <群号>   <次数> <Token> [小时]
/quota set member <群号> <用户ID> <次数> <Token> [小时]
/quota set members <群号> <次数> <Token> [小时]   某群全体成员的默认配额
/quota set userdef <用户ID> <次数> <Token> [小时] 该用户在所有群的成员默认配额
/quota clear  user|group|member|members|userdef <...>  删除覆盖（回落默认）
/quota reset  user|group|member <...>       清空当前窗口用量
/quota monitor add|del group|user <ID>      维护监控名单（allowlist 模式）
/quota exempt  add|del group|user <ID>      维护白名单（all 模式）
/quota stats [天数]                         用量概览；带天数（1-365）时查看历史统计
```
次数 / Token 填 `-1` 表示不限；小时省略则用全局默认窗口。对已有覆盖的实体，
`/quota set` 只更新显式给出的字段，中台配置的回退设置与停用状态保持不变。
`/quota reset member` 会连带扣减全群共享用量（用量事件是单一事实源）。

## 数据中台

WebUI → 插件列表 → 进入「配额中枢」插件详情 → 打开「配额中枢」Page：

- **数据中台**（默认）：概览卡片、用量趋势图、按群 / 按人用量表；每行可「编辑配额 / 重置 / 查看成员」。
- **历史统计**：24 小时 / 7 / 30 / 90 / 365 天时间范围切换；用量趋势（24 小时视图按整点、多日视图按自然日，Token / 调用指标切换）、群 / 用户排行、模型 / 平台分布、周几 × 小时的时段热力。数据来自小时级汇总 + 未固化明细的合并口径，统计到当前时刻。
- **配置**：从 schema 渲染表单，编辑后保存即生效（含监控 / 白名单、默认配额、窗口、拦截文案等）。

## 统计口径说明

- **调用在请求发出前计次**：LLM 调用失败不退还额度（避免失败重试绕过限流）；
  响应未回传 usage 时该次 Token 记 0。
- **多轮工具调用的 Token 以最后一轮响应的 usage 计**（AstrBot 暂未向插件钩子暴露
  全程累计值），实际消耗可能略高于统计值。
- **`/quota reset` 只影响未固化的近期数据**（约最近 1~2 小时），已固化的历史统计
  不会被重置——历史即历史。

## 架构

```
main.py            插件入口：on_llm_request 拦截 / on_llm_response 回填 / 指令 / 注册 Web API
core/aggregator.py 内存滚动窗口聚合器（热路径，零 DB）
core/writer.py     异步批量落盘队列
core/storage.py    SQLite(WAL + busy_timeout，单写连接 + 锁 + to_thread)
core/storage_history.py 小时级汇总固化（usage_hourly）与历史统计查询
core/quota.py      配额解析（覆盖优先）/ 拦截判定 / 文案
core/windows.py    滚动窗口时间计算
core/models.py     不可变模型与作用域工具
api/routes.py      数据中台 Web API（Mixin）
pages/dashboard/   前端（index.html / app.js / style.css）
```

数据存储于 `data/plugin_data/astrbot_plugin_quota_hub/quota.db`。

## 测试

```bash
cd data/plugins/astrbot_plugin_quota_hub
pytest -q                       # 全部单元/集成测试
pytest --cov=core --cov-report=term-missing -q   # 覆盖率（核心逻辑 >90%）
```

## 许可证

[MIT](./LICENSE) © 2026 Dracowyn

## 致谢

- 图表由 [Apache ECharts](https://echarts.apache.org/) 6.0.0 驱动（Apache-2.0，已本地打包，离线可用）。第三方组件声明见 [NOTICE](./NOTICE)。
