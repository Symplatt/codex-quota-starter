import json
import time
import unittest

import test_quota as fixtures
from test_quota import csrf_token
from version import VERSION

FakeRPC, raw = fixtures.FakeRPC, fixtures.raw


class ScheduleTests(unittest.TestCase):
    def setUp(self):
        fixtures.QuotaTests.setUp(self)
        self.store.set("current", {"primary": {"resetsAt": 149}})

    tearDown = fixtures.QuotaTests.tearDown
    engine = fixtures.QuotaTests.engine

    def test_pause_rejects_new_time_and_records_due_plan_without_polling(self):
        fake = FakeRPC([raw(149)])
        e = self.engine(fake, 100)
        e.set_schedule(150)
        e.set_paused(True)
        with self.assertRaisesRegex(ValueError, "暂停"):
            e.set_schedule(160)
        with self.assertRaisesRegex(ValueError, "暂停"):
            e.set_schedule()
        self.assertEqual(self.store.get("schedule")["sendAt"], 150)
        e = self.engine(fake, 150)
        for _ in range(5):
            e.audit_schedule_due()
        events = [r for r in self.store.activity() if r["kind"] == "schedule_run"]
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["time"], 150)
        self.assertIn("暂停", events[0]["detail"]["message"])
        self.assertEqual(fake.reads, 0)
        self.assertEqual(fake.sent, 0)

    def test_due_plan_logs_restriction_then_confirmed_send(self):
        fake = FakeRPC([raw(149, 1, 100)])
        self.engine(fake, 100).set_schedule(150)
        e = self.engine(fake, 150)
        e.tick()
        events = [r for r in self.store.activity() if r["kind"] == "schedule_run"]
        self.assertEqual(len(events), 1)
        self.assertIn("额度受限", events[0]["detail"]["message"])
        for _ in range(5):
            e.audit_schedule_due()
        self.assertEqual(len([r for r in self.store.activity() if r["kind"] == "schedule_run"]), 1)
        fake = FakeRPC([raw(149)])
        self.engine(fake, 160).tick()
        reports = [r["detail"] for r in self.store.activity() if r["kind"] == "schedule_run"]
        self.assertEqual(reports[0]["status"], "completed")
        self.assertTrue(any(r["status"] == "submitted" for r in reports))
        self.assertEqual(fake.sent, 1)

    def test_stopped_connection_records_due_reason_once_across_restarts(self):
        fake = FakeRPC([raw(149)])
        e = self.engine(fake, 100)
        e.set_schedule(150)
        self.store.set("connection", {"stopped": True, "error": "测试断线"})
        self.engine(fake, 150).audit_schedule_due()
        self.engine(fake, 160).audit_schedule_due()
        reports = [r for r in self.store.activity() if r["kind"] == "schedule_run"]
        self.assertEqual(len(reports), 1)
        self.assertIn("测试断线", reports[0]["detail"]["message"])

    def test_read_only_check_at_due_time_reports_why_no_request_was_sent(self):
        fake = FakeRPC([raw(149)])
        self.engine(fake, 100).set_schedule(150)
        e = self.engine(fake, 150)
        e.tick(check_only=True)
        reports = [r for r in self.store.activity() if r["kind"] == "schedule_run"]
        self.assertEqual(len(reports), 1)
        self.assertIn("只读", reports[0]["detail"]["message"])
        self.assertEqual(fake.sent, 0)

    def test_schedule_waits_even_with_empty_quota(self):
        fake = FakeRPC([raw(149, 0)])
        e = self.engine(fake, 100)
        e.set_schedule(150)
        e.tick()
        self.assertEqual(fake.sent, 0)
        self.assertEqual(e.next_poll, 160)
        self.assertEqual(e.timing()["estimatedResetAt"], 18150)

    def test_automatic_cycles_before_plan_preserve_plan_and_do_not_repeat(self):
        # Reproduce 21:58 full quota with a 05:00 send / 10:00 refresh target.
        now = 21 * 3600 + 58 * 60
        send_at = 29 * 3600
        fake = FakeRPC([raw(now + 18000, 0)])
        e = self.engine(fake, now)
        plan = e.set_schedule(refresh_at=send_at + 18000)
        e.tick()
        self.assertEqual(fake.sent, 1)
        self.assertEqual(self.store.get("schedule"), plan)
        self.assertIsNone(self.store.recent("attempts")[0]["detail"]["scheduleId"])
        self.engine(fake, now + 60).tick()
        self.assertEqual(fake.sent, 1)
        # 02:58 is too close to 05:00; wait, then execute the original plan.
        later = FakeRPC([raw(now + 36000, 0)])
        self.engine(later, now + 18000).tick()
        self.assertEqual(later.sent, 0)
        self.assertEqual(self.store.get("schedule"), plan)
        self.engine(later, send_at).tick()
        self.assertEqual(later.sent, 1)
        self.assertEqual(self.store.recent("attempts")[0]["detail"]["scheduleId"], plan["id"])

    def test_multiple_complete_automatic_cycles_before_distant_plan(self):
        plan = self.engine(FakeRPC([]), 100).set_schedule(60000)
        for now in (100, 18160, 36220):
            fake = FakeRPC([raw(now + 18000, 0)])
            self.engine(fake, now).tick()
            self.assertEqual(fake.sent, 1)
            self.assertEqual(self.store.get("schedule"), plan)

    def test_automatic_cycle_leaves_retry_and_uncertainty_margin(self):
        e = self.engine(FakeRPC([]), 100)
        e.set_schedule(20000)
        for now in (1819, 1820, 1821):
            with self.subTest(now=now):
                cycle, _, schedule_id = e.select_candidate(
                    fixtures.normalize(raw(now + 18000, 0)), None, now, False
                )
                self.assertEqual(cycle is not None, now == 1819)
                self.assertIsNone(schedule_id)

    def test_automatic_cycle_rechecks_time_after_preparation(self):
        fake = FakeRPC([raw(18100, 0)])
        e = self.engine(fake, 100)
        plan = e.set_schedule(18300)
        prepare = fake.prepare

        def delayed_prepare(cwd):
            e.sleeper(30)
            return prepare(cwd)

        fake.prepare = delayed_prepare
        e.tick()
        self.assertEqual(fake.sent, 0)
        self.assertEqual(self.store.get("schedule"), plan)

    def test_automatic_cycle_before_plan_respects_pause_limits_and_guard(self):
        plan = self.engine(FakeRPC([]), 100).set_schedule(60000)
        for paused, used, weekly, guard in (
            (True, 0, 20, 0),
            (False, 0, 100, 0),
            (False, 1, 20, 0),
            (False, 0, 20, 20000),
        ):
            with self.subTest(paused=paused, used=used, weekly=weekly, guard=guard):
                self.store.set("paused", paused)
                self.store.set("pollWhilePaused", True)
                self.store.set("guard:test", guard)
                fake = FakeRPC([raw(18100, used, weekly)])
                self.engine(fake, 100).tick()
                self.assertEqual(fake.sent, 0)
                self.assertEqual(self.store.get("schedule"), plan)

    def test_three_am_recovery_waits_for_three_thirty_with_rolling_reset(self):
        reset_at, send_at, refresh_at = 3 * 3600, 3 * 3600 + 30 * 60, 8 * 3600 + 30 * 60
        self.store.set("current", {"primary": {"resetsAt": reset_at, "usedPercent": 10}})
        # Empty quota may report a moving now + 5h timestamp until a request starts it.
        # Each full sample includes its immediate weekly follow-up; time itself
        # advances only at the original sixty-second polling boundary.
        values = [raw(reset_at)] + [
            raw(now + 18000, 0) for now in range(reset_at, send_at, 60) for _ in range(2)
        ]
        values += [
            raw(refresh_at, 0),
            raw(refresh_at, 0),
            raw(refresh_at + 1, 0),
            raw(refresh_at + 1, 0),
            raw(refresh_at, 1),
        ]
        fake = FakeRPC(values)
        e = self.engine(fake, reset_at - 60)
        plan = e.set_schedule(refresh_at=refresh_at)
        e.tick()
        for now in range(reset_at, send_at, 60):
            e.sleeper(60)
            e.tick()
            self.assertEqual(e.clock(), now)
            self.assertEqual(fake.sent, 0)
            self.assertEqual(self.store.get("schedule")["status"], "pending")
            self.assertEqual(e.timing()["sendAt"], send_at)
            self.assertEqual(e.next_poll, now + 60)
        e.sleeper(60)
        e.tick()
        self.assertEqual(fake.sent, 1)
        self.assertEqual(self.store.get("schedule")["status"], "submitted")
        attempt = self.store.recent("attempts")[0]
        self.assertEqual(attempt["detail"]["scheduleId"], plan["id"])
        self.assertEqual(attempt["detail"]["submissions"][0]["startedAt"], send_at)
        self.assertEqual(e.next_poll, send_at + 60)
        e.sleeper(60)
        e.tick()
        self.engine(fake, send_at + 120).tick()
        self.assertEqual(fake.sent, 1)
        self.assertEqual(len(self.store.recent("attempts")), 1)
        self.assertFalse(
            any(row["kind"] == "schedule_cancelled" for row in self.store.recent("events", 100))
        )

    def test_restart_preserves_plan_with_empty_or_unknown_cached_usage(self):
        for stopped in (False, True):
            for primary in ({"resetsAt": 300, "usedPercent": 0}, {"resetsAt": 300}):
                with self.subTest(stopped=stopped, primary=primary):
                    self.store.set("schedule", None)
                    self.store.set("connection", {})
                    self.store.set("current", {"primary": {"resetsAt": 149}})
                    fake = FakeRPC([raw(300, 0)])
                    e = self.engine(fake, 100)
                    plan = e.set_schedule(200)
                    self.store.set("current", {"primary": primary})
                    if stopped:
                        e.stop_connection()
                    restarted = self.engine(fake, 120)
                    self.assertEqual(self.store.get("schedule")["id"], plan["id"])
                    self.assertEqual(self.store.get("schedule")["status"], "pending")
                    restarted.tick()
                    self.assertEqual(fake.reads, 0 if stopped else 2)
                    self.assertEqual(fake.sent, 0)
                    self.assertEqual(self.store.get("schedule")["status"], "pending")

    def test_reconnect_clears_idle_plan_behind_reset_without_sending(self):
        fake = FakeRPC([raw(300, 0)])
        e = self.engine(fake, 100)
        plan = e.set_schedule(200)
        e.reconnect()
        e.tick()
        self.assertEqual(e.timing()["mode"], "auto")
        self.assertEqual(self.store.get("scheduleNotice")["id"], plan["id"])
        self.assertIn("恢复自动", self.store.get("scheduleNotice")["message"])
        self.assertEqual(fake.reads, 2)
        self.assertEqual(fake.sent, 0)
        self.assertEqual(e.next_poll, 160)
        e.reconnect()
        e.tick()
        self.assertEqual(
            len([r for r in self.store.recent("events") if r["kind"] == "schedule_cancelled"]), 1
        )

    def test_reconnect_preserves_idle_plan_equal_to_or_after_reset(self):
        for end in (199, 200):
            with self.subTest(end=end):
                self.store.set("current", {"primary": {"resetsAt": 149}})
                e = self.engine(FakeRPC([raw(end, 0)]), 100)
                e.set_schedule(200)
                e.reconnect()
                e.tick()
                self.assertEqual(e.timing()["mode"], "manual")

    def test_ordinary_poll_keeps_idle_plan_but_reconnect_revalidates(self):
        fake = FakeRPC([raw(149, 0), raw(300, 0)])
        e = self.engine(fake, 100)
        e.set_schedule(200)
        e.tick(check_only=True)
        e.tick(check_only=True)
        self.assertEqual(e.timing()["mode"], "manual")
        e.reconnect()
        e.tick()
        self.assertEqual(e.timing()["mode"], "auto")
        self.assertEqual(fake.sent, 0)

    def test_failed_reconnect_leaves_plan_and_notice_untouched(self):
        e = self.engine(FakeRPC([TimeoutError("offline")]), 100)
        e.set_schedule(200)
        e.reconnect()
        e.tick()
        self.assertEqual(e.timing()["mode"], "manual")
        self.assertIsNone(self.store.get("scheduleNotice"))

    def test_manual_check_network_recovery_also_revalidates_idle_plan(self):
        fake = FakeRPC([TimeoutError("offline"), raw(300, 0)])
        e = self.engine(fake, 100)
        e.set_schedule(200)
        e.request_check()
        e.tick()
        self.assertEqual(e.connection()["failures"], 1)
        e.sleeper(10)
        e.tick()
        self.assertEqual(e.timing()["mode"], "auto")
        self.assertTrue(e.linked)
        self.assertEqual(fake.sent, 0)
        self.assertEqual(e.next_poll, 170)

    def test_automatic_recovery_keeps_idle_plan_and_sends_on_next_eligible_poll(self):
        plan = self.engine(FakeRPC([]), 100).set_schedule(150)
        fake = FakeRPC([TimeoutError("offline"), raw(20000, 0)])
        e = self.engine(fake, 150)
        e.tick()
        e.sleeper(e.next_poll - e.clock())
        e.tick()
        self.assertEqual(self.store.get("schedule")["status"], "pending")
        self.assertEqual(fake.sent, 0)
        e.sleeper(e.next_poll - e.clock())
        e.tick()
        self.assertEqual(self.store.get("schedule")["status"], "submitted")
        self.assertEqual(self.store.recent("attempts")[0]["detail"]["scheduleId"], plan["id"])
        self.assertEqual(fake.sent, 1)

    def test_automatic_recovery_after_backoff_keeps_future_idle_plan(self):
        fake = FakeRPC([raw(20000, 0)])
        e = self.engine(fake, 100)
        plan = e.set_schedule(200)
        e.stop_connection(recoverable=True)
        e.sleeper(e.next_poll - e.clock())
        e.tick()
        self.assertEqual(self.store.get("schedule")["id"], plan["id"])
        self.assertEqual(self.store.get("schedule")["status"], "pending")
        self.assertEqual(fake.sent, 0)

    def test_due_schedule_sends_once_and_survives_restart(self):
        fake = FakeRPC([raw(149)])
        self.engine(fake, 100).set_schedule(150)
        self.engine(fake, 150).tick()
        self.assertEqual(fake.sent, 1)
        self.assertEqual(self.store.get("schedule")["status"], "submitted")
        other = FakeRPC([raw(149)])
        self.engine(other, 151).tick()
        self.assertEqual(other.sent, 0)

    def test_schedule_does_not_bypass_guard(self):
        self.store.claim("prior", "cycle:20000", 100, {})
        fake = FakeRPC([raw(149)])
        e = self.engine(fake, 110)
        e.set_schedule(150)
        self.engine(fake, 150).tick()
        self.assertEqual(fake.sent, 0)
        self.assertEqual(self.store.get("schedule")["status"], "pending")

    def test_schedule_waits_for_weekly_recovery(self):
        fake = FakeRPC([raw(149, 1, 100)])
        self.engine(fake, 100).set_schedule(150)
        self.engine(fake, 150).tick()
        self.assertEqual(fake.sent, 0)
        self.assertEqual(self.store.get("schedule")["status"], "pending")

    def test_schedule_pause_then_resume(self):
        fake = FakeRPC([raw(149)])
        self.engine(fake, 100).set_schedule(150)
        self.store.set("paused", True)
        self.engine(fake, 150).tick()
        self.assertEqual(fake.sent, 0)
        self.store.set("paused", False)
        self.engine(fake, 160).tick()
        self.assertEqual(fake.sent, 1)

    def test_clear_schedule_restores_automatic_policy(self):
        fake = FakeRPC([raw()])
        e = self.engine(fake, 100)
        e.set_schedule(150)
        e.set_schedule()
        e.tick()
        self.assertIsNone(self.store.get("schedule"))
        self.assertEqual(e.timing()["mode"], "auto")
        self.assertEqual(fake.sent, 0)

    def test_schedule_invalid_times(self):
        e = self.engine(FakeRPC([raw()]), 100)
        for value in [True, float("nan"), float("inf"), "150", 99, 100, 40000000]:
            with self.subTest(value=value), self.assertRaises(ValueError):
                e.set_schedule(value)

    def test_schedule_strictly_after_gpt_reset(self):
        e = self.engine(FakeRPC([raw()]), 100)
        for value in [148, 149]:
            with self.assertRaisesRegex(ValueError, "正常刷新"):
                e.set_schedule(value)
        e.set_schedule(150)
        self.assertEqual(e.timing()["minSendAt"], 150)

    def test_schedule_requires_known_reset_but_can_clear(self):
        e = self.engine(FakeRPC([raw()]), 100)
        self.store.set("current", None)
        with self.assertRaisesRegex(ValueError, "先检测"):
            e.set_schedule(150)
        self.assertIsNone(e.timing()["minSendAt"])
        e.set_schedule()

    def test_schedule_rechecks_changed_reset(self):
        e = self.engine(FakeRPC([raw()]), 100)
        self.store.set("current", {"primary": {"resetsAt": 200}})
        with self.assertRaises(ValueError):
            e.set_schedule(150)
        self.assertEqual(e.timing()["minSendAt"], 201)

    def test_expired_reset_requires_future_time(self):
        e = self.engine(FakeRPC([raw()]), 200)
        self.assertEqual(e.timing()["minSendAt"], 201)
        e.set_schedule(201)

    def test_schedule_edit_while_busy_is_rejected(self):
        e = self.engine(FakeRPC([raw()]), 100)
        with e.lock:
            with self.assertRaises(RuntimeError):
                e.set_schedule(150)

    def test_schedule_claim_is_consumed_before_send(self):
        e = self.engine(FakeRPC([raw()]), 100)
        plan = e.set_schedule(150)
        self.assertIsNotNone(self.store.claim("acct", "cycle:20000", 150, {}, plan["id"]))
        self.assertEqual(type(self.store)(self.store.path).get("schedule")["status"], "submitted")

    def test_replaced_schedule_cannot_be_claimed(self):
        e = self.engine(FakeRPC([raw()]), 100)
        old = e.set_schedule(150)
        e.set_schedule(200)
        self.assertIsNone(self.store.claim("acct", "cycle:20000", 150, {}, old["id"]))

    def test_unknown_scheduled_result_stops_after_bounded_retries(self):
        fake = FakeRPC([raw(149)], send_error=True)
        self.engine(fake, 100).set_schedule(150)
        self.engine(fake, 150).tick()
        self.engine(fake, 151).tick()
        self.assertEqual(fake.sent, 5)
        self.assertEqual(self.store.get("schedule")["status"], "submitted")

    def test_refresh_target_converts_to_send_time_and_persists(self):
        e = self.engine(FakeRPC([raw()]), 100)
        e.set_schedule(refresh_at=18180)
        self.assertEqual(e.timing()["sendAt"], 180)
        self.assertEqual(e.timing()["estimatedResetAt"], 18180)
        self.assertEqual(self.engine(FakeRPC([raw()]), 110).timing()["sendAt"], 180)
        self.assertEqual(e.timing()["minRefreshAt"], 18180)

    def test_refresh_target_rejects_seconds_and_invalid_types(self):
        e = self.engine(FakeRPC([raw()]), 100)
        for value in [True, "18180", float("nan"), float("inf"), 18181, 18060]:
            with self.subTest(value=value), self.assertRaises(ValueError):
                e.set_schedule(refresh_at=value)

    def test_refresh_target_respects_guard_and_upper_bound(self):
        e = self.engine(FakeRPC([raw()]), 100)
        self.store.claim("prior", "cycle:20000", 100, {})
        lower = e.timing()["minRefreshAt"]
        with self.assertRaises(ValueError):
            e.set_schedule(refresh_at=lower - 60)
        e.set_schedule(refresh_at=lower)
        upper = e.timing()["maxRefreshAt"]
        e.set_schedule(refresh_at=upper)
        with self.assertRaises(ValueError):
            e.set_schedule(refresh_at=upper + 60)


class ScheduleHTTPTests(unittest.TestCase):
    setUpClass = classmethod(fixtures.HTTPTests.setUpClass.__func__)
    tearDownClass = classmethod(fixtures.HTTPTests.tearDownClass.__func__)
    request = fixtures.HTTPTests.request

    def setUp(self):
        self.engine.store.set("current", {"primary": {"resetsAt": int(time.time()) + 3600}})

    def test_schedule_save_clear_and_status(self):
        _, page = self.request("GET", "/")
        headers = {"Origin": "http://127.0.0.1:18769", "X-Quota-Token": csrf_token(page)}
        target = (int(time.time()) // 60 + 1440) * 60
        self.assertEqual(
            self.request("POST", "/api/schedule", headers, json.dumps({"refreshAt": target}))[0],
            200,
        )
        status = json.loads(self.request("GET", "/api/status")[1])
        self.assertEqual(status["version"], VERSION)
        self.assertEqual(status["timing"]["sendAt"], target - 18000)
        self.assertEqual(status["timing"]["estimatedResetAt"], target)
        self.assertEqual(self.request("POST", "/api/schedule/clear", headers)[0], 200)
        self.assertIsNone(self.engine.store.get("schedule"))

    def test_schedule_endpoint_validation(self):
        _, page = self.request("GET", "/")
        headers = {"Origin": "http://127.0.0.1:18769", "X-Quota-Token": csrf_token(page)}
        for body in ["{}", "null", "[]", "bad", '{"sendAt":null}', '{"sendAt":-1}']:
            self.assertEqual(self.request("POST", "/api/schedule", headers, body)[0], 400)
        self.assertEqual(self.request("POST", "/api/schedule", body="{}")[0], 403)

    def test_banner_delay_setting_persists_and_requires_a_boolean(self):
        _, page = self.request("GET", "/")
        headers = {"Origin": "http://127.0.0.1:18769", "X-Quota-Token": csrf_token(page)}
        path = "/api/settings/delay-error-banner"
        self.assertFalse(json.loads(self.request("GET", "/api/status")[1])["delayErrorBanner"])
        self.assertEqual(self.request("POST", path, headers, '{"enabled":1}')[0], 400)
        try:
            self.assertEqual(self.request("POST", path, headers, '{"enabled":true}')[0], 200)
            self.assertIs(self.engine.store.get("delayErrorBanner"), True)
            self.assertTrue(json.loads(self.request("GET", "/api/status")[1])["delayErrorBanner"])
        finally:
            self.request("POST", path, headers, '{"enabled":false}')

    def test_http_rejects_before_and_equal_reset(self):
        _, page = self.request("GET", "/")
        headers = {"Origin": "http://127.0.0.1:18769", "X-Quota-Token": csrf_token(page)}
        reset = self.engine.store.get("current")["primary"]["resetsAt"]
        for value in [(reset + 18000) // 60 * 60 - 60, (reset + 18000) // 60 * 60]:
            code, body = self.request(
                "POST", "/api/schedule", headers, json.dumps({"refreshAt": value})
            )
            self.assertEqual(code, 400)
            self.assertIn("正常刷新", body)
        self.assertEqual(
            self.request(
                "POST",
                "/api/schedule",
                headers,
                json.dumps({"refreshAt": ((reset + 18000) // 60 + 1) * 60}),
            )[0],
            200,
        )

    def test_help_page_and_undecorated_home(self):
        code, help_page = self.request("GET", "/help")
        self.assertEqual(code, 200)
        for text in ["暂停 / 恢复运行", "重新检测", "选择时间", "恢复自动", "v" + VERSION]:
            self.assertIn(text, help_page)
        page = self.request("GET", "/")[1]
        self.assertNotIn("LOCAL AUTOMATION", page)
        self.assertNotIn("跟随服务器", page)
