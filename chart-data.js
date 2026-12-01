/* Pure chart calculations, shared by the browser and regression tests. */
(() => {
  "use strict";
  function chartData(history, start, end, key, planning = false) {
    // A 60-second wait plus detection time can skip a minute bucket.
    const primaryMaxInterval = 90;
    const weekly = key === "secondaryRemaining";
    const samples = new Map();
    for (const point of history) {
      const checkedAt = point.checkedAt ?? point.minute;
      const sampledAt = planning ? checkedAt : point.minute;
      if (sampledAt < start || sampledAt > end || !Number.isFinite(point[key])) continue;
      const bucket = weekly ? Math.ceil(sampledAt / 3600) - 1 : point.minute / 60;
      const at = weekly ? Math.min(end, (bucket + 1) * 3600) : sampledAt;
      samples.set(bucket, { at, sampledAt, bucket, checkedAt, value: point[key] });
    }
    const points = [...samples.values()];
    for (let i = 0; i < points.length; i++) {
      const previous = points[i - 1],
        point = points[i];
      const elapsed = point.checkedAt - previous?.checkedAt;
      const continuous = weekly
        ? previous && point.bucket - previous.bucket === 1
        : elapsed > 0 && elapsed <= primaryMaxInterval;
      point.delta = continuous ? point.value - previous.value : null;
    }
    return points;
  }
  function chartScale(plotHeight) {
    return { low: 0, high: 100, step: plotHeight < 200 ? 20 : 10 };
  }
  function chartPath(points, x, y) {
    const commands = [];
    // Monotone Hermite interpolation passes through every measurement. Opposing
    // slopes flatten at the sample, so smoothing cannot invent overshoot or hide drops.
    const slope = (a, b) => (b.value - a.value) / (b.at - a.at);
    const tangent = (i) => {
      const a = points[i - 1],
        b = points[i],
        c = points[i + 1];
      const before = a && b.delta !== null ? slope(a, b) : null,
        after = c && c.delta !== null ? slope(b, c) : null;
      if (before === null) return after || 0;
      if (after === null) return before;
      return before * after <= 0 ? 0 : (2 * before * after) / (before + after);
    };
    for (let i = 0; i < points.length; i++) {
      const a = points[i - 1],
        b = points[i],
        bx = x(b.at);
      if (b.delta === null) {
        commands.push(`M${bx} ${y(b.value)}`);
        if (!points[i + 1] || points[i + 1].delta === null) commands.push("l0 0");
        continue;
      }
      const h = (b.at - a.at) / 3,
        ax = x(a.at);
      commands.push(
        `C${ax + (bx - ax) / 3} ${y(a.value + tangent(i - 1) * h)},${bx - (bx - ax) / 3} ${y(b.value - tangent(i) * h)},${bx} ${y(b.value)}`,
      );
    }
    return commands.join(" ");
  }
  const charts = Object.freeze({ chartData, chartScale, chartPath });
  if (typeof module !== "undefined" && module.exports) module.exports = charts;
  else globalThis.QuotaCharts = charts;
})();
