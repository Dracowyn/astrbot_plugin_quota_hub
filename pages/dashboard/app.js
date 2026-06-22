// 配额中枢数据中台前端。通过 window.AstrBotPluginPage bridge 与后端通信。

const bridge = window.AstrBotPluginPage;

const state = {
  view: "groups", // groups | users
  windowHours: 5,
  groups: [],
  users: [],
  members: [], // 当前打开的成员弹窗的成员列表
  membersGroupId: null, // 当前打开成员弹窗的群（null=未打开）
  filter: "",
  schema: {},
  config: {},
  // 各作用域的默认配额（用作配额编辑弹窗的占位提示），随对应列表接口返回刷新
  defaults: { group: {}, private: {}, member: {} },
  providers: [], // 可用聊天模型供应商 [{id,label}]，供回退模型下拉
};

// ---------------------------------------------------------------- 工具

const $ = (sel) => document.querySelector(sel);

function esc(s) {
  return String(s ?? "").replace(/[&<>"']/g, (c) =>
    ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]),
  );
}

const fmt = (n) => Number(n || 0).toLocaleString("en-US");

// 秒数 → 中文可读时长，与后端 windows.format_duration 口径一致（如 2小时15分钟）。
function fmtDuration(seconds) {
  const total = Math.max(0, Math.round(Number(seconds) || 0));
  if (total < 60) return `${total}秒`;
  const minutes = Math.floor(total / 60);
  if (minutes < 60) return `${minutes}分钟`;
  const hours = Math.floor(minutes / 60);
  const rem = minutes % 60;
  return rem ? `${hours}小时${rem}分钟` : `${hours}小时`;
}

let toastTimer = null;
function toast(message, isError) {
  const el = $("#toast");
  clearTimeout(toastTimer); // 连续 toast 时取消上一个定时器，避免新提示被旧定时器提前隐藏
  el.textContent = message;
  el.className = "toast" + (isError ? " err" : "");
  toastTimer = setTimeout(() => el.classList.add("hidden"), 2600);
}

// bridge.apiGet/apiPost 已在 status==ok 时直接 resolve 后端 data 字段，error 时 reject。
async function call(method, endpoint, payload) {
  return method === "GET"
    ? await bridge.apiGet(endpoint, payload || {})
    : await bridge.apiPost(endpoint, payload || {});
}

function meter(used, limit) {
  if (Number(limit) < 0) {
    return `<div class="meter"><span class="num">${fmt(used)} · <span class="inf">∞</span></span></div>`;
  }
  const lim = Number(limit);
  const pct = lim === 0 ? 100 : Math.min(100, (used / lim) * 100);
  const cls = pct >= 100 ? "full" : pct >= 80 ? "warn" : "";
  return `<div class="meter">
    <div class="track"><div class="fill ${cls}" style="width:${pct}%"></div></div>
    <span class="num">${fmt(used)}/${fmt(lim)}</span>
  </div>`;
}

// QQ 头像：数字 id 才走腾讯 CDN（群用 p.qlogo，用户用 q1.qlogo）；非数字 id 仅显示首字母。
// 头像作背景图覆盖在首字母之上，加载失败时自动露出首字母，无需 onerror。
function avatarChip(name, id, kind) {
  const sid = String(id ?? "");
  const initial = esc((name || sid || "?").trim().charAt(0).toUpperCase() || "?");
  let bg = "";
  if (/^\d+$/.test(sid)) {
    const url =
      kind === "group"
        ? `https://p.qlogo.cn/gh/${sid}/${sid}/100`
        : `https://q1.qlogo.cn/g?b=qq&nk=${sid}&s=100`;
    bg = ` style="background-image:url('${url}')"`;
  }
  return `<span class="avatar"${bg}>${initial}</span>`;
}

function entityCell(name, id, remark, kind, hasOverride) {
  const title = name
    ? `<span>${esc(name)}</span>`
    : `<span class="unnamed">(未命名)</span>`;
  const tag = remark ? `<span class="remark-tag">${esc(remark)}</span>` : "";
  const ov = hasOverride ? `<span class="badge">覆盖</span>` : "";
  return `<div class="entity">
    ${avatarChip(name, id, kind)}
    <div class="entity-info">
      <div class="entity-name">${title}${tag}${ov}</div>
      <div class="entity-id">${esc(id)}</div>
    </div>
  </div>`;
}

// 通用确认弹窗（沙箱禁用了原生 confirm，故自建，返回 Promise<boolean>）
let confirmResolve = null;
function confirmDialog(message) {
  if (confirmResolve) settleConfirm(false); // 结束上一个未决确认，避免 resolver 被覆盖而永挂
  return new Promise((resolve) => {
    confirmResolve = resolve;
    $("#confirm-msg").textContent = message;
    $("#confirm-modal").classList.remove("hidden");
  });
}
function settleConfirm(value) {
  $("#confirm-modal").classList.add("hidden");
  const r = confirmResolve;
  confirmResolve = null;
  if (r) r(value);
}
$("#confirm-ok").addEventListener("click", () => settleConfirm(true));
$("#confirm-cancel").addEventListener("click", () => settleConfirm(false));
$("#confirm-modal").addEventListener("click", (ev) => {
  if (ev.target.id === "confirm-modal") settleConfirm(false);
});

// ---------------------------------------------------------------- 概览 + 图表

async function loadDashboard() {
  try {
    const data = await call("GET", "overview");
    state.windowHours = data.window_hours;
    renderCards(data);
    renderTrend(data.timeseries || []);
  } catch (e) {
    toast(e.message, true);
  }
  await loadTable();
}

function card(label, value, opts = {}) {
  const help = opts.help ? `<span class="help" title="${esc(opts.help)}">?</span>` : "";
  const unit = opts.unit ? `<span class="unit">${esc(opts.unit)}</span>` : "";
  const foot = opts.foot ? `<div class="foot">${esc(opts.foot)}</div>` : "";
  const cls = ["v", opts.small ? "small" : "", opts.tone || ""].filter(Boolean).join(" ");
  return `<div class="card">
    <div class="k">${esc(label)}${help}</div>
    <div class="${cls}">${esc(value)}${unit}</div>
    ${foot}
  </div>`;
}

function renderCards(data) {
  const o = data.overview || {};
  const wh = data.window_hours;
  const cards = [
    card(`近 ${wh}h 总调用`, fmt(o.total_calls), {
      unit: "次",
      help: `最近 ${wh} 小时（滚动窗口）内所有作用域的 LLM 调用次数合计。`,
    }),
    card(`近 ${wh}h 总 Token`, fmt(o.total_tokens), {
      unit: "tk",
      help: `最近 ${wh} 小时内累计消耗的 Token（输入 + 输出）。`,
    }),
    card("活跃群", fmt(o.active_groups), { unit: "个", foot: "窗口内有用量的群" }),
    card("活跃用户", fmt(o.active_users), { unit: "人", foot: "窗口内有用量的人" }),
    card("生效模式", data.enforcement_mode === "all" ? "全员限流" : "监控列表", {
      small: true,
      help: "allowlist：仅监控名单内实体生效；all：默认全员、白名单豁免。",
    }),
    card("状态", data.enabled ? "已启用" : "已停用", {
      small: true,
      tone: data.enabled ? "ok" : "off",
    }),
  ];
  if (data.dropped > 0) {
    cards.push(
      card("丢弃落盘", fmt(data.dropped), {
        small: true,
        tone: "off",
        help: "落盘队列溢出被丢弃的事件数（仅影响统计，不影响实时限流）。",
      }),
    );
  }
  $("#cards").innerHTML = cards.join("");
}

// ECharts：本页恒为深色，统一用 CSS 变量同色系，避免依赖 prefers-color-scheme。
const CC = {
  accent: "#5b8def",
  accent2: "#43c59e",
  text: "#e6e8ec",
  muted: "#8a92a3",
  border: "#2a2f3a",
  panel2: "#1f232c",
  panel: "#181b22",
};
const DIST_PALETTE = [
  "#5b8def", "#43c59e", "#e0a528", "#e5594e", "#9b7bff",
  "#13b5b1", "#e8694a", "#3aa0ff", "#f2a93b", "#6c7686",
];

const CHART_SELECTORS = ["#chart-trend", "#chart-dist"];
const chartReady = () => typeof window.echarts !== "undefined";

// 复用同容器已有实例（getInstanceByDom），避免每次刷新都 dispose+init 整块 canvas；
// 渲染时统一 setOption(opt, true)（notMerge）整张替换，不残留旧配置。
function getChart(sel) {
  const el = $(sel);
  return window.echarts.getInstanceByDom(el) || window.echarts.init(el, null, { renderer: "canvas" });
}

function showChart(sel) {
  $(sel).classList.remove("is-hidden");
  $(`${sel}-empty`).classList.add("is-hidden");
}

function setChartEmpty(sel, msg) {
  const el = $(sel);
  if (chartReady()) {
    const inst = window.echarts.getInstanceByDom(el);
    if (inst) inst.dispose();
  }
  el.classList.add("is-hidden");
  const empty = $(`${sel}-empty`);
  empty.classList.remove("is-hidden");
  empty.textContent = msg;
}

function resizeCharts() {
  if (!chartReady()) return;
  for (const sel of CHART_SELECTORS) {
    const el = $(sel);
    const inst = el && window.echarts.getInstanceByDom(el);
    if (inst && el.offsetWidth > 0) {
      try { inst.resize(); } catch (e) { /* noop */ }
    }
  }
}
window.addEventListener("resize", resizeCharts);

function fmtCompact(n) {
  n = Number(n || 0);
  const abs = Math.abs(n);
  if (abs >= 1e6) return (n / 1e6).toFixed(abs % 1e6 ? 1 : 0) + "M";
  if (abs >= 1e3) return (n / 1e3).toFixed(abs % 1e3 ? 1 : 0) + "k";
  return String(n);
}

function tsLabel(ts, multiDay) {
  const d = new Date(ts * 1000);
  const p = (x) => String(x).padStart(2, "0");
  const hm = `${p(d.getHours())}:${p(d.getMinutes())}`;
  return multiDay ? `${p(d.getMonth() + 1)}-${p(d.getDate())} ${hm}` : hm;
}

// 趋势：Token 柱 + 调用折线，双 Y 轴
function renderTrend(series) {
  const legend = $("#series-legend");
  if (!chartReady()) { setChartEmpty("#chart-trend", "图表库未加载"); legend.textContent = ""; return; }
  if (!series.length) { setChartEmpty("#chart-trend", "当前窗口暂无用量数据"); legend.textContent = ""; return; }
  showChart("#chart-trend");
  const span = series[series.length - 1].ts - series[0].ts;
  const multiDay = span > 86400;
  const cats = series.map((p) => tsLabel(p.ts, multiDay));
  const fullTime = series.map((p) => new Date(p.ts * 1000).toLocaleString());
  const tokens = series.map((p) => p.tokens);
  const calls = series.map((p) => p.calls);
  const peak = Math.max(0, ...tokens);
  legend.textContent = `单时段峰值 ${fmt(peak)} token`;
  getChart("#chart-trend").setOption(
    {
      backgroundColor: "transparent",
      textStyle: { fontFamily: "inherit" },
      grid: { left: 8, right: 8, top: 36, bottom: 6, containLabel: true },
      legend: {
        data: ["Token", "调用"], top: 2, right: 4, icon: "roundRect",
        itemWidth: 12, itemHeight: 8, textStyle: { color: CC.muted, fontSize: 11 },
      },
      tooltip: {
        trigger: "axis", confine: true, backgroundColor: CC.panel2,
        borderColor: CC.border, textStyle: { color: CC.text, fontSize: 12 },
        formatter: (ps) => {
          const i = ps[0].dataIndex;
          return `${esc(fullTime[i])}<br/>Token ${fmt(tokens[i])}<br/>调用 ${fmt(calls[i])}`;
        },
      },
      xAxis: {
        type: "category", data: cats, boundaryGap: true,
        axisLine: { lineStyle: { color: CC.border } }, axisTick: { show: false },
        axisLabel: { color: CC.muted, fontSize: 11, hideOverlap: true },
      },
      // 轴名（Token / 调用）与右上角图例重复且会与图例文字重叠，故省略，统一由图例标识。
      yAxis: [
        {
          type: "value",
          splitLine: { lineStyle: { color: CC.border, type: "dashed" } },
          axisLabel: { color: CC.muted, fontSize: 11, formatter: fmtCompact },
        },
        {
          type: "value",
          splitLine: { show: false },
          axisLabel: { color: CC.muted, fontSize: 11, formatter: fmtCompact },
        },
      ],
      series: [
        {
          name: "Token", type: "bar", yAxisIndex: 0, data: tokens, barMaxWidth: 18,
          itemStyle: { color: CC.accent, borderRadius: [3, 3, 0, 0] },
        },
        {
          name: "调用", type: "line", yAxisIndex: 1, data: calls, smooth: true,
          symbol: "circle", symbolSize: 4, lineStyle: { color: CC.accent2, width: 2 },
          itemStyle: { color: CC.accent2 }, areaStyle: { color: "rgba(67,197,158,.08)" },
        },
      ],
    },
    true,
  );
}

// 占比：当前视图（群/人）Top 8 用量环形图，其余并入「其他」
function renderDist(rows, view) {
  const legend = $("#dist-legend");
  if (!chartReady()) { setChartEmpty("#chart-dist", "图表库未加载"); legend.textContent = ""; return; }
  const idField = view === "groups" ? "group_id" : "user_id";
  let metric = "tokens";
  let total = rows.reduce((s, r) => s + Number(r.tokens || 0), 0);
  if (total <= 0) { metric = "calls"; total = rows.reduce((s, r) => s + Number(r.calls || 0), 0); }
  const metricLabel = metric === "tokens" ? "Token" : "调用";
  legend.textContent = `${view === "groups" ? "按群" : "按人"} · ${metricLabel}占比`;
  const ranked = rows
    .filter((r) => Number(r[metric]) > 0)
    .sort((a, b) => Number(b[metric]) - Number(a[metric]));
  if (!ranked.length) { setChartEmpty("#chart-dist", "当前窗口暂无用量数据"); return; }
  showChart("#chart-dist");
  const TOP = 8;
  const top = ranked.slice(0, TOP);
  const restSum = ranked.slice(TOP).reduce((s, r) => s + Number(r[metric]), 0);
  const data = top.map((r, i) => ({
    name: r.name || String(r[idField]),
    value: Number(r[metric]),
    itemStyle: { color: DIST_PALETTE[i % DIST_PALETTE.length] },
  }));
  if (restSum > 0) data.push({ name: "其他", value: restSum, itemStyle: { color: CC.muted } });
  const clip = (s) => { s = String(s || ""); return s.length > 10 ? s.slice(0, 10) + "…" : s; };
  getChart("#chart-dist").setOption(
    {
      backgroundColor: "transparent",
      textStyle: { fontFamily: "inherit" },
      tooltip: {
        trigger: "item", confine: true, backgroundColor: CC.panel2,
        borderColor: CC.border, textStyle: { color: CC.text, fontSize: 12 },
        formatter: (p) => `${esc(p.name)}<br/>${metricLabel} ${fmt(p.value)} (${p.percent}%)`,
      },
      legend: {
        type: "scroll", orient: "horizontal", left: "center", bottom: 0, icon: "circle",
        itemWidth: 9, itemHeight: 9, textStyle: { color: CC.muted, fontSize: 11 },
        pageTextStyle: { color: CC.muted }, pageIconColor: CC.accent,
        pageIconInactiveColor: CC.border, formatter: clip,
      },
      title: {
        text: fmtCompact(total), subtext: `总${metricLabel}`,
        left: "center", top: "40%", textAlign: "center",
        textStyle: { fontSize: 20, color: CC.text },
        subtextStyle: { fontSize: 11, color: CC.muted },
      },
      series: [
        {
          type: "pie", radius: ["48%", "70%"], center: ["50%", "45%"], avoidLabelOverlap: true,
          itemStyle: { borderColor: CC.panel, borderWidth: 2, borderRadius: 4 },
          label: { show: false }, labelLine: { show: false }, data,
        },
      ],
    },
    true,
  );
}

// ---------------------------------------------------------------- 主表格（群 / 人）

async function loadTable() {
  try {
    if (state.view === "groups") {
      const data = await call("GET", "groups");
      state.groups = data.groups || [];
      state.defaults.group = data.defaults || {};
    } else {
      const data = await call("GET", "users");
      state.users = data.users || [];
      state.defaults.private = data.defaults || {};
    }
    renderTable();
    // 占比图用全量数据（不受筛选影响），故在此渲染而非 renderTable 内
    renderDist(state.view === "groups" ? state.groups : state.users, state.view);
  } catch (e) {
    toast(e.message, true);
  }
}

function applyFilter(rows, idField) {
  const f = state.filter.trim();
  if (!f) return rows;
  return rows.filter(
    (r) => String(r[idField]).includes(f) || String(r.name || "").includes(f),
  );
}

function renderTable() {
  if (state.view === "groups") return renderGroups();
  return renderUsers();
}

function renderGroups() {
  const wrap = $("#table-wrap");
  const rows = applyFilter(state.groups, "group_id");
  if (!rows.length) {
    wrap.innerHTML = `<div class="empty">暂无群用量</div>`;
    return;
  }
  wrap.innerHTML = `<table><thead><tr>
      <th>群</th><th>调用</th><th>Token</th><th>操作</th>
    </tr></thead><tbody>${rows
      .map(
        (r) => `<tr>
        <td>${entityCell(r.name, r.group_id, r.remark, "group", r.has_override)}</td>
        <td>${meter(r.calls, r.quota.call_limit)}</td>
        <td>${meter(r.tokens, r.quota.token_limit)}</td>
        <td>${[
          `<button type="button" class="mini-btn" data-act="members" data-g="${esc(r.group_id)}">成员</button>`,
          `<button type="button" class="mini-btn" data-act="edit" data-scope="group" data-g="${esc(r.group_id)}">配额</button>`,
          `<button type="button" class="mini-btn" data-act="remark" data-g="${esc(r.group_id)}">备注</button>`,
          `<button type="button" class="mini-btn danger" data-act="reset" data-scope="group" data-g="${esc(r.group_id)}">重置</button>`,
        ].join("")}</td>
      </tr>`,
      )
      .join("")}</tbody></table>`;
}

function renderUsers() {
  const wrap = $("#table-wrap");
  const rows = applyFilter(state.users, "user_id");
  if (!rows.length) {
    wrap.innerHTML = `<div class="empty">暂无用户用量</div>`;
    return;
  }
  wrap.innerHTML = `<table><thead><tr>
      <th>用户</th><th>调用(私聊额度)</th><th>Token(私聊额度)</th><th>操作</th>
    </tr></thead><tbody>${rows
      .map(
        (r) => `<tr>
        <td>${entityCell(r.name, r.user_id, "", "user", r.has_override)}</td>
        <td>${meter(r.calls, r.private_quota.call_limit)}</td>
        <td>${meter(r.tokens, r.private_quota.token_limit)}</td>
        <td>${[
          `<button type="button" class="mini-btn" data-act="edit" data-scope="private" data-u="${esc(r.user_id)}">配额</button>`,
          `<button type="button" class="mini-btn danger" data-act="reset" data-scope="private" data-u="${esc(r.user_id)}">重置</button>`,
        ].join("")}</td>
      </tr>`,
      )
      .join("")}</tbody></table>`;
}

// 主表事件委托
$("#table-wrap").addEventListener("click", (ev) => {
  const btn = ev.target.closest("button[data-act]");
  if (!btn) return;
  handleAction(btn.dataset.act, btn.dataset.scope, btn.dataset.g || "", btn.dataset.u || "");
});

async function handleAction(act, scope, g, u) {
  if (act === "members") return openMembers(g);
  if (act === "remark") return openRemark(g);
  if (act === "edit") return openQuotaModal(scope, g, u);
  if (act === "reset") {
    const ok = await confirmDialog("确定重置该实体当前窗口的用量？此操作不可撤销。");
    if (!ok) return;
    try {
      await call("POST", "reset", { scope, group_id: g, user_id: u });
      toast("已重置用量");
      await loadDashboard();
      if (state.membersGroupId) await reloadMembers();
    } catch (e) {
      toast(e.message, true);
    }
  }
}

// ---------------------------------------------------------------- 群成员弹窗

async function openMembers(groupId) {
  state.membersGroupId = groupId;
  await reloadMembers();
  $("#members-modal").classList.remove("hidden");
}

async function reloadMembers() {
  try {
    const data = await call("GET", "members", { group_id: state.membersGroupId });
    state.members = data.members || [];
    state.defaults.member = data.defaults || {};
    const label = data.group_name
      ? `${data.group_name}（${data.group_id}）`
      : data.group_id;
    $("#members-title").textContent = "群成员";
    $("#members-sub").textContent = `${label}　共 ${state.members.length} 名活跃成员`;
    renderMembersBody();
  } catch (e) {
    toast(e.message, true);
  }
}

function renderMembersBody() {
  const body = $("#members-body");
  if (!state.members.length) {
    body.innerHTML = `<div class="empty">该群暂无成员用量</div>`;
    return;
  }
  body.innerHTML = `<table><thead><tr>
      <th>成员</th><th>调用</th><th>Token</th><th>额度恢复</th><th>操作</th>
    </tr></thead><tbody>${state.members
      .map(
        (r) => `<tr>
        <td>${entityCell(r.name, r.user_id, "", "user", r.has_override)}</td>
        <td>${meter(r.calls, r.quota.call_limit)}</td>
        <td>${meter(r.tokens, r.quota.token_limit)}</td>
        <td>${resetCell(r.reset_in)}</td>
        <td>${[
          `<button type="button" class="mini-btn" data-mact="edit" data-u="${esc(r.user_id)}">配额</button>`,
          `<button type="button" class="mini-btn danger" data-mact="reset" data-u="${esc(r.user_id)}">重置</button>`,
        ].join("")}</td>
      </tr>`,
      )
      .join("")}</tbody></table>`;
}

// 额度恢复列：窗口内最早一条用量离开窗口的剩余时长（届时开始恢复额度）。
// 无用量（reset_in<=0）显示「—」。
function resetCell(resetIn) {
  const secs = Number(resetIn) || 0;
  if (secs <= 0) return `<span class="muted">—</span>`;
  return `<span title="窗口内最早一次用量离开窗口的剩余时间，届时开始恢复额度">${fmtDuration(secs)}后</span>`;
}

$("#members-body").addEventListener("click", async (ev) => {
  const btn = ev.target.closest("button[data-mact]");
  if (!btn) return;
  const u = btn.dataset.u;
  const g = state.membersGroupId;
  if (btn.dataset.mact === "edit") {
    openQuotaModal("member", g, u);
  } else if (btn.dataset.mact === "reset") {
    const ok = await confirmDialog("确定重置该成员当前窗口的用量？");
    if (!ok) return;
    try {
      await call("POST", "reset", { scope: "member", group_id: g, user_id: u });
      toast("已重置该成员用量");
      await reloadMembers();
      await loadDashboard();
    } catch (e) {
      toast(e.message, true);
    }
  }
});

function closeMembers() {
  state.membersGroupId = null;
  $("#members-modal").classList.add("hidden");
}
$("#members-close").addEventListener("click", closeMembers);
$("#members-modal").addEventListener("click", (ev) => {
  if (ev.target.id === "members-modal") closeMembers();
});

// ---------------------------------------------------------------- 群备注弹窗

function openRemark(groupId) {
  const g = state.groups.find((r) => r.group_id === groupId);
  $("#remark-modal").dataset.g = groupId;
  $("#remark-sub").textContent = g && g.name ? `${g.name}（${groupId}）` : `群 ${groupId}`;
  $("#remark-input").value = (g && g.remark) || "";
  $("#remark-status").textContent = "";
  $("#remark-modal").classList.remove("hidden");
}
function closeRemark() {
  $("#remark-modal").classList.add("hidden");
}
$("#remark-cancel").addEventListener("click", closeRemark);
$("#remark-modal").addEventListener("click", (ev) => {
  if (ev.target.id === "remark-modal") closeRemark();
});
$("#remark-save").addEventListener("click", async () => {
  const groupId = $("#remark-modal").dataset.g;
  try {
    await call("POST", "remark", {
      kind: "group",
      entity_id: groupId,
      remark: $("#remark-input").value.trim(),
    });
    closeRemark();
    toast("备注已保存");
    await loadDashboard();
  } catch (e) {
    $("#remark-status").textContent = e.message;
    $("#remark-status").className = "status err";
  }
});

// ---------------------------------------------------------------- 配额编辑弹窗

function findRow(scope, g, u) {
  if (scope === "group") return state.groups.find((r) => r.group_id === g);
  if (scope === "private") return state.users.find((r) => r.user_id === u);
  if (scope === "member") return state.members.find((r) => r.user_id === u);
  return null;
}

// 输入框占位：把某作用域的默认值提示给用户，留空即沿用该默认。
function defaultHint(value) {
  if (value === undefined || value === null) return "留空用默认";
  return Number(value) < 0 ? "默认：不限" : `默认：${value}`;
}

// 备用模型下拉：首项「继承默认」（值为空，提交时后端按 null 处理 = 继承全局），
// 其后为当前可用供应商；若覆盖里的供应商已不在列表（被删），仍补一项保留其值。
function buildProviderOptions(currentId, defaultId) {
  const inherit = `继承默认（${defaultId ? esc(defaultId) : "无"}）`;
  const opts = [`<option value="" ${currentId == null ? "selected" : ""}>${inherit}</option>`];
  let found = false;
  for (const p of state.providers || []) {
    if (currentId === p.id) found = true;
    opts.push(
      `<option value="${esc(p.id)}" ${currentId === p.id ? "selected" : ""}>${esc(p.label || p.id)}</option>`,
    );
  }
  if (currentId != null && currentId !== "" && !found) {
    opts.push(`<option value="${esc(currentId)}" selected>${esc(currentId)}（不在当前列表）</option>`);
  }
  return opts.join("");
}

function openQuotaModal(scope, g, u) {
  // 预填「单实体覆盖」原始值（无覆盖则留空），默认值改以占位符提示——
  // 这样「留空=用默认」语义成立，也能为成员设置区别于默认的专属上限。
  const ov = findRow(scope, g, u)?.override || null;
  const def = state.defaults[scope] || {};
  const m = $("#modal");
  m.dataset.scope = scope;
  m.dataset.g = g;
  m.dataset.u = u;
  const label =
    scope === "group" ? `群 ${g}` : scope === "private" ? `用户 ${u}` : `群 ${g} · 成员 ${u}`;
  $("#modal-title").textContent = "编辑配额";
  $("#modal-sub").textContent = label;
  const calls = $("#m-calls");
  const tokens = $("#m-tokens");
  const hours = $("#m-hours");
  calls.value = ov?.call_limit ?? "";
  calls.placeholder = defaultHint(def.call_limit);
  tokens.value = ov?.token_limit ?? "";
  tokens.placeholder = defaultHint(def.token_limit);
  hours.value = ov?.window_hours ?? "";
  hours.placeholder = def.window_hours != null ? `默认：${def.window_hours}` : "留空用默认";
  $("#m-fb-provider").innerHTML = buildProviderOptions(
    ov?.fallback_provider_id ?? null,
    def.fallback_provider_id,
  );
  const fbCalls = $("#m-fb-calls");
  const fbTokens = $("#m-fb-tokens");
  fbCalls.value = ov?.fallback_call_limit ?? "";
  fbCalls.placeholder = defaultHint(def.fallback_call_limit);
  fbTokens.value = ov?.fallback_token_limit ?? "";
  fbTokens.placeholder = defaultHint(def.fallback_token_limit);
  $("#m-enabled").checked = ov ? ov.enabled !== false : true;
  $("#modal-status").textContent = "";
  m.classList.remove("hidden");
}

function closeQuotaModal() {
  $("#modal").classList.add("hidden");
}

async function afterQuotaChange() {
  await loadDashboard();
  if (state.membersGroupId) await reloadMembers();
}

$("#m-cancel").addEventListener("click", closeQuotaModal);
$("#modal").addEventListener("click", (ev) => {
  if (ev.target.id === "modal") closeQuotaModal();
});

$("#m-save").addEventListener("click", async () => {
  const m = $("#modal");
  const numOrNull = (v) => (v === "" ? null : Number(v));
  try {
    await call("POST", "override", {
      scope: m.dataset.scope,
      group_id: m.dataset.g,
      user_id: m.dataset.u,
      call_limit: numOrNull($("#m-calls").value),
      token_limit: numOrNull($("#m-tokens").value),
      window_hours: numOrNull($("#m-hours").value),
      enabled: $("#m-enabled").checked,
      // 空字符串 = 继承默认（后端按 null 处理）
      fallback_provider_id: $("#m-fb-provider").value,
      fallback_call_limit: numOrNull($("#m-fb-calls").value),
      fallback_token_limit: numOrNull($("#m-fb-tokens").value),
    });
    closeQuotaModal();
    toast("配额已更新");
    await afterQuotaChange();
  } catch (e) {
    $("#modal-status").textContent = e.message;
    $("#modal-status").className = "status err";
  }
});

$("#m-clear").addEventListener("click", async () => {
  const m = $("#modal");
  try {
    await call("POST", "override/delete", {
      scope: m.dataset.scope,
      group_id: m.dataset.g,
      user_id: m.dataset.u,
    });
    closeQuotaModal();
    toast("已清除覆盖");
    await afterQuotaChange();
  } catch (e) {
    $("#modal-status").textContent = e.message;
    $("#modal-status").className = "status err";
  }
});

// ---------------------------------------------------------------- 配置页

async function loadConfig() {
  try {
    const data = await call("GET", "config");
    state.schema = data.schema || {};
    state.config = data.config || {};
    renderConfigForm();
  } catch (e) {
    toast(e.message, true);
  }
}

function renderConfigForm() {
  const form = $("#config-form");
  const entries = Object.entries(state.schema);
  form.innerHTML = entries
    .map(([key, spec]) => {
      const val = state.config[key];
      const type = spec.type || "string";
      const id = `cf-${esc(key)}`;
      const full = type === "text" || type === "list" ? "full" : "";
      let control = "";
      if (type === "bool") {
        control = `<div class="switch"><input type="checkbox" id="${id}" ${val ? "checked" : ""}/><span>${val ? "开" : "关"}</span></div>`;
      } else if (type === "int" || type === "float") {
        control = `<input type="number" id="${id}" value="${esc(val)}" ${type === "float" ? 'step="0.5"' : ""}/>`;
      } else if (Array.isArray(spec.options)) {
        const labels = Array.isArray(spec.option_labels) ? spec.option_labels : null;
        control = `<select id="${id}">${spec.options
          .map(
            (o, i) =>
              `<option value="${esc(o)}" ${o === val ? "selected" : ""}>${esc(
                labels && labels[i] != null ? labels[i] : o,
              )}</option>`,
          )
          .join("")}</select>`;
      } else if (type === "list") {
        control = `<textarea id="${id}" placeholder="每行一个">${esc((val || []).join("\n"))}</textarea>`;
      } else if (type === "text") {
        control = `<textarea id="${id}">${esc(val ?? "")}</textarea>`;
      } else {
        control = `<input type="text" id="${id}" value="${esc(val ?? "")}"/>`;
      }
      return `<div class="field ${full}">
        <label class="head" for="${id}">${esc(spec.description || key)}</label>
        ${control}
        ${spec.hint ? `<span class="hint">${esc(spec.hint)}</span>` : ""}
      </div>`;
    })
    .join("");
}

function collectConfig() {
  const out = {};
  for (const [key, spec] of Object.entries(state.schema)) {
    const el = document.getElementById(`cf-${key}`);
    if (!el) continue;
    const type = spec.type || "string";
    if (type === "bool") out[key] = el.checked;
    else if (type === "int") out[key] = parseInt(el.value, 10);
    else if (type === "float") out[key] = parseFloat(el.value);
    else if (type === "list")
      out[key] = el.value
        .split("\n")
        .map((s) => s.trim())
        .filter(Boolean);
    else out[key] = el.value;
  }
  return out;
}

$("#save-config").addEventListener("click", async () => {
  const status = $("#config-status");
  try {
    const data = await call("POST", "config", { config: collectConfig() });
    state.config = data.config || {};
    renderConfigForm();
    status.textContent = "✅ 配置已保存";
    status.className = "status ok";
    toast("配置已保存");
  } catch (e) {
    status.textContent = e.message;
    status.className = "status err";
    toast(e.message, true);
  }
});

// ---------------------------------------------------------------- 外壳：标签 / 刷新 / 筛选

document.querySelectorAll(".tab").forEach((tab) => {
  tab.addEventListener("click", () => {
    document.querySelectorAll(".tab").forEach((t) => t.classList.remove("active"));
    document.querySelectorAll(".tab-panel").forEach((p) => p.classList.remove("active"));
    tab.classList.add("active");
    const name = tab.dataset.tab;
    $(`#tab-${name}`).classList.add("active");
    if (name === "config") loadConfig();
    // 图表在隐藏面板里 init 会得到 0 宽，切回中台时重新 resize 以撑满容器
    else requestAnimationFrame(resizeCharts);
  });
});

document.querySelectorAll(".seg-btn").forEach((b) => {
  b.addEventListener("click", () => {
    document.querySelectorAll(".seg-btn").forEach((x) => x.classList.remove("active"));
    b.classList.add("active");
    state.view = b.dataset.view;
    loadTable();
  });
});

$("#filter").addEventListener("input", (ev) => {
  state.filter = ev.target.value;
  renderTable();
});

$("#refresh").addEventListener("click", async () => {
  if ($("#tab-config").classList.contains("active")) {
    await loadConfig();
  } else {
    await loadDashboard();
  }
  toast("已刷新");
});

// ---------------------------------------------------------------- 启动

async function main() {
  try {
    await bridge.ready();
  } catch (e) {
    document.body.innerHTML =
      '<p style="padding:24px;color:#8a92a3">请在 AstrBot WebUI 的插件页面内打开本页面。</p>';
    return;
  }
  loadProviders();
  loadDashboard();
}

// 备用模型供应商列表：失败不阻塞主流程，仅置空（下拉只剩「继承默认」）。
async function loadProviders() {
  try {
    const data = await call("GET", "providers");
    state.providers = data.providers || [];
  } catch (e) {
    state.providers = [];
  }
}

main();
