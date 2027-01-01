/* Pure chart calculations, shared by the browser and regression tests. */
(() => {
  "use strict";
  // Keep reset and reconnect boundaries even within one hourly bucket.
  function timedSegments(history, ranges, key, start, end, weekly) {
    const segments = [];
    const idleGaps = weekly ? history.filter((p) => p.weeklyIdle) : [];
    for (const range of ranges) {
      const intervals = [...(range.resets || [])];
      for (const p of idleGaps) {
        const [from, idle] = p.weeklyIdle;
        if (
          from >= start &&
          range.start <= from &&
          range.end >= p.checkedAt &&
          (idle === from || range.points?.some(([at, value]) => at === idle && value === p[key]))
        )
          intervals.push([from, idle, p.checkedAt, true]);
      }
      for (const [checked, stamp, to, idle] of intervals) {
        const from = Math.floor(checked / 60) * 60;
        if (from > end || to < start) continue;
        const reads = history.filter(
          (p) => p.minute >= from && p.minute <= to && Number.isFinite(p[key]),
        );
        const left = reads.find((p) => p.minute === from),
          right = reads.at(-1);
        const leftAt = left?.checkedAt ?? from;
        // Imported measurements inside an older estimate take precedence.
        if (
          !right ||
          Math.floor(to / 60) !== right.minute / 60 ||
          reads.length !== (left ? 2 : 1) ||
          (left && (leftAt > stamp || (!idle && leftAt === stamp))) ||
          (right.checkedAt ?? right.minute) < stamp
        )
          continue;
        const points = [];
        const shared = segments.some((s) => s.to === checked);
        const add = (at, value, synthetic, reset = false) => {
          if (at < start || at > end) return;
          points.push({
            at,
            sampledAt: at,
            checkedAt: at,
            value,
            bucket: weekly ? Math.ceil(at / 3600) - 1 : Math.floor(at / 60),
            synthetic,
            reset,
            linear: true,
            joined: points.length > 0 || shared,
          });
        };
        if (left && !shared) add(leftAt, left[key], false);
        const rightAt = Math.min(end, right.checkedAt ?? right.minute);
        for (const [at, value] of range.points || []) {
          if (at <= leftAt || at > rightAt) continue;
          if (!idle && at === stamp && left && left[key] < 100) add(at, left[key], true);
          if (at < rightAt)
            add(at, idle && at >= stamp ? right[key] : value, true, !idle && at === stamp);
        }
        add(rightAt, right[key], false, rightAt === stamp);
        segments.push({ from, to, points });
      }
    }
    return segments;
  }
  function chartData(history, start, end, key, planning = false, fills = [], origin = NaN) {
    // A 60-second wait plus detection time can skip a minute bucket.
    const primaryMaxInterval = 90;
    const weekly = key === "secondaryRemaining";
    const ranges = fills.filter((fill) => fill.key === key && fill.planning === planning);
    const segments = timedSegments(history, ranges, key, start, end, weekly);
    const inSegment = (at) => segments.some(({ from, to }) => at >= from && at <= to);
    const samples = new Map();
    let cycleStart, firstWeekly;
    for (const point of history) {
      const checkedAt = point.checkedAt ?? point.minute;
      const sampledAt = planning ? checkedAt : point.minute;
      if (sampledAt < start || sampledAt > end || !Number.isFinite(point[key])) continue;
      const bucket = weekly ? Math.ceil(sampledAt / 3600) - 1 : point.minute / 60;
      const at = weekly ? Math.min(end, (bucket + 1) * 3600) : sampledAt;
      samples.set(bucket, { at, sampledAt, bucket, checkedAt, value: point[key] });
      if (weekly && planning && !firstWeekly) firstWeekly = samples.get(bucket);
    }
    for (const fill of ranges) {
      for (const [sampledAt, value] of fill.points || []) {
        if (sampledAt < start || sampledAt > end || inSegment(sampledAt)) continue;
        const bucket = weekly ? Math.ceil(sampledAt / 3600) - 1 : Math.floor(sampledAt / 60);
        // Keep the cycle origin at its exact timestamp, including when the first
        // real read shares its minute/hour bucket. Real data at the origin wins.
        if (planning && sampledAt === start && value === 100) {
          if (
            firstWeekly?.sampledAt !== start &&
            ![...samples.values()].some((point) => point.sampledAt === start)
          )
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
        if (samples.has(bucket) || sampledAt === origin) continue;
        // The initial planning grid is anchored to the exact weekly reset.
        const initial = firstWeekly && sampledAt < firstWeekly.sampledAt;
        const at = weekly && !initial ? Math.min(end, (bucket + 1) * 3600) : sampledAt;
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
    const points = [...samples.values()].filter((p) => !inSegment(p.sampledAt));
    // The first reading after the weekly origin bounds the initial estimate.
    // A later measurement from its hour must not move that endpoint.
    if (
      firstWeekly &&
      !inSegment(firstWeekly.sampledAt) &&
      (firstWeekly.sampledAt === start ||
        (cycleStart && ranges.some((r) => r.start <= start && r.end >= firstWeekly.sampledAt)))
    ) {
      firstWeekly.at = firstWeekly.sampledAt;
      firstWeekly.joined = true;
      if (!points.includes(firstWeekly)) points.push(firstWeekly);
    }
    for (const segment of segments) points.push(...segment.points);
    points.sort((a, b) => a.at - b.at);
    if (cycleStart) points.unshift(cycleStart);
    // Keep the reset independent of minute/hour aggregation, even when
    // automatic gap filling is disabled. Never invent a second full read.
    if (origin >= start && origin <= end && !cycleStart && !inSegment(origin)) {
      const next = points.findIndex((p) => !p.synthetic && p.checkedAt >= origin);
      const first = points[next];
      if (first && first.value < 100 && first.checkedAt > origin) {
        if (first.at <= origin) {
          first.at = first.sampledAt = first.checkedAt;
          if (weekly) first.bucket = Math.ceil(first.checkedAt / 3600) - 1;
        }
        let insert = next;
        while (insert && points[insert - 1].checkedAt >= origin) insert--;
        const prior = points[insert - 1];
        if (prior && prior.at >= origin) prior.at = prior.checkedAt;
        points.splice(insert, 0, {
          at: origin,
          sampledAt: origin,
          checkedAt: origin,
          bucket: weekly ? Math.ceil(origin / 3600) - 1 : Math.floor(origin / 60),
          value: 100,
          synthetic: true,
          linear: true,
          reset: true,
        });
      }
    }
    for (let i = 0; i < points.length; i++) {
      const previous = points[i - 1],
        point = points[i];
      const elapsed = point.checkedAt - previous?.checkedAt;
      const continuous = weekly
        ? previous &&
          (point.bucket - previous.bucket === 1 ||
            ((previous.reset || point.reset || previous.joined || point.joined !== undefined) &&
              point.bucket === previous.bucket))
        : elapsed > 0 && elapsed <= primaryMaxInterval;
      if (previous?.synthetic) point.linear = true;
      point.delta = previous && (continuous || point.joined) ? point.value - previous.value : null;
    }
    const result = [];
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
    extendToCorners(result);
    constrainEstimates(result);
    return result;
  }
  // Older exports can contain several grids for one gap. Keep real readings
  // and cycle resets intact, even when they show a higher remaining quota.
  function constrainEstimates(points) {
    let left = -1;
    for (let i = 0; i < points.length; i++) {
      const right = points[i];
      if (right.synthetic && !right.reset && i !== 0) continue;
      if (left >= 0 && i > left + 1) {
        const floor = Math.min(points[left].value, right.value);
        for (let j = left + 1; j <= i; j++) {
          const p = points[j],
            previous = points[j - 1].value;
          if (j < i) p.value = Math.max(floor, Math.min(previous, p.value));
          if (p.delta !== null) p.delta = p.value - previous;
        }
      }
      left = i;
    }
  }
  // Use plotted coordinates here: hourly buckets and the clipped last
  // hour can differ from stored timestamps. Also covers older linear fills.
  function extendToCorners(points) {
    for (let i = 1; i < points.length - 2; i++) {
      const before = points[i - 1],
        left = points[i];
      if (before.synthetic || left.synthetic || left.delta === null || points[i + 1].joined)
        continue;
      let j = i + 1;
      while (points[j]?.synthetic && !points[j].reset) j++;
      const right = points[j],
        after = points[j + 1];
      if (
        j === i + 1 ||
        !after ||
        right.synthetic ||
        right.value >= left.value ||
        after.synthetic ||
        after.delta === null ||
        points.slice(i + 1, j + 1).some((p) => p.delta === null)
      )
        continue;
      const flatLeft = left.value === before.value;
      if (flatLeft === (right.value === after.value)) continue;
      const [a, b] = flatLeft ? [right, after] : [before, left];
      const flat = flatLeft ? left.value : right.value;
      const slope = (b.value - a.value) / (b.at - a.at);
      const cross = a.at + (flat - a.value) / slope;
      if (!(left.at < cross && cross < right.at)) continue;
      let k = i + 1;
      while (points[k].at < cross) k++;
      if (points[k].at !== cross) {
        points.splice(k, 0, {
          at: cross,
          sampledAt: cross,
          value: flat,
          synthetic: true,
          linear: true,
        });
        j++;
      }
      for (let n = i + 1; n <= j; n++) {
        const p = points[n];
        if (n < j)
          p.value = (flatLeft ? p.at <= cross : p.at >= cross)
            ? flat
            : a.value + (p.at - a.at) * slope;
        p.delta = p.value - points[n - 1].value;
        p.linear = true;
      }
      i = j - 1;
    }
  }
  function chartScale(plotHeight) {
    return { low: 0, high: 100, step: plotHeight < 200 ? 20 : 10 };
  }
  function chartSlope(points, i) {
    const slope = (a, b) => (b.at === a.at ? null : (b.value - a.value) / (b.at - a.at));

    const a = points[i - 1],
      b = points[i],
      c = points[i + 1];
    const before = a && b.delta !== null && !b.linear ? slope(a, b) : null,
      after = c && c.delta !== null && !c.linear ? slope(b, c) : null;
    if (before === null && after === null) {
      if (a && b.linear && b.delta !== null && a.at !== b.at) return slope(a, b);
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
