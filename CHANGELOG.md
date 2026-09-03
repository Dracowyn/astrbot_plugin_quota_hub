# 更新日志

本项目所有值得注意的变更都记录在此文件。

格式参考 [Keep a Changelog](https://keepachangelog.com/zh-CN/1.1.0/)，
版本号遵循 [语义化版本 SemVer](https://semver.org/lang/zh-CN/)。

## [未发布]

## [0.4.0] - 2026-09-03

### 新增

- **长窗口（天级锚定配额）**：在原有小时级滚动「短窗口」之外，新增以天计的
  「长窗口」（`long_window_days`，全局默认 7 天）。实体第一次放行调用时开窗
  （即便长窗口配额为 `-1` 不限，周期也会开启，否则重置次数永远补不满），满
  N 天整体到期归零，每个实体的开窗时刻各不相同；判定顺序为**先长窗口后短
  窗口**，同一窗口内群共享池先于成员，长窗口耗尽**永远拦截**、不参与回退。
  新增配置项 `default_{private,group,member}_long_{calls,tokens}`（默认
  `-1` 不限）；`/quota setlong user|group|member|members|userdef <...>
  <次数> <Token> [天数]` 只写长窗口字段。
- **自助重置**：新增配置项 `allow_self_reset`（默认关闭）。开启后用户可用
  `/quota reset me [long]` 重置自己短 / 长窗口的用量，每次消耗一次「重置
  次数」；次数按实体、按短 / 长窗口分别计（`self_reset_short_count` /
  `self_reset_long_count`，可逐实体覆盖），仅在长窗口**自然到期**时补满到
  配置值——由重置结束的周期再开窗不补满。群共享池不能自助重置，只能由
  管理员重置。`/quota setreset user|member|members|userdef <...> <短窗次
  数> <长窗次数>` 只写重置次数字段。
- **追加重置次数的申请流程**：新增配置项 `allow_reset_request`（默认关闭）、
  `request_max_count`（单次最多申请数量，默认 3）、`request_notify_sessions`
  （审批通知会话列表）。用户 `/quota request short|long [数量=1] [理由]`
  发起申请（需要该实体当前有进行中的长窗口周期，同一实体同时只能有一条
  待审批申请），推送到 `request_notify_sessions` 后由管理员
  `/quota requests` 查看、`/quota approve <id> [数量]` / `/quota deny <id>
  [理由]` 审批；批准即发放到当前周期，主动通知申请者，推送失败（如
  `qq_official` 平台不支持主动推送）则在申请者下次 `/quota me` 时展示一次。
  新增 `/quota grant user|member <...> <短窗次数> <长窗次数>`（管理员直接
  发放，不经过申请）与 `/quota session`（打印当前会话标识，用于填入
  `request_notify_sessions`）。
- **`/quota me` 支持普通用户查询**：新增配置项 `allow_user_query`（默认开启，
  管理员不受限）与拒绝提示文案 `query_denied_message`。输出改为每个作用域
  两行（短窗口一行含「约 X 后开始恢复」、长窗口一行含到期时间或「当前无进
  行中的周期」），末尾一行显示剩余自助重置次数、待审批申请与尚未送达的
  审批结果。

### 变更

- **重置改为写标记 / 关闭周期，不再删除用量事件**：`/quota reset`（指令与
  中台）此前直接删除 `usage_events` 行，会污染尚未固化的历史统计、且允许
  通过反复重置刷空群共享池；现改为短窗口写入「重置标记」时间戳（该窗口只
  统计标记之后的用量）、长窗口结束当前周期，事件本身永不删除。管理员重置
  与自助重置走同一机制（管理员不消耗次数）。**`/quota reset member` 不再
  连带扣减群共享池用量**——这是本版本刻意的行为变更，历史统计完全不受
  影响。详见 [ADR 0001](./docs/adr/0001-reset-marker-instead-of-deleting-events.md)。
  README「统计口径说明」与「管理员指令」相应描述已更新。
- **拦截 / 回退提示模板新增变量**：`{window_label}`（如「短窗口(5小时)」/
  「长窗口(7天)」）与 `{window_days}`；`block_message` 默认文案改为
  `⚠️ 已达使用上限（{scope_label} {window_label} {metric_label}：
  {used}/{limit}），约 {reset_in} 后恢复。如需提升请联系管理员。`。时长
  展示 ≥24 小时时改用「N天M小时」而非「N小时」，避免长窗口读数无意义。
- **数据中台 API**：`override` 接口的覆盖保存改为只更新请求体中出现的字段，
  避免清空未提交的长窗口 / 重置次数等字段；`reset` 接口新增 `window`
  参数（`short` / `long`）；按群 / 按人用量按「标记后口径」展示当前窗口
  用量，「按人」合计只扣减私聊实体标记前的那一段用量。逐实体编辑长窗口 /
  重置次数与「申请与重置」管理页面留待下一阶段前端工作，本版本仅指令与
  API 支持。
- **明细清理护栏扩展到长窗口**：`retention_days` 小于当前最长的长窗口天数
  时，清理以长窗口天数为准（长窗口用量从明细重算，见
  [ADR 0002](./docs/adr/0002-anchored-long-window-rebuilt-from-events.md)）。

### 数据库

- 新增 `entity_state`（每实体的周期状态：长窗口开窗时刻、短窗口重置标记、
  剩余自助重置次数）、`reset_log`（重置日志）、`reset_requests`（重置次数
  申请）三张表；`overrides` 表新增 `long_calls` / `long_tokens` /
  `long_window_days` / `self_reset_short` / `self_reset_long` 五列。旧库
  初始化时自动建表 / `ALTER TABLE` 补列，无需手动迁移。

## [0.3.0] - 2026-07-19

### 新增

- **历史数据统计**：在受 `retention_days` 约束的逐条明细之外，新增**小时级汇总表
  `usage_hourly` 长期保留**（`history_retention_days` 配置保留天数，`0`=永久，默认永久，
  存储开销极小）。维护循环把「已关账」的整点小时从明细聚合固化（幂等重算水位小时，
  吸收迟到的 token 回填）；明细清理以固化水位线为护栏，保证未固化数据不会先被清掉。
  - **数据中台新增「历史统计」TAB**：24 小时 / 7 / 30 / 90 / 365 天时间范围切换；
    概览卡片（总量 / 日均 / 活跃群 / 活跃用户，24 小时视图不展示日均）；用量趋势
    （单轴柱状，Token / 调用指标切换，24 小时视图按整点、多日视图按自然日）；
    群 / 用户 Top 10 排行（横向条形）；模型 / 平台用量分布（环形图）；周几 × 小时
    的 7×24 时段热力图。历史查询自动合并「已固化汇总 + 水位线之后的实时明细」，
    统计到当前时刻。
  - **`/quota stats [天数]`**：带天数（1-365）时输出历史统计文字版（总量、日均、
    活跃数、Top 群、Top 模型），群名优先显示备注。
  - 新增 `GET history` 接口（`days` 参数），返回 totals / daily / top_groups /
    top_users / models / platforms / heatmap / end_day / end_ts（后两者为服务端
    本地日期与当前时刻，供前端补零日历 / 小时轴对齐）；`days<=2` 时额外返回按整点
    的 hourly 序列。

- **两层成员默认覆盖（新覆盖层）**：新增 `member_default`（某群全体成员的默认
  配额）与 `user_default`（某用户在所有群的成员默认配额）两个覆盖作用域，均含
  窗口与回退字段。成员生效配额解析链（后者优先）：「全局 `default_member_*` →
  群成员默认 → 用户级成员默认 → 具体成员专属覆盖」，逐字段继承。指令
  `/quota set members <群号> ...`、`/quota set userdef <用户ID> ...` 与对应的
  `clear`；中台成员弹窗新增「成员默认配额」编辑入口（已设置时高亮）、按人表
  新增「群内默认」编辑按钮，按群 / 按人列表显示对应徽标。复用 overrides 表，
  无需迁移。

### 修复

- **`/quota set` 不再清掉中台配置的逐实体设置**：指令只更新显式给出的字段
  （次数 / Token / 窗口），既有覆盖的回退供应商、回退额度与停用状态保持不变
  （此前整行 upsert 会把它们重置为默认）。
- **窗口调大后内存用量即时回填**：通过指令 / 中台修改全局或单实体窗口时，从 DB
  重建内存聚合器；此前已按旧小窗口驱逐的记录要到重启才回来，期间限流偏松。
- **明细清理增加窗口护栏**：`retention_days` 误配得小于最大限流窗口时，仍在窗口
  内的明细不再被清掉（避免重启恢复后用量凭空变少）。
- **回退提示与实际供应商对账**：仅当预选钩子真正切换了备用模型才发送「已切换」
  提示；预选未生效（旧版 AstrBot 缺 `on_waiting_llm_request` 钩子，或并发下两次
  判定间越过边界）时不再误报，改记日志。
- **配置保存快速失败**：类型不合法的配置值现在返回带字段名的明确错误，而不是
  静默存入垃圾值（list 类型收到字符串时甚至可能清空监控 / 白名单）；新增
  `window_hours > 0` 校验。
- 非数字群号（如 qq_official 的 openid）不再反复尝试 OneBot 协议拉取群成员而刷
  警告日志；移除未使用的 `TOP_N` 常量。
- **大数值缩写展示**：概览 / 历史统计卡片与表格用量条中 ≥100 万的数值缩写为
  `k` / `M`（如 `45.6M`），鼠标悬停显示精确值，避免千万级 Token 撑破卡片布局。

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

[未发布]: https://github.com/Dracowyn/astrbot_plugin_quota_hub/compare/v0.4.0...HEAD
[0.4.0]: https://github.com/Dracowyn/astrbot_plugin_quota_hub/compare/v0.3.0...v0.4.0
[0.3.0]: https://github.com/Dracowyn/astrbot_plugin_quota_hub/compare/v0.2.0...v0.3.0
[0.2.0]: https://github.com/Dracowyn/astrbot_plugin_quota_hub/compare/v0.1.0...v0.2.0
[0.1.0]: https://github.com/Dracowyn/astrbot_plugin_quota_hub/releases/tag/v0.1.0
