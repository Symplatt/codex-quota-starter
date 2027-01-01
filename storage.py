"""SQLite transactions, quota history and durable monthly event archives."""

import hashlib
import json
import math
import os
import re
import shutil
import sqlite3
import sys
import tempfile
import threading
import time
import uuid
from contextlib import ExitStack, closing, contextmanager
from datetime import datetime
from pathlib import Path

from quota_policy import BEIJING, WINDOW, evidence
from quota_statistics import WEEK, weekly_idle_start


class Store:
    def __init__(self, path, clock=time.time):
        self.path = Path(path)
        self.clock = clock
        self.log_dir = self.path.parent / "logs"
        self.trigger_dir = self.log_dir  # Compatibility alias; one active archive.
        self._archive_lock = threading.Lock()
        self._archive_error = None
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.connect() as db:
            db.executescript("""
                PRAGMA journal_mode=WAL;
                CREATE TABLE IF NOT EXISTS state (key TEXT PRIMARY KEY, value TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS attempts (
                    id INTEGER PRIMARY KEY, account TEXT NOT NULL, cycle TEXT NOT NULL,
                    started REAL NOT NULL, status TEXT NOT NULL, detail TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS claims (
                    account TEXT NOT NULL, cycle TEXT NOT NULL, attempt INTEGER NOT NULL,
                    PRIMARY KEY(account, cycle));
                CREATE TABLE IF NOT EXISTS events (
                    id INTEGER PRIMARY KEY, time REAL NOT NULL, kind TEXT NOT NULL, detail TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS quota_samples (
                    account TEXT NOT NULL, minute INTEGER NOT NULL, checked REAL NOT NULL,
                    primary_used REAL NOT NULL, secondary_used REAL,
                    PRIMARY KEY(account, minute));
                CREATE TABLE IF NOT EXISTS quota_fill_points (
                    account TEXT, quota TEXT, planning INTEGER, stamp REAL, value REAL,
                    PRIMARY KEY(account, quota, planning, stamp));
                CREATE TABLE IF NOT EXISTS quota_chart_fills (
                    account TEXT NOT NULL, quota TEXT NOT NULL, planning INTEGER NOT NULL,
                    start REAL NOT NULL, end REAL NOT NULL,
                    PRIMARY KEY(account, quota, planning, start, end));
                CREATE TABLE IF NOT EXISTS quota_reset_fills (
                    account TEXT NOT NULL, quota TEXT NOT NULL, start REAL NOT NULL,
                    stamp REAL NOT NULL, end REAL NOT NULL,
                    PRIMARY KEY(account, quota, start));
            """)
            db.execute("BEGIN IMMEDIATE")
            if not db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='quota_sample_resets'"
            ).fetchone():
                db.execute("""CREATE TABLE quota_sample_resets (
                    account TEXT NOT NULL, minute INTEGER NOT NULL, primary_end REAL,
                    secondary_end REAL, PRIMARY KEY(account, minute))""")
                self._recover_sample_resets(db)
        self._archive_events()

    def _recover_sample_resets(self, db):
        # Older check events have no account ID. Only match a unique local read
        # with both usage values and a check logged immediately after sampling.
        cutoff = self.clock() - 7 * 86400 - 60
        samples = {}
        for row in db.execute("SELECT * FROM quota_samples WHERE minute>=?", (cutoff,)):
            minute = row["minute"]
            samples[minute] = row if minute not in samples else None
        if not samples:
            return
        matches = {}
        for at, detail in db.execute(
            "SELECT time,detail FROM events WHERE kind='check' AND time>=?", (cutoff,)
        ):
            minute = int(at // 60) * 60
            row = samples.get(minute)
            if row is None or not 0 <= at - row["checked"] <= 1:
                continue
            try:
                check = json.loads(detail)
                primary, secondary = check["primary"], check.get("secondary") or {}
                if (primary["usedPercent"], secondary.get("usedPercent")) != (
                    row["primary_used"],
                    row["secondary_used"],
                ):
                    continue
                ends = primary["resetsAt"], secondary.get("resetsAt")
                if not all(
                    v is None or type(v) in (int, float) and math.isfinite(v) and v > 0
                    for v in ends
                ):
                    continue
            except (ValueError, TypeError, KeyError, AttributeError):
                continue
            matches[minute] = (row["account"], minute, *ends) if minute not in matches else None
        db.executemany(
            "INSERT INTO quota_sample_resets VALUES (?,?,?,?)", filter(None, matches.values())
        )

    @contextmanager
    def connect(self):
        db = sqlite3.connect(self.path, timeout=15)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA synchronous=FULL")
        try:
            with db:
                yield db
            if db.total_changes:
                self._archive_events()
        finally:
            db.close()

    def _archive_events(self):
        # All events, including routine quota reads and model-request evidence,
        # share the same monthly JSONL; SQLite remains the retry source.
        archives = ((self.log_dir, "quota-starter", "logArchiveId"),)
        with self._archive_lock:
            try:
                for folder, *_ in archives:
                    folder.mkdir(parents=True, exist_ok=True)
                with closing(sqlite3.connect(self.path, timeout=15)) as archive_db:
                    today = datetime.fromtimestamp(self.clock(), BEIJING)
                    month_number = today.year * 12 + today.month - 1 - 2
                    year, month = divmod(month_number, 12)
                    cutoff = f"{year:04d}-{month + 1:02d}"
                    retention_month = today.strftime("%Y-%m")
                    retention = archive_db.execute(
                        "SELECT value FROM state WHERE key='logRetentionMonth'"
                    ).fetchone()
                    if not retention or json.loads(retention[0]) != retention_month:
                        # Delete only our exact monthly names. An offline month
                        # boundary is caught at startup; failed deletions retry.
                        for folder, prefix, *_ in archives:
                            for path in folder.glob(prefix + "-*.jsonl"):
                                match = re.fullmatch(
                                    re.escape(prefix) + r"-(\d{4}-(?:0[1-9]|1[0-2]))\.jsonl",
                                    path.name,
                                )
                                if match and match[1] < cutoff:
                                    path.unlink()
                        cutoff_stamp = datetime(year, month + 1, 1, tzinfo=BEIJING).timestamp()
                        archive_db.execute(
                            "DELETE FROM quota_samples WHERE minute < ?", (cutoff_stamp,)
                        )
                        archive_db.execute(
                            "DELETE FROM quota_sample_resets WHERE minute < ?", (cutoff_stamp,)
                        )
                        archive_db.execute(
                            "INSERT OR REPLACE INTO state VALUES ('logRetentionMonth',?)",
                            (json.dumps(retention_month),),
                        )
                        archive_db.commit()
                    for folder, prefix, cursor_key in archives:
                        row = archive_db.execute(
                            "SELECT value FROM state WHERE key=?", (cursor_key,)
                        ).fetchone()
                        last_id = int(json.loads(row[0])) if row else 0
                        while True:
                            rows = archive_db.execute(
                                "SELECT id,time,kind,detail FROM events WHERE id>? ORDER BY id LIMIT 1000",
                                (last_id,),
                            )
                            previous_id = last_id
                            # Keep only one event in memory, even after a long
                            # outage; the checkpoint still commits in batches.
                            with ExitStack() as files:
                                outputs = {}
                                for event_id, stamp, kind, detail in rows:
                                    last_id = event_id
                                    date = datetime.fromtimestamp(stamp, BEIJING)
                                    month = date.strftime("%Y-%m")
                                    # Expired backlog must not recreate deleted files.
                                    if month < cutoff:
                                        continue
                                    if month not in outputs:
                                        outputs[month] = files.enter_context(
                                            (folder / f"{prefix}-{month}.jsonl").open(
                                                "a", encoding="utf-8"
                                            )
                                        )
                                    record = {
                                        "id": event_id,
                                        "time": date.isoformat(),
                                        "kind": kind,
                                        "detail": json.loads(detail),
                                    }
                                    json.dump(record, outputs[month], ensure_ascii=False)
                                    outputs[month].write("\n")
                                for output in outputs.values():
                                    output.flush()
                                    os.fsync(output.fileno())
                            if last_id == previous_id:
                                break
                            archive_db.execute(
                                "INSERT OR REPLACE INTO state VALUES (?,?)",
                                (cursor_key, json.dumps(last_id)),
                            )
                            archive_db.commit()
                # Flush the database backlog/cursor first so merging legacy IDs
                # cannot be followed by re-appending those same database events.
                self._merge_legacy_triggers(cutoff)
                self._archive_error = None
            except (OSError, sqlite3.Error, ValueError) as exc:
                if str(exc) != self._archive_error:
                    print(f"日志归档暂时失败，将在下次写入时重试：{exc}", file=sys.stderr)
                    self._archive_error = str(exc)

    def _merge_legacy_triggers(self, cutoff):
        legacy = self.path.parent / "triggers"
        if not legacy.is_dir():
            return
        for source in legacy.glob("quota-triggers-*.jsonl"):
            match = re.fullmatch(r"quota-triggers-(\d{4}-(?:0[1-9]|1[0-2]))\.jsonl", source.name)
            if not match:
                continue
            if match[1] < cutoff:
                source.unlink()  # Same existing calendar retention policy.
                continue
            target = self.log_dir / f"quota-starter-{match[1]}.jsonl"
            backup_dir = self.path.parent / "legacy-archive-backups"
            backup_dir.mkdir(exist_ok=True)
            with source.open("rb") as original:
                digest = hashlib.file_digest(original, "sha256").hexdigest()
            backup = backup_dir / (source.name + "." + digest[:12] + ".bak")
            if not backup.exists():
                with source.open("rb") as original, backup.open("xb") as output:
                    shutil.copyfileobj(original, output, length=64 * 1024)
                    output.flush()
                    os.fsync(output.fileno())
            with backup.open("rb") as saved:
                if hashlib.file_digest(saved, "sha256").hexdigest() != digest:
                    raise OSError("旧归档备份校验失败，保留原文件：" + source.name)
            # Deduplication and sorting can span an entire month. Use a scratch
            # database on disk instead of retaining both files and every record.
            with tempfile.TemporaryDirectory(prefix="legacy-merge-", dir=self.log_dir) as scratch:
                scratch = Path(scratch)
                with closing(sqlite3.connect(scratch / "merge.sqlite3")) as merged:
                    merged.execute("PRAGMA cache_size=-512")
                    merged.execute("PRAGMA temp_store=FILE")
                    merged.execute(
                        "CREATE TABLE records (key TEXT PRIMARY KEY, stamp TEXT, event_id INTEGER, data TEXT)"
                    )
                    for path in (backup, target):
                        if not path.exists():
                            continue
                        with path.open(encoding="utf-8-sig") as content:
                            for line in content:
                                line = line.rstrip("\r\n")
                                if not line.strip():
                                    continue
                                record = json.loads(line)
                                if not isinstance(record, dict) or not all(
                                    k in record for k in ("time", "kind", "detail")
                                ):
                                    raise ValueError("旧归档格式无效，保留原文件：" + source.name)
                                event_id = record.get("id")
                                key = (
                                    "id:" + str(int(event_id))
                                    if isinstance(event_id, int)
                                    else "raw:" + line
                                )
                                row = merged.execute(
                                    "SELECT data FROM records WHERE key=?", (key,)
                                ).fetchone()
                                previous = json.loads(row[0]) if row else {}
                                if previous and any(
                                    previous.get(k) != record.get(k)
                                    for k in ("time", "kind", "detail")
                                ):
                                    raise ValueError(
                                        "旧归档事件编号冲突，保留原文件：" + source.name
                                    )
                                # General-log fields win after the event content
                                # has been checked; retain legacy-only metadata.
                                record = {**previous, **record}
                                merged.execute(
                                    "INSERT INTO records VALUES (?,?,?,?) ON CONFLICT(key) DO UPDATE SET "
                                    "stamp=excluded.stamp,event_id=excluded.event_id,data=excluded.data",
                                    (
                                        key,
                                        str(record["time"]),
                                        event_id if isinstance(event_id, int) else 0,
                                        json.dumps(record, ensure_ascii=False),
                                    ),
                                )
                    merged.execute("CREATE INDEX merge_order ON records(stamp,event_id)")
                    temporary = scratch / "merged.jsonl"
                    with temporary.open("w", encoding="utf-8") as output:
                        for row in merged.execute(
                            "SELECT data FROM records ORDER BY stamp,event_id"
                        ):
                            output.write(row[0] + "\n")
                        output.flush()
                        os.fsync(output.fileno())
                with source.open("rb") as original:
                    if hashlib.file_digest(original, "sha256").hexdigest() != digest:
                        raise OSError("旧归档已变化，保留原文件并稍后重试：" + source.name)
                temporary.replace(target)
                source.unlink()
        # Keep unrelated user files; only remove the directory when empty.
        if not any(legacy.iterdir()):
            legacy.rmdir()

    def get(self, key, default=None):
        with self.connect() as db:
            row = db.execute("SELECT value FROM state WHERE key=?", (key,)).fetchone()
        return json.loads(row[0]) if row else default

    def get_many(self, defaults: dict) -> dict:
        """Read related settings from one SQLite snapshot without caching writes."""
        values = dict(defaults)
        if not values:
            return values
        placeholders = ",".join("?" for _ in values)
        with self.connect() as db:
            rows = db.execute(
                f"SELECT key,value FROM state WHERE key IN ({placeholders})", tuple(values)
            )
            values.update((row["key"], json.loads(row["value"])) for row in rows)
        return values

    def set(self, key, value):
        with self.connect() as db:
            db.execute(
                "INSERT OR REPLACE INTO state VALUES (?,?)",
                (key, json.dumps(value, ensure_ascii=False)),
            )
            # Retry rounds and manual reconnects reset the connection record.
            # Keep the first failure until a verified quota reading arrives.
            if key == "connection" and value and (value.get("failures") or value.get("stopped")):
                db.execute(
                    "INSERT OR IGNORE INTO state VALUES ('disconnectedAt',?)",
                    (json.dumps(self.clock()),),
                )

    @staticmethod
    def fill_timing(db, now):
        state = {
            key: json.loads(value)
            for key, value in db.execute(
                "SELECT key,value FROM state WHERE key IN ('current','disconnectedAt','autoFillAfter')"
            )
        }
        # A suspended or stopped process may have missed the entire outage.
        last = (state.get("current") or {}).get("checkedAt", now)
        since = state.get("disconnectedAt", last)
        return now - since > 180, state.get("autoFillAfter")

    def auto_fill_blocked(self, db):
        now = self.clock()
        disconnected, due = self.fill_timing(db, now)
        return disconnected or (due is not None and now < due)

    def publish_current(self, current):
        now = current["checkedAt"]
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            disconnected, due = self.fill_timing(db, now)
            if disconnected:
                due = now + 3600
                db.execute(
                    "INSERT OR REPLACE INTO state VALUES ('autoFillAfter',?)", (json.dumps(due),)
                )
            db.execute("DELETE FROM state WHERE key='disconnectedAt'")
            db.execute("INSERT OR REPLACE INTO state VALUES ('current',?)", (json.dumps(current),))
            if due is not None and now >= due:
                db.execute("DELETE FROM state WHERE key='autoFillAfter'")
                return True
        return False

    def apply_install_defaults(self, version):
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                "SELECT value FROM state WHERE key='settingsDefaultsVersion'"
            ).fetchone()
            saved_version = json.dumps(version)
            if row and row[0] == saved_version:
                return
            db.executemany(
                "INSERT OR REPLACE INTO state VALUES (?,?)",
                (
                    ("pollWhilePaused", "true"),
                    ("autoFill", "true"),
                    ("settingsDefaultsVersion", saved_version),
                ),
            )

    def log(self, kind, detail, now=None):
        with self.connect() as db:
            db.execute(
                "INSERT INTO events(time,kind,detail) VALUES (?,?,?)",
                (time.time() if now is None else now, kind, json.dumps(detail, ensure_ascii=False)),
            )
            # Roughly a month of normal polling; attempts and their evidence are retained.
            db.execute(
                "DELETE FROM events WHERE id < (SELECT MAX(id)-60000 FROM events) "
                "AND id <= COALESCE((SELECT CAST(value AS INTEGER) FROM state WHERE key='logArchiveId'),0)"
            )

    def guard_until(self, db=None):
        if db is None:
            with self.connect() as connection:
                return self.guard_until(connection)
        # Account/read and rateLimits/read can expose different identity fields across hosts.
        # This single-account utility deliberately shares the submission guard across identities.
        rows = db.execute("SELECT value FROM state WHERE key LIKE 'guard:%'").fetchall()
        return max((float(json.loads(row[0])) for row in rows), default=0)

    def guard_blocks(self, cycle, now, db=None):
        if db is None:
            with self.connect() as connection:
                return self.guard_blocks(cycle, now, connection)
        if now >= self.guard_until(db):
            return False
        if cycle.startswith("weekly:"):
            recent = db.execute(
                "SELECT status FROM attempts WHERE started >= ? ORDER BY id DESC",
                (now - WINDOW - 120,),
            ).fetchall()
            return any(row[0] != "completed" for row in recent)
        return True

    def claim(self, account, cycle, now, detail, schedule_id=None):
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            if self.guard_blocks(cycle, now, db):
                return None
            if db.execute("SELECT 1 FROM claims WHERE cycle=?", (cycle,)).fetchone():
                return None
            schedule = None
            if schedule_id:
                row = db.execute("SELECT value FROM state WHERE key='schedule'").fetchone()
                schedule = json.loads(row[0]) if row else None
                if not schedule or schedule["id"] != schedule_id or schedule["status"] != "pending":
                    return None
            cursor = db.execute(
                "INSERT INTO attempts(account,cycle,started,status,detail) VALUES (?,?,?,?,?)",
                (account, cycle, now, "reserved", json.dumps(detail, ensure_ascii=False)),
            )
            attempt = cursor.lastrowid
            db.execute("INSERT INTO claims VALUES (?,?,?)", (account, cycle, attempt))
            weekly_cycle = (detail.get("before") or {}).get("weeklyCycle")
            if weekly_cycle:
                db.execute(
                    "INSERT OR IGNORE INTO claims VALUES (?,?,?)", (account, weekly_cycle, attempt)
                )
            if schedule:
                schedule.update(status="submitted", attemptId=attempt, submittedAt=now)
                db.execute("UPDATE state SET value=? WHERE key='schedule'", (json.dumps(schedule),))
            # Persist BEFORE turn/start. A crash/timeout cannot cause immediate duplicate submission.
            db.execute(
                "INSERT OR REPLACE INTO state VALUES (?,?)",
                ("guard:" + account, json.dumps(now + WINDOW + 120)),
            )
            db.execute("INSERT OR REPLACE INTO state VALUES (?,?)", ("sending", "true"))
            return attempt

    def cancel_invalid_schedule(self, reset_at, now, *, used_percent=None, reconnected=False):
        # An idle window can report a rolling reset of now + five hours before
        # any request. That timestamp alone must not discard the user's plan.
        # Legacy snapshots without usage wait for a fresh read before cancelling.
        active_window = (
            not isinstance(used_percent, bool)
            and isinstance(used_percent, (int, float))
            and math.isfinite(used_percent)
            and 0 < used_percent <= 100
        )
        if not active_window and not reconnected:
            return False
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT value FROM state WHERE key='schedule'").fetchone()
            schedule = json.loads(row[0]) if row else None
            if not schedule or schedule["status"] != "pending" or schedule["sendAt"] > reset_at:
                return False
            # A fresh reconnect supersedes the idle-window exception only when
            # the planned send is strictly behind the newly reported reset.
            if not active_window and schedule["sendAt"] == reset_at:
                return False
            schedule.update(
                status="cancelled",
                cancelledAt=now,
                serverResetAt=reset_at,
                reason="服务器刷新时间已达到或超过计划发送时间",
            )
            db.execute("UPDATE state SET value=? WHERE key='schedule'", (json.dumps(schedule),))
            db.execute(
                "INSERT INTO events(time,kind,detail) VALUES (?,?,?)",
                (now, "schedule_cancelled", json.dumps(schedule, ensure_ascii=False)),
            )
            notice = {
                "id": schedule.get("id") or uuid.uuid4().hex,
                "time": now,
                "message": "定时计划已失效，已恢复自动",
            }
            db.execute(
                "INSERT OR REPLACE INTO state VALUES (?,?)",
                ("scheduleNotice", json.dumps(notice, ensure_ascii=False)),
            )
            return True

    def record_submission(self, attempt, account, detail, now):
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute(
                "UPDATE attempts SET detail=? WHERE id=?",
                (json.dumps(detail, ensure_ascii=False), attempt),
            )
            db.execute(
                "INSERT OR REPLACE INTO state VALUES (?,?)",
                ("guard:" + account, json.dumps(now + WINDOW + 120)),
            )

    def finish(self, attempt, account, status, detail, after, now):
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute(
                "UPDATE attempts SET status=?,detail=? WHERE id=?",
                (status, json.dumps(detail, ensure_ascii=False), attempt),
            )
            if after and after["primary"]["resetsAt"] > now:
                end = after["primary"]["resetsAt"]
                db.execute(
                    "INSERT OR IGNORE INTO claims VALUES (?,?,?)",
                    (account, f"cycle:{end}", attempt),
                )
                # Only a completed request can shorten the uncertainty guard.
                if status == "completed":
                    db.execute(
                        "INSERT OR REPLACE INTO state VALUES (?,?)",
                        ("guard:" + account, json.dumps(end)),
                    )

    def recent(self, table, limit=20):
        if table not in ("events", "attempts"):
            raise ValueError("Invalid table")
        with self.connect() as db:
            rows = db.execute(
                f"SELECT * FROM {table} ORDER BY id DESC LIMIT ?", (limit,)
            ).fetchall()
        return [{**dict(row), "detail": json.loads(row["detail"])} for row in rows]

    def report_schedule(self, status, message, now, schedule_id=None, **extra):
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT value FROM state WHERE key='schedule'").fetchone()
            schedule = json.loads(row[0]) if row else None
            if (
                not schedule
                or schedule["sendAt"] > now
                or schedule_id
                and schedule["id"] != schedule_id
                or schedule["status"] not in ("pending", "submitted")
                or status == "waiting"
                and schedule["status"] != "pending"
            ):
                return
            report = [status, message]
            if schedule.get("lastReport") == report:
                return
            schedule["lastReport"] = report
            db.execute("UPDATE state SET value=? WHERE key='schedule'", (json.dumps(schedule),))
            detail = dict(
                id=schedule["id"],
                sendAt=schedule["sendAt"],
                status=status,
                message=message,
                **extra,
            )
            db.execute(
                "INSERT INTO events(time,kind,detail) VALUES (?,?,?)",
                (now, "schedule_run", json.dumps(detail, ensure_ascii=False)),
            )

    def activity(self, limit=50):
        with self.connect() as db:
            rows = db.execute(
                "SELECT * FROM events WHERE kind != 'check' ORDER BY id DESC LIMIT ?", (limit,)
            ).fetchall()
        events = [{**dict(row), "detail": json.loads(row["detail"])} for row in rows]
        # Attempts remain the authoritative evidence even if a crash prevented
        # writing the final trigger event. Merge by attempt ID to avoid duplicates.
        recorded = {e["detail"].get("attempt") for e in events if e["kind"] == "trigger"}
        for attempt in self.recent("attempts", limit):
            if attempt["id"] in recorded:
                continue
            detail = dict(attempt["detail"])
            if detail.get("before") and detail.get("after"):
                start = detail.get("submissions", [{}])[-1].get("startedAt", attempt["started"])
                detail["evidence"] = evidence(
                    detail["before"], detail["after"], start, attempt["status"] == "completed"
                )
            detail.update(attempt=attempt["id"], status=attempt["status"])
            events.append(
                {
                    "id": "attempt:" + str(attempt["id"]),
                    "time": attempt["started"],
                    "kind": "trigger",
                    "detail": detail,
                }
            )
        return sorted(events, key=lambda e: e["time"], reverse=True)[:limit]

    def sample(self, account, snapshot, now):
        with self.connect() as db:
            secondary = snapshot.get("secondary")
            minute = math.floor(now / 60) * 60
            saved = db.execute(
                "INSERT INTO quota_samples VALUES (?,?,?,?,?) "
                "ON CONFLICT(account,minute) DO UPDATE SET checked=excluded.checked, "
                "primary_used=excluded.primary_used, secondary_used=excluded.secondary_used "
                "WHERE excluded.checked >= quota_samples.checked",
                (
                    account,
                    minute,
                    now,
                    snapshot["primary"]["usedPercent"],
                    secondary["usedPercent"] if secondary else None,
                ),
            )
            if saved.rowcount:
                db.execute(
                    "INSERT OR REPLACE INTO quota_sample_resets VALUES (?,?,?,?)",
                    (
                        account,
                        minute,
                        snapshot["primary"].get("resetsAt"),
                        (secondary or {}).get("resetsAt"),
                    ),
                )

    def quota_history(self, now=None, *, compact=False):
        current = self.get("current")
        if not current or not current.get("account"):
            return []
        now = self.clock() if now is None else now
        points, primary, weekly = [], {}, {}
        primary_start = math.floor(now / 60) * 60 - WINDOW
        plan_start = (current.get("weeklyResetAt") or 0) - WEEK
        with self.connect() as db:
            # The first read after a weekly reset may not be the last in its hour.
            edges = (
                {
                    int(at // 60) * 60
                    for pair in db.execute(
                        "SELECT start,end FROM quota_reset_fills WHERE account=? AND end>=?",
                        (current["account"], now - 7 * 86400),
                    )
                    for at in pair
                }
                if compact
                else set()
            )
            rows = db.execute(
                "SELECT minute,checked,primary_used,secondary_used,primary_end,secondary_end "
                "FROM quota_samples LEFT JOIN quota_sample_resets USING(account,minute) "
                "WHERE account=? AND minute>=? AND minute<=? ORDER BY minute",
                (current["account"], math.floor(now / 60) * 60 - 7 * 86400, now),
            )
            previous = previous_point = None
            for row in rows:
                point = {
                    "minute": row["minute"],
                    "checkedAt": row["checked"],
                    "primaryRemaining": 100 - row["primary_used"],
                    "secondaryRemaining": None
                    if row["secondary_used"] is None
                    else 100 - row["secondary_used"],
                }
                read = dict(
                    point,
                    primaryResetsAt=row["primary_end"],
                    secondaryResetsAt=row["secondary_end"],
                )
                if previous and (idle := weekly_idle_start(previous, read)):
                    point["weeklyIdle"] = [previous["checkedAt"], idle]
                    if compact:
                        primary[previous["minute"]] = previous_point
                        primary[point["minute"]] = point
                previous, previous_point = read, point
                if not compact:
                    points.append(point)
                    continue
                if row["minute"] >= primary_start or row["minute"] in edges:
                    primary[row["minute"]] = point
                if row["secondary_used"] is not None:
                    if 0 < plan_start <= row["checked"]:
                        primary[row["minute"]] = point
                        plan_start = 0
                    # The existing history chart buckets minute timestamps;
                    # planning buckets actual check times. Keep the last valid
                    # sample for both so hour boundaries retain identical plots.
                    for mode, stamp in enumerate((row["minute"], row["checked"])):
                        weekly[mode, math.ceil(stamp / 3600) - 1] = point
        if not compact:
            return points
        primary.update((point["minute"], point) for point in weekly.values())
        return sorted(primary.values(), key=lambda point: point["minute"])

    def trigger_history(self, limit=15):
        with self.connect() as db:
            rows = db.execute(
                "SELECT started,status,detail,'minimal' AS requestKind FROM attempts "
                "UNION ALL SELECT time,'completed',detail,'quota' FROM events WHERE kind='check' "
                "ORDER BY 1 DESC LIMIT ?",
                (limit,),
            ).fetchall()
        result = []
        for row in rows:
            detail = json.loads(row["detail"])
            if row["requestKind"] == "quota":
                detail = {"evidence": "已发送请求获取当前额度信息"}
            elif detail.get("before") and detail.get("after"):
                started = detail.get("submissions", [{}])[-1].get("startedAt", row["started"])
                detail["evidence"] = evidence(
                    detail["before"], detail["after"], started, row["status"] == "completed"
                )
            result.append({**dict(row), "detail": detail})
        return result
