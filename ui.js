/* exported token */
"use strict";
const { chartData, chartScale, chartPath } = QuotaCharts;
const helpDialog = document.getElementById("help-dialog");
document.getElementById("open-help").addEventListener("click", () => helpDialog.showModal());
document.getElementById("close-help").addEventListener("click", () => helpDialog.close());
let backdropDown = false;
helpDialog.addEventListener("pointerdown", (e) => {
  const r = helpDialog.getBoundingClientRect();
  backdropDown =
    e.clientX < r.left || e.clientX > r.right || e.clientY < r.top || e.clientY > r.bottom;
});
helpDialog.addEventListener("click", (e) => {
  const r = helpDialog.getBoundingClientRect();
  if (
    backdropDown &&
    (e.clientX < r.left || e.clientX > r.right || e.clientY < r.top || e.clientY > r.bottom)
  )
    helpDialog.close();
  backdropDown = false;
});
let token = document.getElementById("quota-session").content;
let paused = false,
  snapshot = null,
  startupBusy = false,
  refreshPromise = null,
  recheckBusy = false,
  connected = false,
  pollSettingBusy = false,
  delayErrorBanner = false;
const cacheKey = "quota-starter:last-status:v1";
const bannerDelay = 5 * 60 * 1000;
const bannerCacheKey = "quota-starter:active-banner-error";
let bannerError = null,
  bannerTimer;
try {
  bannerError = JSON.parse(sessionStorage.getItem(bannerCacheKey));
} catch {}
let operationError = "";
let schedulePreviews = [];
const pendingActions = new Set();
const $ = (id) => document.getElementById(id);
const timeFormat = new Intl.DateTimeFormat("zh-CN", {
  timeZone: "Asia/Shanghai",
  year: "numeric",
  month: "2-digit",
  day: "2-digit",
  hour: "2-digit",
  minute: "2-digit",
  second: "2-digit",
  hour12: false,
});
const chartDateFormat = new Intl.DateTimeFormat("zh-CN", {
  timeZone: "Asia/Shanghai",
  month: "2-digit",
  day: "2-digit",
});
const time = (s) => (s ? timeFormat.format(new Date(s * 1000)) : "—");
const labels = {
  completed: "已完成",
  failed: "失败",
  interrupted: "已中断",
  unknown: "结果未知",
  reserved: "待核实",
};
const clockTime = (s) => (s ? time(s).split(" ")[1] : "—");
function weeklyResetText(at, now = Date.now() / 1000) {
  return at - now >= 86400 ? time(at).split(" ")[0] : clockTime(at);
}
function renderQuota(id, quota, weeklyResetAt) {
  const value = quota ? Math.max(0, Math.min(100, 100 - quota.usedPercent)) : null;
  $(id).textContent = value === null ? "—" : value + "%";
  $(id + "-ring").setAttribute("style", "--progress:" + (value ?? 0));
  $(id + "-ring").setAttribute(
    "aria-label",
    (id === "remaining" ? "五小时额度" : "周额度") +
      "：" +
      (value === null ? "未返回" : value + "%"),
  );
  $(id + "-copy").textContent =
    value === null
      ? "未返回额度"
      : id === "weekly"
        ? weeklyResetAt
          ? "更新：" + weeklyResetText(weeklyResetAt)
          : "预计更新待检测"
        : value > 0
          ? value < 10
            ? "额度即将耗尽"
            : "可正常发送请求"
          : "额度已用尽";
  if (id === "weekly")
    $("weekly-copy").setAttribute(
      "data-tooltip",
      value !== null && weeklyResetAt ? "预计更新：" + time(weeklyResetAt) : "",
    );
}
function timeBlock(id, dateId, value) {
  $(id).textContent = clockTime(value);
  $(dateId).textContent = value ? time(value).split(" ")[0] : "—";
}
function paintErrorBanner() {
  clearTimeout(bannerTimer);
  const wait = bannerError && delayErrorBanner ? bannerDelay - (Date.now() - bannerError.since) : 0;
  const banner = $("error-banner");
  banner.textContent = wait > 0 ? "" : bannerError?.message || "";
  banner.hidden = !banner.textContent;
  if (wait > 0) bannerTimer = setTimeout(paintErrorBanner, wait);
}
function setErrorBanner(message) {
  if ((bannerError?.message || "") !== message) {
    bannerError = message ? { message, since: Date.now() } : null;
    try {
      sessionStorage.setItem(bannerCacheKey, JSON.stringify(bannerError));
    } catch {}
  }
  paintErrorBanner();
}
function renderErrorBanner(s) {
  setErrorBanner(
    s.connection?.error ||
      s.autostart?.error ||
      s.scheduleQueue?.last?.error ||
      operationError ||
      "",
  );
}
function shortStatus(s) {
  if (s.connection?.stopped) return "已断开，等待重新连接";
  if (s.connection?.recoveryAt) return "等待自动重连";
  const phases = {
    connecting: "正在连接",
    checking: "正在检测额度",
    preparing: "正在准备小额请求",
    sending: "正在发送小额请求",
    verifying: "正在核验请求结果",
  };
  if (s.busy && phases[s.phase]) return phases[s.phase];
  if (s.connection?.failures) return "等待第 " + (s.connection.failures + 1) + "/5 次尝试";
  if (s.paused) return "已暂停";
  const v = s.status;
  if (v.includes("计划已取消")) return "计划已自动取消";
  if (v.includes("额度已更新")) return "已连接，检测完成";
  if (v.startsWith("连接/检测失败")) return "检测失败";
  if (v.includes("额度受限")) return "额度受限";
  if (v.includes("手动设定")) return "等待计划";
  if (v.includes("本周期") || v.includes("已处理")) return "本轮已处理";
  if (v.includes("重置时间") || v.includes("窗口已变化")) return "等待刷新";
  if (v.includes("请求完成") || v.includes("观察到")) return "已完成";
  if (v.includes("未确认")) return "待核实";
  return s.busy ? "处理中" : "等待检测";
}
function displayedTiming() {
  const t = snapshot?.timing,
    preview = schedulePreviews.at(-1);
  if (!t || !preview) return t;
  const sendAt = preview.clear ? t.automaticSendAt : preview.refreshAt - 18000;
  return {
    ...t,
    sendAt,
    estimatedResetAt: sendAt ? sendAt + 18000 : null,
    mode: preview.clear ? "auto" : "manual",
    schedule: null,
  };
}
function savingSchedule() {
  return pendingActions.has("schedule") || pendingActions.has("schedule/clear");
}
function updateControls() {
  const busy = Boolean(snapshot?.busy),
    offline = !connected,
    stopped = Boolean(snapshot?.connection?.stopped);
  const changing = savingSchedule(),
    timing = displayedTiming();
  $("reconnect").disabled = offline || busy || pendingActions.has("reconnect");
  $("recheck").disabled = offline || busy || stopped || recheckBusy || pendingActions.has("check");
  $("choose-time").disabled = offline || paused || changing || !snapshot?.timing?.minRefreshAt;
  $("schedule-timeline").setAttribute("data-paused", String(Boolean(paused)));
  if (paused && refreshDialog.open) refreshDialog.close();
  const manualPlan = timing?.mode === "manual" || timing?.schedule?.status === "pending";
  $("auto-time").disabled = offline || paused || changing || !manualPlan;
  $("save-time").disabled =
    offline || paused || changing || manualDirty || !snapshot?.timing?.minRefreshAt;
  $("pause").disabled = offline || pendingActions.has("pause") || pendingActions.has("resume");
  $("timeline-handle").disabled = $("choose-time").disabled || !timing?.sendAt;
  $("poll-while-paused").disabled = offline || pollSettingBusy;
  $("auto-fill").disabled = offline || pendingActions.has("settings/auto-fill");
  $("delay-error-banner").disabled = offline || pendingActions.has("settings/delay-error-banner");
}
let timelineGeometry = null,
  timelineDrag = null;
function renderTimeline(t) {
  if (timelineDrag) return;
  timeBlock("timeline-reset-at", "timeline-reset-date", t.serverResetAt);
  timeBlock("send-at", "send-date", t.sendAt);
  timeBlock("estimated-reset", "reset-date", t.estimatedResetAt);
  const known = [t.serverResetAt, t.sendAt, t.estimatedResetAt].every(
    (v) => Number.isFinite(v) && v > 0,
  );
  const wait = known ? Math.max(0, t.sendAt - t.serverResetAt) : 0;
  const cycle = known ? Math.max(1, t.estimatedResetAt - t.sendAt) : 18000;
  const compressed = known && wait > cycle;
  // Cap the waiting segment at one cycle; keep nearly simultaneous markers legible.
  const shownWait = Math.min(wait, cycle);
  const position = known ? 10 + 0.8 * Math.max(5, (100 * shownWait) / (shownWait + cycle)) : 50;
  const breakPosition = 10 + (position - 10) / 2;
  const timeline = $("schedule-timeline");
  timeline.setAttribute("style", `--send-position:${position}%;--break-position:${breakPosition}%`);
  timeline.setAttribute("data-send-align", position < 25 ? "start" : "center");
  $("timeline-break").hidden = !compressed;
  $("timeline-break").title = compressed
    ? "已省略部分等待区间：" + time(t.serverResetAt) + " → " + time(t.sendAt)
    : "";
  const rail = $("timeline-rail"),
    ticks = $("timeline-ticks");
  rail.setAttribute("data-known", String(known));
  ticks.replaceChildren();
  if (!known) return;
  // Omit the middle of a long wait, preserving real time on both visible sides.
  const visibleSpan = shownWait + cycle,
    padding = visibleSpan / 8,
    span = visibleSpan + 2 * padding;
  const segments = compressed
    ? [
        [t.serverResetAt - padding, t.serverResetAt + cycle / 2, 0],
        [t.sendAt - cycle / 2, t.estimatedResetAt + padding, padding + cycle / 2],
      ]
    : [[t.serverResetAt - padding, t.estimatedResetAt + padding, 0]];
  const width = rail.clientWidth || 560,
    sendX = Math.max(width * 0.1 + 12, (position * width) / 100);
  let lastLabel = -Infinity;
  timelineGeometry = { span, width, position };
  const handle = $("timeline-handle");
  handle.setAttribute("aria-valuemin", t.minSendAt || 0);
  handle.setAttribute("aria-valuemax", (t.maxRefreshAt || 18000) - 18000);
  handle.setAttribute("aria-valuenow", t.sendAt);
  handle.setAttribute(
    "aria-valuetext",
    time(t.sendAt) + "发送，" + time(t.estimatedResetAt) + "预计刷新",
  );
  for (const [start, end, offset] of segments) {
    for (let at = Math.ceil(start / 600) * 600; at <= end; at += 600) {
      const percent = (100 * (at - start + offset)) / span,
        x = (percent * width) / 100;
      if (compressed && (Math.abs(percent - breakPosition) * width) / 100 < 16) continue;
      const tick = document.createElement("span"),
        major = at % 3600 === 0;
      tick.className = "timeline-tick" + (major ? " major" : "");
      tick.setAttribute("style", `left:${percent}%`);
      if (
        major &&
        x >= 18 &&
        x <= width - 18 &&
        x - lastLabel >= 42 &&
        Math.abs(x - sendX) >= 10 &&
        (!compressed || (Math.abs(percent - breakPosition) * width) / 100 >= 30)
      ) {
        const label = document.createElement("span");
        label.className = "timeline-hour";
        label.textContent = clockTime(at).slice(0, 5);
        tick.append(label);
        lastLabel = x;
      }
      ticks.append(tick);
    }
  }
}
function dragSendTarget(initial, delta) {
  if (!delta) return initial;
  const raw =
    delta > 0
      ? Math.floor(initial / 600) * 600 + Math.ceil(delta / 600) * 600
      : Math.ceil(initial / 600) * 600 + Math.floor(delta / 600) * 600;
  const { min, max } = bounds();
  if (!min || !max) return null;
  const lower = Math.ceil((min - 18000) / 600) * 600,
    upper = Math.floor((max - 18000) / 600) * 600;
  return lower > upper ? null : Math.max(lower, Math.min(upper, raw));
}
async function saveDraggedTime(sendAt) {
  if (!connected || !sendAt) return;
  await action("schedule", "schedule-feedback", { refreshAt: sendAt + 18000 });
}
const timelineHandle = $("timeline-handle");
timelineHandle.addEventListener("pointerdown", (e) => {
  if (timelineHandle.disabled || e.button !== 0 || !timelineGeometry) return;
  timelineDrag = {
    pointer: e.pointerId,
    x: e.clientX,
    initial: displayedTiming().sendAt,
    target: null,
    ...timelineGeometry,
  };
  timelineHandle.setPointerCapture(e.pointerId);
  e.preventDefault();
});
timelineHandle.addEventListener("pointermove", (e) => {
  const d = timelineDrag;
  if (!d || e.pointerId !== d.pointer) return;
  const pixels = e.clientX - d.x;
  if (Math.abs(pixels) < 3 && !d.target) return;
  const target = dragSendTarget(d.initial, (pixels * d.span) / d.width);
  if (target === null) return;
  d.target = target;
  const position = d.position + ((target - d.initial) / d.span) * 100;
  $("schedule-timeline").setAttribute(
    "style",
    `--send-position:${Math.max(2, Math.min(98, position))}%;--break-position:${10 + (d.position - 10) / 2}%`,
  );
  $("schedule-timeline").setAttribute("data-dragging", "true");
  timeBlock("send-at", "send-date", target);
  timeBlock("estimated-reset", "reset-date", target + 18000);
  timelineHandle.setAttribute("aria-valuenow", target);
  timelineHandle.setAttribute(
    "aria-valuetext",
    time(target) + "发送，" + time(target + 18000) + "预计刷新",
  );
});
function endTimelineDrag(e, save) {
  const d = timelineDrag;
  if (!d || e.pointerId !== d.pointer) return;
  timelineDrag = null;
  $("schedule-timeline").setAttribute("data-dragging", "false");
  if (
    save &&
    connected &&
    !paused &&
    !savingSchedule() &&
    d.target !== null &&
    d.target !== d.initial
  )
    saveDraggedTime(d.target);
  else renderTiming();
}
timelineHandle.addEventListener("pointerup", (e) => endTimelineDrag(e, true));
timelineHandle.addEventListener("pointercancel", (e) => endTimelineDrag(e, false));
timelineHandle.addEventListener("lostpointercapture", (e) => endTimelineDrag(e, false));
timelineHandle.addEventListener("keydown", (e) => {
  if (timelineHandle.disabled || !["ArrowLeft", "ArrowRight"].includes(e.key)) return;
  e.preventDefault();
  saveDraggedTime(dragSendTarget(displayedTiming().sendAt, e.key === "ArrowLeft" ? -1 : 1));
});
function renderTiming() {
  const t = displayedTiming();
  if (!t) return;
  renderTimeline(t);
  updateControls();
  if (refreshDialog.open) renderWheels();
  countdown();
}
if (typeof ResizeObserver !== "undefined")
  new ResizeObserver(() => {
    const t = displayedTiming();
    if (t) renderTimeline(t);
  }).observe($("schedule-timeline"));

const refreshDialog = $("refresh-dialog");
let draftRefresh = null,
  wheelSignature = "",
  manualDirty = false;
const manualKeys = ["year", "month", "day", "hour", "minute"];
function syncManualDate() {
  manualDirty = false;
  const p = parts(draftRefresh);
  p[1]++;
  manualKeys.forEach((key, i) => {
    $("manual-" + key).value = i === 0 ? String(p[i]) : pad(p[i]);
    $("manual-" + key).setAttribute("aria-invalid", "false");
  });
  $("refresh-error").textContent = "";
}
function applyManualDate() {
  if (!manualDirty) return true;
  const values = manualKeys.map((key) => $("manual-" + key).value.trim());
  let message = "请输入有效的年、月、日、时、分";
  if (values.every((v, i) => (i === 0 ? /^\d{4}$/ : /^\d{1,2}$/).test(v))) {
    const p = values.map(Number);
    p[1]--;
    const next = stamp(p),
      actual = parts(next);
    if (actual.every((v, i) => v === p[i])) {
      const { min, max } = bounds();
      if (min && next >= min && next <= max) {
        draftRefresh = next;
        syncManualDate();
        wheelSignature = "";
        renderWheels();
        return true;
      }
      message = "所选时间不在可选范围内";
    }
  }
  $("refresh-error").textContent = message;
  manualKeys.forEach((key) => $("manual-" + key).setAttribute("aria-invalid", "true"));
  $("save-time").disabled = true;
  return false;
}
manualKeys.forEach((key) => {
  const input = $("manual-" + key);
  input.addEventListener("input", () => {
    manualDirty = true;
    $("save-time").disabled = true;
  });
  input.addEventListener("change", applyManualDate);
  input.addEventListener("keydown", (e) => {
    if (e.key === "Enter") {
      e.preventDefault();
      if (applyManualDate()) $("save-time").focus();
    }
  });
});
const fields = [
  ["year", "年"],
  ["month", "月"],
  ["day", "日"],
  ["hour", "时"],
  ["minute", "分"],
];
const pad = (n) => String(n).padStart(2, "0");
function bounds() {
  const t = snapshot?.timing;
  return {
    min: t?.minRefreshAt
      ? Math.max(t.minRefreshAt, (Math.floor(Date.now() / 60000) + 1) * 60 + 18000)
      : null,
    max: t?.maxRefreshAt,
  };
}
function parts(ts) {
  const d = new Date(ts * 1000 + 28800000);
  return [d.getUTCFullYear(), d.getUTCMonth(), d.getUTCDate(), d.getUTCHours(), d.getUTCMinutes()];
}
function stamp(p) {
  return Date.UTC(p[0], p[1], p[2], p[3], p[4]) / 1000 - 28800;
}
function candidates(index) {
  const p = parts(draftRefresh),
    { min, max } = bounds(),
    lo = parts(min),
    hi = parts(max),
    items = [];
  const count =
    index === 0
      ? hi[0] - lo[0] + 3
      : index === 1
        ? 12
        : index === 2
          ? new Date(Date.UTC(p[0], p[1] + 1, 0)).getUTCDate()
          : index === 3
            ? 24
            : 60;
  for (let i = 0; i < count; i++) {
    const value = index === 0 ? lo[0] - 1 + i : index === 2 ? i + 1 : i;
    const q = p.slice();
    q[index] = value;
    for (let j = index + 1; j < 5; j++) q[j] = j === 2 ? 1 : 0;
    const start = stamp(q);
    let end;
    if (index === 0) end = stamp([value + 1, 0, 1, 0, 0]) - 60;
    else if (index === 1) end = stamp([p[0], value + 1, 1, 0, 0]) - 60;
    else end = start + (index === 2 ? 86400 : index === 3 ? 3600 : 60) - 60;
    items.push({
      value,
      label: index === 0 ? String(value) : pad(index === 1 ? value + 1 : value),
      start,
      end,
      disabled: end < min || start > max,
    });
  }
  return items;
}
function selected(index) {
  return parts(draftRefresh)[index];
}
function selectPart(index, item) {
  if (item.disabled) return;
  const p = parts(draftRefresh);
  p[index] = item.value;
  if (index < 2) p[2] = Math.min(p[2], new Date(Date.UTC(p[0], p[1] + 1, 0)).getUTCDate());
  const { min, max } = bounds();
  draftRefresh = Math.max(min, Math.min(max, stamp(p)));
  syncManualDate();
  renderWheels();
}
function stepWheel(index, direction) {
  const items = candidates(index).filter((x) => !x.disabled),
    current = items.findIndex((x) => x.value === selected(index));
  if (!items.length) return;
  const next = current < 0 ? (direction > 0 ? 0 : items.length - 1) : current + direction;
  selectPart(index, items[(next + items.length) % items.length]);
}
function renderWheels() {
  const { min, max } = bounds();
  if (!min || !max) return;
  $("save-time").disabled =
    !connected || savingSchedule() || manualDirty || draftRefresh < min || draftRefresh > max;
  const signature = [min, max, draftRefresh, snapshot.busy].join(":");
  if (signature === wheelSignature) return;
  wheelSignature = signature;
  fields.forEach(([key], index) => {
    const list = $("wheel-" + key);
    list.replaceChildren();
    const items = candidates(index);
    const current = items.findIndex((item) => item.value === selected(index));
    // Keep both neighbours visible even at the numerical seam of the dial.
    for (let offset = -2; offset <= 2; offset++) {
      const item = items[(((current + offset) % items.length) + items.length) % items.length];
      const button = document.createElement("button");
      button.type = "button";
      button.textContent = item.label;
      button.disabled = item.disabled;
      button.className = "wheel-option" + (offset === 0 ? " selected" : "");
      button.setAttribute("aria-pressed", String(offset === 0));
      button.setAttribute("aria-label", item.label + fields[index][1]);
      button.addEventListener("click", () => selectPart(index, item));
      list.append(button);
    }
    const active = list.querySelector(".selected");
    if (active) list.scrollTop = active.offsetTop - (list.clientHeight - active.offsetHeight) / 2;
  });
  $("save-time").disabled =
    !connected ||
    pendingActions.has("schedule") ||
    manualDirty ||
    draftRefresh < min ||
    draftRefresh > max;
}
fields.forEach(([key, label], index) => {
  const column = document.createElement("div");
  column.className = "wheel-column";
  const list = document.createElement("div");
  list.id = "wheel-" + key;
  list.className = "wheel-list";
  list.tabIndex = 0;
  list.setAttribute("role", "group");
  list.setAttribute("aria-label", label);
  column.append(list);
  $("wheel-grid").append(column);
  let last = 0;
  column.addEventListener(
    "wheel",
    (e) => {
      e.preventDefault();
      if (!e.deltaY) return;
      const now = Date.now();
      if (now - last < (index === 4 ? 8 : index === 3 ? 16 : 30)) return;
      last = now;
      const steps = wheelSteps(index, e);
      for (let n = 0; n < steps; n++) stepWheel(index, e.deltaY > 0 ? 1 : -1);
    },
    { passive: false },
  );
  list.addEventListener("keydown", (e) => {
    if (["ArrowDown", "ArrowUp", "PageDown", "PageUp"].includes(e.key)) {
      e.preventDefault();
      stepWheel(index, ["ArrowDown", "PageDown"].includes(e.key) ? 1 : -1);
      list.focus();
    }
  });
});
function wheelSteps(index, event) {
  if (index < 3) return 1;
  const pixels =
    Math.abs(event.deltaY) * (event.deltaMode === 1 ? 16 : event.deltaMode === 2 ? 240 : 1);
  return Math.max(1, Math.min(index === 3 ? 3 : 5, Math.round(pixels / (index === 3 ? 60 : 40))));
}
$("choose-time").addEventListener("click", () => {
  const { min, max } = bounds();
  if (!min || !max) return;
  draftRefresh = Math.max(
    min,
    Math.min(max, Math.ceil((displayedTiming().estimatedResetAt || min) / 60) * 60),
  );
  syncManualDate();
  wheelSignature = "";
  refreshDialog.showModal();
  renderWheels();
});
for (const id of ["close-refresh", "cancel-refresh"])
  $(id).addEventListener("click", () => refreshDialog.close());
let refreshBackdrop = false;
refreshDialog.addEventListener("pointerdown", (e) => {
  refreshBackdrop = e.target === refreshDialog;
});
refreshDialog.addEventListener("click", (e) => {
  if (refreshBackdrop && e.target === refreshDialog) {
    const r = refreshDialog.getBoundingClientRect();
    if (e.clientX < r.left || e.clientX > r.right || e.clientY < r.top || e.clientY > r.bottom)
      refreshDialog.close();
  }
  refreshBackdrop = false;
});
function countdown() {
  const t = displayedTiming();
  if (!t) return;
  const left = t.sendAt - Date.now() / 1000;
  const pad = (n) => String(n).padStart(2, "0");
  $("countdown").textContent = snapshot.connection?.stopped
    ? "已停止，等待重新连接"
    : paused
      ? "已暂停"
      : snapshot.connection?.recoveryAt
        ? "等待自动重连，计划保留"
        : !t.sendAt
          ? "待检测"
          : left > 0
            ? "倒计时 " +
              pad(Math.floor(left / 3600)) +
              ":" +
              pad(Math.floor((left % 3600) / 60)) +
              ":" +
              pad(Math.floor(left % 60))
            : "已到点";
}
function activityText(event) {
  const d = event.detail || {},
    details = [];
  const names = {
    service: "服务启动",
    schedule: "设置定时请求",
    schedule_cancelled: "自动取消定时请求",
    schedule_run: "定时刷新执行结果",
    connection_failure: "连接检测失败",
    connection_recovery: "等待自动重连",
    connection_recovered: "连接已恢复",
    connection_stopped: "连接已停止",
    trigger: "发送小额请求",
    error: "运行异常",
  };
  const actions = {
    open_logs: "打开日志文件夹",
    open_triggers: "打开触发记录文件夹",
    check: "重新检测",
    reconnect: "重新连接",
    pause: "暂停运行",
    resume: "恢复运行",
    trigger: "手动发送请求",
    poll_while_paused: "暂停后额度检测",
    "autostart/enable": "开启开机自启动",
    "autostart/disable": "关闭开机自启动",
  };
  let name = names[event.kind] || event.kind;
  if (event.kind === "schedule") {
    name =
      d.action === "clear" || !event.detail
        ? "取消定时请求，恢复自动"
        : d.action === "update"
          ? "修改定时请求"
          : "设置定时请求";
    if (d.previous?.sendAt) details.push("原发送时间：" + time(d.previous.sendAt));
    if (d.sendAt) {
      details.push("发送时间：" + time(d.sendAt));
      details.push("预计刷新：" + time(d.refreshAt || d.sendAt + 18000));
    }
  } else if (event.kind === "schedule_run") {
    name =
      {
        waiting: "定时刷新暂未发送",
        submitted: "定时刷新开始发送",
        completed: "定时刷新请求已完成",
        unknown: "定时刷新结果未知",
        failed: "定时刷新未完成",
      }[d.status] || name;
    if (d.sendAt) details.push("计划发送时间：" + time(d.sendAt));
    if (d.afterError) details.push("额度核验失败：" + d.afterError);
  } else if (event.kind === "schedule_cancelled") {
    if (d.sendAt) details.push("原发送时间：" + time(d.sendAt));
    if (d.serverResetAt) details.push("服务器刷新：" + time(d.serverResetAt));
  } else if (event.kind === "control") {
    name = actions[d.action] || d.action || "操作";
    if (d.action === "check" || d.action === "reconnect") details.push("已提交，等待检测结果");
    if (d.result?.error) details.push("操作失败：" + d.result.error);
    if (d.action === "poll_while_paused") details.push(d.enabled ? "已开启" : "已关闭");
  } else if (event.kind === "task") {
    const taskActions = {
      created: "创建预设任务",
      edited: "修改预设任务",
      started: "开始预设任务",
      submitted: "提交预设任务",
      session_started: "任务会话已启动",
      sandbox_ready: "任务沙箱已就绪",
      execution_step: "执行预设任务",
      completed: "预设任务已完成",
      failed: "预设任务失败",
      cancelled: "预设任务已取消",
      cancel_requested: "请求中断预设任务",
      waiting: "预设任务继续等待",
      recovered: "任务结果未知",
      settings: "修改任务设置",
      models: "检测任务模型",
      deleted: "删除预设任务",
      delete_failed: "任务文档删除失败",
    };
    name = taskActions[d.action] || "预设任务";
    if (d.title) details.push("任务：" + d.title);
    if (d.id) details.push("任务 ID：" + d.id);
    if (d.cwd) details.push("执行目录：" + d.cwd);
    if (d.model) details.push("模型：" + d.model + (d.effort ? " · " + d.effort : ""));
    if (d.resultPath) details.push("结果文档：" + d.resultPath);
  } else if (event.kind === "trigger") {
    const refreshed = [];
    if (d.status === "completed" && d.before && d.after) {
      for (const [key, label] of [
        ["primary", "五小时额度已刷新"],
        ["secondary", "周额度已刷新"],
      ]) {
        const before = d.before[key],
          after = d.after[key];
        // A window may already be full before the request; its reset timestamp
        // then stays almost unchanged even though quota has been restored.
        if (before && after && (after.usedPercent === 0 || after.resetsAt > before.resetsAt + 5))
          refreshed.push(label);
      }
    }
    details.push([labels[d.status] || d.status || "", ...refreshed].join("；"));
    if (refreshed.length) name = "已发送小额请求，" + refreshed.join("，") + "。";
    if (d.evidence) details.push(d.evidence);
    else details.push("请求已预留，本周期不重复提交");
    if (d.stoppedReason) details.push(d.stoppedReason);
    if (d.afterError) details.push("核验失败：" + d.afterError);
  }
  if (d.message) details.push(d.message);
  if (d.reason) details.push(d.reason);
  if (d.error && d.error !== d.message) details.push("错误：" + d.error);
  if (d.failures) details.push("失败次数：" + d.failures);
  if (d.nextAt) details.push("下次尝试：" + time(d.nextAt));
  if (d.durationSeconds != null) details.push("耗时：" + d.durationSeconds + " 秒");
  if (!details.length && !names[event.kind] && event.kind !== "control")
    details.push(typeof event.detail === "string" ? event.detail : JSON.stringify(event.detail));
  return [name, details.filter(Boolean).join("\n") || "—"];
}
let activitySignature = "";
function renderActivity(s) {
  const events = (Array.isArray(s.activity) ? s.activity : s.events).filter(
    (e) => e.kind !== "check",
  );
  const signature = JSON.stringify(events);
  if (signature === activitySignature) return;
  activitySignature = signature;
  const body = $("activity"),
    viewport = body.parentElement?.parentElement,
    scroll = viewport?.scrollTop || 0;
  body.replaceChildren();
  for (const event of events) {
    const tr = document.createElement("tr");
    for (const text of [time(event.time), ...activityText(event)]) {
      const td = document.createElement("td");
      td.textContent = text;
      tr.append(td);
    }
    body.append(tr);
  }
  if (!events.length) {
    const tr = document.createElement("tr"),
      td = document.createElement("td");
    td.colSpan = 3;
    td.textContent = "暂无操作记录";
    tr.append(td);
    body.append(tr);
  }
  if (viewport) viewport.scrollTop = scroll;
}
let chartSignature = "";
let chartToolsBusy = false;
function closeChartTools(focus = false) {
  $("chart-tools-menu").hidden = true;
  $("chart-tools-toggle").setAttribute("aria-expanded", "false");
  if (focus) $("chart-tools-toggle").focus();
}
$("chart-tools-toggle").addEventListener("click", () => {
  const menu = $("chart-tools-menu");
  menu.hidden = !menu.hidden;
  $("chart-tools-toggle").setAttribute("aria-expanded", String(!menu.hidden));
});
if (typeof window !== "undefined") {
  window.addEventListener("click", (event) => {
    if (!event.target.closest(".chart-tools")) closeChartTools();
  });
  window.addEventListener("keydown", (event) => {
    if (event.key === "Escape" && !$("chart-tools-menu").hidden) {
      event.preventDefault();
      closeChartTools(true);
    }
  });
  window.addEventListener("focusin", (event) => {
    if (!event.target.closest(".chart-tools")) closeChartTools();
  });
}
async function manageChartData(operation) {
  if (chartToolsBusy) return;
  chartToolsBusy = true;
  closeChartTools(true);
  $("chart-tools-toggle").disabled = true;
  try {
    if (operation === "export") {
      const response = await fetch("/api/statistics/export", { cache: "no-store" });
      const data = await response.json();
      if (!response.ok) throw Error(data.error || "统计数据读取失败");
      if (!navigator.clipboard?.writeText) throw Error("浏览器不支持剪贴板写入");
      await navigator.clipboard.writeText(JSON.stringify(data));
      showFeedback(
        "toast",
        `已导出 ${data.samples.length} 条采样及 ${data.fills.length} 段补全数据`,
        true,
      );
    } else if (operation === "import") {
      if (!navigator.clipboard?.readText) throw Error("浏览器不支持剪贴板读取");
      const text = await navigator.clipboard.readText();
      if (text.length > 8_000_000) throw Error("剪贴板统计数据超过 8 MB");
      let data;
      try {
        data = JSON.parse(text);
      } catch {
        throw Error("剪贴板中没有有效的额度统计数据");
      }
      const result = await action(
        "statistics/import",
        "toast",
        { ...data, conflictPolicy: null },
        true,
      );
      if (result?.conflicts) {
        const policy = await chooseImportConflict(result.conflicts);
        if (policy) await action("statistics/import", "toast", { ...data, conflictPolicy: policy });
      }
    } else {
      await action("statistics/fill-all", "toast", { account: snapshot?.current?.account });
    }
  } catch (error) {
    showFeedback(
      "toast",
      error.name === "NotAllowedError"
        ? "剪贴板访问被拒绝，请允许浏览器访问剪贴板后重试"
        : error.message || "统计操作失败",
    );
  } finally {
    chartToolsBusy = false;
    $("chart-tools-toggle").disabled = false;
  }
}
for (const operation of ["export", "import", "fill"])
  $("chart-" + operation).addEventListener("click", () => manageChartData(operation));
function chooseImportConflict(count) {
  const dialog = $("import-conflict");
  $("import-conflict-message").textContent = `发现 ${count} 处数据冲突，请选择保留哪一方的数据。`;
  dialog.returnValue = "";
  return new Promise((resolve) => {
    dialog.addEventListener("close", () => resolve(dialog.returnValue), { once: true });
    dialog.showModal();
  });
}
let planningRecheckPending = false;
const chartPreferencesKey = "quota-starter:chart-preferences:v1";
const chartSettingsKey = "quota-starter:chart-settings";
const weeklyAutoPlan = $("weekly-auto-plan"),
  primaryAutoHistory = $("primary-auto-history");
let chartSettingsVersion;
function restoreChartPreferences() {
  weeklyAutoPlan.checked = primaryAutoHistory.checked = true;
  try {
    const saved = JSON.parse(localStorage.getItem(chartPreferencesKey));
    if (saved && ["primaryRemaining", "secondaryRemaining"].includes(saved.quota))
      $("chart-quota").value = saved.quota;
    if (saved?.mode === "plan") $("chart-mode").value = "plan";
  } catch {}
}
function restoreChartSettings(version) {
  if (!version || version === chartSettingsVersion) return;
  chartSettingsVersion = version;
  weeklyAutoPlan.disabled = primaryAutoHistory.disabled = false;
  weeklyAutoPlan.checked = primaryAutoHistory.checked = true;
  try {
    const saved = JSON.parse(localStorage.getItem(chartSettingsKey));
    if (saved?.version === version) {
      weeklyAutoPlan.checked = saved.weeklyAutoPlan !== false;
      primaryAutoHistory.checked = saved.primaryAutoHistory !== false;
      return;
    }
  } catch {}
  rememberChartSettings();
}
function rememberChartSettings() {
  try {
    localStorage.setItem(
      chartSettingsKey,
      JSON.stringify({
        version: chartSettingsVersion,
        weeklyAutoPlan: weeklyAutoPlan.checked,
        primaryAutoHistory: primaryAutoHistory.checked,
      }),
    );
  } catch {}
}
function rememberChartPreferences() {
  try {
    localStorage.setItem(
      chartPreferencesKey,
      JSON.stringify({
        quota: $("chart-quota").value,
        mode: $("chart-mode").value,
      }),
    );
  } catch {}
}
restoreChartPreferences();
function planningResetAt(weekly, now) {
  const current = snapshot?.current;
  const reset = weekly
    ? current?.secondary
      ? current.weeklyResetAt
      : null
    : current?.primary?.resetsAt;
  return Number.isFinite(reset) && reset > now ? reset : null;
}
function recheckPlanningIfNeeded() {
  if (!planningRecheckPending || !connected) return;
  const weekly = $("chart-quota").value === "secondaryRemaining";
  if (planningResetAt(weekly, Date.now() / 1000)) {
    planningRecheckPending = false;
    return;
  }
  if ($("recheck").disabled || snapshot?.connection?.failures || snapshot?.connection?.recoveryAt)
    return;
  planningRecheckPending = false;
  return recheckQuota();
}
function changeChartPreferences() {
  rememberChartPreferences();
  renderChart();
  planningRecheckPending = $("chart-mode").value === "plan";
  return recheckPlanningIfNeeded();
}
function svgPart(name, attributes = {}, text) {
  const node = document.createElementNS("http://www.w3.org/2000/svg", name);
  for (const [key, value] of Object.entries(attributes)) node.setAttribute(key, value);
  if (text !== undefined) node.textContent = text;
  return node;
}
function fitChartCard() {
  if (typeof window === "undefined") return;
  const card = $("quota-chart-panel"),
    top = card.getBoundingClientRect().top + window.scrollY;
  const gap = parseFloat(getComputedStyle(card).getPropertyValue("--card-gap")) || 20;
  const banner = $("error-banner");
  let bannerSpace = 0;
  if (!banner.hidden) {
    const style = getComputedStyle(banner);
    bannerSpace =
      banner.getBoundingClientRect().height +
      (parseFloat(style.getPropertyValue("margin-top")) || 0) +
      (parseFloat(style.getPropertyValue("margin-bottom")) || 0);
  }
  // Ignore the banner's flow space when sizing: an error shifts the whole
  // card down without shrinking it, including on initial load or resize.
  const available = window.innerHeight - (top - bannerSpace) - gap;
  // Only the statistics card absorbs the remaining viewport height. The
  // title, schedule/status cards and their spacing keep their CSS sizes.
  // Narrow layouts may stack the fixed cards; fit whenever they leave room.
  card.style.height = available >= 0 ? available + "px" : "";
}
function hideChartTooltip() {
  $("chart-tooltip").hidden = true;
}
function showChartTooltip(at, statistics, x, y, slope) {
  const tip = $("chart-tooltip");
  $("tooltip-time").textContent = time(at);
  $("tooltip-statistics").textContent = statistics;
  const weekly = $("chart-quota").value === "secondaryRemaining";
  const rate = Number.isFinite(slope)
    ? Number((-slope * (weekly ? 3600 : 60)).toFixed(1)) +
      (weekly ? "%\u2009/\u2009h" : "%\u2009/\u2009min")
    : "—";
  $("tooltip-speed").textContent = "速度：" + rate;
  tip.hidden = false;
  const bounds = tip.getBoundingClientRect();
  tip.style.left = Math.max(12, Math.min(x + 12, window.innerWidth - bounds.width - 12)) + "px";
  tip.style.top = Math.max(12, Math.min(y + 16, window.innerHeight - bounds.height - 12)) + "px";
}
if (typeof window !== "undefined") {
  window.addEventListener("scroll", hideChartTooltip, { passive: true });
  window.addEventListener("resize", hideChartTooltip);
}
function renderChart() {
  fitChartCard();
  const history = snapshot?.quotaHistory || [],
    key = $("chart-quota").value || "primaryRemaining",
    weekly = key === "secondaryRemaining",
    planning = $("chart-mode").value === "plan",
    duration = weekly ? 7 * 86400 : 5 * 3600,
    now = Date.now() / 1000,
    minute = Math.floor(now / 60) * 60,
    cycleEnd = planningResetAt(weekly, now),
    origin = (cycleEnd ?? NaN) - duration,
    reset = planning ? cycleEnd : null,
    end = reset ?? (origin >= minute ? now : minute),
    start = end - duration;
  const points =
    planning && reset === null
      ? []
      : chartData(
          history,
          start,
          planning ? Math.min(now, end) : end,
          key,
          planning,
          snapshot?.quotaFills || [],
          origin,
        );
  const height = Math.max(60, $("quota-chart").clientHeight || 180),
    width = Math.max(280, $("quota-chart").clientWidth || 960),
    signature = JSON.stringify([
      points,
      history.length > 0,
      key,
      planning,
      reset,
      end,
      minute,
      width,
      height,
    ]);
  if (signature === chartSignature) return;
  chartSignature = signature;
  hideChartTooltip();
  const svg = $("quota-chart-svg");
  svg.replaceChildren();
  svg.setAttribute("viewBox", `0 0 ${width} ${height}`);
  svg.setAttribute("preserveAspectRatio", "none");
  const left = 42,
    right = width - 16,
    plot = right - left,
    bottom = height - 25,
    plotHeight = height - 37,
    { low, high, step } = chartScale(plotHeight);
  const x = (minute) => left + ((minute - start) / (end - start)) * plot,
    y = (value) => bottom - ((value - low) / (high - low)) * plotHeight;
  if (planning && reset === null) {
    $("chart-empty").hidden = false;
    $("chart-empty").textContent = "暂无额度周期";
    svg.setAttribute("aria-label", "暂无额度周期");
    return;
  }
  for (let value = low; value <= high; value += step) {
    if (value > low) {
      svg.append(
        svgPart("line", {
          x1: left,
          x2: right,
          y1: y(value),
          y2: y(value),
          class: "chart-grid",
        }),
      );
    }
    svg.append(
      svgPart(
        "text",
        {
          x: left - 7,
          y: y(value) + 4,
          "text-anchor": "end",
          class: "chart-axis",
        },
        value + "%",
      ),
    );
  }
  const minor = planning ? (weekly ? 86400 : 3600) : weekly ? 4 * 3600 : 5 * 60;
  const major = weekly ? 86400 : width < 500 ? 3600 : 1800;
  const dayOffset = 8 * 3600;
  const addTimeLabel = (at, anchor) => {
    const label = weekly ? chartDateFormat.format(new Date(at * 1000)) : clockTime(at).slice(0, 5);
    svg.append(
      svgPart(
        "text",
        {
          x: x(at),
          y: height - 5,
          "text-anchor": anchor,
          class: "chart-axis" + (planning && at > now ? " chart-axis-future" : ""),
        },
        label,
      ),
    );
  };
  for (let at = planning ? start : Math.ceil(start / minor) * minor; at <= end; at += minor) {
    const majorTick = planning || (at + (weekly ? dayOffset : 0)) % major === 0;
    const future = planning && at > now ? " chart-axis-future" : "";
    svg.append(
      svgPart("line", {
        x1: x(at),
        x2: x(at),
        y1: bottom,
        y2: bottom + (majorTick ? 7 : 4),
        class: "chart-tick" + future,
      }),
    );
    if (majorTick) {
      svg.append(
        svgPart("line", {
          x1: x(at),
          x2: x(at),
          y1: 12,
          y2: bottom,
          class: "chart-grid",
        }),
      );
      const repeatsEnd = weekly && end - at < 86400;
      if (planning) addTimeLabel(at, at === start ? "start" : at === end ? "end" : "middle");
      else if (!planning && !repeatsEnd && x(at) - left >= 44 && right - x(at) >= 44)
        addTimeLabel(at, "middle");
    }
  }
  if (!planning) {
    addTimeLabel(start, "start");
    addTimeLabel(end, "end");
  }
  const elapsed = planning ? x(Math.min(end, Math.max(start, now))) : right;
  svg.append(
    svgPart("line", {
      x1: left,
      x2: elapsed,
      y1: bottom,
      y2: bottom,
      class: "chart-axis-line",
    }),
  );
  if (planning) {
    svg.append(
      svgPart("line", {
        x1: elapsed,
        x2: right,
        y1: bottom,
        y2: bottom,
        class: "chart-axis-line chart-axis-future",
      }),
    );
    svg.append(
      svgPart("line", {
        x1: left,
        x2: right,
        y1: y(100),
        y2: y(0),
        class: "chart-pace",
      }),
    );
  }
  const remainingLabel = (at, value) => {
    if (!planning) return "剩余：" + value + "%";
    const reference = Math.max(0, Math.min(100, ((end - at) / duration) * 100));
    const difference = Number((reference - value).toFixed(1));
    return "剩余：" + value + "% (" + (difference > 0 ? "+" : "") + difference + "%)";
  };
  let showCorner;
  if (points.length) {
    svg.append(svgPart("path", { d: chartPath(points, x, y), class: "chart-line" }));
    const hit = svgPart("rect", {
      x: left,
      y: 8,
      width: plot,
      height: plotHeight + 6,
      class: "chart-hit",
      tabindex: 0,
      "aria-label": "额度采样，使用方向键查看",
    });
    let selected = points.length - 1;
    const showPoint = (index, event) => {
      selected = index;
      const point = points[index];
      const statistics =
        remainingLabel(point.sampledAt, Number(point.value.toFixed(2))) +
        (point.synthetic ? " · 补全估算" : "");
      const bounds = svg.getBoundingClientRect();
      hit.setAttribute("aria-label", time(point.sampledAt) + " " + statistics);
      showChartTooltip(
        point.sampledAt,
        statistics,
        event?.clientX ?? bounds.left + (x(point.at) / width) * bounds.width,
        event?.clientY ?? bounds.top + (y(point.value) / height) * bounds.height,
        QuotaCharts.chartSlope(points, index),
      );
    };
    const nearestPoint = (event, cornersOnly) => {
      const bounds = svg.getBoundingClientRect();
      // Hit testing uses screen pixels on both axes so SVG resizing cannot
      // turn the circular hover area into a tall strip around a timestamp.
      let nearest = -1,
        distance = 8;
      for (let i = 0; i < points.length; i++) {
        const point = points[i];
        if (cornersOnly) {
          const next = points[i + 1];
          if (
            !next ||
            point.delta === null ||
            next.delta === null ||
            (point.delta === 0) === (next.delta === 0)
          )
            continue;
        }
        const candidate = Math.hypot(
          event.clientX - (bounds.left + (x(point.at) / width) * bounds.width),
          event.clientY - (bounds.top + (y(point.value) / height) * bounds.height),
        );
        if (candidate <= distance) {
          nearest = i;
          distance = candidate;
        }
      }
      return nearest;
    };
    showCorner = (event) => {
      const index = nearestPoint(event, true);
      if (index < 0) return false;
      showPoint(index, event);
      return true;
    };
    hit.addEventListener("pointermove", (event) => {
      if (planning && showCorner(event)) return;
      const nearest = nearestPoint(event, false);
      if (nearest >= 0) showPoint(nearest, event);
      else hideChartTooltip();
    });
    hit.addEventListener("focus", () => showPoint(selected));
    hit.addEventListener("keydown", (event) => {
      const index = {
        ArrowLeft: Math.max(0, selected - 1),
        ArrowRight: Math.min(points.length - 1, selected + 1),
        Home: 0,
        End: points.length - 1,
      }[event.key];
      if (!Number.isInteger(index)) return;
      event.preventDefault();
      showPoint(index);
    });
    hit.addEventListener("pointerleave", hideChartTooltip);
    hit.addEventListener("blur", hideChartTooltip);
    svg.append(hit);
  }
  if (planning) {
    // Only turns between flat and sloped segments outrank the reference line.
    const paceHit = svgPart("line", {
      x1: left,
      x2: right,
      y1: y(100),
      y2: y(0),
      class: "chart-pace-hit",
      tabindex: 0,
      "aria-label": "平均消耗参考线",
      stroke: "transparent",
      "stroke-width": 12,
      "pointer-events": "stroke",
    });
    const showPace = (event) => {
      if (event && showCorner?.(event)) return;
      const bounds = svg.getBoundingClientRect();
      const ratio = event
        ? Math.max(
            0,
            Math.min(1, (((event.clientX - bounds.left) / bounds.width) * width - left) / plot),
          )
        : 0.5;
      const at = start + ratio * duration;
      const remaining = Number((100 * (1 - ratio)).toFixed(1));
      const statistics = "平均消耗参考 · 剩余：" + remaining + "%";
      paceHit.setAttribute("aria-label", time(at) + " " + statistics);
      showChartTooltip(
        at,
        statistics,
        event?.clientX ?? bounds.left + (x(at) / width) * bounds.width,
        event?.clientY ?? bounds.top + (y(remaining) / height) * bounds.height,
        -100 / duration,
      );
    };
    paceHit.addEventListener("pointerenter", showPace);
    paceHit.addEventListener("pointermove", showPace);
    paceHit.addEventListener("pointerleave", hideChartTooltip);
    paceHit.addEventListener("focus", () => showPace());
    paceHit.addEventListener("blur", hideChartTooltip);
    svg.append(paceHit);
  }
  if (planning && start <= now) {
    const addMagnet = (at, value, sampleTime, kind) => {
      const cx = x(at),
        cy = y(value);
      const label = remainingLabel(sampleTime, value);
      const hit = svgPart("circle", {
        cx,
        cy,
        r: 7,
        class: "chart-hit chart-" + kind + "-hit",
        tabindex: 0,
        "aria-label": time(sampleTime) + " " + label,
      });
      const show = (event) => {
        const bounds = svg.getBoundingClientRect();
        const screenX = bounds.left + (cx / width) * bounds.width,
          screenY = bounds.top + (cy / height) * bounds.height;
        if (
          event?.type?.startsWith("pointer") &&
          Math.hypot(event.clientX - screenX, event.clientY - screenY) > 8
        ) {
          hideChartTooltip();
          return;
        }
        const index = kind === "end" ? points.length - 1 : 0;
        const slope = points[index]?.at === at ? QuotaCharts.chartSlope(points, index) : null;
        showChartTooltip(sampleTime, label, screenX, screenY, slope);
      };
      hit.addEventListener("pointerenter", show);
      hit.addEventListener("pointermove", show);
      hit.addEventListener("pointerleave", hideChartTooltip);
      hit.addEventListener("focus", show);
      hit.addEventListener("blur", hideChartTooltip);
      svg.append(hit);
    };
    addMagnet(start, 100, start, "start");
    const last = points.at(-1);
    if (last && (last.at !== start || last.value !== 100))
      addMagnet(last.at, last.value, last.sampledAt, "end");
  }
  let consumed = 0,
    recovered = 0;
  for (const point of points) {
    if (point.delta < 0) consumed -= point.delta;
    else if (point.delta > 0) recovered += point.delta;
  }
  $("chart-empty").hidden = points.length > 0;
  $("chart-empty").textContent = history.length ? "所选范围暂无额度数据" : "等待额度检测";
  const description = points.length
    ? `已记录 ${points.filter((point) => !point.synthetic).length} ${weekly ? "小时" : "分钟"} · 消耗 ${Number(consumed.toFixed(0))} 个百分点 · 恢复 ${Number(recovered.toFixed(0))} 个百分点`
    : "未检测时留空";
  svg.setAttribute("aria-label", "Codex" + (weekly ? "周" : "五小时") + "额度变化，" + description);
}
$("chart-mode").addEventListener("change", changeChartPreferences);
$("chart-quota").addEventListener("change", () => {
  if ($("chart-quota").value === "secondaryRemaining") {
    if (weeklyAutoPlan.checked) $("chart-mode").value = "plan";
  } else if (primaryAutoHistory.checked) {
    $("chart-mode").value = "history";
  }
  changeChartPreferences();
});
weeklyAutoPlan.addEventListener("change", rememberChartSettings);
primaryAutoHistory.addEventListener("change", rememberChartSettings);
if (typeof ResizeObserver !== "undefined")
  new ResizeObserver(renderChart).observe($("quota-chart"));
if (typeof window !== "undefined") window.addEventListener("resize", renderChart);
// Render synchronously: the browser paints only after the complete snapshot is applied.
function renderStatus(s, announce = true) {
  connected = true;
  if (announce) {
    const pendingIds = s.scheduleQueue?.pendingIds || [];
    const result = s.scheduleQueue?.last;
    if (
      result?.status === "failed" &&
      schedulePreviews.some(
        (preview) => preview.operationId === result.id && !pendingIds.includes(result.id),
      )
    )
      showFeedback("schedule-feedback", result.error);
    schedulePreviews = schedulePreviews.filter(
      (preview) => !preview.operationId || pendingIds.includes(preview.operationId),
    );
  }
  if (!s.current && snapshot?.current)
    s = { ...s, current: snapshot.current, timing: snapshot.timing };
  snapshot = s;
  restoreChartSettings(s.version);
  paused = s.paused;
  $("refresh-panel").setAttribute("data-paused", String(Boolean(paused)));
  $("quota-chart-panel").setAttribute("data-paused", String(Boolean(paused)));
  $("version").textContent = "v" + s.version;
  $("installation-path").textContent = s.installationPath || "—";
  $("badge").textContent = paused
    ? "停止运行"
    : s.connection?.stopped
      ? "已断开"
      : s.connection?.recoveryAt || s.connection?.failures
        ? "等待重连"
        : s.linked
          ? "后台运行"
          : s.busy
            ? "正在连接"
            : "等待连接";
  $("pause").textContent = paused ? "恢复运行" : "暂停";
  $("status").textContent = shortStatus(s);
  $("status-detail").textContent = s.status;
  $("status").title = s.status;
  if (!pendingActions.has("settings/auto-fill")) $("auto-fill").checked = s.autoFill === true;
  delayErrorBanner = s.delayErrorBanner === true;
  if (announce) renderErrorBanner(s);
  const c = s.current;
  if (c) {
    renderQuota("remaining", c.primary);
    renderQuota("weekly", c.secondary, c.weeklyResetAt);
    if (s.linked === false) $("remaining-copy").textContent = "连接中断，显示上次额度";
    timeBlock("checked", "checked-date", c.checkedAt);
    $("checked").title = time(c.checkedAt);
  }
  timeBlock("next-check", "next-check-date", s.nextPoll);
  $("next-check").title = time(s.nextPoll);
  renderTiming();
  renderAutostart(s.autostart);
  if (!pollSettingBusy) $("poll-while-paused").checked = s.pollWhilePaused === true;
  if (!pendingActions.has("settings/delay-error-banner"))
    $("delay-error-banner").checked = delayErrorBanner;
  renderChart();
  renderActivity(s);
  if (announce) showScheduleNotice(s.scheduleNotice);
  if (announce) recheckPlanningIfNeeded();
}

let lastScheduleNotice = null;
function showScheduleNotice(notice) {
  if (
    !notice?.id ||
    notice.id === lastScheduleNotice ||
    Math.abs(Date.now() / 1000 - notice.time) > 120
  )
    return;
  lastScheduleNotice = notice.id;
  try {
    if (sessionStorage.getItem("quota-starter:schedule-notice") === notice.id) return;
    sessionStorage.setItem("quota-starter:schedule-notice", notice.id);
  } catch (e) {
    /* In-memory deduplication remains available. */
  }
  showFeedback("toast", notice.message, true);
}

function showOffline() {
  setErrorBanner("无法连接本机后台服务，请通过桌面快捷方式启动软件；若仍失败，请检查后台日志。");
  connected = false;
  if (snapshot?.current) $("remaining-copy").textContent = "连接中断，显示上次额度";
  $("badge").textContent = "连接中断";
  $("status").textContent = "等待重连";
  $("status-detail").textContent = snapshot
    ? "连接暂时中断，保留上次数据，正在自动重试。"
    : "请通过桌面快捷方式启动。";
  $("status").title = $("status-detail").textContent;
  for (const id of [
    "reconnect",
    "pause",
    "recheck",
    "save-time",
    "auto-time",
    "autostart",
    "choose-time",
    "poll-while-paused",
    "delay-error-banner",
  ])
    $(id).disabled = true;
}
function completeStatus(s) {
  return (
    s?.service === "quota-starter" &&
    typeof s.status === "string" &&
    typeof s.paused === "boolean" &&
    s.timing &&
    Array.isArray(s.attempts) &&
    Array.isArray(s.events)
  );
}
function restoreStatus() {
  try {
    const s = JSON.parse(sessionStorage.getItem(cacheKey));
    if (completeStatus(s)) {
      renderStatus(s, false);
      connected = false;
      // Cached values are for display only until the live service answers.
      for (const id of [
        "reconnect",
        "pause",
        "recheck",
        "save-time",
        "auto-time",
        "autostart",
        "choose-time",
        "poll-while-paused",
        "delay-error-banner",
      ])
        $(id).disabled = true;
    }
  } catch (e) {
    /* Storage may be disabled or contain an obsolete snapshot. */
  }
}
async function refresh() {
  if (refreshPromise) return refreshPromise;
  refreshPromise = (async () => {
    const controller = new AbortController();
    const timeout = setTimeout(() => controller.abort(), 15000);
    try {
      const r = await fetch("/api/status", {
        signal: controller.signal,
        cache: "no-store",
      });
      if (!r.ok) throw Error(r.status);
      const s = await r.json();
      if (!completeStatus(s)) throw Error("invalid status");
      renderStatus(s);
      if (!s.busy)
        try {
          sessionStorage.setItem(cacheKey, JSON.stringify(s));
        } catch (e) {}
    } catch (e) {
      showOffline();
    } finally {
      clearTimeout(timeout);
    }
  })();
  try {
    await refreshPromise;
  } finally {
    refreshPromise = null;
  }
}
const feedbackTimers = new Map();
function showFeedback(id, message, success = false) {
  clearTimeout(feedbackTimers.get(id));
  feedbackTimers.delete(id);
  $(id).textContent = message;
  if (id === "schedule-feedback" || id === "toast") {
    feedbackTimers.set(
      id,
      setTimeout(
        () => {
          $(id).textContent = "";
          feedbackTimers.delete(id);
        },
        success ? 3500 : 7000,
      ),
    );
  }
}
async function recheckQuota() {
  if (recheckBusy) return;
  recheckBusy = true;
  updateControls();
  try {
    await action("check");
  } finally {
    recheckBusy = false;
    updateControls();
  }
}
async function action(name, feedback = "toast", body, returnResult = false) {
  const scheduleEdit = name === "schedule" || name === "schedule/clear";
  if (pendingActions.has(name) || (scheduleEdit && savingSchedule())) return false;
  pendingActions.add(name);
  const preview =
    scheduleEdit && (name === "schedule/clear" || Number.isFinite(body?.refreshAt))
      ? { clear: name === "schedule/clear", refreshAt: body?.refreshAt }
      : null;
  if (preview) {
    schedulePreviews.push(preview);
    renderTiming();
  } else updateControls();
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), 25000);
  try {
    const payload = body === undefined ? undefined : JSON.stringify(body);
    const send = () =>
      fetch("/api/" + name, {
        method: "POST",
        signal: controller.signal,
        headers: {
          "X-Quota-Token": token,
          "Content-Type": "application/json",
        },
        body: payload,
      });
    let r = await send(),
      d = await r.json();
    if (r.status === 403 && d.code === "stale_session") {
      const session = await fetch("/api/session", {
        signal: controller.signal,
        headers: { "X-Quota-Session": "refresh" },
        cache: "no-store",
      });
      if (!session.ok) throw Error("session refresh failed");
      const fresh = await session.json();
      if (typeof fresh.token !== "string" || !fresh.token) throw Error("invalid session");
      token = fresh.token;
      r = await send();
      d = await r.json();
    }
    operationError = r.ok ? "" : d.error || d.message || "操作失败，请检查日志";
    if (preview && !r.ok) {
      schedulePreviews = schedulePreviews.filter((item) => item !== preview);
      renderTiming();
    }
    showFeedback(feedback, d.message || d.error, r.ok);
    if (refreshPromise) await refreshPromise;
    // A poll already in flight may predate this edit's admission to the queue.
    if (preview && r.ok) preview.operationId = d.operationId;
    await refresh();
    return returnResult ? (r.ok ? d : null) : r.ok;
  } catch (e) {
    showOffline();
    showFeedback(feedback, "操作结果未确认，请检查当前状态后重试");
    return false;
  } finally {
    clearTimeout(timer);
    pendingActions.delete(name);
    if (preview && !preview.operationId)
      schedulePreviews = schedulePreviews.filter((item) => item !== preview);
    if (scheduleEdit) renderTiming();
    else updateControls();
  }
}

async function saveTime() {
  if (!applyManualDate()) return;
  const { min, max } = bounds();
  if (!min || draftRefresh < min || draftRefresh > max) {
    $("refresh-error").textContent = "请选择可选范围内的刷新时间";
    renderWheels();
    return;
  }
  if (savingSchedule()) return;
  refreshDialog.close();
  await action("schedule", "schedule-feedback", { refreshAt: draftRefresh });
}
$("save-time").addEventListener("click", saveTime);
function renderAutostart(a) {
  if (startupBusy || !a) return;
  $("autostart").disabled = !a.available;
  if (a.enabled !== null) $("autostart").checked = a.enabled === true;
  $("startup-error").textContent = a.error || "";
}
async function setAutostart(enabled) {
  startupBusy = true;
  $("autostart").disabled = true;
  await action("autostart/" + (enabled ? "enable" : "disable"));
  startupBusy = false;
  await refresh();
}
async function setPollWhilePaused(enabled) {
  pollSettingBusy = true;
  updateControls();
  try {
    await action("settings/poll-while-paused", "toast", { enabled });
  } finally {
    pollSettingBusy = false;
    await refresh();
    updateControls();
  }
}
async function setDelayErrorBanner(enabled) {
  await action("settings/delay-error-banner", "toast", { enabled });
  $("delay-error-banner").checked = delayErrorBanner;
}
// Bind controls in one place so the HTML contains no executable event attributes.
$("auto-time").addEventListener("click", () => action("schedule/clear", "schedule-feedback"));
$("recheck").addEventListener("click", recheckQuota);
$("reconnect").addEventListener("click", () => action("reconnect"));
$("pause").addEventListener("click", () => action(paused ? "resume" : "pause"));
$("open-logs").addEventListener("click", () => action("logs/open"));
$("open-installation").addEventListener("click", () => action("installation/open"));
$("autostart").addEventListener("change", (event) => setAutostart(event.currentTarget.checked));
$("poll-while-paused").addEventListener("change", (event) =>
  setPollWhilePaused(event.currentTarget.checked),
);
$("auto-fill").addEventListener("change", async (event) => {
  await action("settings/auto-fill", "toast", { enabled: event.target.checked });
  await refresh();
});
$("delay-error-banner").addEventListener("change", (event) =>
  setDelayErrorBanner(event.currentTarget.checked),
);
restoreStatus();
setInterval(countdown, 1000);
setInterval(refresh, 3000);
refresh();

let titleClicks = 0,
  titleBubbleTimer;
$("app-title").addEventListener("click", () => {
  if (titleClicks >= 20) return;
  titleClicks++;
  if (titleClicks !== 10 && titleClicks !== 20) return;
  const bubble = $("title-bubble");
  bubble.textContent = titleClicks === 10 ? "你点我也没用啊" : "连点100次有惊喜哦";
  bubble.hidden = false;
  clearTimeout(titleBubbleTimer);
  titleBubbleTimer = setTimeout(() => {
    bubble.hidden = true;
  }, 3000);
});
