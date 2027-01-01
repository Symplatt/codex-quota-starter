const { test } = require("node:test");
const assert = require("node:assert/strict");
const vm = require("node:vm");
const fs = require("node:fs");
const charts = require("./chart-data.js");

test("statistics gap fill interpolates exact straight lines and never extrapolates", () => {
  for (const key of ["primaryRemaining", "secondaryRemaining"]) {
    for (const planning of [false, true]) {
      const interval = key === "primaryRemaining" ? 60 : 3600;
      const history = [1, 2, 5, 6, 9].map((i) => ({
        minute: i * interval,
        checkedAt: i * interval + 5,
        [key]: 100 - i * 5,
      }));
      const original = charts.chartData(history, 0, 12 * interval, key, planning);
      const fills = original.flatMap((point, i) =>
        i && point.delta === null
          ? [{ key, planning, start: original[i - 1].sampledAt, end: point.sampledAt }]
          : [],
      );
      const filled = charts.chartData(history, 0, 12 * interval, key, planning, fills);
      assert.equal(filled.filter((p) => p.synthetic).length, 4);
      assert.equal(filled.filter((p) => p.delta === null).length, 1);
      assert.equal(filled[0].at, original[0].at);
      assert.equal(filled.at(-1).at, original.at(-1).at);
      for (const point of filled.filter((p) => p.synthetic)) {
        const a = original.findLast((p) => p.at < point.at),
          b = original.find((p) => p.at > point.at);
        assert.ok(
          Math.abs(
            point.value - (a.value + ((b.value - a.value) * (point.at - a.at)) / (b.at - a.at)),
          ) < 1e-9,
        );
      }
      const path = charts.chartPath(
        filled,
        (x) => x,
        (y) => y,
      );
      assert.equal((path.match(/L/g) || []).length, 6);
      assert.deepEqual(
        charts.chartData(history, 0, 12 * interval, key, !planning, fills),
        charts.chartData(history, 0, 12 * interval, key, !planning),
      );
    }
  }
});

test("imported real samples take precedence over interpolated gap values", () => {
  const fills = [{ key: "primaryRemaining", planning: false, start: 0, end: 240 }];
  const history = [0, 120, 240].map((minute) => ({
    minute,
    checkedAt: minute,
    primaryRemaining: minute === 120 ? 10 : 80,
  }));
  const points = charts.chartData(history, 0, 240, "primaryRemaining", false, fills);
  assert.equal(points.find((p) => p.at === 120).value, 10);
  assert.equal(points.find((p) => p.at === 120).synthetic, undefined);
  assert.equal(points.find((p) => p.at === 60).value, 45);
});

test("planning origin stays at the left edge even in the first real sample bucket", () => {
  for (const key of ["primaryRemaining", "secondaryRemaining"]) {
    const start = 3610,
      end = 3700;
    const history = [{ minute: 3600, checkedAt: 3620, [key]: 85 }];
    const fills = [{ key, planning: true, start, end: 3620, points: [[start, 100]] }];
    const points = charts.chartData(history, start, end, key, true, fills);
    assert.equal(points[0].at, start);
    assert.equal(points[0].value, 100);
    assert.equal(points.at(-1).value, 85);
    assert.ok(
      charts
        .chartPath(
          points,
          (x) => x,
          (y) => y,
        )
        .startsWith("M3610 100 L"),
    );
    const real = charts.chartData(
      [{ minute: 3600, checkedAt: start, [key]: 80 }],
      start,
      end,
      key,
      true,
      fills,
    );
    assert.equal(real.filter((p) => p.synthetic).length, 0);
    assert.equal(real[0].value, 80);
  }
});
const source =
  fs.readFileSync(__dirname + "/chart-data.js", "utf8") +
  "\n" +
  fs.readFileSync(__dirname + "/ui.js", "utf8");
function setup(storage = {}, preferences = {}) {
  const elements = new Map();
  function element() {
    return {
      content: "__CSRF__",
      value: "",
      textContent: "",
      disabled: false,
      children: [],
      options: [],
      attributes: {},
      events: {},
      setAttribute(key, value) {
        this.attributes[key] = value;
      },
      querySelector() {
        return null;
      },
      addEventListener(name, callback) {
        this.events[name] = callback;
      },
      append(child) {
        this.children.push(child);
        this.options.push(child);
        if (!this.value) this.value = child.value;
      },
      replaceChildren() {
        this.children = [];
      },
      showModal() {},
      close() {},
      focus() {},
    };
  }
  const intervals = [];
  let response,
    requests = 0;
  const c = vm.createContext({
    document: {
      getElementById(id) {
        if (!elements.has(id)) elements.set(id, element());
        return elements.get(id);
      },
      createElement: element,
      createElementNS: element,
    },
    Intl,
    Date: class extends Date {},
    JSON,
    AbortController,
    setTimeout,
    clearTimeout,
    setInterval(f) {
      intervals.push(f);
    },
    sessionStorage: { getItem: (k) => storage[k] || null, setItem: (k, v) => (storage[k] = v) },
    localStorage: {
      getItem: (k) => preferences[k] || null,
      setItem: (k, v) => (preferences[k] = v),
    },
    fetch: () => {
      requests++;
      return new Promise((resolve) => (response = resolve));
    },
  });
  vm.runInContext(source, c);
  return {
    c,
    e: (id) => elements.get(id),
    run: (code) => vm.runInContext(code, c),
    respond: async (s) => {
      response({ ok: true, json: async () => s });
      await vm.runInContext("refreshPromise", c);
    },
    requests: () => requests,
    storage,
  };
}
test("statistics clipboard operations use full export and report permission or format failures", async () => {
  const t = setup();
  t.c.navigator = {
    clipboard: {
      writeText: async (text) => {
        t.c.copied = text;
      },
      readText: async () => "invalid",
    },
  };
  t.c.fetch = async () => ({
    ok: true,
    json: async () => ({
      format: "quota-starter-statistics",
      samples: [{ minute: 123 }],
      fills: [],
    }),
  });
  await t.run('manageChartData("export")');
  assert.equal(JSON.parse(t.c.copied).samples[0].minute, 123);
  assert.match(t.e("toast").textContent, /已导出 1 条采样/);
  await t.run('manageChartData("import")');
  assert.match(t.e("toast").textContent, /没有有效/);
  t.c.navigator.clipboard.readText = async () => {
    const e = new Error();
    e.name = "NotAllowedError";
    throw e;
  };
  await t.run('manageChartData("import")');
  assert.match(t.e("toast").textContent, /访问被拒绝/);
  assert.equal(t.e("chart-tools-toggle").disabled, false);
});

function status() {
  const at = Date.parse("2090-10-09T19:09:00+08:00") / 1000;
  return {
    service: "quota-starter",
    version: "1.4.5",
    paused: false,
    busy: false,
    status: "等待重置时间",
    current: { primary: { usedPercent: 20, resetsAt: at }, checkedAt: at - 3600 },
    timing: {
      serverResetAt: at,
      minSendAt: at + 1,
      minRefreshAt: at + 18060,
      maxRefreshAt: at + 366 * 86400,
      sendAt: at + 2,
      estimatedResetAt: at + 18002,
      schedule: null,
    },
    nextPoll: at,
    attempts: [],
    events: [],
    autostart: { available: true, enabled: true },
  };
}

test("pause disables timing edits and grays all timeline events until resumed", async () => {
  const p = setup(),
    s = status();
  s.paused = true;
  s.timing.mode = "manual";
  s.timing.schedule = { status: "pending" };
  await p.respond(s);
  assert.equal(p.e("choose-time").disabled, true);
  assert.equal(p.e("save-time").disabled, true);
  assert.equal(p.e("auto-time").disabled, true);
  assert.equal(p.e("timeline-handle").disabled, true);
  assert.equal(p.e("schedule-timeline").attributes["data-paused"], "true");
  assert.equal(p.e("refresh-panel").attributes["data-paused"], "true");
  assert.equal(p.e("quota-chart-panel").attributes["data-paused"], "true");
  p.run("refresh()");
  await p.respond({ ...s, paused: false });
  assert.equal(p.e("choose-time").disabled, false);
  assert.equal(p.e("auto-time").disabled, false);
  assert.equal(p.e("schedule-timeline").attributes["data-paused"], "false");
  assert.equal(p.e("refresh-panel").attributes["data-paused"], "false");
});

test("scheduled refresh activity shows planned time and actual result or waiting reason", async () => {
  const p = setup();
  await p.respond(status());
  p.c.event = {
    kind: "schedule_run",
    detail: { status: "completed", sendAt: 100, message: "请求完成；周期起点未验证" },
  };
  assert.equal(p.run("activityText(event)[0]"), "定时刷新请求已完成");
  assert.match(p.run("activityText(event)[1]"), /计划发送时间/);
  assert.match(p.run("activityText(event)[1]"), /周期起点未验证/);
});

test("hour and minute wheels respond more quickly with bounded steps across delta modes", async () => {
  const p = setup();
  await p.respond(status());
  for (const index of [0, 1, 2])
    assert.equal(p.run(`wheelSteps(${index},{deltaY:120,deltaMode:0})`), 1);
  for (const index of [3, 4]) {
    assert.equal(p.run(`wheelSteps(${index},{deltaY:120,deltaMode:0})`), index === 3 ? 2 : 3);
    assert.equal(p.run(`wheelSteps(${index},{deltaY:-120,deltaMode:0})`), index === 3 ? 2 : 3);
    assert.equal(p.run(`wheelSteps(${index},{deltaY:3,deltaMode:1})`), 1);
    assert.equal(p.run(`wheelSteps(${index},{deltaY:10000,deltaMode:0})`), index === 3 ? 3 : 5);
  }
});

test("error banner shows current failures safely and disappears after recovery", async () => {
  const p = setup(),
    s = status();
  await p.respond(s);
  assert.equal(p.e("error-banner").hidden, true);
  s.connection = {
    stopped: true,
    upgradeRequired: true,
    error: "Codex CLI 版本过低（0.144.4） <script>test</script>",
  };
  p.run("refresh()");
  await p.respond(s);
  assert.equal(p.e("error-banner").hidden, false);
  assert.equal(p.e("error-banner").textContent, s.connection.error);
  assert.equal(p.e("status").textContent, "已断开，等待重新连接");
  p.run("refresh()");
  await p.respond({
    ...status(),
    events: [{ kind: "connection_failure", detail: { error: "old" } }],
  });
  assert.equal(p.e("error-banner").hidden, true);
  assert.equal(p.e("error-banner").textContent, "");
  await p.run('fetch=async()=>{throw Error("offline")};refresh();');
  assert.equal(p.e("error-banner").hidden, false);
  assert.match(p.e("error-banner").textContent, /本机后台/);
});

test("drag snaps off-grid minutes in the movement direction and respects bounds", async () => {
  const p = setup(),
    s = status(),
    base = Math.floor(s.timing.minRefreshAt / 600) * 600 + 3600;
  s.timing.minRefreshAt = base - 1800;
  s.timing.maxRefreshAt = base + 86400;
  await p.respond(s);
  p.c.initial = base - 18000 + 3 * 60;
  assert.equal(p.run("dragSendTarget(initial,-1)"), base - 18000);
  assert.equal(p.run("dragSendTarget(initial,1)"), base - 18000 + 600);
  assert.equal(p.run("dragSendTarget(initial,601)"), base - 18000 + 1200);
  assert.equal(p.run("dragSendTarget(initial,-601)"), base - 18000 - 600);
  assert.equal(p.run("dragSendTarget(initial,0)"), p.c.initial);
  assert.equal(
    p.run("dragSendTarget(initial,1e12)"),
    Math.floor((s.timing.maxRefreshAt - 18000) / 600) * 600,
  );
  assert.equal(
    p.run("dragSendTarget(initial,-1e12)"),
    Math.ceil((s.timing.minRefreshAt - 18000) / 600) * 600,
  );
});

test("timeline handle follows live availability including stale sessions and pending saves", async () => {
  const p = setup(),
    s = status();
  await p.respond(s);
  assert.equal(p.e("timeline-handle").disabled, false);
  p.run("pendingActions.add('schedule');updateControls()");
  assert.equal(p.e("timeline-handle").disabled, true);
  p.run("pendingActions.clear();connected=false;updateControls()");
  assert.equal(p.e("timeline-handle").disabled, true);
});

test("timing edits remain available during detection and only real queued errors show a banner", async () => {
  const p = setup(),
    s = { ...status(), busy: true, phase: "checking" };
  await p.respond(s);
  assert.equal(p.e("choose-time").disabled, false);
  assert.equal(p.e("timeline-handle").disabled, false);
  assert.equal(p.e("error-banner").hidden, true);
  s.scheduleQueue = { pending: 1, last: { status: "queued" } };
  p.run("refresh()");
  await p.respond(s);
  assert.equal(p.e("error-banner").hidden, true);
  s.scheduleQueue = { pending: 0, last: { status: "failed", error: "时间已失效" } };
  p.run("refresh()");
  await p.respond(s);
  assert.equal(p.e("error-banner").textContent, "时间已失效");
});

test("minute chart keeps gaps unknown and reports consumption separately from recovery", async () => {
  const p = setup(),
    s = status();
  await p.respond(s);
  p.c.points = [
    { minute: 0, primaryRemaining: 90 },
    { minute: 60, primaryRemaining: 88 },
    { minute: 180, primaryRemaining: 85 },
    { minute: 240, primaryRemaining: 100 },
  ];
  const values = JSON.parse(p.run("JSON.stringify(chartData(points,0,240,'primaryRemaining'))"));
  assert.deepEqual(
    values.map((v) => v.delta),
    [null, -2, null, 15],
  );
  assert.equal(p.run("chartData(points,0,240,'secondaryRemaining').length"), 0);
  s.quotaHistory = [
    { minute: Math.floor(Date.now() / 60000) * 60, primaryRemaining: 60, secondaryRemaining: null },
  ];
  p.run("refresh()");
  await p.respond(s);
  assert.equal(p.e("chart-empty").hidden, true);
  assert.match(p.e("quota-chart-svg").attributes["aria-label"], /已记录 1 分钟/);
  assert.ok(
    p
      .e("quota-chart-svg")
      .children.some((c) => c.attributes.class === "chart-line" && c.attributes.d.endsWith("l0 0")),
  );
  p.e("chart-quota").value = "secondaryRemaining";
  p.run("renderChart()");
  assert.equal(p.e("chart-empty").hidden, false);
});

test("five-hour charts connect delayed reads across minute buckets but keep longer gaps", async () => {
  const p = setup();
  await p.respond(status());
  p.c.history = [
    { minute: 0, checkedAt: 59, primaryRemaining: 90 },
    { minute: 120, checkedAt: 121, primaryRemaining: 88 },
    { minute: 180, checkedAt: 211, primaryRemaining: 85 },
    { minute: 300, checkedAt: 302, primaryRemaining: 100 },
  ];
  for (const planning of [false, true]) {
    const points = `chartData(history,0,302,'primaryRemaining',${planning})`;
    const samples = JSON.parse(p.run(`JSON.stringify(${points})`));
    assert.deepEqual(
      samples.map((sample) => sample.delta),
      [null, -2, -3, null],
    );
    assert.deepEqual(
      samples.map((sample) => sample.at),
      planning ? [59, 121, 211, 302] : [0, 120, 180, 300],
    );
    const path = p.run(`chartPath(${points},v=>v,v=>v)`);
    assert.equal((path.match(/C/g) || []).length, 2);
    assert.ok(path.endsWith(`M${planning ? 302 : 300} 100 l0 0`));
  }
});

test("smooth line preserves steep drops, extrema, and disconnect gaps", async () => {
  const p = setup();
  await p.respond(status());
  p.c.points = [
    { at: 0, value: 90, delta: null },
    { at: 60, value: 89, delta: -1 },
    { at: 120, value: 60, delta: -29 },
    { at: 180, value: 61, delta: 1 },
    { at: 300, value: 40, delta: null },
  ];
  const path = p.run("chartPath(points,v=>v,v=>v)");
  const paths = path.match(/C[^MC]+/g);
  assert.equal(paths.length, 3);
  assert.ok(path.startsWith("M0 90 C"));
  assert.ok(path.endsWith("M300 40 l0 0"));
  assert.ok(paths[1].trim().endsWith(",120 60"));
  // Every control stays between the true endpoints; there is no invented peak/trough.
  for (let i = 0; i < paths.length; i++) {
    const numbers = paths[i].match(/-?[\d.]+/g).map(Number),
      min = Math.min(p.c.points[i].value, p.c.points[i + 1].value),
      max = Math.max(p.c.points[i].value, p.c.points[i + 1].value);
    assert.ok(numbers[1] >= min && numbers[1] <= max);
    assert.ok(numbers[3] >= min && numbers[3] <= max);
  }
});

test("chart fixes zero-to-hundred bounds and switches tick density below 200px plot height", async () => {
  const p = setup(),
    s = status(),
    end = Math.floor(Date.now() / 60000) * 60;
  await p.respond(s);
  for (const height of [60, 180, 236, 237, 238, 600])
    for (const quota of ["primaryRemaining", "secondaryRemaining"])
      for (const values of [[], [98, 99], [0, 100], [40, 90]]) {
        const step = height - 37 < 200 ? 20 : 10,
          expected = Array.from({ length: 100 / step + 1 }, (_, i) => i * step + "%");
        p.e("quota-chart").clientHeight = height;
        p.e("chart-quota").value = quota;
        p.c.history = values.map((value, i) => ({
          minute: end - (values.length - 1 - i) * 60,
          [quota]: value,
        }));
        p.run("snapshot.quotaHistory=history;renderChart()");
        assert.deepEqual(
          p
            .e("quota-chart-svg")
            .children.filter((n) => String(n.textContent).endsWith("%"))
            .map((n) => n.textContent),
          expected,
        );
      }
});

test("consolidated log omits routine reads and preserves small request evidence", async () => {
  const p = setup(),
    s = status();
  s.activity = [
    { time: s.nextPoll, kind: "check", detail: {} },
    {
      time: s.nextPoll - 1,
      kind: "trigger",
      detail: { status: "completed", evidence: "周期已核验" },
    },
    { time: s.nextPoll - 2, kind: "trigger", detail: { status: "reserved" } },
  ];
  await p.respond(s);
  const rows = p.e("activity").children.map((r) => r.children.map((c) => c.textContent));
  assert.equal(rows.length, 2);
  assert.equal(rows[0][1], "发送小额请求");
  assert.match(rows[0][2], /已完成\n周期已核验/);
  assert.match(rows[1][2], /待核实/);
  assert.equal(p.e("history"), undefined);
});

test("paused sampling setting reflects server state and locks offline controls", async () => {
  const p = setup(),
    s = status();
  await p.respond(s);
  assert.equal(p.e("poll-while-paused").checked, false);
  s.pollWhilePaused = true;
  p.run("refresh()");
  await p.respond(s);
  assert.equal(p.e("poll-while-paused").checked, true);
  p.run("showOffline()");
  assert.equal(p.e("poll-while-paused").disabled, true);
});

test("paused badge never claims background running even when still connected", async () => {
  const p = setup(),
    s = status();
  s.linked = true;
  s.paused = true;
  await p.respond(s);
  assert.equal(p.e("badge").textContent, "停止运行");
  s.busy = true;
  p.run("refresh()");
  await p.respond(s);
  assert.equal(p.e("badge").textContent, "停止运行");
  s.paused = false;
  s.busy = false;
  p.run("refresh()");
  await p.respond(s);
  assert.equal(p.e("badge").textContent, "后台运行");
  s.connection = { recoveryAt: Date.now() / 1000 + 1200 };
  p.run("refresh()");
  await p.respond(s);
  assert.equal(p.e("badge").textContent, "等待重连");
  s.connection = { stopped: true };
  p.run("refresh()");
  await p.respond(s);
  assert.equal(p.e("badge").textContent, "已断开");
});

test("refresh time wheels wrap within each column's selectable values", async () => {
  const p = setup();
  await p.respond(status());
  p.run('$("choose-time").events.click()');
  for (const index of [0, 1, 2, 3, 4]) {
    p.run(`{
      const items = candidates(${index}).filter(item => !item.disabled);
      selectPart(${index}, items.at(-1));
      stepWheel(${index}, 1);
      if (selected(${index}) !== items[0].value) throw new Error("downward wrap failed");
      stepWheel(${index}, -1);
      if (selected(${index}) !== items.at(-1).value) throw new Error("upward wrap failed");
    }`);
  }
});

test("chart switches default to checked after upgrade and remember same-version edits", async () => {
  const preferences = {},
    ids = ["weekly-auto-plan", "primary-auto-history"],
    first = setup({}, preferences);
  await first.respond(status());
  for (const id of ids) {
    assert.equal(first.e(id).checked, true);
    first.e(id).checked = false;
    first.e(id).events.change();
  }
  const same = setup({}, preferences);
  await same.respond(status());
  for (const id of ids) assert.equal(same.e(id).checked, false);
  const upgraded = setup({}, preferences);
  await upgraded.respond({ ...status(), version: "1.4.6" });
  for (const id of ids) assert.equal(upgraded.e(id).checked, true);
});

test("minute dial shows neighbours across both seams without empty rows", async () => {
  const p = setup();
  await p.respond(status());
  p.run('$("choose-time").events.click()');
  p.run("stepWheel(3, 1)");
  for (const value of [0, 59]) {
    p.run(`selectPart(4, candidates(4).find(item => item.value === ${value}))`);
    assert.deepEqual(
      p.e("wheel-minute").children.map((n) => n.textContent),
      value === 0 ? ["58", "59", "00", "01", "02"] : ["57", "58", "59", "00", "01"],
    );
    assert.equal(
      p.e("wheel-minute").children.filter((n) => n.className.includes("selected")).length,
      1,
    );
  }
});

test("clipboard conflicts require a choice and cancel performs no second import", async () => {
  for (const policy of ["", "existing", "incoming"]) {
    const p = setup();
    await p.respond(status());
    p.c.navigator = {
      clipboard: {
        readText: async () =>
          JSON.stringify({ format: "quota-starter-statistics", conflictPolicy: "incoming" }),
      },
    };
    p.c.calls = [];
    p.run("action = async (...args) => {calls.push(args); return {conflicts: 2}}");
    const pending = p.run('manageChartData("import")');
    await new Promise((resolve) => setImmediate(resolve));
    const dialog = p.e("import-conflict");
    assert.match(p.e("import-conflict-message").textContent, /2 处数据冲突/);
    assert.equal(p.c.calls[0][2].conflictPolicy, null);
    dialog.returnValue = policy;
    dialog.events.close();
    await pending;
    assert.equal(p.c.calls.length, policy ? 2 : 1);
    if (policy) assert.equal(p.c.calls[1][2].conflictPolicy, policy);
    assert.equal(p.e("chart-tools-toggle").disabled, false);
  }
});

test("chart selections survive reload and a new browser session", async () => {
  const preferences = {},
    p = setup({}, preferences);
  await p.respond(status());
  p.e("chart-mode").value = "plan";
  p.e("chart-quota").value = "secondaryRemaining";
  p.run("rememberChartPreferences()");
  const reopened = setup({}, preferences);
  await reopened.respond(status());
  assert.equal(reopened.e("chart-mode").value, "plan");
  assert.equal(reopened.e("chart-quota").value, "secondaryRemaining");
  reopened.e("chart-mode").value = "history";
  reopened.run("rememberChartPreferences()");
  const again = setup({}, preferences);
  await again.respond(status());
  assert.notEqual(again.e("chart-mode").value, "plan");
  assert.equal(again.e("chart-quota").value, "secondaryRemaining");
});

test("invalid or unavailable chart storage never breaks the dashboard", async () => {
  const preferences = {
      "quota-starter:chart-preferences:v1": '{"window":"invalid","quota":"invalid"}',
    },
    p = setup({}, preferences);
  await p.respond(status());
  assert.notEqual(p.e("chart-mode").value, "invalid");
  assert.notEqual(p.e("chart-quota").value, "invalid");
  p.run('localStorage.setItem=()=>{throw Error("blocked")};rememberChartPreferences()');
  assert.ok(p.e("quota-chart-svg").children.length > 0);
  const corrupt = setup({}, { "quota-starter:chart-preferences:v1": "{broken" });
  await corrupt.respond(status());
  assert.equal(corrupt.e("version").textContent, "v1.4.5");
});

test("startup and operation errors use banner without showing normal pause as error", async () => {
  const p = setup(),
    s = status();
  s.paused = true;
  await p.respond(s);
  assert.equal(p.e("error-banner").hidden, true);
  s.autostart.error = "无法设置自启";
  p.run("refresh()");
  await p.respond(s);
  assert.equal(p.e("error-banner").textContent, "无法设置自启");
  p.run("operationError='操作失败';refresh()");
  await p.respond(status());
  assert.equal(p.e("error-banner").textContent, "操作失败");
  p.run("operationError='';refresh()");
  await p.respond(status());
  assert.equal(p.e("error-banner").hidden, true);
});
test("timeline places near-immediate sends visibly and keeps exact cross-day times", async () => {
  const p = setup(),
    s = status();
  await p.respond(s);
  assert.equal(p.e("timeline-reset-at").textContent, "19:09:00");
  assert.equal(p.e("send-at").textContent, "19:09:02");
  assert.equal(p.e("estimated-reset").textContent, "00:09:02");
  assert.equal(p.e("reset-date").textContent, "2090/10/10");
  assert.match(p.e("schedule-timeline").attributes.style, /--send-position:14%/);
  assert.equal(p.e("timeline-break").hidden, true);
});
test("timeline compresses long waits without changing timestamps and removes break after edits", async () => {
  const p = setup(),
    s = status(),
    at = s.timing.serverResetAt;
  s.timing.sendAt = at + 300 * 86400;
  s.timing.estimatedResetAt = s.timing.sendAt + 18000;
  await p.respond(s);
  assert.equal(p.e("timeline-break").hidden, false);
  assert.match(p.e("schedule-timeline").attributes.style, /--send-position:50%/);
  assert.equal(p.e("send-date").textContent, p.run(`time(${s.timing.sendAt}).split(' ')[0]`));
  assert.ok(p.e("timeline-break").title.includes(p.run(`time(${s.timing.sendAt})`)));
  s.timing.sendAt = at + 3600;
  s.timing.estimatedResetAt = at + 21600;
  p.run("refresh()");
  await p.respond(s);
  assert.equal(p.e("timeline-break").hidden, true);
  const position = Number(p.e("schedule-timeline").attributes.style.match(/position:([\d.]+)/)[1]);
  assert.ok(Math.abs(position - (10 + (0.8 * 100) / 6)) < 0.001);
  s.timing.sendAt = at + 18000;
  s.timing.estimatedResetAt = at + 36000;
  p.run("refresh()");
  await p.respond(s);
  assert.equal(p.e("timeline-break").hidden, true);
});
test("timeline tolerates missing times and retains all three events offline", async () => {
  const p = setup(),
    s = status();
  s.current = null;
  s.timing = { sendAt: null, serverResetAt: null, estimatedResetAt: null };
  await p.respond(s);
  assert.equal(p.e("timeline-reset-at").textContent, "—");
  assert.equal(p.e("timeline-break").hidden, true);
  p.run("refresh()");
  await p.respond(status());
  await p.run('fetch=async()=>{throw Error("offline")};refresh();');
  assert.equal(p.e("timeline-reset-at").textContent, "19:09:00");
  assert.equal(p.e("send-at").textContent, "19:09:02");
});
test("hour labels follow Beijing time across midnight and become sparser in narrow cards", async () => {
  const p = setup(),
    s = status(),
    at = Date.parse("2090-10-09T20:00:00+08:00") / 1000;
  s.timing = { ...s.timing, serverResetAt: at, sendAt: at + 2, estimatedResetAt: at + 18002 };
  await p.respond(s);
  const hours = () =>
    p.e("timeline-ticks").children.flatMap((t) => t.children.map((l) => l.textContent));
  assert.deepEqual(hours(), ["20:00", "21:00", "22:00", "23:00", "00:00", "01:00"]);
  p.e("timeline-rail").clientWidth = 160;
  p.run("renderTimeline(snapshot.timing)");
  assert.ok(hours().length < 4);
  assert.ok(hours().every((h) => h.endsWith(":00")));
  p.e("timeline-rail").clientWidth = 560;
  s.timing.sendAt = at + 5 * 86400;
  s.timing.estimatedResetAt = s.timing.sendAt + 18000;
  p.run("refresh()");
  await p.respond(s);
  assert.equal(p.e("timeline-break").hidden, false);
  assert.ok(p.e("timeline-ticks").children.length < 80);
  assert.ok(hours().includes("00:00"));
});
test("restore automatic is disabled without a pending manual schedule", async () => {
  const p = setup(),
    s = status();
  await p.respond(s);
  assert.equal(p.e("auto-time").disabled, true);
  s.timing.mode = "manual";
  s.timing.schedule = { status: "pending", sendAt: s.timing.sendAt };
  p.run("refresh()");
  await p.respond(s);
  assert.equal(p.e("auto-time").disabled, false);
  s.timing.mode = "auto";
  s.timing.schedule.status = "cancelled";
  p.run("refresh()");
  await p.respond(s);
  assert.equal(p.e("auto-time").disabled, true);
});
test("slow polling keeps data, countdown and serializes requests", async () => {
  const p = setup();
  await p.respond(status());
  const count = p.e("countdown").textContent;
  p.run("refresh();refresh();refresh();");
  assert.equal(p.requests(), 2);
  assert.equal(p.e("remaining").textContent, "80%");
  p.run('Date.now=()=>Date.parse("2090-10-09T18:09:00+08:00");countdown();');
  assert.notEqual(p.e("countdown").textContent, count);
  const next = status();
  next.current.primary.usedPercent = 30;
  await p.respond(next);
  assert.equal(p.e("remaining").textContent, "70%");
});
test("busy and empty interim snapshots keep complete timing", async () => {
  const p = setup();
  await p.respond(status());
  const send = p.e("send-at").textContent;
  p.run("refresh()");
  await p.respond({ ...status(), busy: true, current: null, timing: { sendAt: null } });
  assert.equal(p.e("remaining").textContent, "80%");
  assert.equal(p.e("send-at").textContent, send);
  assert.equal(p.e("recheck").disabled, true);
});
test("failure preserves values and recovery restores controls", async () => {
  const p = setup();
  await p.respond(status());
  await p.run('fetch=async()=>{throw Error("offline")};refresh();');
  assert.equal(p.e("remaining").textContent, "80%");
  assert.equal(p.e("status").textContent, "等待重连");
  p.c.next = status();
  await p.run("fetch=async()=>({ok:true,json:async()=>next});refresh();");
  assert.equal(p.e("recheck").disabled, false);
});
test("reload restores session display without enabling stale actions", async () => {
  const p = setup();
  await p.respond(status());
  const q = setup(p.storage);
  assert.equal(q.e("remaining").textContent, "80%");
  assert.equal(q.e("recheck").disabled, true);
  await q.respond(status());
});
test("refresh picker disables invalid minutes and converts cross-day time", async () => {
  const p = setup();
  await p.respond(status());
  p.run("draftRefresh=snapshot.timing.minRefreshAt;renderWheels();");
  assert.equal(
    p.run("new Date(draftRefresh * 1000 + 8 * 3600000).toISOString().slice(0, 19)"),
    "2090-10-10T00:10:00",
  );
  assert.equal(p.run("candidates(4).filter(x=>x.disabled).length"), 10);
  p.run("stepWheel(4,-1)");
  assert.equal(p.run("parts(draftRefresh)[4]"), 59);
  p.run("stepWheel(4,1)");
  assert.equal(p.run("parts(draftRefresh)[4]"), 10);
});
test("changing months clamps month-end and handles year rollover", async () => {
  const p = setup();
  await p.respond(status());
  p.run("draftRefresh=stamp([2091,0,31,12,0]);selectPart(1,candidates(1).find(x=>x.value===1));");
  assert.equal(
    p.run("new Date(draftRefresh * 1000 + 8 * 3600000).toISOString().slice(0, 19)"),
    "2091-02-28T12:00:00",
  );
});
test("open draft survives status polling and upper bound disables later values", async () => {
  const p = setup();
  await p.respond(status());
  p.run("draftRefresh=snapshot.timing.minRefreshAt+3600;refreshDialog.open=true;renderWheels();");
  const draft = p.run("draftRefresh");
  p.run("refresh()");
  await p.respond(status());
  assert.equal(p.run("draftRefresh"), draft);
  p.run("draftRefresh=snapshot.timing.maxRefreshAt;renderWheels();");
  assert.ok(p.run("candidates(4).some(x=>x.disabled)"));
});

test("manual date preserves time and rejects invalid or out-of-range dates", async () => {
  const p = setup();
  await p.respond(status());
  p.run("draftRefresh=snapshot.timing.minRefreshAt+3600;syncManualDate();");
  ["2091", "02", "28", "01", "10"].forEach(
    (v, i) => (p.e("manual-" + ["year", "month", "day", "hour", "minute"][i]).value = v),
  );
  p.run("manualDirty=true;applyManualDate();");
  assert.equal(
    p.run("new Date(draftRefresh * 1000 + 8 * 3600000).toISOString().slice(0, 19)"),
    "2091-02-28T01:10:00",
  );
  for (const value of ["2091-02-29", "2091-13-01", "2090-01-01", "2091-02-"]) {
    value.split("-").forEach((v, i) => (p.e("manual-" + ["year", "month", "day"][i]).value = v));
    p.run("manualDirty=true;applyManualDate();renderWheels();");
    assert.equal(p.e("save-time").disabled, true);
    assert.equal(
      p.run("new Date(draftRefresh * 1000 + 8 * 3600000).toISOString().slice(0, 19)"),
      "2091-02-28T01:10:00",
    );
  }
  p.run("stepWheel(4,1);");
  assert.equal(p.e("manual-day").value, "28");
  assert.equal(p.run("manualDirty"), false);
});

test("manual hour and minute synchronize and reject overflow", async () => {
  const p = setup();
  await p.respond(status());
  p.run("draftRefresh=snapshot.timing.minRefreshAt;syncManualDate();");
  p.e("manual-hour").value = "13";
  p.e("manual-minute").value = "45";
  p.run("manualDirty=true;applyManualDate();");
  assert.equal(
    p.run("new Date(draftRefresh * 1000 + 8 * 3600000).toISOString().slice(0, 19)"),
    "2090-10-10T13:45:00",
  );
  for (const [key, value] of [
    ["hour", "24"],
    ["minute", "60"],
  ]) {
    p.run("syncManualDate();");
    p.e("manual-" + key).value = value;
    p.run("manualDirty=true;applyManualDate();");
    assert.equal(p.e("save-time").disabled, true);
  }
});

test("quota recheck stays available while paused and never calls the trigger endpoint", async () => {
  const p = setup();
  const state = { ...status(), paused: true };
  await p.respond(state);
  assert.equal(p.e("recheck").disabled, false);
  const calls = [];
  p.c.calls = calls;
  p.c.next = state;
  await p.run(
    "fetch=async (url,options)=>{calls.push([url,options?.method||'GET']);return {ok:true,json:async()=>options?.method==='POST'?{message:'当前额度已更新'}:next}};recheckQuota();",
  );
  assert.deepEqual(
    calls.filter(([_url, method]) => method === "POST").map(([url]) => url),
    ["/api/check"],
  );
  assert.equal(p.e("recheck").disabled, false);
  await p.run("fetch=async()=>{throw Error('offline')};recheckQuota();");
  assert.equal(p.e("recheck").disabled, true);
});

test("stopped connection without quota still exposes reconnect", async () => {
  const p = setup();
  const s = status();
  s.current = null;
  s.connection = { stopped: true };
  s.nextPoll = null;
  s.timing.sendAt = null;
  s.timing.estimatedResetAt = null;
  await p.respond(s);
  assert.equal(p.e("badge").textContent, "已断开");
  assert.equal(p.e("reconnect").disabled, false);
  assert.equal(p.e("recheck").disabled, true);
  assert.equal(p.e("countdown").textContent, "已停止，等待重新连接");
});
test("reconnect uses its own endpoint", async () => {
  const p = setup();
  await p.respond(status());
  const calls = [];
  p.c.calls = calls;
  p.c.next = status();
  await p.run(
    "fetch=async(url,options)=>{calls.push(url);return {ok:true,json:async()=>options?.method==='POST'?{message:'正在重新连接'}:next}};action('reconnect');",
  );
  assert.equal(calls[0], "/api/reconnect");
});

test("attempt counter includes initial try in five-attempt limit", async () => {
  const p = setup();
  await p.respond({ ...status(), connection: { failures: 4 } });
  assert.equal(p.e("status").textContent, "等待第 5/5 次尝试");
});

test("network cooldown displays automatic recovery and retains schedule", async () => {
  const p = setup();
  const s = {
    ...status(),
    linked: false,
    connection: { stopped: false, failures: 5, recoveryAt: 12345 },
  };
  await p.respond(s);
  assert.equal(p.e("status").textContent, "等待自动重连");
  assert.equal(p.e("badge").textContent, "等待重连");
  assert.equal(p.e("countdown").textContent, "等待自动重连，计划保留");
  assert.notEqual(p.e("send-at").textContent, "—");
  assert.equal(p.e("reconnect").disabled, false);
  p.run("refresh()");
  await p.respond({ ...status(), linked: true });
  assert.equal(p.e("badge").textContent, "后台运行");
  assert.match(p.e("countdown").textContent, /倒计时/);
});

test("expired session refreshes token and retries same draft once", async () => {
  const p = setup();
  await p.respond(status());
  const calls = [];
  p.c.calls = calls;
  p.c.next = status();
  await p.run(`let posts=0;fetch=async(url,options)=>{
 calls.push({url,body:options?.body,token:options?.headers?.['X-Quota-Token']});
 if(url==='/api/session')return {ok:true,json:async()=>({token:'new-token'})};
 if(options?.method==='POST'){posts++;return posts===1?{ok:false,status:403,json:async()=>({code:'stale_session'})}:{ok:true,json:async()=>({message:'已保存时间'})};}
 return {ok:true,json:async()=>next};};action('schedule','refresh-error',{refreshAt:12345});`);
  const posts = calls.filter((c) => c.url === "/api/schedule");
  assert.equal(posts.length, 2);
  assert.equal(posts[0].body, posts[1].body);
  assert.equal(posts[1].token, "new-token");
  assert.equal(p.e("refresh-error").textContent, "已保存时间");
});
test("origin rejection is not retried", async () => {
  const p = setup();
  await p.respond(status());
  const calls = [];
  p.c.calls = calls;
  p.c.next = status();
  await p.run(
    `fetch=async(url,options)=>{calls.push(url);return options?.method==='POST'?{ok:false,status:403,json:async()=>({error:'请求来源校验失败'})}:{ok:true,json:async()=>next}};action('schedule');`,
  );
  assert.equal(calls.filter((u) => u === "/api/schedule").length, 1);
  assert.ok(!calls.includes("/api/session"));
});

test("sending status updates live quota while showing connected state", async () => {
  const p = setup();
  await p.respond(status());
  p.run("refresh()");
  const s = { ...status(), linked: true, busy: true, phase: "sending" };
  s.current.primary.usedPercent = 40;
  await p.respond(s);
  assert.equal(p.e("remaining").textContent, "60%");
  assert.equal(p.e("badge").textContent, "后台运行");
  assert.equal(p.e("status").textContent, "正在发送小额请求");
  assert.equal(p.e("reconnect").disabled, true);
  assert.equal(p.e("pause").disabled, false);
});

test("pending schedule cannot be resubmitted or reenabled by polling", async () => {
  const p = setup();
  await p.respond(status());
  p.run(
    "draftRefresh=snapshot.timing.minRefreshAt;refreshDialog.open=true;globalThis.firstAction=action('schedule','refresh-error',{refreshAt:draftRefresh});",
  );
  assert.equal(p.e("save-time").disabled, true);
  await p.run("action('schedule','refresh-error',{refreshAt:draftRefresh})");
  assert.equal(p.requests(), 2);
  p.c.next = status();
  p.run("renderStatus(next)");
  assert.equal(p.e("save-time").disabled, true);
  // Complete the POST, then the follow-up status poll.
  await p.respond({ message: "saved" });
  await new Promise((resolve) => setImmediate(resolve));
  await p.respond(status());
  await p.run("firstAction");
  assert.equal(p.e("save-time").disabled, false);
});

test("queued timing remains visible across stale polls and rolls back on rejection", async () => {
  const p = setup(),
    s = status(),
    target = s.timing.minRefreshAt + 3600;
  await p.respond(s);
  p.c.target = target;
  p.run("globalThis.edit=action('schedule','schedule-feedback',{refreshAt:target})");
  const currentText = p.run("clockTime(target-18000)"),
    priorText = p.run("clockTime(snapshot.timing.sendAt)");
  assert.equal(p.e("send-at").textContent, currentText);
  p.c.next = s;
  p.run("renderStatus(next)");
  assert.equal(p.e("send-at").textContent, currentText);
  await p.respond({ queued: true, operationId: "edit-one" });
  await new Promise((resolve) => setImmediate(resolve));
  await p.respond({ ...s, scheduleQueue: { pendingIds: ["edit-one"] } });
  await p.run("edit");
  assert.equal(p.e("send-at").textContent, currentText);
  p.run("refresh()");
  await p.respond({
    ...s,
    scheduleQueue: {
      pendingIds: [],
      last: { id: "edit-one", status: "failed", error: "时间已失效" },
    },
  });
  assert.equal(p.e("send-at").textContent, priorText);
  assert.equal(p.e("schedule-feedback").textContent, "时间已失效");
});

test("error banner waits five minutes and recovery resets its timer across reloads", async () => {
  const storage = {},
    p = setup(storage),
    s = status();
  const start = Date.now();
  let now = start;
  p.c.Date.now = () => now;
  s.delayErrorBanner = true;
  s.connection = { error: "额度检测失败" };
  await p.respond(s);
  assert.equal(p.e("delay-error-banner").checked, true);
  assert.equal(p.e("error-banner").hidden, true);
  now = start + 299999;
  p.run("paintErrorBanner()");
  assert.equal(p.e("error-banner").hidden, true);
  p.run("clearTimeout(bannerTimer)");
  const reopened = setup(storage);
  reopened.c.Date.now = () => now;
  await reopened.respond(s);
  now = start + 300000;
  reopened.run("paintErrorBanner()");
  assert.equal(reopened.e("error-banner").textContent, s.connection.error);
  reopened.run("refresh()");
  await reopened.respond({ ...s, connection: {} });
  assert.equal(reopened.e("error-banner").hidden, true);
  reopened.run("refresh()");
  await reopened.respond(s);
  assert.equal(reopened.e("error-banner").hidden, true);
  reopened.run("refresh()");
  await reopened.respond({ ...s, delayErrorBanner: false });
  assert.equal(reopened.e("error-banner").textContent, s.connection.error);
});

test("invalid status disables stale controls without erasing data", async () => {
  const p = setup();
  await p.respond(status());
  p.run("refresh()");
  await p.respond({ service: "unexpected" });
  assert.equal(p.e("remaining").textContent, "80%");
  assert.equal(p.e("reconnect").disabled, true);
  assert.equal(p.e("pause").disabled, true);
});

test("rejected replacement token is never retried a third time", async () => {
  const p = setup();
  await p.respond(status());
  p.c.next = status();
  await p.run(
    "globalThis.postCount=0;fetch=async(url,options)=>{if(url==='/api/session')return {ok:true,json:async()=>({token:'another'})};if(options?.method==='POST'){postCount++;return {ok:false,status:403,json:async()=>({code:'stale_session',error:'expired'})};}return {ok:true,json:async()=>next};};action('schedule');",
  );
  assert.equal(p.run("postCount"), 2);
});

test("operation toasts expire and old timers cannot erase a replacement", async () => {
  const p = setup();
  await p.respond(status());
  p.run(
    "globalThis.feedbackClock=new Map();globalThis.timerId=0;setTimeout=(f,ms)=>{feedbackClock.set(++timerId,{f,ms});return timerId;};clearTimeout=id=>feedbackClock.delete(id);",
  );
  p.run("showFeedback('toast','正在重新连接',true)");
  assert.equal(p.e("toast").textContent, "正在重新连接");
  assert.equal(p.run("[...feedbackClock.values()][0].ms"), 3500);
  p.run("showFeedback('toast','检测失败',false)");
  assert.equal(p.run("feedbackClock.size"), 1);
  assert.equal(p.run("[...feedbackClock.values()][0].ms"), 7000);
  p.run("[...feedbackClock.values()][0].f()");
  assert.equal(p.e("toast").textContent, "");
  p.run("showFeedback('refresh-error','请选择有效时间')");
  assert.equal(p.e("refresh-error").textContent, "请选择有效时间");
  assert.equal(p.run("feedbackTimers.size"), 0);
});

test("persistent activity shows schedule changes and connection events alongside trigger records", async () => {
  const p = setup(),
    s = status(),
    at = s.current.checkedAt;
  s.attempts = [{ started: at, status: "completed", detail: { evidence: "周期已核验" } }];
  s.events = [{ time: at, kind: "check", detail: { primary: s.current.primary } }];
  s.activity = [
    {
      time: at,
      kind: "schedule",
      detail: {
        action: "update",
        previous: { sendAt: at + 1800 },
        sendAt: at + 3600,
        refreshAt: at + 21600,
      },
    },
    {
      time: at - 1,
      kind: "schedule",
      detail: { action: "clear", previous: { sendAt: at + 1800 } },
    },
    { time: at - 2, kind: "control", detail: { action: "check" } },
    {
      time: at - 3,
      kind: "control",
      detail: { action: "autostart/enable", result: { error: "无法写入设置" } },
    },
    {
      time: at - 4,
      kind: "connection_failure",
      detail: { error: "读取超时", failures: 1, nextAt: at + 10 },
    },
    { time: at - 5, kind: "connection_recovered", detail: { durationSeconds: 12 } },
  ];
  await p.respond(s);
  const rows = p.e("activity").children.map((row) => row.children.map((cell) => cell.textContent));
  assert.equal(rows.length, 6);
  assert.equal(rows[0][1], "修改定时请求");
  assert.match(rows[0][2], /原发送时间：.*\n发送时间：.*\n预计刷新：/);
  assert.ok(rows[0][2].includes(p.run(`time(${at + 21600})`)));
  assert.equal(rows[1][1], "取消定时请求，恢复自动");
  assert.match(rows[1][2], /原发送时间/);
  assert.equal(rows[2][1], "重新检测");
  assert.match(rows[3][2], /操作失败：无法写入设置/);
  assert.match(rows[4][2], /错误：读取超时\n失败次数：1\n下次尝试：/);
  assert.equal(rows[5][1], "连接已恢复");
  assert.equal(rows[5][2], "耗时：12 秒");
  assert.equal(p.e("history"), undefined);
  assert.equal(p.e("logs"), undefined);
});

test("activity reads old schedule records and excludes routine checks", async () => {
  const p = setup(),
    s = status(),
    at = s.current.checkedAt;
  s.events = [
    { time: at, kind: "check", detail: {} },
    { time: at - 1, kind: "schedule", detail: null },
    { time: at - 2, kind: "schedule", detail: { sendAt: at + 3600 } },
  ];
  await p.respond(s);
  const rows = p.e("activity").children.map((row) => row.children.map((cell) => cell.textContent));
  assert.equal(rows.length, 2);
  assert.equal(rows[0][1], "取消定时请求，恢复自动");
  assert.equal(rows[1][1], "设置定时请求");
  assert.match(rows[1][2], /发送时间：.*\n预计刷新：/);
});

test("quota rings show live values, clamp percentages and handle missing weekly data", async () => {
  const p = setup(),
    s = status();
  s.current.secondary = { usedPercent: 68, windowDurationMins: 10080 };
  await p.respond(s);
  assert.equal(p.e("weekly").textContent, "32%");
  assert.equal(p.e("weekly-ring").attributes.style, "--progress:32");
  assert.equal(p.e("weekly-copy").textContent, "预计更新待检测");
  s.current.weeklyResetAt = s.current.primary.resetsAt;
  p.run("refresh()");
  await p.respond(s);
  assert.equal(
    p.e("weekly-copy").textContent,
    "更新：" + p.run('time(snapshot.current.weeklyResetAt).split(" ")[0]'),
  );
  assert.equal(
    p.e("weekly-copy").attributes["data-tooltip"],
    "预计更新：" + p.run("time(snapshot.current.weeklyResetAt)"),
  );
  p.run("renderQuota('weekly',null)");
  assert.equal(p.e("weekly").textContent, "—");
  assert.equal(p.e("weekly-ring").attributes.style, "--progress:0");
  p.run("renderQuota('remaining',{usedPercent:150})");
  assert.equal(p.e("remaining").textContent, "0%");
  assert.equal(p.e("remaining-copy").textContent, "额度已用尽");
});

test("weekly update label switches from date to Beijing clock below 24 hours", async () => {
  const p = setup();
  await p.respond(status());
  const now = Date.parse("2026-10-23T23:30:00+08:00") / 1000;
  p.c.labelNow = now;
  for (const offset of [7 * 86400, 86401, 86400, 86399, 3600, 1, 0, -1]) {
    p.c.labelAt = now + offset;
    assert.equal(
      p.run("weeklyResetText(labelAt,labelNow)"),
      p.run(offset >= 86400 ? 'time(labelAt).split(" ")[0]' : "clockTime(labelAt)"),
    );
  }
  assert.equal(p.run("weeklyResetText(labelNow+3600,labelNow)"), "00:30:00");
  p.run('renderQuota("weekly",{usedPercent:20},Date.now()/1000+3600)');
  assert.match(p.e("weekly-copy").textContent, /^更新：\d{2}:\d{2}:\d{2}$/);
  p.run('renderQuota("weekly",{usedPercent:20},null)');
  assert.equal(p.e("weekly-copy").textContent, "预计更新待检测");
  assert.equal(p.e("weekly-copy").attributes["data-tooltip"], "");
  p.run('renderQuota("weekly",null,labelAt)');
  assert.equal(p.e("weekly-copy").textContent, "未返回额度");
  assert.equal(p.e("weekly-copy").attributes["data-tooltip"], "");
});

test("schedule auto recovery notice appears once and ignores stale notices", async () => {
  const p = setup(),
    s = status();
  s.scheduleNotice = {
    id: "plan-one",
    time: Date.now() / 1000,
    message: "定时计划已失效，已恢复自动",
  };
  await p.respond(s);
  assert.equal(p.e("toast").textContent, s.scheduleNotice.message);
  p.run("document.getElementById('toast').textContent='other operation';refresh()");
  await p.respond(s);
  assert.equal(p.e("toast").textContent, "other operation");
  const reopened = setup(p.storage);
  await reopened.respond(s);
  assert.notEqual(reopened.e("toast")?.textContent, s.scheduleNotice.message);
  s.scheduleNotice = { ...s.scheduleNotice, id: "old-plan", time: Date.now() / 1000 - 121 };
  p.run("refresh()");
  await p.respond(s);
  assert.equal(p.e("toast").textContent, "other operation");
});

test("only statistics height absorbs available viewport space, including below the old cutoff", async () => {
  const p = setup();
  await p.respond(status());
  p.run(`window={innerHeight:600,innerWidth:1280,scrollY:100};
   getComputedStyle=()=>({getPropertyValue:()=> '20'});
   document.getElementById('quota-chart-panel').style={};
   document.getElementById('quota-chart-panel').getBoundingClientRect=()=>({top:352});
   fitChartCard();`);
  assert.equal(p.e("quota-chart-panel").style.height, "128px");
  p.run(
    'window.innerWidth=1000;window.innerHeight=1080;document.getElementById("quota-chart-panel").getBoundingClientRect=()=>({top:707});fitChartCard()',
  );
  assert.equal(p.e("quota-chart-panel").style.height, "253px");
  assert.equal(p.e("timeline-reset-at").textContent, "19:09:00");
});

test("error banners shift the statistics card without reducing its height", async () => {
  const p = setup();
  await p.respond(status());
  p.run(`window={innerHeight:1080,scrollY:0};
   getComputedStyle=()=>({getPropertyValue:key=>key==='margin-bottom'?'0':'20'});
   document.getElementById('quota-chart-panel').style={};
   document.getElementById('quota-chart-panel').getBoundingClientRect=()=>({top:500});
   fitChartCard();`);
  assert.equal(p.e("quota-chart-panel").style.height, "560px");
  for (const height of [56, 200, 600]) {
    p.run(`document.getElementById('error-banner').hidden=false;
    document.getElementById('error-banner').getBoundingClientRect=()=>({height:${height}});
    document.getElementById('quota-chart-panel').getBoundingClientRect=()=>({top:${500 + height + 20}});
    fitChartCard();`);
    assert.equal(p.e("quota-chart-panel").style.height, "560px");
  }
  p.run("window.innerHeight=900;fitChartCard()");
  assert.equal(p.e("quota-chart-panel").style.height, "380px");
  p.run(`document.getElementById('error-banner').hidden=true;
   document.getElementById('quota-chart-panel').getBoundingClientRect=()=>({top:500});fitChartCard()`);
  assert.equal(p.e("quota-chart-panel").style.height, "380px");
});

test("software information renders the current backend installation path as text", async () => {
  const p = setup(),
    s = status();
  s.installationPath = "E:\\源码 & <目录>\\quota-starter";
  await p.respond(s);
  assert.equal(p.e("installation-path").textContent, s.installationPath);
  p.run("refresh()");
  await p.respond(status());
  assert.equal(p.e("installation-path").textContent, "—");
});

test("disconnected quota labels never claim requests can currently be sent", async () => {
  const p = setup(),
    s = status();
  s.linked = false;
  await p.respond(s);
  assert.equal(p.e("remaining-copy").textContent, "连接中断，显示上次额度");
  s.linked = true;
  p.run("refresh()");
  await p.respond(s);
  assert.equal(p.e("remaining-copy").textContent, "可正常发送请求");
  p.run("showOffline()");
  assert.equal(p.e("remaining-copy").textContent, "连接中断，显示上次额度");
});

test("seven-day chart restores the legacy quota selection and draws an hour at a time", async () => {
  const p = setup(
    {},
    { "quota-starter:chart-preferences:v1": '{"window":"1440","quota":"secondaryRemaining"}' },
  );
  const s = status(),
    end = Math.floor(Date.now() / 60000) * 60;
  s.quotaHistory = Array.from({ length: 10081 }, (_, i) => ({
    minute: end - (10080 - i) * 60,
    secondaryRemaining: 80,
  }));
  await p.respond(s);
  assert.equal(p.e("chart-quota").value, "secondaryRemaining");
  const labels = p
    .e("quota-chart-svg")
    .children.filter((n) => /^\d{2}\/\d{2}$/.test(n.textContent));
  assert.ok(labels.length >= 6 && labels.length <= 9);
  assert.ok(p.e("quota-chart-svg").children.length < 200);
  assert.equal(
    p.e("quota-chart-svg").children.filter((n) => n.attributes.class === "chart-hit").length,
    1,
  );
  p.c.rows = [
    { minute: 60, secondaryRemaining: 95 },
    { minute: 120, secondaryRemaining: 92 },
    { minute: 3660, secondaryRemaining: 80 },
    { minute: 10860, secondaryRemaining: 75 },
  ];
  const points = JSON.parse(p.run("JSON.stringify(chartData(rows,0,14400,'secondaryRemaining'))"));
  assert.deepEqual(
    points.map(({ at, value, delta }) => [at, value, delta]),
    [
      [3600, 92, null],
      [7200, 80, -12],
      [14400, 75, null],
    ],
  );
});

test("planning anchors to the quota reset and splits the axis at the current time", async () => {
  const p = setup(),
    s = status(),
    now = Date.parse("2026-11-05T00:09:00+08:00") / 1000,
    reset = now + 3600,
    start = reset - 18000;
  p.c.Date.now = () => now * 1000;
  s.current.primary.resetsAt = reset;
  s.quotaHistory = [
    { minute: start - 60, primaryRemaining: 20 },
    { minute: start + 60, primaryRemaining: 93 },
    { minute: now + 60, primaryRemaining: 45 },
  ];
  await p.respond(s);
  p.e("chart-mode").value = "plan";
  p.run("renderChart()");
  const svg = p.e("quota-chart-svg"),
    pace = svg.children.find((n) => n.attributes.class === "chart-pace").attributes;
  const elapsed = svg.children.find((n) => n.attributes.class === "chart-axis-line").attributes;
  const future = svg.children.find(
    (n) => n.attributes.class === "chart-axis-line chart-axis-future",
  ).attributes;
  assert.equal(pace.x1, elapsed.x1);
  assert.equal(pace.x2, future.x2);
  assert.equal(pace.y1, 12);
  assert.equal(pace.y2, future.y2);
  assert.equal(elapsed.x2, future.x1);
  assert.equal((elapsed.x2 - pace.x1) / (pace.x2 - pace.x1), 0.8);
  assert.match(svg.attributes["aria-label"], /已记录 1 分钟/);
  const timeLabels = () =>
    svg.children.filter((n) => /^\d{2}[/:]\d{2}/.test(n.textContent)).map((n) => n.textContent);
  assert.deepEqual(timeLabels(), ["20:09", "21:09", "22:09", "23:09", "00:09", "01:09"]);
  p.c.Date.now = () => (now + 6 * 3600) * 1000;
  s.current.primary.resetsAt = reset + 6 * 3600;
  p.run("renderChart()");
  assert.deepEqual(timeLabels(), ["02:09", "03:09", "04:09", "05:09", "06:09", "07:09"]);
});

test("weekly planning shows eight date-only ticks anchored to the exact reset time", async () => {
  const p = setup(),
    s = status(),
    now = Date.parse("2026-11-08T12:00:00+08:00");
  p.c.Date.now = () => now;
  s.current.weeklyResetAt = Date.parse("2026-11-11T00:09:17+08:00") / 1000;
  s.current.secondary = { usedPercent: 30, resetsAt: s.current.weeklyResetAt + 3600 };
  await p.respond(s);
  p.e("chart-quota").value = "secondaryRemaining";
  p.e("chart-mode").value = "plan";
  p.run("changeChartPreferences()");
  const svg = p.e("quota-chart-svg");
  const labels = svg.children.filter((n) => /^\d{2}\/\d{2}/.test(n.textContent));
  assert.deepEqual(
    labels.map((n) => n.textContent),
    Array.from({ length: 8 }, (_, i) => `11/${String(i + 4).padStart(2, "0")}`),
  );
  const xs = labels.map((n) => n.attributes.x);
  assert.ok(xs.every((x, i) => Math.abs(x - xs[0] - (i * (xs[7] - xs[0])) / 7) < 0.001));
  const elapsed = svg.children.find((n) => n.attributes.class === "chart-axis-line").attributes;
  assert.ok(
    Math.abs(
      (elapsed.x2 - xs[0]) / (xs[7] - xs[0]) -
        (now / 1000 - (s.current.weeklyResetAt - 7 * 86400)) / (7 * 86400),
    ) < 0.000001,
  );
  assert.equal(p.requests(), 1);
});

test("switching to planning queues one read-only check when the selected reset is missing or expired", async () => {
  for (const [quota, expired] of [
    ["secondaryRemaining", false],
    ["primaryRemaining", true],
  ]) {
    const p = setup(),
      s = status();
    if (expired) s.current.primary.resetsAt = Math.floor(Date.now() / 1000) - 60;
    s.busy = true;
    await p.respond(s);
    const posts = [];
    p.c.posts = posts;
    p.c.next = { ...s, busy: false };
    p.run(
      "fetch=async (url,options)=>{if(options?.method==='POST')posts.push(url);return {ok:true,json:async()=>options?.method==='POST'?{message:'正在检测额度'}:next}}",
    );
    p.e("chart-quota").value = quota;
    p.e("chart-mode").value = "plan";
    await p.run("changeChartPreferences()");
    assert.deepEqual(posts, []);
    await p.run("refresh()");
    await p.run("refresh()");
    assert.deepEqual(posts, ["/api/check"]);
    assert.equal(p.e("chart-empty").textContent, "暂无额度周期");
    p.e("chart-mode").value = "history";
    await p.run("changeChartPreferences()");
    assert.deepEqual(posts, ["/api/check"]);
  }
});

test("external script binds the existing controls and setting values", async () => {
  const p = setup();
  await p.respond(status());
  const calls = [];
  p.c.calls = calls;
  p.run(
    'action = async (...args) => calls.push(args); recheckQuota = async () => calls.push(["check"]);',
  );
  // The recheck listener captures the original function; inspect its binding separately.
  assert.equal(typeof p.e("recheck").events.click, "function");
  await p.e("auto-time").events.click();
  await p.e("reconnect").events.click();
  await p.e("pause").events.click();
  p.run("paused = true");
  await p.e("pause").events.click();
  await p.e("open-logs").events.click();
  await p.e("open-installation").events.click();
  p.run(
    'setAutostart = async value => calls.push(["autostart", value]); setPollWhilePaused = async value => calls.push(["poll", value]); setDelayErrorBanner = async value => calls.push(["delay", value]);',
  );
  await p.e("autostart").events.change({ currentTarget: { checked: false } });
  await p.e("poll-while-paused").events.change({ currentTarget: { checked: true } });
  await p.e("delay-error-banner").events.change({ currentTarget: { checked: false } });
  assert.deepEqual(JSON.parse(JSON.stringify(calls)), [
    ["schedule/clear", "schedule-feedback"],
    ["reconnect"],
    ["pause"],
    ["resume"],
    ["logs/open"],
    ["installation/open"],
    ["autostart", false],
    ["poll", true],
    ["delay", false],
  ]);
});

test("remaining quota warns below ten percent and keeps exhausted state", async () => {
  const p = setup();
  await p.respond(status());
  for (const [used, text] of [
    [90, "可正常发送请求"],
    [91, "额度即将耗尽"],
    [100, "额度已用尽"],
  ]) {
    p.c.used = used;
    p.run('renderQuota("remaining", {usedPercent:used})');
    assert.equal(p.e("remaining-copy").textContent, text);
  }
});
test("completed request lists only verified refreshed quota windows", async () => {
  const p = setup();
  await p.respond(status());
  p.c.record = {
    kind: "trigger",
    detail: {
      status: "completed",
      before: { primary: { resetsAt: 10 }, secondary: { resetsAt: 20 } },
      after: { primary: { resetsAt: 30 }, secondary: { resetsAt: 40 } },
    },
  };
  assert.match(p.run("activityText(record)[1]"), /^已完成；五小时额度已刷新；周额度已刷新/);
  assert.equal(
    p.run("activityText(record)[0]"),
    "已发送小额请求，五小时额度已刷新，周额度已刷新。",
  );
  p.c.record.detail.after = null;
  assert.doesNotMatch(p.run("activityText(record)[1]"), /额度已刷新/);
});
test("completed request marks restored quota even when reset time stays unchanged", async () => {
  const p = setup();
  await p.respond(status());
  for (const [primary, secondary, expected] of [
    [0, 47, "已完成；五小时额度已刷新"],
    [15, 0, "已完成；周额度已刷新"],
    [0, 0, "已完成；五小时额度已刷新；周额度已刷新"],
    [15, 47, "已完成"],
    [null, null, "已完成"],
  ]) {
    p.c.record = {
      kind: "trigger",
      detail: {
        status: "completed",
        before: {
          primary: { usedPercent: primary, resetsAt: 100 },
          secondary: { usedPercent: secondary, resetsAt: 200 },
        },
        after: {
          primary: { usedPercent: primary, resetsAt: 103 },
          secondary: { usedPercent: secondary, resetsAt: 200 },
        },
        evidence: "刷新时间未变",
      },
    };
    assert.equal(p.run("activityText(record)[1]"), expected + "\n刷新时间未变");
    p.c.record.detail.status = "unknown";
    assert.doesNotMatch(p.run("activityText(record)[1]"), /额度已刷新/);
  }
});

test("title responds only at its two click thresholds", async () => {
  const p = setup();
  await p.respond(status());
  const click = p.e("app-title").events.click;
  for (let i = 0; i < 10; i++) click();
  assert.equal(p.e("title-bubble").textContent, "你点我也没用啊");
  for (let i = 0; i < 10; i++) click();
  assert.equal(p.e("title-bubble").textContent, "连点100次有惊喜哦");
  p.e("title-bubble").hidden = true;
  for (let i = 0; i < 1000; i++) click();
  assert.equal(p.e("title-bubble").hidden, true);
  p.run("clearTimeout(titleBubbleTimer)");
});

test("planning sample and endpoint tooltips show reference minus remaining at the sample time", async () => {
  for (const weekly of [false, true]) {
    for (const [ratio, value, expected] of [
      [0.2, 60, "+20"],
      [0.4, 80, "-20"],
      [0.2, 80, "0"],
      [0.201, 80, "-0.1"],
    ]) {
      const p = setup(),
        s = status(),
        duration = weekly ? 604800 : 18000;
      const start = 1796000000,
        sampledAt = start + duration * ratio;
      s.current.weeklyResetAt = start + duration;
      p.c.Date.now = () => (sampledAt + 30) * 1000;
      s.current[weekly ? "secondary" : "primary"] = {
        usedPercent: 100 - value,
        resetsAt: start + duration,
      };
      s.quotaHistory = [
        {
          minute: Math.floor(sampledAt / 60) * 60,
          checkedAt: sampledAt,
          [weekly ? "secondaryRemaining" : "primaryRemaining"]: value,
        },
      ];
      await p.respond(s);
      p.e("chart-mode").value = "plan";
      p.e("chart-quota").value = weekly ? "secondaryRemaining" : "primaryRemaining";
      p.run("globalThis.window={innerWidth:1200,innerHeight:900}; fitChartCard = () => {};");
      const svg = p.e("quota-chart-svg"),
        tip = p.e("chart-tooltip");
      svg.getBoundingClientRect = () => ({ left: 0, top: 0, width: 960, height: 180 });
      tip.getBoundingClientRect = () => ({ width: 200, height: 60 });
      tip.style = {};
      p.run("renderChart()");
      const sample = svg.children.find((n) => n.attributes.class === "chart-hit");
      sample.events.focus();
      assert.equal(p.e("tooltip-statistics").textContent, `剩余：${value}% (${expected}%)`);
      const endpoint = svg.children.find((n) => n.attributes.class === "chart-hit chart-end-hit");
      endpoint.events.focus();
      assert.equal(p.e("tooltip-statistics").textContent, `剩余：${value}% (${expected}%)`);
      svg.children.find((n) => n.attributes.class === "chart-hit chart-start-hit").events.focus();
      assert.equal(p.e("tooltip-statistics").textContent, "剩余：100% (0%)");
      p.e("chart-mode").value = "history";
      p.run("renderChart()");
      svg.children.find((n) => n.attributes.class === "chart-hit").events.focus();
      assert.equal(p.e("tooltip-statistics").textContent, `剩余：${value}%`);
    }
  }
});

test("tooltip speed uses at most one decimal and spaced units", () => {
  const p = setup();
  p.run('$("chart-tooltip"); $("chart-quota"); $("tooltip-speed");');
  const tip = p.e("chart-tooltip");
  tip.style = {};
  tip.getBoundingClientRect = () => ({ width: 200, height: 60 });
  p.run("globalThis.window={innerWidth:1200,innerHeight:900};");
  p.e("chart-quota").value = "primaryRemaining";
  p.run("showChartTooltip(0, '', 10, 10, -0.02074)");
  assert.equal(p.e("tooltip-speed").textContent, "速度：1.2% / min");
  p.e("chart-quota").value = "secondaryRemaining";
  p.run("showChartTooltip(0, '', 10, 10, -0.0005)");
  assert.equal(p.e("tooltip-speed").textContent, "速度：1.8% / h");
  p.run("showChartTooltip(0, '', 10, 10, null)");
  assert.equal(p.e("tooltip-speed").textContent, "速度：—");
});

test("sample hover uses Euclidean screen distance across steep drops and SVG scaling", async () => {
  for (const weekly of [false, true]) {
    for (const planning of [false, true]) {
      for (const [scaleX, scaleY] of [
        [1, 1],
        [0.5, 2],
      ]) {
        const p = setup(),
          s = status(),
          now = 1800000000;
        const key = weekly ? "secondaryRemaining" : "primaryRemaining";
        const interval = weekly ? 3600 : 60,
          duration = weekly ? 604800 : 18000;
        p.c.Date.now = () => now * 1000;
        s.current.primary.resetsAt = now + 3600;
        s.current.secondary = { usedPercent: 0, resetsAt: now + 3600 };
        s.current.weeklyResetAt = now + 3600;
        s.quotaHistory = [2, 1].map((offset, i) => ({
          minute: now - interval * offset,
          checkedAt: now - interval * offset,
          [key]: i * 100,
        }));
        await p.respond(s);
        p.e("chart-quota").value = key;
        p.e("chart-mode").value = planning ? "plan" : "history";
        p.run("globalThis.window={innerWidth:1200,innerHeight:900}; fitChartCard=()=>{};");
        const svg = p.e("quota-chart-svg"),
          tip = p.e("chart-tooltip");
        svg.getBoundingClientRect = () => ({
          left: 100,
          top: 50,
          width: 960 * scaleX,
          height: 180 * scaleY,
        });
        tip.getBoundingClientRect = () => ({ width: 200, height: 60 });
        tip.style = {};
        p.run("renderChart()");
        const end = planning ? now + 3600 : now;
        const screen = (point) => ({
          clientX: 100 + (42 + ((point.at - end + duration) / duration) * 902) * scaleX,
          clientY: 50 + (155 - (point.value / 100) * 143) * scaleY,
        });
        const hit = svg.children.find((n) => n.attributes.class === "chart-hit");
        const zero = screen({ at: now - interval * 2, value: 0 }),
          full = screen({ at: now - interval, value: 100 });
        hit.events.pointermove(zero);
        assert.equal(tip.hidden, false);
        hit.events.pointermove({ clientX: zero.clientX, clientY: zero.clientY - 70 });
        assert.equal(tip.hidden, true);
        hit.events.pointermove({ clientX: zero.clientX + 5, clientY: zero.clientY + 5 });
        assert.equal(tip.hidden, false);
        hit.events.pointermove({ clientX: zero.clientX + 6, clientY: zero.clientY + 6 });
        assert.equal(tip.hidden, true);
        if (!weekly) {
          hit.events.pointermove({ clientX: zero.clientX, clientY: full.clientY });
          assert.equal(tip.hidden, false);
          assert.match(p.e("tooltip-statistics").textContent, /剩余：100%/);
        }
      }
    }
  }
});

test("overlapping estimates never rise before a real reading or reset", () => {
  for (const key of ["primaryRemaining", "secondaryRemaining"]) {
    const step = key === "primaryRemaining" ? 60 : 3600;
    for (const planning of [false, true]) {
      for (const end of [65, 68, 100]) {
        const history = [
          { minute: step, [key]: 68 },
          { minute: 5 * step, [key]: end },
        ];
        const fills = [
          {
            key,
            planning,
            start: step,
            end: 5 * step,
            points: [
              [2 * step, 66.5],
              [3 * step, 68],
              [4 * step, 63],
            ],
          },
        ];
        const points = charts.chartData(history, 0, 6 * step, key, planning, fills);
        assert.equal(points.at(-1).value, end);
        assert.deepEqual(
          points.slice(1, -1).map((p) => p.value),
          end === 65 ? [66.5, 66.5, 65] : [68, 68, 68],
        );
        assert.ok(points.filter((p) => p.synthetic).every((p) => p.delta <= 0));
      }
    }
  }
});

test("gap corners preserve both slopes between samples in either direction", () => {
  for (const key of ["primaryRemaining", "secondaryRemaining"]) {
    const step = key === "primaryRemaining" ? 60 : 3600;
    for (const planning of [false, true]) {
      for (const values of [
        [80, 80, 65, 55],
        [45, 35, 20, 20],
      ]) {
        const history = [1, 2, 5, 6].map((i, n) => ({ minute: i * step, [key]: values[n] }));
        const fills = [
          {
            key,
            planning,
            start: step * 2,
            end: step * 5,
            points: [
              [3 * step, 70],
              [4 * step, 70],
            ],
          },
        ];
        const points = charts.chartData(history, 0, 7 * step, key, planning, fills);
        const flat = values[0] === values[1] ? values[0] : values[3];
        assert.equal(points.find((p) => p.at === 3.5 * step).value, flat);
        assert.deepEqual(
          points.filter((p) => !p.synthetic).map((p) => p.value),
          values,
        );
        assert.equal(
          points.find((p) => p.at === 3 * step).value,
          values[0] === flat ? flat : (values[1] + values[2] * 2) / 3,
        );
      }
    }
  }
});

test("weekly charts separate equal reconnect readings from usage later in the hour", () => {
  const key = "secondaryRemaining";
  for (const planning of [false, true]) {
    for (const resume of [1705, 30505]) {
      const history = [
        { minute: 600, checkedAt: 625, [key]: 84 },
        { minute: resume - 25, checkedAt: resume, [key]: 84, weeklyIdle: [625, 625] },
        { minute: resume + 575, checkedAt: resume + 600, [key]: 78 },
      ];
      const points = Array.from({ length: Math.floor(resume / 3600) }, (_, i) => [
        (i + 1) * 3600,
        84,
      ]);
      const fills = [{ key, planning, start: 625, end: resume, points }];
      const chart = charts.chartData(history, 0, 36000, key, planning, fills);
      assert.deepEqual(
        chart.filter((p) => !p.synthetic).map((p) => p.value),
        [84, 84, 78],
      );
      assert.equal(chart.at(-2).at, resume);
      assert.ok(chart.slice(1, -1).every((p) => p.delta === 0));
      assert.equal(chart.at(-1).delta, -6);
      assert.ok(!charts.chartData(history, 0, 36000, key, planning).some((p) => p.at === resume));
    }
  }
});

test("weekly planning stops the initial estimate at the actual first read", () => {
  const key = "secondaryRemaining";
  for (const value of [100, 96]) {
    const history = [
      { minute: 8400, checkedAt: 8448, [key]: value },
      { minute: 9600, checkedAt: 9617, [key]: 87 },
    ];
    const fills = [
      {
        key,
        planning: true,
        start: 1200,
        end: 8448,
        points: [
          [1200, 100],
          [4800, (100 + value) / 2],
          [8400, 100 + ((value - 100) * 7200) / 7248],
        ],
      },
    ];
    const chart = charts.chartData(history, 1200, 11000, key, true, fills, 1200);
    assert.deepEqual(
      chart.filter((p) => !p.synthetic).map((p) => [p.checkedAt, p.value]),
      [
        [8448, value],
        [9617, 87],
      ],
    );
    assert.equal(chart.at(-2).at, 8448);
    assert.equal(chart[1].at, 4800);
    assert.ok(chart.slice(0, -1).every((p) => p.value >= value));
    assert.equal(chart.at(-1).delta, 87 - value);
  }
});

test("weekly charts hold the first full-window read flat from the five-hour reset", () => {
  const key = "secondaryRemaining";
  for (const planning of [false, true]) {
    const history = [
      { minute: 3540, checkedAt: 3550, [key]: 95 },
      { minute: 6300, checkedAt: 6357, [key]: 86 },
      { minute: 16980, checkedAt: 17005, [key]: 84, weeklyIdle: [6357, 8006] },
      { minute: 17940, checkedAt: 17963, [key]: 81 },
      { minute: 21540, checkedAt: 21568, [key]: 81 },
    ];
    const fills = [
      {
        key,
        planning,
        start: 6357,
        end: 17005,
        points: [
          [7200, 85],
          [8006, 84],
          [10800, 84],
          [14400, 84],
        ],
      },
    ];
    const points = charts.chartData(history, 0, 22000, key, planning, fills);
    const flat = points.filter((p) => p.at >= 8006 && p.at <= 17005);
    assert.deepEqual(
      flat.map((p) => [p.at, p.value]),
      [
        [8006, 84],
        [10800, 84],
        [14400, 84],
        [17005, 84],
      ],
    );
    assert.equal(flat.at(-1).synthetic, false);
    assert.ok(flat.slice(1).every((p) => p.delta === 0));
    assert.equal(points.filter((p) => p.delta === null).length, 1);
    assert.deepEqual(
      points.filter((p) => !p.synthetic).map((p) => p.value),
      [95, 86, 84, 81, 81],
    );
    assert.ok(!charts.chartData(history, 0, 22000, key, planning).some((p) => p.at === 8006));
  }
});

test("filled recovery jumps vertically at the deadline before idle time and reuse", () => {
  for (const key of ["primaryRemaining", "secondaryRemaining"]) {
    for (const remaining of [100, 80, 13, 5]) {
      const history = [
        { minute: 60, checkedAt: 87, [key]: 13 },
        { minute: 420, checkedAt: 443, [key]: remaining },
        { minute: 480, checkedAt: 503, [key]: remaining },
      ];
      const fills = [
        {
          key,
          planning: false,
          start: 87,
          end: 443,
          resets: [[87, 173, 443]],
          points: [
            [120, 13],
            [173, 100],
            [240, 100],
            [303, 100],
            [373, (100 + remaining) / 2],
          ],
        },
      ];
      const points = charts.chartData(history, 0, 540, key, false, fills, 303);
      assert.deepEqual(
        points.map((p) => p.value),
        [13, 13, 13, 100, 100, 100, (100 + remaining) / 2, remaining, remaining],
      );
      assert.deepEqual(
        points.filter((p) => p.at === 173).map((p) => p.value),
        [13, 100],
      );
      assert.equal(points.filter((p) => p.delta === null).length, 1);
      assert.match(
        charts.chartPath(
          points,
          (x) => x,
          (y) => y,
        ),
        /L173 13 L173 100/,
      );
      assert.ok(points.every((_, i) => Number.isFinite(charts.chartSlope(points, i) ?? 0)));
      assert.deepEqual(
        points.filter((p) => !p.synthetic).map((p) => p.value),
        [13, remaining, remaining],
      );
    }
  }
});

test("a full read with unknown reset time is the upper bound, not a ramp", () => {
  const key = "primaryRemaining";
  const fills = [
    {
      key,
      planning: false,
      start: 60,
      end: 241,
      resets: [[60, 241, 241]],
      points: [
        [120, 8],
        [180, 8],
        [241, 100],
      ],
    },
  ];
  const points = charts.chartData(
    [
      { minute: 60, [key]: 8 },
      { minute: 240, checkedAt: 241, [key]: 100 },
    ],
    0,
    300,
    key,
    false,
    fills,
  );
  assert.deepEqual(
    points.slice(-2).map((p) => [p.at, p.value, p.synthetic]),
    [
      [241, 8, true],
      [241, 100, false],
    ],
  );
});

test("reset survives a consumed first read in the same bucket without auto-fill", () => {
  for (const key of ["primaryRemaining", "secondaryRemaining"]) {
    for (const planning of [false, true]) {
      const chart = (value) =>
        charts.chartData(
          [{ minute: 3600, checkedAt: 3620, [key]: value }],
          planning ? 3610 : 0,
          3660,
          key,
          planning,
          [],
          3610,
        );
      const points = chart(96);
      assert.deepEqual(
        points.map((p) => p.value),
        [100, 96],
      );
      assert.equal(points[0].at, 3610);
      assert.equal(points[1].delta, -4);
      assert.equal(chart(100).length, 1);
    }
  }
});

test("planning turns outrank the reference line only near the corner", async () => {
  const p = setup(),
    s = status(),
    now = 1800000000;
  p.c.Date.now = () => now * 1000;
  s.current.primary.resetsAt = now + 3600;
  s.quotaHistory = [50, 50, 40].map((primaryRemaining, i) => ({
    minute: now - 5400 + (i - 1) * 60,
    primaryRemaining,
  }));
  await p.respond(s);
  p.e("chart-mode").value = "plan";
  p.run("globalThis.window={innerWidth:1200,innerHeight:900}; fitChartCard=()=>{};");
  const svg = p.e("quota-chart-svg"),
    tip = p.e("chart-tooltip");
  svg.getBoundingClientRect = () => ({ left: 0, top: 0, width: 960, height: 180 });
  tip.getBoundingClientRect = () => ({ width: 200, height: 60 });
  tip.style = {};
  p.run("renderChart()");
  const pace = svg.children.find((n) => n.attributes.class === "chart-pace-hit");
  pace.events.pointermove({ clientX: 493, clientY: 83.5 });
  assert.match(p.e("tooltip-statistics").textContent, /^剩余：50%/);
  pace.events.pointermove({ clientX: 510, clientY: 86 });
  assert.match(p.e("tooltip-statistics").textContent, /平均消耗参考/);
});
