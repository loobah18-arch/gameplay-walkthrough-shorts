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

    def test_slot_is_1700_utc_and_2230_ist_every_day(self):
        # IST has no DST: the slot never moves, winter or summer.
        for d in (date(2026, 12, 3), date(2026, 7, 15), date(2027, 3, 14), date(2026, 11, 1)):
            slot = publish_slot.slot_on(d)
            self.assertEqual(slot, utc(d.year, d.month, d.day, 17, 0), d)
            from zoneinfo import ZoneInfo
            ist = slot.astimezone(ZoneInfo("Asia/Kolkata"))
            self.assertEqual((ist.hour, ist.minute), (22, 30), d)
        gap = publish_slot.slot_on(date(2027, 3, 14)) - publish_slot.slot_on(date(2027, 3, 13))
        self.assertEqual(gap, timedelta(hours=24))
        ok, _ = publish_slot.spacing_ok(utc(2027, 3, 13, 17, 15), publish_slot.slot_on(date(2027, 3, 14)))
        self.assertTrue(ok)  # 23.75h and a new IST day

    def test_run_window_and_catchup(self):
        # Roblox-auto-shorts model: render release 90 min before the slot
        # (21:00 IST = 15:30 UTC), then a 12h late grace after the slot.
        last = utc(2026, 12, 2, 17, 5)
        for now, expect in [
            (utc(2026, 12, 3, 15, 29), False),  # 20:59 IST: 91 min before slot, too early
            (utc(2026, 12, 3, 15, 30), True),   # 21:00 IST: render release opens
            (utc(2026, 12, 3, 16, 57), True),   # 22:27 IST
            (utc(2026, 12, 3, 17, 0), True),    # 22:30 IST: at the slot
            (utc(2026, 12, 3, 17, 37), True),   # 23:07 IST: catch-up
            (utc(2026, 12, 3, 23, 0), True),    # 04:30 IST next day: within 12h grace
            (utc(2026, 12, 4, 5, 0), True),     # slot+12h exactly: last catch-up instant
            (utc(2026, 12, 4, 5, 1), False),    # grace closed; next release is hours away
            (utc(2026, 12, 4, 5, 56), False),   # the Dec-13-style morning stray: skip cheaply
        ]:
            self.assertEqual(publish_slot.plan(now, last)["proceed"], expect, now)

    def test_run_window_same_in_summer(self):
        last = utc(2026, 7, 14, 17, 3)
        self.assertFalse(publish_slot.plan(utc(2026, 7, 15, 15, 29), last)["proceed"])
        self.assertTrue(publish_slot.plan(utc(2026, 7, 15, 15, 37), last)["proceed"])
        self.assertTrue(publish_slot.plan(utc(2026, 7, 15, 17, 37), last)["proceed"])  # catch-up
        self.assertTrue(publish_slot.plan(utc(2026, 7, 15, 23, 7), last)["proceed"])   # 04:37 IST, grace
        self.assertFalse(publish_slot.plan(utc(2026, 7, 16, 5, 37), last)["proceed"])  # grace closed

    def test_one_per_ist_day(self):
        # Published 11:00 IST on Dec 3 (05:30 UTC): Dec 3 slot is blocked, Dec 4 is next.
        last = utc(2026, 12, 3, 5, 30)
        p = publish_slot.plan(utc(2026, 12, 3, 16, 57), last)
        self.assertFalse(p["proceed"])
        self.assertEqual(p["due_at"], utc(2026, 12, 4, 17, 0))

    def test_never_within_20h(self):
        # Last upload 23:30 IST Dec 3; 19h later is 18:30 IST Dec 4 (new IST day, still < 20h).
        last = utc(2026, 12, 3, 18, 0)
        ok, why = publish_slot.spacing_ok(last, utc(2026, 12, 4, 13, 0))
        self.assertFalse(ok)
        self.assertIn("20h", why)
        self.assertEqual(publish_slot.next_eligible_slot(utc(2026, 12, 4, 13, 0), last), utc(2026, 12, 4, 17, 0))

    def test_catchup_spacing_judged_at_publish_time(self):
        # Catch-up start 23:00 IST Dec 3, last upload 22:30 IST Dec 2: 24.5h, new IST day.
        last = utc(2026, 12, 2, 17, 0)
        self.assertTrue(publish_slot.plan(utc(2026, 12, 3, 17, 30), last)["proceed"])

    def test_preflight_decide_slot_mode_winter_and_summer(self):
        with tempfile.TemporaryDirectory() as tmp:
            hist = write_hist(tmp, utc(2026, 12, 2, 17, 0))
            self.assertFalse(decide(history_path=hist, now=utc(2026, 12, 3, 12, 30))["proceed"])
            self.assertFalse(decide(history_path=hist, now=utc(2026, 12, 3, 15, 29))["proceed"])
            r = decide(history_path=hist, now=utc(2026, 12, 3, 16, 57))
            self.assertTrue(r["proceed"])
            self.assertEqual(r["due_at"], "2026-12-03T17:00:00Z")
            self.assertEqual(r["next_cron"], "7,17,27,37,47,57 16,17,18 * * *")
            # Late catch-up that night still proceeds.
            self.assertTrue(decide(history_path=hist, now=utc(2026, 12, 3, 17, 37))["proceed"])
            # Summer is identical (IST has no DST).
            hist = write_hist(tmp, utc(2026, 7, 14, 17, 10))
            self.assertTrue(decide(history_path=hist, now=utc(2026, 7, 15, 16, 57))["proceed"])
            self.assertTrue(decide(history_path=hist, now=utc(2026, 7, 15, 17, 37))["proceed"])
            self.assertTrue(decide(history_path=hist, now=utc(2026, 7, 15, 18, 37))["proceed"])

    def test_preflight_slot_mode_without_history_keeps_window(self):
        with tempfile.TemporaryDirectory() as tmp:
            hist = write_hist(tmp, None)
            self.assertFalse(decide(history_path=hist, now=utc(2026, 12, 3, 9, 7))["proceed"])
            self.assertTrue(decide(history_path=hist, now=utc(2026, 12, 3, 15, 37))["proceed"])
            self.assertTrue(decide(history_path=hist, now=utc(2026, 12, 3, 17, 37))["proceed"])

    def test_schedule_updater_ist_slot_never_moves(self):
        with tempfile.TemporaryDirectory() as tmp:
            hist = write_hist(tmp, utc(2027, 3, 13, 17, 0))
            info = calculate_next_schedule(history_path=hist, now=utc(2027, 3, 13, 20, 0))
            self.assertEqual(info["due_at"], "2027-03-14T17:00:00Z")
            self.assertEqual(info["slot_cron_utc"], "0 17 * * *")
            self.assertEqual(info["cron"], "7,17,27,37,47,57 16,17,18 * * *")

    def test_candle_gate_layer0_matches_rule(self):
        self.assertEqual(MIN_UPLOAD_SPACING_HOURS, 20.0)
        g = CandleGate()
        # Same IST day (00:05 -> 23:50 IST) is blocked even after 23.75h.
        r = g.evaluate_upload_spacing(23.75, last_published_at=utc(2026, 12, 3, 18, 35), now=utc(2026, 12, 4, 18, 20))
        self.assertFalse(r["can_upload"])
        self.assertEqual(r["decision"], "UPLOAD_BLOCKED_SAME_IST_DAY")
        self.assertFalse(g.evaluate_upload_spacing(19.0, max_inline_wait_hours=0.0)["can_upload"])
        r = g.evaluate_upload_spacing(24.0, last_published_at=utc(2026, 12, 2, 17, 0), now=utc(2026, 12, 3, 17, 0))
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

    def test_wait_for_slot_refuses_too_late_or_repeat_but_allows_catchup(self):
        with tempfile.TemporaryDirectory() as tmp:
            hist = write_hist(tmp, utc(2026, 12, 2, 17, 0))
            # Catch-up renders publish immediately, up to slot+12h (roblox grace).
            ok, why = publish_slot.wait_for_slot(hist, now_fn=lambda: utc(2026, 12, 3, 17, 19), sleep_fn=lambda s: None)
            self.assertTrue(ok, why)
            ok, why = publish_slot.wait_for_slot(hist, now_fn=lambda: utc(2026, 12, 4, 4, 40), sleep_fn=lambda s: None)
            self.assertTrue(ok, why)  # slot+700 min (04:10 IST)
            ok, _ = publish_slot.wait_for_slot(hist, now_fn=lambda: utc(2026, 12, 4, 5, 1), sleep_fn=lambda s: None)
            self.assertFalse(ok)  # slot+721 min: grace closed (too early for next slot)
            # Render crossing IST midnight belongs to yesterday's catch-up.
            ok, why = publish_slot.wait_for_slot(hist, now_fn=lambda: utc(2026, 12, 3, 18, 35), sleep_fn=lambda s: None)
            self.assertTrue(ok, why)  # 00:05 IST Dec 4
            # Too early for today's slot (render done >150 min before it).
            ok, _ = publish_slot.wait_for_slot(hist, now_fn=lambda: utc(2026, 12, 3, 14, 0), sleep_fn=lambda s: None)
            self.assertFalse(ok)
            # History already shows today's publish (another run got there first).
            hist = write_hist(tmp, utc(2026, 12, 3, 17, 1))
            ok, why = publish_slot.wait_for_slot(hist, now_fn=lambda: utc(2026, 12, 3, 17, 5), sleep_fn=lambda s: None)
            self.assertFalse(ok)
            self.assertIn("IST day", why)

    def test_has_published_today_uses_ist_date_and_ignores_unpublished(self):
        with tempfile.TemporaryDirectory() as tmp:
            hist = write_hist(tmp, utc(2026, 12, 8, 17, 0))  # 22:30 IST Dec 8
            # 18:00 UTC = 23:30 IST on Dec 8 -> published today.
            self.assertTrue(publish_slot.has_published_today(hist, now=utc(2026, 12, 8, 18, 0)))
            # 18:29 UTC = 23:59 IST Dec 8 -> still today in IST.
            self.assertTrue(publish_slot.has_published_today(hist, now=utc(2026, 12, 8, 18, 29)))
            # 18:30 UTC = 00:00 IST Dec 9 -> no longer today.
            self.assertFalse(publish_slot.has_published_today(hist, now=utc(2026, 12, 8, 18, 30)))
            # An unpublished render must not count as the day's upload.
            hist.write_text(json.dumps([{
                "timestamp": utc(2026, 12, 8, 17, 0).isoformat(),
                "youtube_id": "", "published": False, "status": "ready_for_upload",
            }]))
            self.assertFalse(publish_slot.has_published_today(hist, now=utc(2026, 12, 8, 18, 0)))

    def test_wait_for_slot_summer_day(self):
        with tempfile.TemporaryDirectory() as tmp:
            hist = write_hist(tmp, utc(2027, 3, 13, 17, 0))
            clock = [utc(2027, 3, 14, 16, 45)]  # 22:15 IST, 15 min before the slot

            def sleep(s):
                clock[0] += timedelta(seconds=s)

            ok, why = publish_slot.wait_for_slot(hist, now_fn=lambda: clock[0], sleep_fn=sleep)
            self.assertTrue(ok, why)
            self.assertEqual(clock[0], utc(2027, 3, 14, 17, 0))

    def test_render_deadline_capped_by_slot(self):
        # 16:57 UTC (slot-3), publish deadline slot+720, 10 min margin -> 713 min.
        self.assertEqual(publish_slot.render_deadline_seconds(utc(2026, 12, 3, 16, 57)), 713 * 60)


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
