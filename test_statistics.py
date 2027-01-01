"""Minute sampling, request descriptions and Beijing calendar retention."""

import json
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

from core import BEIJING, Store, evidence, normalize
from quota_statistics import Statistics, reset_gap, weekly_idle_start
from test_quota import raw


def stamp(year, month, day=1, hour=0):
    return datetime(year, month, day, hour, tzinfo=BEIJING).timestamp()


class StatisticsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.now = [stamp(2026, 10, 1)]
        self.path = Path(self.tmp.name) / "quota.sqlite3"
        self.store = Store(self.path, clock=lambda: self.now[0])

    def tearDown(self):
        self.tmp.cleanup()

    def statistics_fixture(self):
        self.store.set("current", {"account": "A"})
        for offset in (120, 60, 0):
            self.store.sample(
                "A",
                {"primary": {"usedPercent": 20}, "secondary": {"usedPercent": 40}},
                self.now[0] - offset,
            )
        return Statistics(self.store)

    def test_statistics_roundtrip_clipboard_wins_and_preserves_other_state(self):
        stats = self.statistics_fixture()
        before = self.store.get("current")
        self.store.set("paused", True)
        data = stats.export()
        data["samples"][0]["primaryRemaining"] = 12
        data["samples"][0]["secondaryRemaining"] = None
        data["conflictPolicy"] = "incoming"
        data["fills"] = [
            {
                "key": "primaryRemaining",
                "planning": False,
                "start": self.now[0] - 120,
                "end": self.now[0],
            }
        ]
        stats.apply(data)
        restarted = Statistics(Store(self.path, clock=lambda: self.now[0]))
        self.assertEqual(restarted.export()["samples"], data["samples"])
        self.assertEqual(restarted.export()["fills"], data["fills"])
        self.assertEqual(self.store.get("current"), before)
        self.assertTrue(self.store.get("paused"))
        self.assertEqual(len(self.store.quota_history()), 3)

    def test_statistics_invalid_import_is_atomic_and_separates_accounts(self):
        stats = self.statistics_fixture()
        before = stats.export()
        for invalid in (float("nan"), True, -1, 101):
            data = stats.export()
            data["samples"][0]["primaryRemaining"] = 12
            data["samples"][-1]["primaryRemaining"] = invalid
            with self.assertRaises(ValueError):
                stats.apply(data)
            self.assertEqual(stats.export(), before)
        data = stats.export()
        data["account"] = "B"
        with self.assertRaises(ValueError):
            stats.apply(data)
        self.assertEqual(stats.export(), before)

    def test_statistics_exports_full_week_and_skips_expired_imports(self):
        stats = self.statistics_fixture()
        self.store.sample("A", {"primary": {"usedPercent": 50}}, self.now[0] - 6 * 86400)
        data = stats.export()
        self.assertEqual(len(data["samples"]), 4)
        self.assertEqual(len(self.store.quota_history(compact=True)), 3)
        data["samples"].append(
            {
                "minute": self.now[0] - 8 * 86400,
                "checkedAt": self.now[0] - 8 * 86400,
                "primaryRemaining": 10,
                "secondaryRemaining": None,
            }
        )
        stats.apply(data)
        self.assertEqual(len(stats.export()["samples"]), 4)

    def test_fill_only_is_idempotent_and_keeps_real_samples(self):
        stats = self.statistics_fixture()
        before = stats.export()["samples"]
        body = {
            "account": "A",
            "fills": [
                {
                    "key": "primaryRemaining",
                    "planning": False,
                    "start": self.now[0] - 120,
                    "end": self.now[0],
                }
            ],
        }
        self.assertIn("已补全 1 段", stats.apply(body, fill_only=True)["message"])
        self.assertIn("没有需要", stats.apply(body, fill_only=True)["message"])
        self.assertEqual(stats.export()["samples"], before)
        self.assertEqual(stats.fills(), body["fills"])
        body["fills"][0]["points"] = [[self.now[0] - 60, 73.5]]
        self.assertIn("已补全 1 段", stats.apply(body, fill_only=True)["message"])
        self.assertIn("没有需要", stats.apply(body, fill_only=True)["message"])
        with self.store.connect() as db:
            self.assertEqual(
                db.execute("SELECT COUNT(*) FROM events WHERE kind='control'").fetchone()[0],
                2,
            )

    def test_automatic_fill_does_not_log_the_same_gap_after_another_sample(self):
        stats = self.statistics_fixture()
        sample = {"primary": {"usedPercent": 10}, "secondary": {"usedPercent": 20}}
        self.store.sample("A", sample, self.now[0] - 600)
        self.assertIn("已补全 1 段", stats.fill_all("A")["message"])
        self.now[0] += 60
        self.store.sample("A", sample, self.now[0])
        self.assertIn("没有需要", stats.fill_all("A")["message"])

    def test_install_defaults_only_reset_target_settings_once_per_version(self):
        self.store.apply_install_defaults("1")
        self.assertTrue(self.store.get("pollWhilePaused"))
        self.assertTrue(self.store.get("autoFill"))
        self.assertIsNone(self.store.get("delayErrorBanner"))
        for key in ("delayErrorBanner", "paused"):
            self.store.set(key, True)
        for key in ("pollWhilePaused", "autoFill"):
            self.store.set(key, False)
        self.store.apply_install_defaults("1")
        self.assertFalse(self.store.get("pollWhilePaused"))
        self.assertFalse(self.store.get("autoFill"))
        self.store.apply_install_defaults("2")
        for key in ("pollWhilePaused", "autoFill", "delayErrorBanner", "paused"):
            self.assertTrue(self.store.get(key))

    def test_import_conflicts_are_atomic_and_respect_both_choices(self):
        stats = self.statistics_fixture()
        before = stats.export()
        data = stats.export()
        data["samples"][0]["primaryRemaining"] = 12
        self.assertEqual(stats.apply(data)["conflicts"], 1)
        self.assertEqual(stats.export(), before)
        data["conflictPolicy"] = "existing"
        stats.apply(data)
        self.assertEqual(stats.export(), before)
        data["conflictPolicy"] = "incoming"
        stats.apply(data)
        self.assertEqual(stats.export()["samples"], data["samples"])

    def test_fill_conflict_requires_choice_and_preserves_nonconflicting_points(self):
        stats = self.statistics_fixture()
        now = self.now[0]
        fill = dict(
            key="primaryRemaining",
            planning=False,
            start=now - 120,
            end=now,
            points=[[now - 60, 70]],
        )
        stats.apply(dict(account="A", fills=[fill]), fill_only=True)
        data = stats.export()
        data["fills"][0]["points"] = [[now - 60, 30], [now - 30, 40]]
        self.assertEqual(stats.apply(data)["conflicts"], 1)
        data["conflictPolicy"] = "existing"
        stats.apply(data)
        self.assertEqual(stats.fills()[0]["points"], [[now - 60, 70], [now - 30, 40]])
        data["conflictPolicy"] = "incoming"
        stats.apply(data)
        self.assertEqual(stats.fills()[0]["points"], data["fills"][0]["points"])

    def test_outage_threshold_retry_restart_and_manual_fill(self):
        stats = self.statistics_fixture()
        self.store.set("connection", {"failures": 1})
        self.now[0] += 180
        self.store.publish_current({"account": "A", "checkedAt": self.now[0]})
        self.assertIsNone(self.store.get("autoFillAfter"))
        self.store.set("connection", {"failures": 1})
        self.now[0] += 150
        self.store.set("connection", {"failures": 2})
        self.store.set("connection", {})
        self.now[0] += 31
        self.assertIn("仅可手动", stats.fill_all("A", automatic=True)["message"])
        self.store.publish_current({"account": "A", "checkedAt": self.now[0]})
        self.store.sample("A", {"primary": {"usedPercent": 50}}, self.now[0])
        deadline = self.now[0] + 3600
        restarted = Store(self.path, clock=lambda: self.now[0])
        stats = Statistics(restarted)
        self.assertEqual(restarted.get("autoFillAfter"), deadline)
        self.assertIn("仅可手动", stats.fill_all("A", automatic=True)["message"])
        self.assertEqual(stats.fills(), [])
        self.assertIn("已补全", stats.fill_all("A")["message"])
        for seconds in range(60, 3600, 60):
            now = self.now[0] = deadline - 3600 + seconds
            self.assertFalse(restarted.publish_current({"account": "A", "checkedAt": now}))
        self.now[0] = deadline - 1
        self.assertIn("仅可手动", stats.fill_all("A", automatic=True)["message"])
        self.now[0] = deadline
        self.assertTrue(restarted.publish_current({"account": "A", "checkedAt": deadline}))
        self.assertNotIn("仅可手动", stats.fill_all("A", automatic=True)["message"])

    def test_sleep_and_second_long_gap_restart_the_hour(self):
        now = self.now[0]
        for elapsed in (0, 181, 181):
            self.now[0] += elapsed
            self.store.publish_current({"account": "A", "checkedAt": self.now[0]})
        self.assertEqual(self.store.get("autoFillAfter"), now + 362 + 3600)

    def test_later_weekly_read_replaces_old_grid_in_both_charts(self):
        now = self.now[0]
        self.store.set(
            "current",
            {
                "account": "A",
                "secondary": {"usedPercent": 45},
                "weeklyResetAt": now - 14 * 3600 + 604800,
            },
        )

        def sample(offset, remaining):
            self.store.sample(
                "A",
                {"primary": {"usedPercent": 15}, "secondary": {"usedPercent": 100 - remaining}},
                now - offset,
            )

        sample(13 * 3600 + 12, 68)
        sample(13 * 3600 - 112, 68)
        sample(5400, 68)
        stats = Statistics(self.store)
        stats.fill_all("A")
        sample(3617, 65)
        sample(17, 55)
        original = stats.export()["samples"]
        stats.fill_all("A")
        self.assertEqual(stats.export()["samples"], original)
        for planning in (True, False):
            gap = next(
                f
                for f in stats.fills()
                if f["key"] == "secondaryRemaining"
                and f["planning"] == planning
                and f["end"] > now - 7200
            )
            values = [v for at, v in gap["points"] if at > now - 13 * 3600]
            self.assertEqual(len(values), 11)
            self.assertEqual(values, sorted(values, reverse=True))
            self.assertEqual(values[5], 68)
        self.assertIn("没有需要", stats.fill_all("A")["message"])

    def test_gap_joins_plateau_to_slope_in_both_directions(self):
        for values, expected in [
            ([80, 80, 65, 55], [80, 75]),
            ([80, 70, 55, 55], [60, 55]),
            ([55, 65, 80, 80], [65, 65]),
        ]:
            self.store.set("current", {"account": "A"})
            for offset, value in zip((300, 240, 60, 0), values, strict=True):
                self.store.sample(
                    "A", {"primary": {"usedPercent": 100 - value}}, self.now[0] - offset
                )
            stats = Statistics(self.store)
            stats.fill_all("A")
            self.assertEqual([v for _, v in stats.fills()[0]["points"]], expected)

    def test_leading_plateau_with_gaps_extends_to_left_edge(self):
        self.store.set("current", {"account": "A"})
        now = self.now[0]
        for offset in (7200, 7140, 4800, 4740):
            self.store.sample("A", {"primary": {"usedPercent": 0}}, now - offset)
        stats = Statistics(self.store)
        self.assertIn("已补全", stats.fill_all("A")["message"])
        fill = next(f for f in stats.fills() if not f["planning"])
        self.assertEqual(fill["start"], now - 18000)
        self.assertEqual(fill["points"][0], [now - 18000, 100])
        self.assertIn("没有需要", stats.fill_all("A")["message"])

    def test_automatic_reset_uses_last_deadline_despite_idle_drift_and_roundtrips(self):
        now = self.now[0]
        old, reset, resumed = now - 7203, now - 5417, now - 155
        self.store.set("current", {"account": "A"})
        for at, used, deadline in [
            (old, 87, reset),
            (old - 3, 80, reset + 30),
            (resumed, 0, resumed + 18000),
            (now - 55, 0, now + 17945),
        ]:
            self.store.sample("A", {"primary": {"usedPercent": used, "resetsAt": deadline}}, at)
        stats = Statistics(self.store)
        before = stats.export()["samples"]
        self.assertIn("已补全", stats.fill_all("A", automatic=True)["message"])
        data = stats.export()
        self.assertEqual(data["samples"], before)
        fill = next(f for f in data["fills"] if f.get("resets"))
        self.assertEqual(fill["resets"], [[old, reset, resumed]])
        self.assertIn([reset, 100], fill["points"])
        for at, value in fill["points"]:
            self.assertEqual(value, 13 if at < reset else 100)
        self.assertIn("没有需要", stats.fill_all("A", automatic=True)["message"])
        other = Store(self.path.with_name("other.db"), clock=lambda: now)
        other.set("current", {"account": "A"})
        restored = Statistics(other)
        restored.apply(data)
        self.assertEqual(restored.export(), data)
        self.assertIn("没有需要", restored.fill_all("A")["message"])
        data["fills"][0]["resets"][0][1] = old - 1
        with self.assertRaises(ValueError):
            restored.apply(data)

    def test_reset_and_reuse_are_distinct_even_for_lower_or_equal_readings(self):
        for key, field, step, duration in [
            ("primaryRemaining", "primaryResetsAt", 60, 18000),
            ("secondaryRemaining", "secondaryResetsAt", 3600, 604800),
        ]:
            for remaining in (0, 35, 65, 95):
                left = {"checkedAt": 5, key: 65, field: step + 17}
                right = {"checkedAt": 5 * step, key: remaining, field: duration + 3 * step}
                gap = reset_gap(left, right, key, step, duration, None)
                self.assertEqual(gap["resets"], [[5, step + 17, 5 * step]])
                values = dict(gap["points"])
                self.assertEqual(values[step], 65)
                self.assertEqual(values[step + 17], 100)
                self.assertEqual(values[2 * step], 100)
                self.assertEqual(values[3 * step], 100)
                self.assertEqual(values[4 * step], (100 + remaining) / 2)
                del left[field]
                fallback = reset_gap(left, right, key, step, duration, None)
                self.assertEqual(fallback["resets"][0][1], 3 * step)
                del right[field]
                self.assertIsNone(reset_gap(left, right, key, step, duration, None))

    def test_weekly_reset_keeps_both_reads_in_one_hour_after_compaction(self):
        now = self.now[0]
        hour = now - 86400
        self.store.set("current", {"account": "A"})
        for offset, used, deadline in [(10, 60, 127), (300, 20, 604980), (900, 28, 604980)]:
            self.store.sample(
                "A",
                {
                    "primary": {"usedPercent": 20},
                    "secondary": {"usedPercent": used, "resetsAt": hour + deadline},
                },
                hour + offset,
            )
        stats = Statistics(self.store)
        stats.fill_all("A", automatic=True)
        weekly = next(f for f in stats.fills() if f.get("resets"))
        self.assertEqual(weekly["key"], "secondaryRemaining")
        self.assertEqual(weekly["resets"], [[hour + 10, hour + 127, hour + 300]])
        self.assertEqual(
            [p["secondaryRemaining"] for p in self.store.quota_history(compact=True)], [40, 80, 72]
        )

    def test_weekly_idle_uses_reconnect_not_hour_end_in_both_charts(self):
        now = self.now[0]
        hour = now - 12 * 3600
        left, reset = hour + 2757, hour + 4406
        resumed, later = hour + 13405, hour + 14363
        deadline = hour - 3600 + 604800
        self.store.set(
            "current", {"account": "A", "secondary": {"usedPercent": 19}, "weeklyResetAt": deadline}
        )
        for at, primary, weekly in [(left, 87, 14), (resumed, 0, 16), (later, 22, 19)]:
            self.store.sample(
                "A",
                {
                    "primary": {
                        "usedPercent": primary,
                        "resetsAt": reset if at == left else resumed + 18000,
                    },
                    "secondary": {"usedPercent": weekly, "resetsAt": deadline},
                },
                at,
            )
        stats = Statistics(self.store)
        samples = stats.export()["samples"]
        for planning in (True, False):
            stats.apply(
                {
                    "account": "A",
                    "fills": [
                        dict(
                            key="secondaryRemaining",
                            planning=planning,
                            start=left,
                            end=later,
                            points=[[reset + 600, 85]],
                        )
                    ],
                },
                fill_only=True,
            )
        stats.fill_all("A", automatic=True)
        self.assertEqual(stats.export()["samples"], samples)
        for planning in (True, False):
            gap = next(
                f
                for f in stats.fills()
                if f["planning"] == planning
                and f["key"] == "secondaryRemaining"
                and f["start"] <= left < f["end"]
            )
            self.assertEqual([v for at, v in gap["points"] if at >= reset], [84, 84, 84])
            self.assertIn([reset, 84], gap["points"])
            self.assertTrue(84 < dict(gap["points"])[hour + 3600] < 86)
        history = self.store.quota_history(compact=True)
        self.assertEqual([p["secondaryRemaining"] for p in history], [86, 84, 81])
        self.assertEqual(history[1]["weeklyIdle"], [left, reset])
        self.assertIn("没有需要", stats.fill_all("A")["message"])
        other = Store(self.path.with_name("other.db"), clock=lambda: now)
        other.set("current", self.store.get("current"))
        Statistics(other).apply(stats.export())
        self.assertEqual(other.quota_history(compact=True), history)

    def test_equal_weekly_reads_stay_flat_across_long_full_reconnect(self):
        start = self.now[0] - 20 * 3600
        left, resumed, later = start + 700, start + 9 * 3600 + 605, start + 9 * 3600 + 1800
        deadline = start + 604800
        self.store.set(
            "current", {"account": "A", "secondary": {"usedPercent": 22}, "weeklyResetAt": deadline}
        )
        for at, used in [(left, 16), (resumed, 16), (later, 22)]:
            self.store.sample(
                "A",
                {
                    "primary": {"usedPercent": 20 if at == later else 0},
                    "secondary": {"usedPercent": used, "resetsAt": deadline},
                },
                at,
            )
        stats = Statistics(self.store)
        samples = stats.export()["samples"]
        stats.fill_all("A", automatic=True)
        for planning in (False, True):
            gap = next(
                f
                for f in stats.fills()
                if f["key"] == "secondaryRemaining"
                and f["planning"] == planning
                and f["start"] <= left < f["end"]
            )
            self.assertEqual(gap["end"], resumed)
            self.assertEqual([v for at, v in gap["points"] if at > left], [84] * 9)
        history = self.store.quota_history(compact=True)
        self.assertEqual([p["secondaryRemaining"] for p in history], [84, 84, 78])
        self.assertEqual(history[1]["weeklyIdle"], [left, left])
        self.assertIn("没有需要", stats.fill_all("A")["message"])
        self.assertEqual(stats.export()["samples"], samples)

    def test_weekly_planning_origin_stops_at_first_read_after_reconnect(self):
        start = self.now[0] - 16 * 3600
        resumed = start + 7 * 3600 + 1228
        self.store.set(
            "current",
            {"account": "A", "secondary": {"usedPercent": 13}, "weeklyResetAt": start + 604800},
        )
        for at, used in [(start - 3600, 27), (resumed, 0), (resumed + 900, 13)]:
            self.store.sample(
                "A",
                {"primary": {"usedPercent": used}, "secondary": {"usedPercent": used}},
                at,
            )
        stats = Statistics(self.store)
        stats.fill_all("A", automatic=True)
        plan = next(f for f in stats.fills() if f["key"] == "secondaryRemaining" and f["planning"])
        self.assertEqual(plan["end"], resumed)
        self.assertEqual([v for _, v in plan["points"]], [100] * 8)
        self.assertIn(resumed, [p["checkedAt"] for p in self.store.quota_history(compact=True)])
        self.assertIn("没有需要", stats.fill_all("A")["message"])

    def test_declining_weekly_idle_requires_a_single_primary_recovery_in_the_same_week(self):
        left = dict(
            checkedAt=10,
            primaryRemaining=15,
            secondaryRemaining=86,
            primaryResetsAt=100,
            secondaryResetsAt=61000,
        )
        right = dict(
            checkedAt=200, primaryRemaining=100, secondaryRemaining=84, secondaryResetsAt=61000
        )
        self.assertEqual(weekly_idle_start(left, right), 100)
        for change in [
            dict(primaryRemaining=99),
            dict(secondaryRemaining=90),
            dict(secondaryRemaining=None),
            dict(secondaryResetsAt=604950),
            dict(checkedAt=18100),
        ]:
            self.assertIsNone(weekly_idle_start(left, right | change))
        self.assertIsNone(weekly_idle_start(left | dict(primaryResetsAt=None), right))
        self.assertIsNone(weekly_idle_start(left | dict(secondaryResetsAt=95), right))
        equal = right | dict(secondaryRemaining=86)
        self.assertEqual(weekly_idle_start(left | dict(primaryResetsAt=None), equal), 10)
        self.assertEqual(weekly_idle_start(left, equal | dict(checkedAt=18100)), 10)
        self.assertIsNone(weekly_idle_start(left, equal | dict(secondaryResetsAt=604950)))
        self.assertIsNone(weekly_idle_start(left, equal | dict(primaryRemaining=99)))

    def test_weekly_idle_inside_first_hour_preserves_planning_origin(self):
        hour = self.now[0] - 3600
        self.store.set(
            "current",
            {"account": "A", "secondary": {"usedPercent": 12}, "weeklyResetAt": hour + 604800},
        )
        for offset, primary, weekly in [(600, 50, 10), (1800, 0, 11), (3000, 10, 12)]:
            self.store.sample(
                "A",
                {
                    "primary": {
                        "usedPercent": primary,
                        "resetsAt": hour + 1200 if primary == 50 else hour + 19800,
                    },
                    "secondary": {"usedPercent": weekly, "resetsAt": hour + 604800},
                },
                hour + offset,
            )
        stats = Statistics(self.store)
        stats.fill_all("A")
        plan = next(f for f in stats.fills() if f["planning"])
        self.assertEqual(plan["points"], [[hour, 100], [hour + 1200, 89]])
        self.assertIn("没有需要", stats.fill_all("A")["message"])

    def test_upgrade_recovers_only_unambiguous_matching_checks(self):
        now = self.now[0]
        self.store.set("current", {"account": "A"})
        snap = {"primary": {"usedPercent": 20, "resetsAt": now + 99}}
        for account, offset in [("A", 180), ("B", 180), ("A", 120), ("A", 60)]:
            self.store.sample(account, snap, now - offset)
        for offset in (180, 120, 60):
            self.store.log("check", snap, now - offset + (2 if offset == 120 else 0.1))
        with self.store.connect() as db:
            db.execute("DROP TABLE quota_sample_resets")
        upgraded = Statistics(Store(self.path, clock=lambda: now))
        self.assertEqual(
            [p.get("primaryResetsAt") for p in upgraded.export()["samples"]], [None, None, now + 99]
        )

    def test_planning_fill_starts_full_and_persists_for_both_windows(self):
        now = self.now[0]
        start = now - 7200
        self.store.set(
            "current",
            {
                "account": "A",
                "primary": {"resetsAt": start + 18000},
                "secondary": {"usedPercent": 20},
                "weeklyResetAt": start + 604800,
            },
        )
        self.store.sample(
            "A", {"primary": {"usedPercent": 15}, "secondary": {"usedPercent": 25}}, now - 3600
        )
        stats = Statistics(self.store)
        stats.fill_all("A")
        for key, value in (("primaryRemaining", 85), ("secondaryRemaining", 75)):
            fill = next(f for f in stats.fills() if f["planning"] and f["key"] == key)
            self.assertEqual(fill["points"][0], [start, 100])
            self.assertEqual(fill["end"], now - 3600)
            for at, remaining in fill["points"]:
                self.assertAlmostEqual(remaining, 100 + (value - 100) * (at - start) / 3600)
        self.assertEqual(Statistics(Store(self.path, clock=lambda: now)).fills(), stats.fills())
        self.assertIn("没有需要", stats.fill_all("A")["message"])

    def test_planning_fill_without_samples_saves_only_origin(self):
        now = self.now[0]
        self.store.set("current", {"account": "A", "primary": {"resetsAt": now + 17970}})
        stats = Statistics(self.store)
        stats.fill_all("A")
        self.assertEqual(stats.fills()[0]["points"], [[now - 30, 100]])

    def test_real_sample_at_planning_origin_is_not_replaced(self):
        now = self.now[0]
        self.store.set("current", {"account": "A", "primary": {"resetsAt": now + 17940}})
        self.store.sample("A", {"primary": {"usedPercent": 20}}, now - 60)
        stats = Statistics(self.store)
        stats.fill_all("A")
        self.assertEqual(stats.fills(), [])

    def test_estimates_survive_reopen_and_export(self):
        stats = self.statistics_fixture()
        end = self.now[0]
        fill = dict(
            key="primaryRemaining",
            planning=False,
            start=end - 120,
            end=end,
            points=[[end - 60, 73.5]],
        )
        stats.apply(dict(account="A", fills=[fill]), fill_only=True)
        restarted = Statistics(Store(self.path, clock=lambda: end))
        self.assertEqual(restarted.export()["fills"], [fill])

    def test_retention_catches_up_and_only_removes_own_expired_months(self):
        for month in ("2025-01", "2026-07", "2026-08", "2026-09", "2026-10"):
            (self.store.log_dir / f"quota-starter-{month}.jsonl").write_text("log")
        unrelated = self.store.log_dir / "other-2026-07.jsonl"
        unrelated.write_text("keep")
        invalid = self.store.log_dir / "quota-starter-2026-00.jsonl"
        invalid.write_text("keep")
        self.now[0] = stamp(2026, 11, 5)
        Store(self.path, clock=lambda: self.now[0])
        self.assertFalse((self.store.log_dir / "quota-starter-2026-08.jsonl").exists())
        self.assertTrue((self.store.log_dir / "quota-starter-2026-09.jsonl").exists())
        self.assertTrue((self.store.log_dir / "quota-starter-2026-10.jsonl").exists())
        self.assertTrue(unrelated.exists())
        self.assertTrue(invalid.exists())

    def test_october_first_retains_august_and_year_rollover_retains_november(self):
        self.now[0] = stamp(2026, 9, 30, 23)
        for month in (7, 8, 9):
            self.store.log("check", {}, stamp(2026, month, 30))
        self.now[0] = stamp(2026, 10, 1)
        self.store.log("check", {}, self.now[0])
        self.assertFalse((self.store.log_dir / "quota-starter-2026-07.jsonl").exists())
        self.assertTrue((self.store.log_dir / "quota-starter-2026-08.jsonl").exists())
        self.now[0] = stamp(2027, 1, 1)
        self.store.log("check", {}, self.now[0])
        self.assertFalse((self.store.log_dir / "quota-starter-2026-10.jsonl").exists())
        self.assertTrue((self.store.log_dir / "quota-starter-2027-01.jsonl").exists())

    def test_expired_backlog_advances_cursor_without_recreating_old_logs(self):
        with self.store.connect() as db:
            db.execute(
                "INSERT INTO events(time,kind,detail) VALUES (?, ?, ?)",
                (stamp(2026, 7), "check", "{}"),
            )
        self.assertFalse((self.store.log_dir / "quota-starter-2026-07.jsonl").exists())
        self.assertEqual(self.store.get("logArchiveId"), 1)

    def test_failed_cleanup_retries_without_marking_month_complete(self):
        old = self.store.log_dir / "quota-starter-2026-08.jsonl"
        old.write_text("old")
        self.now[0] = stamp(2026, 11)
        with patch.object(Path, "unlink", side_effect=PermissionError("locked")):
            self.store.log("check", {}, self.now[0])
        self.assertEqual(self.store.get("logRetentionMonth"), "2026-10")
        self.store.log("check", {}, self.now[0])
        self.assertFalse(old.exists())
        self.assertEqual(self.store.get("logRetentionMonth"), "2026-11")

    def test_samples_keep_latest_read_per_minute_and_survive_restart(self):
        start = self.now[0]
        self.store.set("current", {"account": "one"})
        self.store.sample("one", normalize(raw(used=10)), start + 1)
        self.store.sample("one", normalize(raw(used=13)), start + 59)
        self.store.sample("one", normalize(raw(used=11)), start + 10)
        self.store.sample("one", normalize(raw(used=20)), start + 121)
        restarted = Store(self.path, clock=lambda: start + 130)
        rows = restarted.quota_history()
        self.assertEqual([p["primaryRemaining"] for p in rows], [87, 80])
        self.assertEqual(rows[1]["minute"] - rows[0]["minute"], 120)
        self.assertEqual(rows[0]["secondaryRemaining"], 80)

    def test_history_separates_accounts_and_bounds_to_last_seven_days(self):
        now = self.now[0]
        self.store.set("current", {"account": "one"})
        for account, when in [
            ("one", now - 7 * 86400 - 60),
            ("one", now - 7 * 86400),
            ("one", now - 86460),
            ("one", now),
            ("two", now),
            ("one", now + 60),
        ]:
            self.store.sample(account, normalize(raw()), when)
        self.assertEqual(len(self.store.quota_history()), 3)
        self.store.set("current", {"account": "two"})
        self.assertEqual(len(self.store.quota_history()), 1)

    def test_weekly_missing_stays_unknown(self):
        self.store.set("current", {"account": "one"})
        snapshot = normalize(raw())
        snapshot["secondary"] = None
        self.store.sample("one", snapshot, self.now[0])
        self.assertIsNone(self.store.quota_history()[0]["secondaryRemaining"])

    def test_trigger_history_merges_reads_without_creating_submission_claims(self):
        self.store.log("check", normalize(raw()), self.now[0])
        self.store.log("control", {"action": "pause"}, self.now[0] + 1)
        rows = self.store.trigger_history()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["requestKind"], "quota")
        self.assertEqual(rows[0]["detail"]["evidence"], "已发送请求获取当前额度信息")
        self.assertEqual(self.store.recent("attempts"), [])
        self.assertEqual(self.store.guard_until(), 0)

    def test_old_small_request_is_described_without_rewriting_its_evidence(self):
        detail = {
            "before": normalize(raw(20000)),
            "after": normalize(raw(20005)),
            "evidence": "legacy",
        }
        attempt = self.store.claim("one", "cycle:20000", 20002, detail)
        self.store.finish(attempt, "one", "completed", detail, None, 20003)
        row = self.store.trigger_history()[0]
        self.assertEqual(row["requestKind"], "minimal")
        self.assertEqual(
            row["detail"]["evidence"],
            "发送小额请求，该请求并未导致下次额度刷新时间出现变化（相差≤5秒视为不变）",
        )
        self.assertEqual(self.store.recent("attempts")[0]["detail"]["evidence"], "legacy")

    def test_trigger_card_keeps_only_fifteen_latest_rows_but_archive_keeps_all(self):
        self.store.claim("one", "cycle:one", 100, {})
        for i in range(40):
            self.store.log("check", {}, self.now[0] + i)
        rows = self.store.trigger_history()
        self.assertEqual(len(rows), 15)
        self.assertEqual([r["started"] for r in rows], [self.now[0] + i for i in range(39, 24, -1)])
        archived = self.store.log_dir / "quota-starter-2026-10.jsonl"
        self.assertEqual(len(archived.read_text(encoding="utf-8").splitlines()), 40)

    def test_trigger_archive_contains_both_request_types_and_restarts_without_duplicates(self):
        self.store.log("check", {"primary": {"usedPercent": 20}}, self.now[0])
        self.store.log("trigger", {"status": "completed", "evidence": "result"}, self.now[0] + 1)
        self.store.log("control", {"action": "pause"}, self.now[0] + 2)
        Store(self.path, clock=lambda: self.now[0])
        rows = [
            json.loads(line)
            for line in (self.store.log_dir / "quota-starter-2026-10.jsonl")
            .read_text(encoding="utf-8")
            .splitlines()
        ]
        self.assertEqual([r["kind"] for r in rows], ["check", "trigger", "control"])
        self.assertEqual(rows[0]["detail"]["primary"]["usedPercent"], 20)
        self.assertEqual(rows[1]["detail"]["evidence"], "result")
        self.assertFalse((self.path.parent / "triggers").exists())

    def test_trigger_archive_retention_catches_up_and_does_not_recreate_expired_files(self):
        self.store.log("check", {}, stamp(2026, 8))
        self.store.log("check", {}, stamp(2026, 9))
        self.now[0] = stamp(2026, 11, 5)
        self.store.log("check", {}, self.now[0])
        self.assertFalse((self.store.log_dir / "quota-starter-2026-08.jsonl").exists())
        self.assertTrue((self.store.log_dir / "quota-starter-2026-09.jsonl").exists())
        self.store.log("check", {}, stamp(2026, 8))
        self.assertFalse((self.store.log_dir / "quota-starter-2026-08.jsonl").exists())

    def test_legacy_trigger_archive_merges_without_duplicate_ids_and_keeps_backup(self):
        self.store.log("check", {}, self.now[0])
        legacy = self.path.parent / "triggers"
        legacy.mkdir()
        current = (self.store.log_dir / "quota-starter-2026-10.jsonl").read_text(encoding="utf-8")
        record = json.loads(current)
        record.update(requestKind="quota", evidence="旧检测证据")
        extra = dict(record, id=900, kind="trigger", detail={"evidence": "完整旧结果"})
        original = (
            json.dumps(record, ensure_ascii=False)
            + "\n"
            + json.dumps(extra, ensure_ascii=False)
            + "\n"
        )
        source = legacy / "quota-triggers-2026-10.jsonl"
        source.write_text(original, encoding="utf-8")
        Store(self.path, clock=lambda: self.now[0])
        Store(self.path, clock=lambda: self.now[0])
        rows = [
            json.loads(line)
            for line in (self.store.log_dir / "quota-starter-2026-10.jsonl")
            .read_text(encoding="utf-8")
            .splitlines()
        ]
        self.assertEqual([r["id"] for r in rows], [1, 900])
        self.assertEqual(rows[0]["evidence"], "旧检测证据")
        self.assertEqual(rows[1]["detail"]["evidence"], "完整旧结果")
        self.assertFalse(source.exists())
        backups = list((self.path.parent / "legacy-archive-backups").glob("*.bak"))
        self.assertEqual(len(backups), 1)
        self.assertEqual(backups[0].read_text(encoding="utf-8"), original)

    def test_invalid_legacy_archive_keeps_source_and_retry_succeeds(self):
        legacy = self.path.parent / "triggers"
        legacy.mkdir()
        source = legacy / "quota-triggers-2026-10.jsonl"
        source.write_text("invalid", encoding="utf-8")
        self.store.log("check", {}, self.now[0])
        self.assertTrue(source.exists())
        self.assertIsNotNone(self.store._archive_error)
        source.write_text("", encoding="utf-8")
        self.store.log("control", {"action": "pause"}, self.now[0] + 1)
        self.assertFalse(source.exists())
        self.assertIsNone(self.store._archive_error)

    def test_conflicting_event_id_preserves_both_files(self):
        self.store.log("check", {}, self.now[0])
        target = self.store.log_dir / "quota-starter-2026-10.jsonl"
        record = json.loads(target.read_text(encoding="utf-8"))
        record["detail"] = {"evidence": "conflict"}
        legacy = self.path.parent / "triggers"
        legacy.mkdir()
        source = legacy / "quota-triggers-2026-10.jsonl"
        source.write_text(json.dumps(record) + "\n", encoding="utf-8")
        before = target.read_bytes()
        Store(self.path, clock=lambda: self.now[0])
        self.assertTrue(source.exists())
        self.assertEqual(target.read_bytes(), before)

    def test_failed_atomic_merge_keeps_original_and_retries(self):
        self.store.log("check", {}, self.now[0])
        target = self.store.log_dir / "quota-starter-2026-10.jsonl"
        legacy = self.path.parent / "triggers"
        legacy.mkdir()
        source = legacy / "quota-triggers-2026-10.jsonl"
        source.write_bytes(target.read_bytes())
        with patch.object(Path, "replace", side_effect=PermissionError("locked")):
            Store(self.path, clock=lambda: self.now[0])
        self.assertTrue(source.exists())
        Store(self.path, clock=lambda: self.now[0])
        self.assertFalse(source.exists())
        self.assertEqual(len(target.read_text(encoding="utf-8").splitlines()), 1)

    def test_reset_change_must_match_countdown_before_claiming_success(self):
        self.assertEqual(
            evidence(normalize(raw(20000)), normalize(raw(38002)), 20002, True),
            "发送小额请求，ChatGPT将于5小时后刷新额度",
        )
        self.assertNotIn(
            "ChatGPT将于", evidence(normalize(raw(20000)), normalize(raw(50000)), 20002, True)
        )
        self.assertNotIn(
            "ChatGPT将于", evidence(normalize(raw(20000)), normalize(raw(38002)), 20002, False)
        )


if __name__ == "__main__":
    unittest.main()
