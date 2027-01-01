"""Portable seven-day statistics and explicit, chart-only gap interpolation."""

import json
import math

FORMAT = "quota-starter-statistics"
KEYS = ("primaryRemaining", "secondaryRemaining")
RESET_KEYS = ("primaryResetsAt", "secondaryResetsAt")
WEEK = 7 * 86400
WAIT_MESSAGE = "连接中断超过 3 分钟，重连后 1 小时内仅可手动补全"


def number(value):
    return type(value) in (int, float) and math.isfinite(value)


def gap_points(points, index, step, weekly):
    left, right = points[index : index + 2]
    span = right[1] - left[1]
    count = max(2, math.ceil(span / step))
    stamps = [left[1] + span * i / count for i in range(1, count)]
    if right[2] >= left[2]:
        # A higher read is evidence of a refresh, not gradual replenishment.
        return [[at, left[2]] for at in stamps]
    if index and index + 2 < len(points):
        before, after = points[index - 1], points[index + 2]
        if connected(before, left, weekly) and connected(right, after, weekly):
            flat_left = before[2] == left[2]
            if flat_left != (right[2] == after[2]):
                a, b = (right, after) if flat_left else (before, left)
                flat = left[2] if flat_left else right[2]
                slope = (b[2] - a[2]) / (b[1] - a[1])
                cross = a[1] + (flat - a[2]) / slope
                if left[1] < cross < right[1]:
                    return [
                        [
                            at,
                            flat
                            if (at <= cross if flat_left else at >= cross)
                            else a[2] + (at - a[1]) * slope,
                        ]
                        for at in stamps
                    ]
    return [[at, left[2] + (right[2] - left[2]) * i / count] for i, at in enumerate(stamps, 1)]


def connected(left, right, weekly):
    return right[0] == left[0] + 1 if weekly else 0 < right[3] - left[3] <= 90


def weekly_idle_start(left, right):
    """Find the start of an estimated plateau ending at a full primary read."""
    start, end = left["checkedAt"], right["checkedAt"]
    if (
        end - start <= 90
        or right["primaryRemaining"] != 100
        or left["secondaryRemaining"] is None
        or right["secondaryRemaining"] is None
        or right["secondaryRemaining"] > left["secondaryRemaining"]
    ):
        return None
    # Full weekly windows can report a moving deadline on every check.
    if left["secondaryRemaining"] == right["secondaryRemaining"] == 100:
        return start
    old, new = left.get("secondaryResetsAt"), right.get("secondaryResetsAt")
    if (old and old <= end) or (new and (new <= end or start < new - WEEK <= end)):
        return None
    if old and new and abs(new - old) > 5:
        return None
    # Equal weekly readings need no assumption about how many primary
    # windows elapsed. A drop can only be dated with a single known reset.
    if left["secondaryRemaining"] == right["secondaryRemaining"]:
        return start
    reset = left.get("primaryResetsAt")
    if left["primaryRemaining"] < 100 and reset and start < reset < end < reset + 5 * 3600:
        return reset
    return None


def weekly_idle_gap(left, right, idle, planning):
    start, end = left["checkedAt"], right["checkedAt"]
    before, after = left[KEYS[1]], right[KEYS[1]]
    stamps = set(range((int(start) // 3600 + 1) * 3600, math.ceil(end), 3600))
    if idle > start:
        stamps.add(idle)
    return dict(
        key=KEYS[1],
        planning=planning,
        start=start,
        end=end,
        points=[
            [
                at,
                after if at >= idle else before + (after - before) * (at - start) / (idle - start),
            ]
            for at in sorted(stamps)
        ],
    )


def reset_gap(left, right, key, step, duration, current_end):
    """Locate recovery separately from the new window's first usage."""
    start, end = left["checkedAt"], right["checkedAt"]
    if end - start <= 90 or left[key] == right[key] == 100:
        return None
    field = RESET_KEYS[KEYS.index(key)]
    old_end = left.get(field)
    new_end = right.get(field) or current_end
    origin = new_end - duration if number(new_end) else None
    # Idle full windows can advance on every poll. Their moving origin is
    # not evidence for the time at which the previous window expired.
    active = origin if right[key] < 100 and origin and start < origin <= end else None
    if left[key] < 100 and old_end and start < old_end <= end:
        reset = old_end
    elif active and (not old_end or abs(new_end - old_end) > 5):
        reset = active
    elif right[key] == 100:
        # Without a reliable deadline the first full read is only an upper bound.
        reset = end
    else:
        return None
    usage = max(reset, active or reset)
    stamps = {reset, usage}
    stamps.update(range(math.ceil(start / step) * step, math.ceil(end), step))
    points = []
    for at in sorted(stamps):
        if at <= start or at > end or at == end and at != reset:
            continue
        if at < reset:
            value = left[key]
        elif at <= usage:
            value = 100
        else:
            value = 100 + (right[key] - 100) * (at - usage) / (end - usage)
        points.append([at, value])
    return dict(
        key=key,
        planning=False,
        start=start,
        end=end,
        points=points,
        resets=[[start, reset, end]],
    )


class Statistics:
    def __init__(self, store):
        self.store = store

    def account(self, db):
        row = db.execute("SELECT value FROM state WHERE key='current'").fetchone()
        current = json.loads(row[0]) if row else None
        if not current or not current.get("account"):
            raise ValueError("尚未检测到账户，无法操作额度统计")
        return current["account"]

    def fills(self):
        with self.store.connect() as db:
            try:
                account = self.account(db)
            except ValueError:
                return []
            return self._fills(db, account, self.store.clock())

    def _fills(self, db, account, now):
        rows = db.execute(
            "SELECT quota,planning,start,end FROM quota_chart_fills "
            "WHERE account=? AND end>? AND start<=? ORDER BY start,end",
            (account, math.floor(now / 60) * 60 - WEEK, now),
        )
        ranges = [
            {
                "key": r[0],
                "planning": bool(r[1]),
                "start": max(r[2], math.floor(now / 60) * 60 - WEEK),
                "end": r[3],
            }
            for r in rows
        ]

        for fill in ranges:
            points = db.execute(
                "SELECT stamp,value FROM quota_fill_points WHERE account=? AND quota=? "
                "AND planning=? AND stamp BETWEEN ? AND ? ORDER BY stamp",
                (account, fill["key"], fill["planning"], fill["start"], fill["end"]),
            ).fetchall()
            if points:
                fill["points"] = [list(row) for row in points]
            if not fill["planning"]:
                resets = db.execute(
                    "SELECT start,stamp,end FROM quota_reset_fills WHERE account=? AND quota=? "
                    "AND start>=? AND end<=? ORDER BY start",
                    (account, fill["key"], fill["start"], fill["end"]),
                ).fetchall()
                # A clipboard conflict may have kept a different value at
                # the same timestamp. Never promote that value to a reset.
                if resets:
                    full = {at for at, value in points if value == 100}
                    confirmed = [list(row) for row in resets if row[1] in full]
                    if confirmed:
                        fill["resets"] = confirmed
        return ranges

    def export(self, *, include_fills=True):
        now = self.store.clock()
        with self.store.connect() as db:
            db.execute("BEGIN")
            account = self.account(db)
            rows = db.execute(
                "SELECT minute,checked,primary_used,secondary_used,primary_end,secondary_end "
                "FROM quota_samples LEFT JOIN quota_sample_resets USING(account,minute) "
                "WHERE account=? AND minute>=? AND minute<=? ORDER BY minute",
                (account, math.floor(now / 60) * 60 - WEEK, now),
            )
            samples = [
                {
                    "minute": r[0],
                    "checkedAt": r[1],
                    "primaryRemaining": 100 - r[2],
                    "secondaryRemaining": None if r[3] is None else 100 - r[3],
                    **{
                        key: value
                        for key, value in zip(RESET_KEYS, r[4:], strict=True)
                        if value is not None
                    },
                }
                for r in rows
            ]
            return dict(
                format=FORMAT,
                schemaVersion=1,
                account=account,
                exportedAt=now,
                samples=samples,
                fills=self._fills(db, account, now) if include_fills else [],
            )

    def fill_all(self, account, *, automatic=False):
        if automatic:
            with self.store.connect() as db:
                if self.store.auto_fill_blocked(db):
                    return {"message": WAIT_MESSAGE}
        data = self.export(include_fills=False)
        current = self.store.get("current") or {}
        if not account or account != current.get("account") or account != data["account"]:
            raise ValueError("额度统计账户已变化")
        now = data["exportedAt"]
        fills = []
        for key in KEYS:
            weekly = key == KEYS[1]
            step = 3600 if weekly else 60
            duration = WEEK if weekly else 5 * 3600
            cycle_end = (
                current.get("weeklyResetAt")
                if weekly and current.get("secondary")
                else None
                if weekly
                else (current.get("primary") or {}).get("resetsAt")
            )
            for planning in (False, True):
                end = math.floor(now / 60) * 60
                if planning:
                    end = cycle_end
                    if not number(end) or end <= now:
                        continue
                start = end - duration
                buckets = {}
                timed_gaps = {}
                idle_edges = {}
                first_at, first_value = start, 100
                previous = None
                prior_read = None
                for sample in data["samples"]:
                    stamp = sample["checkedAt" if planning else "minute"]
                    # Find the first full read before hourly aggregation replaces
                    # it with a later read that may already include new usage.
                    if weekly and prior_read and prior_read["checkedAt"] >= start:
                        idle = weekly_idle_start(prior_read, sample)
                        if idle:
                            idle_edges[prior_read["checkedAt"]] = prior_read
                            timed_gaps[prior_read["checkedAt"]] = weekly_idle_gap(
                                prior_read, sample, idle, planning
                            )
                    prior_read = sample
                    if not planning and sample[key] is not None:
                        if previous and stamp >= start:
                            gap = reset_gap(previous, sample, key, step, duration, cycle_end)
                            if (
                                gap
                                and gap["end"] - gap["start"] <= WEEK
                                and gap["resets"][0][1] >= start
                            ):
                                timed_gaps[previous["checkedAt"]] = gap
                        previous = sample
                    if start <= stamp <= min(end, now) and sample[key] is not None:
                        # A reconnect can be the first read of a new week,
                        # with no previous reading inside the planning window.
                        if planning and not buckets:
                            first_at, first_value = stamp, sample[key]
                        bucket = math.ceil(stamp / step) - 1 if weekly else sample["minute"] // step
                        buckets[bucket] = (bucket, stamp, sample[key], sample["checkedAt"])
                # A short gap can start and end in the first hour. Keep its
                # left boundary so the planning origin and prior gap stop there.
                points = list(buckets.values())
                if idle_edges:
                    for at, sample in idle_edges.items():
                        stamp = at if planning else sample["minute"]
                        bucket = math.ceil(stamp / step) - 1
                        if bucket in buckets and buckets[bucket][3] != at:
                            points.append((bucket, stamp, sample[key], at))
                    points.sort(key=lambda point: point[3])
                fills.extend(timed_gaps.values())
                resumed = {gap["end"] for gap in timed_gaps.values()}
                if planning and start < now and (not points or first_at > start):
                    # The cycle starts full. Persist that assumed point separately
                    # from measured samples and interpolate only up to a real read.
                    count = max(1, math.ceil((first_at - start) / step))
                    fills.append(
                        dict(
                            key=key,
                            planning=True,
                            start=start,
                            end=first_at if points else min(now, start + 1),
                            points=[
                                [
                                    start + i * step,
                                    100 + (first_value - 100) * i * step / (first_at - start)
                                    if points
                                    else 100,
                                ]
                                for i in range(count)
                            ],
                        )
                    )
                if not points:
                    continue
                first = points[0]
                leading = not planning and not any(at < first[1] for at in timed_gaps)
                for index, right in enumerate(points[1:]):
                    left = points[index]
                    # Equal endpoints across a missing interval are filled flat
                    # below, so that gap must not discard the leading plateau.
                    leading = leading and right[2] == first[2]
                    if leading and first[1] > start and right[1] - first[1] > 1800:
                        # Use a fixed grid so a rolling window does not add new
                        # estimates for the same buckets on every poll.
                        origin = (
                            math.ceil(start / step) * step if weekly and not planning else start
                        )
                        estimates = [
                            [origin + i * step, first[2]]
                            for i in range(max(0, math.ceil((first[1] - origin) / step)))
                        ]
                        fills.append(
                            dict(
                                key=key,
                                planning=planning,
                                start=start,
                                end=first[1],
                                points=estimates,
                            )
                        )
                        leading = False
                    if not connected(left, right, weekly) and left[3] not in timed_gaps:
                        # A recovery segment ends at the exact check, not at
                        # its minute. The next grid must not overwrite its tail.
                        begin = left[3] if left[3] in resumed else left[1]
                        estimates = [
                            p for p in gap_points(points, index, step, weekly) if p[0] > begin
                        ]
                        fills.append(
                            dict(
                                key=key,
                                planning=planning,
                                start=begin,
                                end=right[1],
                                points=estimates,
                            )
                        )
        if not fills:
            return {"message": "四张图表均无可补全的缺失区域"}
        return self.apply(
            {"account": account, "fills": fills},
            fill_only=True,
            generated=True,
            automatic=automatic,
        )

    def validate_fills(self, fills, now):
        if not isinstance(fills, list) or len(fills) > 20162:
            raise ValueError("补全数据格式或数量无效")
        total = 0
        for fill in fills:
            if (
                not isinstance(fill, dict)
                or fill.get("key") not in KEYS
                or type(fill.get("planning")) is not bool
                or not number(fill.get("start"))
                or not number(fill.get("end"))
                or not 0 <= fill["start"] < fill["end"] <= now
                or fill["end"] - fill["start"] > WEEK
            ):
                raise ValueError("补全区间无效")
            points = fill.get("points", [])
            if not isinstance(points, list):
                raise ValueError("补全点格式无效")
            resets = fill.get("resets", [])
            if not isinstance(resets, list) or (resets and fill["planning"]):
                raise ValueError("补全刷新记录无效")
            total += len(points) + len(resets)
            if total > 50000:
                raise ValueError("补全点数量过多")
            for point in points:
                if (
                    not isinstance(point, list)
                    or len(point) != 2
                    or not all(number(v) for v in point)
                    or not fill["start"] <= point[0] <= fill["end"]
                    or not 0 <= point[1] <= 100
                ):
                    raise ValueError("补全点时间或额度无效")
            full = {at for at, value in points if value == 100}
            for entry in resets:
                if (
                    not isinstance(entry, list)
                    or len(entry) != 3
                    or not all(number(v) for v in entry)
                    or not fill["start"] <= entry[0] < entry[1] <= entry[2] <= fill["end"]
                    or entry[1] not in full
                ):
                    raise ValueError("补全刷新时间无效")

    def write_fill(self, db, account, fill, cutoff, *, preserve_existing=False, generated=False):
        key, planning = fill["key"], fill["planning"]
        start, end = fill["start"], fill["end"]
        removed = 0
        resets = {a: (t, b) for a, t, b in fill.get("resets", []) if a >= cutoff}
        if not planning and generated:
            previous = db.execute(
                "SELECT start FROM quota_reset_fills WHERE account=? AND quota=? AND start>=? AND start<?",
                (account, key, start, end),
            ).fetchall()
            removed += db.executemany(
                "DELETE FROM quota_reset_fills WHERE account=? AND quota=? AND start=?",
                ((account, key, a) for (a,) in previous if a not in resets),
            ).rowcount
        markers = db.executemany(
            "INSERT INTO quota_reset_fills VALUES (?,?,?,?,?) ON CONFLICT(account,quota,start) "
            + (
                "DO NOTHING"
                if preserve_existing
                else "DO UPDATE SET stamp=excluded.stamp,end=excluded.end "
                "WHERE stamp IS NOT excluded.stamp OR end IS NOT excluded.end"
            ),
            ((account, key, a, t, b) for a, (t, b) in resets.items()),
        ).rowcount
        if generated:
            # The last reading of an hourly bucket moves as new data arrives.
            # Replace this gap's grid, without touching adjacent gaps or imports.
            stamps = {at for at, _ in fill["points"]}
            old = db.execute(
                "SELECT stamp FROM quota_fill_points WHERE account=? AND quota=? "
                "AND planning=? AND stamp BETWEEN ? AND ?",
                (account, key, planning, start, end),
            ).fetchall()
            removed += db.executemany(
                "DELETE FROM quota_fill_points WHERE account=? AND quota=? AND planning=? AND stamp=?",
                (
                    (account, key, planning, at)
                    for (at,) in old
                    if at not in stamps and (planning or at != start)
                ),
            ).rowcount
        # Check coverage and point changes inside the same write transaction,
        # including when an automatic fill races with a manual fill.
        overlaps = db.execute(
            "SELECT start,end FROM quota_chart_fills WHERE account=? AND quota=? "
            "AND planning=? AND start<=? AND end>=?",
            (account, key, planning, end, start),
        ).fetchall()
        extended = not any(left <= start and right >= end for left, right in overlaps)
        if extended:
            # Coalesce overlapping ranges to bound the ledger.
            start = min([start, *(left for left, _ in overlaps)])
            end = max([end, *(right for _, right in overlaps)])
            db.execute(
                "DELETE FROM quota_chart_fills WHERE account=? AND quota=? "
                "AND planning=? AND start<=? AND end>=?",
                (account, key, planning, end, start),
            )
            db.execute(
                "INSERT INTO quota_chart_fills VALUES (?,?,?,?,?)",
                (account, key, planning, start, end),
            )
        changed = db.executemany(
            "INSERT INTO quota_fill_points VALUES (?,?,?,?,?) "
            + (
                "ON CONFLICT(account,quota,planning,stamp) DO NOTHING"
                if preserve_existing
                else "ON CONFLICT(account,quota,planning,stamp) DO UPDATE SET value=excluded.value "
                "WHERE value IS NOT excluded.value"
            ),
            (
                (account, key, planning, at, value)
                for at, value in fill.get("points", [])
                if at >= cutoff
            ),
        ).rowcount
        return extended or changed > 0 or removed > 0 or markers > 0

    def apply(self, body, *, fill_only=False, generated=False, automatic=False):
        now = self.store.clock()
        cutoff = math.floor(now / 60) * 60 - WEEK
        if not isinstance(body, dict):
            raise ValueError("统计数据格式无效")
        if not fill_only and (body.get("format") != FORMAT or body.get("schemaVersion") != 1):
            raise ValueError("请导入本软件导出的额度统计数据")
        policy = body.get("conflictPolicy")
        if policy not in (None, "existing", "incoming"):
            raise ValueError("请选择有效的冲突处理方式")
        fills = body.get("fills", [])
        self.validate_fills(fills, now)
        fills = [fill for fill in fills if fill["end"] > cutoff]
        samples = body.get("samples", []) if not fill_only else []
        if not isinstance(samples, list) or len(samples) > 10081:
            raise ValueError("统计采样格式或数量无效")
        valid = {}
        for point in samples:
            if not isinstance(point, dict):
                raise ValueError("统计采样格式无效")
            minute, checked = point.get("minute"), point.get("checkedAt")
            primary, secondary = (point.get(key) for key in KEYS)
            ends = tuple(point.get(key) for key in RESET_KEYS)
            if (
                not number(minute)
                or minute < 0
                or minute % 60 != 0
                or not number(checked)
                or not minute <= checked < minute + 60
                or checked > now
                or not number(primary)
                or not 0 <= primary <= 100
                or secondary is not None
                and (not number(secondary) or not 0 <= secondary <= 100)
                or any(v is not None and (not number(v) or v <= 0) for v in ends)
                or secondary is None
                and ends[1] is not None
            ):
                raise ValueError("统计采样的时间或额度无效")
            if minute >= cutoff:
                valid[minute] = (
                    minute,
                    checked,
                    100 - primary,
                    None if secondary is None else 100 - secondary,
                    *ends,
                )
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            if automatic and self.store.auto_fill_blocked(db):
                return {"message": WAIT_MESSAGE}
            account = self.account(db)
            if body.get("account") != account:
                raise ValueError("统计数据不属于当前账户，请切换到对应账户后导入")
            conflicts = 0
            saved_resets = []
            if not fill_only:
                for point in valid.values():
                    old = db.execute(
                        "SELECT checked,primary_used,secondary_used,primary_end,secondary_end "
                        "FROM quota_samples LEFT JOIN quota_sample_resets USING(account,minute) "
                        "WHERE account=? AND minute=?",
                        (account, point[0]),
                    ).fetchone()
                    if not old or policy != "existing":
                        # Older exports omit deadlines. An identical reading
                        # can keep its local evidence, a changed one cannot.
                        ends = point[4:]
                        if old and old[:3] == point[1:4]:
                            ends = tuple(
                                b if b is not None else a
                                for a, b in zip(old[3:], ends, strict=True)
                            )
                        saved_resets.append((account, point[0], *ends))
                    conflicts += bool(
                        old
                        and (
                            old[:3] != point[1:4]
                            or any(
                                a is not None and b is not None and a != b
                                for a, b in zip(old[3:], point[4:], strict=True)
                            )
                        )
                    )
                for fill in fills:
                    for a, t, b in fill.get("resets", []):
                        old = db.execute(
                            "SELECT stamp,end FROM quota_reset_fills WHERE account=? AND quota=? AND start=?",
                            (account, fill["key"], a),
                        ).fetchone()
                        conflicts += bool(old and tuple(old) != (t, b))
                    for at, value in fill.get("points", []):
                        old = db.execute(
                            "SELECT value FROM quota_fill_points WHERE account=? AND quota=? "
                            "AND planning=? AND stamp=?",
                            (account, fill["key"], fill["planning"], at),
                        ).fetchone()
                        conflicts += bool(old and old[0] != value)
                if conflicts and policy is None:
                    return {"conflicts": conflicts, "message": "存在数据冲突，尚未导入"}
            db.executemany(
                "INSERT OR REPLACE INTO quota_sample_resets VALUES (?,?,?,?)",
                saved_resets,
            )
            db.executemany(
                "INSERT INTO quota_samples VALUES (?,?,?,?,?) ON CONFLICT(account,minute) "
                + (
                    "DO NOTHING"
                    if policy == "existing"
                    else "DO UPDATE SET checked=excluded.checked,primary_used=excluded.primary_used,"
                    "secondary_used=excluded.secondary_used"
                ),
                ((account, *point[:4]) for point in valid.values()),
            )
            db.execute("DELETE FROM quota_fill_points WHERE stamp<?", (cutoff,))
            db.execute("DELETE FROM quota_reset_fills WHERE start<?", (cutoff,))
            db.execute("DELETE FROM quota_chart_fills WHERE end<?", (now - WEEK - 60,))
            changed = sum(
                self.write_fill(
                    db,
                    account,
                    fill,
                    cutoff,
                    preserve_existing=policy == "existing",
                    generated=generated,
                )
                for fill in fills
            )
            if fill_only and not changed:
                return {"message": "没有需要新增或更新的补全数据"}
            message = (
                f"已补全 {changed} 段缺失区域"
                if fill_only
                else f"已导入 {len(valid)} 条采样及 {len(fills)} 段补全数据"
            )
            db.execute(
                "INSERT INTO events(time,kind,detail) VALUES (?,?,?)",
                (
                    now,
                    "control",
                    json.dumps(
                        {
                            "action": "statistics/fill" if fill_only else "statistics/import",
                            "message": message,
                        },
                        ensure_ascii=False,
                    ),
                ),
            )
        return {"message": message}
