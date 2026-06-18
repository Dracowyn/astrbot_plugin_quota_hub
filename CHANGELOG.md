# 更新日志

本项目所有值得注意的变更都记录在此文件。

格式参考 [Keep a Changelog](https://keepachangelog.com/zh-CN/1.1.0/)，
版本号遵循 [语义化版本 SemVer](https://semver.org/lang/zh-CN/)。

## [未发布]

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

[未发布]: https://github.com/Dracowyn/astrbot_plugin_quota_hub/compare/v0.1.0...HEAD
[0.1.0]: https://github.com/Dracowyn/astrbot_plugin_quota_hub/releases/tag/v0.1.0
