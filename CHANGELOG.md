# 更新日志

本项目所有值得注意的变更都记录在此文件。

格式参考 [Keep a Changelog](https://keepachangelog.com/zh-CN/1.1.0/)，
版本号遵循 [语义化版本 SemVer](https://semver.org/lang/zh-CN/)。

## [未发布]

## [0.3.0] - 2026-07-19

### 新增

- **历史数据统计**：在受 `retention_days` 约束的逐条明细之外，新增**小时级汇总表
  `usage_hourly` 长期保留**（`history_retention_days` 配置保留天数，`0`=永久，默认永久，
  存储开销极小）。维护循环把「已关账」的整点小时从明细聚合固化（幂等重算水位小时，
  吸收迟到的 token 回填）；明细清理以固化水位线为护栏，保证未固化数据不会先被清掉。
  - **数据中台新增「历史统计」TAB**：7/30/90/365 天时间范围切换；概览卡片（总量 / 日均 /
    活跃群 / 活跃用户）；每日用量趋势（单轴柱状，Token / 调用指标切换）；群 / 用户
    Top 10 排行（横向条形）；模型 / 平台用量分布（环形图）；周几 × 小时的 7×24
    时段热力图。历史查询自动合并「已固化汇总 + 水位线之后的实时明细」，统计到当前时刻。
  - **`/quota stats [天数]`**：带天数（1-365）时输出历史统计文字版（总量、日均、
    活跃数、Top 群、Top 模型），群名优先显示备注。
  - 新增 `GET history` 接口（`days` 参数），返回 totals / daily / top_groups /
    top_users / models / platforms / heatmap / end_day（服务端本地时区的「今天」，
    供前端补零日历对齐）。

### 数据库

- 新增 `usage_hourly` 表（主键 `hour_ts + platform + group_id + user_id + model`）
  及 `group_id` / `user_id` 维度索引；旧库初始化时自动建表，无需迁移。

## [0.2.0] - 2026-06-22

### 新增

- **超限回退到备用模型**：新增「超限时的措施」配置（`block` 拦截 / `fallback` 回退）。
  选择回退后，作用域达到常规上限时不再拦截，而是在 `常规上限 + 回退额度` 的硬上限
  之内改用备用模型继续回复，超过硬上限才拦截。
  - 回退额度对「调用次数 / Token」分别设置（`fallback_call_limit` / `fallback_token_limit`，
    `0` 表示该指标不回退）；硬上限 = 常规上限 + 回退额度。
  - 备用模型供应商与回退额度均可**逐实体覆盖**（个人 / 群 / 群内成员），留空则继承全局默认；
    中台「配额」弹窗新增备用模型下拉与额外额度输入。
  - 在 `on_waiting_llm_request` 钩子内于 AstrBot 选择供应商前写入 `selected_provider`
    完成切换；落盘用量记录的模型名即为备用模型。
  - 切换时可在会话内提示一次（`send_fallback_message` / `fallback_message`，同一会话一个
    窗口内只提示一次）。
  - 新增 `GET providers` 接口与配置页备用供应商下拉（动态注入当前已加载的聊天模型供应商）。
- **群成员额度恢复时间**：成员弹窗新增「额度恢复」列，显示窗口内最早一次用量离开窗口的
  剩余时长（口径与拦截提示 / `/quota me` 的「约 X 后恢复」一致）。

### 变更

- **配额编辑弹窗改为按「覆盖值」预填**：留空即继承默认，默认值以输入框占位提示展示，
  「留空用默认」语义自此成立；可清晰地为单个成员设置区别于默认的专属上限，并修复了
  编辑带自定义窗口的覆盖时窗口被重置的问题。

### 修复

- 从成员弹窗点击「配额」时，编辑弹窗层级低于成员弹窗导致被遮挡、无法操作的问题
  （提升编辑 / 确认弹窗的 `z-index`）。
- 配额编辑弹窗在屏幕较矮的设备上内容（含保存按钮）被裁剪、无法滚动到的问题
  （卡片限高并内部滚动，弹窗四周留白）。
- 用量趋势图右上角 Y 轴名与图例文字重叠（移除冗余轴名，统一由图例标识）；
  峰值文案「峰值 … token / 桶」改为更易懂的「单时段峰值 … token」。

### 文档

- 移除「替代 `astrbot_plugin_daily_limit`」的表述，改为中性的功能冲突提示
  （二者勿同时启用，避免双重限流）。

### 数据库

- `overrides` 表新增 `fallback_provider_id` / `fallback_call_limit` / `fallback_token_limit`
  三列；旧库在初始化时自动 `ALTER TABLE` 补列，新列为 `NULL`（语义=继承默认）。

## [0.1.0] - 2026-06-18

首个公开发布版本。

### 新增

- **三作用域限额**：对「个人私聊 / 全群共享 / 群内成员」按滚动时间窗口（默认 5 小时，可配）同时做「调用次数」（硬限）与「Token」（软限）双重限额；任一作用域超限即拦截，`-1` 表示该指标不限。
- **逐实体覆盖**：可对某个人 / 某个群 / 某群内某成员设置专属配额与窗口，覆盖全局默认。
- **两种生效范围**：`allowlist`（仅监控名单内生效，默认）与 `all`（全员生效，白名单豁免），可切换。
- **管理员指令组 `/quota`**：`me` / `help` / `set` / `clear` / `reset` / `monitor` / `exempt` / `stats` / `remark`。
- **数据中台（插件页面）**：
  - 概览卡片、ECharts 用量趋势图（Token 柱状 + 调用折线，双 Y 轴）与用量占比环形图；
  - 按群 / 按人用量表，支持在线编辑配额、重置用量、设置群备注、下钻查看群成员；
  - 顶部 TAB 切换到配置页，从 schema 渲染表单并保存即时生效。
- **协议数据增强**：自动获取 QQ 群名与群成员昵称，群 / 成员展示头像。
- **高并发架构**：限流判定走内存滚动窗口聚合器（零数据库访问），用量异步批量落盘到 SQLite（WAL + 单写连接 + 锁），重启后从近窗口事件恢复。
- **图表本地化**：本地打包 [Apache ECharts](https://echarts.apache.org/) 6.0.0（Apache-2.0），无需外网 CDN，离线可用。
- **测试**：pytest 单元 / 集成测试，核心逻辑覆盖率 >90%。

### 安全

- 内置 `.gitignore` 排除运行时 `data/`（含 SQLite 数据库与主框架配置）、`*.db`、缓存等，避免敏感数据误入版本库。

[未发布]: https://github.com/Dracowyn/astrbot_plugin_quota_hub/compare/v0.3.0...HEAD
[0.3.0]: https://github.com/Dracowyn/astrbot_plugin_quota_hub/compare/v0.2.0...v0.3.0
[0.2.0]: https://github.com/Dracowyn/astrbot_plugin_quota_hub/compare/v0.1.0...v0.2.0
[0.1.0]: https://github.com/Dracowyn/astrbot_plugin_quota_hub/releases/tag/v0.1.0
