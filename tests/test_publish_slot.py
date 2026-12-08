import json
import os
import tempfile
import unittest
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from core import phone_route, publish_slot
from core.candle_gate import MIN_UPLOAD_SPACING_HOURS, CandleGate
from core.preflight_gate import decide
from core.schedule_updater import calculate_next_schedule
from core.video_renderer import VideoRenderer


def utc(*a):
    return datetime(*a, tzinfo=timezone.utc)


def write_hist(tmp, ts):
    hist = Path(tmp) / "upload_history.json"
    recs = [] if ts is None else [{
        "timestamp": ts.isoformat(), "youtube_id": "ytX", "published": True, "status": "published",
    }]
    hist.write_text(json.dumps(recs))
    return hist


SLOT_ENV = {k: v for k, v in os.environ.items() if not k.startswith(("SLOT_", "PUBLISH_SLOT"))}


class TestSlotTimes(unittest.TestCase):
    def setUp(self):
        self._env = patch.dict(os.environ, SLOT_ENV, clear=True)
        self._env.start()

    def tearDown(self):
        self._env.stop()

    def test_est_slot_is_1700_utc_and_2230_ist(self):
        slot = publish_slot.slot_on(date(2026, 12, 3))
        self.assertEqual(slot, utc(2026, 12, 3, 17, 0))
        from zoneinfo import ZoneInfo
        ist = slot.astimezone(ZoneInfo("Asia/Kolkata"))
        self.assertEqual((ist.hour, ist.minute), (22, 30))

    def test_edt_slot_is_1600_utc(self):
        self.assertEqual(publish_slot.slot_on(date(2026, 7, 15)), utc(2026, 7, 15, 16, 0))

    def test_spring_forward_day(self):
        # 2027-03-14: clocks jump 02:00 EST -> 03:00 EDT; noon is already EDT.
        self.assertEqual(publish_slot.slot_on(date(2027, 3, 13)), utc(2027, 3, 13, 17, 0))
        self.assertEqual(publish_slot.slot_on(date(2027, 3, 14)), utc(2027, 3, 14, 16, 0))
        gap = publish_slot.slot_on(date(2027, 3, 14)) - publish_slot.slot_on(date(2027, 3, 13))
        self.assertEqual(gap, timedelta(hours=23))
        ok, _ = publish_slot.spacing_ok(utc(2027, 3, 13, 17, 15), publish_slot.slot_on(date(2027, 3, 14)))
        self.assertTrue(ok)  # 22.75h and a new ET day

    def test_fall_back_day(self):
        # 2026-11-01: clocks fall 02:00 EDT -> 01:00 EST; noon is EST.
        self.assertEqual(publish_slot.slot_on(date(2026, 10, 31)), utc(2026, 10, 31, 16, 0))
        self.assertEqual(publish_slot.slot_on(date(2026, 11, 1)), utc(2026, 11, 1, 17, 0))
        gap = publish_slot.slot_on(date(2026, 11, 1)) - publish_slot.slot_on(date(2026, 10, 31))
        self.assertEqual(gap, timedelta(hours=25))

    def test_run_window_est(self):
        last = utc(2026, 12, 2, 17, 5)
        for now, expect in [
            (utc(2026, 12, 3, 15, 37), False),  # 83 min before
            (utc(2026, 12, 3, 16, 7), True),    # 53 min before (:07 run)
            (utc(2026, 12, 3, 16, 37), True),   # 23 min before (:37 run)
            (utc(2026, 12, 3, 16, 52), False),  # 8 min before: too late to render
            (utc(2026, 12, 3, 17, 7), False),
        ]:
            self.assertEqual(publish_slot.plan(now, last)["proceed"], expect, now)

    def test_run_window_edt(self):
        last = utc(2026, 7, 14, 16, 3)
        self.assertFalse(publish_slot.plan(utc(2026, 7, 15, 14, 37), last)["proceed"])
        self.assertTrue(publish_slot.plan(utc(2026, 7, 15, 15, 7), last)["proceed"])
        self.assertTrue(publish_slot.plan(utc(2026, 7, 15, 15, 37), last)["proceed"])
        self.assertFalse(publish_slot.plan(utc(2026, 7, 15, 16, 7), last)["proceed"])

    def test_run_window_on_dst_change_days(self):
        # Spring forward: yesterday's 17:00 UTC slot, today's is 16:00 UTC.
        last = utc(2027, 3, 13, 17, 0)
        self.assertTrue(publish_slot.plan(utc(2027, 3, 14, 15, 37), last)["proceed"])
        self.assertFalse(publish_slot.plan(utc(2027, 3, 14, 16, 37), last)["proceed"])
        # Fall back: yesterday's 16:00 UTC slot, today's is 17:00 UTC.
        last = utc(2026, 10, 31, 16, 0)
        self.assertFalse(publish_slot.plan(utc(2026, 11, 1, 15, 37), last)["proceed"])
        self.assertTrue(publish_slot.plan(utc(2026, 11, 1, 16, 37), last)["proceed"])

    def test_one_per_et_day(self):
        # Published 00:30 EST on Dec 3 (05:30 UTC): Dec 3 slot is blocked, Dec 4 is next.
        last = utc(2026, 12, 3, 5, 30)
        p = publish_slot.plan(utc(2026, 12, 3, 16, 37), last)
        self.assertFalse(p["proceed"])
        self.assertEqual(p["due_at"], utc(2026, 12, 4, 17, 0))

    def test_never_within_20h(self):
        # 23:00 EST Dec 2 = 04:00 UTC Dec 3: new ET day at the Dec 3 slot, but only 13h.
        last = utc(2026, 12, 3, 4, 0)
        ok, why = publish_slot.spacing_ok(last, utc(2026, 12, 3, 17, 0))
        self.assertFalse(ok)
        self.assertIn("20h", why)
        self.assertEqual(publish_slot.next_eligible_slot(utc(2026, 12, 3, 10, 0), last), utc(2026, 12, 4, 17, 0))

    def test_spacing_judged_at_publish_time(self):
        # At 16:07 UTC only 19.1h have passed, but at the 17:00 slot it is 20h exactly.
        last = utc(2026, 12, 2, 21, 0)
        self.assertTrue(publish_slot.plan(utc(2026, 12, 3, 16, 7), last)["proceed"])

    def test_preflight_decide_slot_mode_est_and_edt(self):
        with tempfile.TemporaryDirectory() as tmp:
            hist = write_hist(tmp, utc(2026, 12, 2, 3, 28))
            self.assertFalse(decide(history_path=hist, now=utc(2026, 12, 3, 12, 30))["proceed"])
            r = decide(history_path=hist, now=utc(2026, 12, 3, 16, 37))
            self.assertTrue(r["proceed"])
            self.assertEqual(r["due_at"], "2026-12-03T17:00:00Z")
            self.assertEqual(r["next_cron"], "7,37 * * * *")
            hist = write_hist(tmp, utc(2026, 7, 14, 16, 10))
            self.assertTrue(decide(history_path=hist, now=utc(2026, 7, 15, 15, 37))["proceed"])
            self.assertFalse(decide(history_path=hist, now=utc(2026, 7, 15, 16, 37))["proceed"])

    def test_preflight_slot_mode_without_history_keeps_window(self):
        with tempfile.TemporaryDirectory() as tmp:
            hist = write_hist(tmp, None)
            self.assertFalse(decide(history_path=hist, now=utc(2026, 12, 3, 9, 7))["proceed"])
            self.assertTrue(decide(history_path=hist, now=utc(2026, 12, 3, 16, 37))["proceed"])

    def test_schedule_updater_follows_dst(self):
        with tempfile.TemporaryDirectory() as tmp:
            hist = write_hist(tmp, utc(2027, 3, 13, 17, 0))
            info = calculate_next_schedule(history_path=hist, now=utc(2027, 3, 13, 20, 0))
            self.assertEqual(info["due_at"], "2027-03-14T16:00:00Z")
            self.assertEqual(info["slot_cron_utc"], "0 16 * * *")
            self.assertEqual(info["cron"], "7,37 * * * *")

    def test_candle_gate_layer0_matches_rule(self):
        self.assertEqual(MIN_UPLOAD_SPACING_HOURS, 20.0)
        g = CandleGate()
        # Same ET day (00:05 -> 23:50 EST) is blocked even after 23.75h.
        r = g.evaluate_upload_spacing(23.75, last_published_at=utc(2026, 12, 3, 5, 5), now=utc(2026, 12, 4, 4, 50))
        self.assertFalse(r["can_upload"])
        self.assertEqual(r["decision"], "UPLOAD_BLOCKED_SAME_ET_DAY")
        self.assertFalse(g.evaluate_upload_spacing(19.0, max_inline_wait_hours=0.0)["can_upload"])
        r = g.evaluate_upload_spacing(21.0, last_published_at=utc(2026, 12, 2, 20, 0), now=utc(2026, 12, 3, 17, 0))
        self.assertTrue(r["can_upload"])

    def test_wait_for_slot_sleeps_then_publishes(self):
        clock = [utc(2026, 12, 3, 16, 31)]
        slept = []

        def sleep(s):
            slept.append(s)
            clock[0] += timedelta(seconds=s)

        with tempfile.TemporaryDirectory() as tmp:
            hist = write_hist(tmp, utc(2026, 12, 2, 17, 0))
            ok, why = publish_slot.wait_for_slot(hist, now_fn=lambda: clock[0], sleep_fn=sleep)
        self.assertTrue(ok, why)
        self.assertEqual(clock[0], utc(2026, 12, 3, 17, 0))
        self.assertAlmostEqual(sum(slept), 29 * 60)

    def test_wait_for_slot_refuses_late_or_repeat(self):
        with tempfile.TemporaryDirectory() as tmp:
            hist = write_hist(tmp, utc(2026, 12, 2, 17, 0))
            ok, _ = publish_slot.wait_for_slot(hist, now_fn=lambda: utc(2026, 12, 3, 17, 21), sleep_fn=lambda s: None)
            self.assertFalse(ok)
            ok, _ = publish_slot.wait_for_slot(hist, now_fn=lambda: utc(2026, 12, 3, 17, 19), sleep_fn=lambda s: None)
            self.assertTrue(ok)
            # History already shows today's publish (another run got there first).
            hist = write_hist(tmp, utc(2026, 12, 3, 17, 1))
            ok, why = publish_slot.wait_for_slot(hist, now_fn=lambda: utc(2026, 12, 3, 17, 5), sleep_fn=lambda s: None)
            self.assertFalse(ok)
            self.assertIn("ET day", why)

    def test_has_published_today_uses_et_date_and_ignores_unpublished(self):
        with tempfile.TemporaryDirectory() as tmp:
            hist = write_hist(tmp, utc(2026, 12, 8, 17, 0))
            # 18:00 UTC = 13:00 ET on Dec 8 -> published today.
            self.assertTrue(publish_slot.has_published_today(hist, now=utc(2026, 12, 8, 18, 0)))
            # 03:00 UTC Dec 9 = 22:00 ET Dec 8 -> still today in ET.
            self.assertTrue(publish_slot.has_published_today(hist, now=utc(2026, 12, 9, 3, 0)))
            # 05:00 UTC Dec 9 = 00:00 ET Dec 9 -> no longer today.
            self.assertFalse(publish_slot.has_published_today(hist, now=utc(2026, 12, 9, 5, 0)))
            # An unpublished render must not count as the day's upload.
            hist.write_text(json.dumps([{
                "timestamp": utc(2026, 12, 8, 17, 0).isoformat(),
                "youtube_id": "", "published": False, "status": "ready_for_upload",
            }]))
            self.assertFalse(publish_slot.has_published_today(hist, now=utc(2026, 12, 8, 18, 0)))

    def test_wait_for_slot_edt_and_dst_day(self):
        with tempfile.TemporaryDirectory() as tmp:
            hist = write_hist(tmp, utc(2027, 3, 13, 17, 0))
            clock = [utc(2027, 3, 14, 15, 45)]

            def sleep(s):
                clock[0] += timedelta(seconds=s)

            ok, why = publish_slot.wait_for_slot(hist, now_fn=lambda: clock[0], sleep_fn=sleep)
            self.assertTrue(ok, why)
            self.assertEqual(clock[0], utc(2027, 3, 14, 16, 0))

    def test_render_deadline_capped_by_slot(self):
        # 16:37 UTC, slot 17:00, publish window closes 17:20, 10 min margin -> 33 min.
        self.assertEqual(publish_slot.render_deadline_seconds(utc(2026, 12, 3, 16, 37)), 33 * 60)


class TestPhoneWait(unittest.TestCase):
    STATUS_OFF = {"Peer": {"k": {"HostName": "pixel", "DNSName": "pixel.tail1.ts.net.",
                                 "TailscaleIPs": ["100.64.0.9"], "ExitNodeOption": True, "Online": False}}}
    STATUS_ON = {"Peer": {"k": {**STATUS_OFF["Peer"]["k"], "Online": True}}}

    def test_find_peer_by_ip_host_or_dns(self):
        for n in ["100.64.0.9", "pixel", "pixel.tail1.ts.net"]:
            self.assertIsNotNone(phone_route.find_peer(self.STATUS_ON, n))
        self.assertTrue(phone_route.is_online(self.STATUS_ON, "pixel"))
        self.assertFalse(phone_route.is_online(self.STATUS_OFF, "pixel"))
        self.assertEqual(phone_route.resolve_exit_node(self.STATUS_OFF), "100.64.0.9")

    def test_waits_until_phone_comes_online(self):
        t = [0.0]
        seq = [self.STATUS_OFF, self.STATUS_OFF, self.STATUS_ON]

        def sleep(s):
            t[0] += s

        ok = phone_route.wait_until_online("pixel", 600, status_fn=lambda: seq.pop(0) if len(seq) > 1 else seq[0],
                                           sleep_fn=sleep, clock=lambda: t[0])
        self.assertTrue(ok)
        self.assertEqual(t[0], 40.0)

    def test_gives_up_after_ten_minutes(self):
        t = [0.0]

        def sleep(s):
            t[0] += s

        ok = phone_route.wait_until_online("pixel", 600, status_fn=lambda: self.STATUS_OFF,
                                           sleep_fn=sleep, clock=lambda: t[0])
        self.assertFalse(ok)
        self.assertEqual(t[0], 600.0)

    def test_renderer_falls_back_to_cookies_when_phone_offline(self):
        VideoRenderer._phone_wait_left = 0.0
        with patch.dict(os.environ, {"PHONE_EXIT_NODE": "pixel"}), \
                patch("core.phone_route.tailscale_status", return_value=self.STATUS_OFF), \
                patch("core.video_renderer.subprocess.run") as run:
            self.assertFalse(VideoRenderer._phone_route(True))
            self.assertFalse(VideoRenderer._phone_on)
            VideoRenderer._phone_route(False)
            run.assert_not_called()  # never routes to an offline exit node
        VideoRenderer._phone_wait_left = None

    def test_renderer_routes_when_phone_online(self):
        VideoRenderer._phone_wait_left = None
        with patch.dict(os.environ, {"PHONE_EXIT_NODE": "pixel"}), \
                patch("core.phone_route.tailscale_status", return_value=self.STATUS_ON), \
                patch("core.video_renderer.time.sleep"), \
                patch("core.video_renderer.subprocess.run") as run:
            run.return_value.returncode = 0
            self.assertTrue(VideoRenderer._phone_route(True))
            VideoRenderer._phone_route(False)
            self.assertEqual(run.call_count, 2)
            self.assertFalse(VideoRenderer._phone_on)
        VideoRenderer._phone_wait_left = None


if __name__ == "__main__":
    unittest.main()
