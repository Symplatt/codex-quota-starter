/* Pure chart calculations, shared by the browser and regression tests. */
(() => {
  "use strict";
  function chartData(history, start, end, key, planning = false, fills = []) {
    // A 60-second wait plus detection time can skip a minute bucket.
    const primaryMaxInterval = 90;
    const weekly = key === "secondaryRemaining";
    const samples = new Map();
    let cycleStart;
    for (const point of history) {
      const checkedAt = point.checkedAt ?? point.minute;
      const sampledAt = planning ? checkedAt : point.minute;
      if (sampledAt < start || sampledAt > end || !Number.isFinite(point[key])) continue;
      const bucket = weekly ? Math.ceil(sampledAt / 3600) - 1 : point.minute / 60;
      const at = weekly ? Math.min(end, (bucket + 1) * 3600) : sampledAt;
      samples.set(bucket, { at, sampledAt, bucket, checkedAt, value: point[key] });
    }
    for (const fill of fills) {
      if (fill.key !== key || fill.planning !== planning) continue;
      for (const [sampledAt, value] of fill.points || []) {
        if (sampledAt < start || sampledAt > end) continue;
        const bucket = weekly ? Math.ceil(sampledAt / 3600) - 1 : Math.floor(sampledAt / 60);
        // Keep the cycle origin at its exact timestamp, including when the first
        // real read shares its minute/hour bucket. Real data at the origin wins.
        if (planning && sampledAt === start && value === 100) {
          if (![...samples.values()].some((point) => point.sampledAt === start))
            cycleStart = {
              at: start,
              sampledAt,
              checkedAt: start,
              bucket,
              value,
              synthetic: true,
              linear: true,
            };
          continue;
        }
        if (samples.has(bucket)) continue;
        const at = weekly ? Math.min(end, (bucket + 1) * 3600) : sampledAt;
        samples.set(bucket, {
          at,
          sampledAt,
          checkedAt: sampledAt,
          bucket,
          value,
          synthetic: true,
          linear: true,
        });
      }
    }
    const points = [...samples.values()].sort((a, b) => a.bucket - b.bucket);
    if (cycleStart) points.unshift(cycleStart);
    for (let i = 0; i < points.length; i++) {
      const previous = points[i - 1],
        point = points[i];
      const elapsed = point.checkedAt - previous?.checkedAt;
      const continuous = weekly
        ? previous && point.bucket - previous.bucket === 1
        : elapsed > 0 && elapsed <= primaryMaxInterval;
      if (previous?.synthetic) point.linear = true;
      point.delta = continuous ? point.value - previous.value : null;
    }
    const result = [];
    const ranges = fills.filter((fill) => fill.key === key && fill.planning === planning);
    for (let i = 0; i < points.length; i++) {
      const previous = points[i - 1],
        point = points[i];
      if (
        previous &&
        point.delta === null &&
        ranges.some((fill) => fill.start <= previous.sampledAt && fill.end >= point.sampledAt)
      ) {
        // Synthetic values stay separate from measured samples and form an exact
        // straight line, including both joins, instead of the normal smooth curve.
        const steps = Math.max(2, Math.ceil((point.at - previous.at) / (weekly ? 3600 : 60)));
        for (let step = 1; step < steps; step++) {
          const ratio = step / steps;
          const value = previous.value + (point.value - previous.value) * ratio;
          result.push({
            at: previous.at + (point.at - previous.at) * ratio,
            sampledAt: previous.sampledAt + (point.sampledAt - previous.sampledAt) * ratio,
            value,
            delta: value - result.at(-1).value,
            synthetic: true,
            linear: true,
          });
        }
        point.delta = point.value - result.at(-1).value;
        point.linear = true;
      }
      result.push(point);
    }
    return result;
  }
  function chartScale(plotHeight) {
    return { low: 0, high: 100, step: plotHeight < 200 ? 20 : 10 };
  }
  function chartSlope(points, i) {
    const slope = (a, b) => (b.value - a.value) / (b.at - a.at);

    const a = points[i - 1],
      b = points[i],
      c = points[i + 1];
    const before = a && b.delta !== null && !b.linear ? slope(a, b) : null,
      after = c && c.delta !== null && !c.linear ? slope(b, c) : null;
    if (before === null && after === null) {
      if (a && b.linear && b.delta !== null) return slope(a, b);
      if (c && c.linear && c.delta !== null) return slope(b, c);
      return null;
    }
    if (before === null) return after;
    if (after === null) return before;
    return before * after <= 0 ? 0 : (2 * before * after) / (before + after);
  }
  function chartPath(points, x, y) {
    const commands = [];
    // Monotone Hermite interpolation passes through every measurement. Opposing
    // slopes flatten at the sample, so smoothing cannot invent overshoot or hide drops.
    const tangent = (i) => chartSlope(points, i) ?? 0;
    for (let i = 0; i < points.length; i++) {
      const a = points[i - 1],
        b = points[i],
        bx = x(b.at);
      if (b.delta === null) {
        commands.push(`M${bx} ${y(b.value)}`);
        if (!points[i + 1] || points[i + 1].delta === null) commands.push("l0 0");
        continue;
      }
      if (b.linear) {
        commands.push(`L${bx} ${y(b.value)}`);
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
  const charts = Object.freeze({ chartData, chartScale, chartPath, chartSlope });
  if (typeof module !== "undefined" && module.exports) module.exports = charts;
  else globalThis.QuotaCharts = charts;
})();
