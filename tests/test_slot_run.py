"""
slot_run: a workflow_dispatch with slot_run=true behaves exactly like a scheduled run
(slot window, early wait, wait for the slot, every gate), never like a manual/forced run.
"""
import io
import json
import os
import re
import tempfile
import unittest
from contextlib import redirect_stdout
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import yaml

from core import preflight_gate, publish_slot
from core.preflight_gate import decide, wait_for_run_window

ROOT = Path(__file__).resolve().parent.parent
WORKFLOW = ROOT / ".github" / "workflows" / "daily_walkthrough_short.yml"
CLEAN_ENV = {k: v for k, v in os.environ.items()
             if not k.startswith(("SLOT_", "PUBLISH_SLOT", "PREFLIGHT_", "BLOCK_", "GITHUB_"))}

WINTER = date(2026, 12, 4)   # slot 17:00 UTC (22:30 IST)
SUMMER = date(2027, 7, 15)   # slot 17:00 UTC (IST has no DST)


def utc(*a):
    return datetime(*a, tzinfo=timezone.utc)


def write_hist(tmp, *stamps):
    hist = Path(tmp) / "upload_history.json"
    hist.write_text(json.dumps([
        {"timestamp": ts.isoformat(), "youtube_id": f"yt{i}", "published": True, "status": "published"}
        for i, ts in enumerate(stamps)
    ]))
    return hist


class FakeClock:
    def __init__(self, start):
        self.now = start
        self.slept = 0.0

    def __call__(self):
        return self.now

    def sleep(self, s):
        self.slept += s
        self.now += timedelta(seconds=s)


class _Env(unittest.TestCase):
    def setUp(self):
        self._env = patch.dict(os.environ, CLEAN_ENV, clear=True)
        self._env.start()

    def tearDown(self):
        self._env.stop()


class TestEarlyWaitSeconds(_Env):
    def test_wait_is_until_window_open_capped_at_one_chunk(self):
        # Window opens at slot-10 min (22:20 IST); one chunk is 240 min.
        for day in (WINTER, SUMMER):
            slot = publish_slot.slot_on(day)
            self.assertEqual(publish_slot.early_wait_seconds(slot - timedelta(minutes=250)), 240 * 60)
            self.assertEqual(publish_slot.early_wait_seconds(slot - timedelta(minutes=120)), 110 * 60)
            self.assertEqual(publish_slot.early_wait_seconds(slot - timedelta(minutes=11)), 60)

    def test_in_window_or_after_slot_does_not_wait(self):
        slot = publish_slot.slot_on(WINTER)
        self.assertEqual(publish_slot.early_wait_seconds(slot - timedelta(minutes=10)), 0)
        self.assertEqual(publish_slot.early_wait_seconds(slot - timedelta(minutes=3)), 0)
        self.assertEqual(publish_slot.early_wait_seconds(slot + timedelta(minutes=5)), 0)

    def test_cap_fits_gate_timeout(self):
        wf = yaml.safe_load(WORKFLOW.read_text())
        gate_timeout = wf["jobs"]["preflight_gate"]["timeout-minutes"]
        cap = int(wf["jobs"]["preflight_gate"]["steps"][-1]["env"]["SLOT_EARLY_WAIT_MAX_MINUTES"])
        self.assertEqual(cap, publish_slot.early_wait_max_minutes())
        self.assertGreaterEqual(gate_timeout, cap + 10)  # checkout/setup/pip headroom


class TestWaitForRunWindow(_Env):
    def test_early_run_waits_then_proceeds(self):
        slot = publish_slot.slot_on(WINTER)
        with tempfile.TemporaryDirectory() as tmp:
            hist = write_hist(tmp, slot - timedelta(days=1, minutes=-3))
            clock = FakeClock(slot - timedelta(minutes=120))
            with redirect_stdout(io.StringIO()):
                res = wait_for_run_window(hist, now_fn=clock, sleep_fn=clock.sleep)
            self.assertIsNone(res)
            self.assertAlmostEqual(clock.slept, 110 * 60, delta=1)
            self.assertGreaterEqual(clock.now, slot - timedelta(minutes=10))
            after = decide(history_path=hist, now=clock.now, state_file=Path(tmp) / "s.json")
            self.assertTrue(after["proceed"], after["reason"])

    def test_early_run_beyond_one_chunk_chains_successor(self):
        slot = publish_slot.slot_on(WINTER)
        with tempfile.TemporaryDirectory() as tmp:
            hist = write_hist(tmp, slot - timedelta(days=1))
            clock = FakeClock(slot - timedelta(minutes=300))  # window opens in 290 min
            calls = []
            with redirect_stdout(io.StringIO()):
                res = wait_for_run_window(
                    hist, now_fn=clock, sleep_fn=clock.sleep,
                    dispatch_fn=lambda: calls.append(1) or True,
                )
            self.assertIsNotNone(res)
            self.assertFalse(res["proceed"])
            self.assertIn("Chained", res["reason"])
            self.assertEqual(calls, [1])
            self.assertAlmostEqual(clock.slept, 240 * 60, delta=1)
            self.assertEqual(clock.now, slot - timedelta(minutes=60))

    def test_chain_dispatch_failure_is_reported_not_silent(self):
        slot = publish_slot.slot_on(WINTER)
        with tempfile.TemporaryDirectory() as tmp:
            hist = write_hist(tmp, slot - timedelta(days=1))
            clock = FakeClock(slot - timedelta(minutes=300))
            with redirect_stdout(io.StringIO()):
                res = wait_for_run_window(
                    hist, now_fn=clock, sleep_fn=clock.sleep, dispatch_fn=lambda: False,
                )
            self.assertFalse(res["proceed"])
            self.assertIn("FAILED", res["reason"])

    def test_early_run_skips_at_once_when_already_published_today(self):
        slot = publish_slot.slot_on(WINTER)
        with tempfile.TemporaryDirectory() as tmp:
            # Published today at 19:00 IST (manual run): no wait, no chain, skip.
            hist = write_hist(tmp, slot - timedelta(hours=3, minutes=30))
            clock = FakeClock(slot - timedelta(minutes=120))
            calls = []
            res = wait_for_run_window(
                hist, now_fn=clock, sleep_fn=clock.sleep,
                dispatch_fn=lambda: calls.append(1) or True,
            )
            self.assertIsNotNone(res)
            self.assertFalse(res["proceed"])
            self.assertEqual(clock.slept, 0)
            self.assertEqual(calls, [])

    def test_run_within_one_chunk_waits_then_proceeds(self):
        slot = publish_slot.slot_on(WINTER)
        with tempfile.TemporaryDirectory() as tmp:
            hist = write_hist(tmp)
            clock = FakeClock(slot - timedelta(minutes=200))  # opens in 190 min < chunk
            with redirect_stdout(io.StringIO()):
                self.assertIsNone(wait_for_run_window(hist, now_fn=clock, sleep_fn=clock.sleep))
            self.assertAlmostEqual(clock.slept, 190 * 60, delta=1)
            self.assertTrue(decide(history_path=hist, now=clock.now)["proceed"])


class TestGateMain(_Env):
    def _run_main(self, env, decide_result):
        out = Path(tempfile.mkdtemp()) / "out"
        env = {**env, "GITHUB_OUTPUT": str(out), "SLOT_EARLY_WAIT": "true"}
        with patch.dict(os.environ, env), \
                patch.object(preflight_gate, "decide", return_value=decide_result) as d, \
                patch.object(preflight_gate, "wait_for_run_window", return_value=None) as w, \
                patch.object(preflight_gate, "build_youtube_client", None), \
                patch.object(preflight_gate, "_recent_download_block", return_value=None), \
                patch("sys.argv", ["preflight_gate.py"]), redirect_stdout(io.StringIO()) as buf:
            preflight_gate.main()
        return out.read_text(), d, w, buf.getvalue()

    SKIP = {"proceed": False, "elapsed_hours": 1.0, "last_video_id": "x", "remaining_seconds": 60,
            "due_at": "", "next_cron": "50,57 16 * * *", "reason": "⏳ Not yet"}

    def test_slot_run_is_never_bypassed(self):
        # Even if PREFLIGHT_BYPASS were somehow true, a slot run gets the full gate.
        out, d, w, _ = self._run_main({"SLOT_RUN": "true", "PREFLIGHT_BYPASS": "true"}, self.SKIP)
        self.assertIn("proceed=false", out)
        d.assert_called_once()
        w.assert_called_once()

    def test_plain_manual_dispatch_still_bypasses(self):
        out, d, w, text = self._run_main({"SLOT_RUN": "false", "PREFLIGHT_BYPASS": "true"}, self.SKIP)
        self.assertIn("proceed=true", out)
        self.assertIn("PREFLIGHT_BYPASS", text)
        d.assert_not_called()
        w.assert_not_called()

    def test_slot_run_honours_download_backoff(self):
        ok = {**self.SKIP, "proceed": True, "reason": "ok"}
        out = Path(tempfile.mkdtemp()) / "out"
        with patch.dict(os.environ, {"SLOT_RUN": "true", "PREFLIGHT_BYPASS": "false", "GITHUB_OUTPUT": str(out)}), \
                patch.object(preflight_gate, "decide", return_value=ok), \
                patch.object(preflight_gate, "wait_for_run_window", return_value=None), \
                patch.object(preflight_gate, "build_youtube_client", None), \
                patch.object(preflight_gate, "_recent_download_block", return_value="blocked"), \
                redirect_stdout(io.StringIO()):
            preflight_gate.main()
        self.assertIn("proceed=false", out.read_text())


def _gh_eval(expr, event_name, inputs):
    """Tiny evaluator for the ${{ }} expressions used here (==, !=, &&, ||, true/false, null inputs)."""
    body = re.fullmatch(r"\$\{\{\s*(.*?)\s*\}\}", expr.strip()).group(1)
    py = body.replace("&&", " and ").replace("||", " or ")
    py = re.sub(r"\btrue\b", "True", re.sub(r"\bfalse\b", "False", py))
    ctx = {"github": SimpleNamespace(event_name=event_name),
           "inputs": SimpleNamespace(**{k: inputs.get(k) for k in ("slot_run", "force_run", "publish_to_youtube", "game")})}
    return bool(eval(py, {"__builtins__": {}}, ctx))


class TestWorkflowWiring(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.wf = yaml.safe_load(WORKFLOW.read_text())
        cls.on = cls.wf[True] if True in cls.wf else cls.wf["on"]
        cls.gate_env = cls.wf["jobs"]["preflight_gate"]["steps"][-1]["env"]
        steps = cls.wf["jobs"]["daily_walkthrough_short"]["steps"]
        cls.clip_env = next(s for s in steps if "cli.py daily-job" in s.get("run", ""))["env"]

    def test_slot_run_input(self):
        inp = self.on["workflow_dispatch"]["inputs"]["slot_run"]
        self.assertEqual(inp["type"], "boolean")
        self.assertIs(inp["default"], False)

    CASES = {
        # name: (event, inputs, slot_run, bypass, force, slot_wait)
        "schedule": ("schedule", {}, True, False, False, True),
        "slot_run": ("workflow_dispatch", {"slot_run": True, "force_run": False}, True, False, False, True),
        "slot_run+force": ("workflow_dispatch", {"slot_run": True, "force_run": True}, True, False, False, True),
        "manual": ("workflow_dispatch", {"slot_run": False, "force_run": False}, False, True, False, False),
        "forced": ("workflow_dispatch", {"slot_run": False, "force_run": True}, False, True, True, False),
    }

    def test_expressions(self):
        for name, (ev, inputs, slot, bypass, force, wait) in self.CASES.items():
            with self.subTest(name):
                self.assertEqual(_gh_eval(self.gate_env["SLOT_RUN"], ev, inputs), slot)
                self.assertEqual(_gh_eval(self.gate_env["PREFLIGHT_BYPASS"], ev, inputs), bypass)
                self.assertEqual(_gh_eval(self.clip_env["FORCE_RUN"], ev, inputs), force)
                self.assertEqual(_gh_eval(self.clip_env["SLOT_WAIT"], ev, inputs), wait)

    def test_concurrency_serialises_cron_and_dispatch(self):
        conc = self.wf["concurrency"]
        self.assertIn("github.ref", conc["group"])
        self.assertNotIn("event_name", conc["group"])
        self.assertNotIn("run_id", conc["group"])
        self.assertIs(conc["cancel-in-progress"], False)

    def test_crons_are_ist_evening_primary_plus_catchup_only(self):
        crons = [c["cron"] for c in self.on["schedule"]]
        self.assertEqual(crons, ["57 2,8,14 * * *", "50,57 16 * * *", "7,37 17 * * *", "7 18 * * *"])
        fires = []
        for c in crons:
            mins, hours = c.split()[:2]
            hs = range(24) if hours == "*" else [int(h) for h in hours.split(",")]
            ms = [int(m) for m in mins.split(",")]
            self.assertTrue(all(m not in (0, 30) for m in ms), c)
            fires += [(h, m) for h in hs for m in ms]
        self.assertEqual(len(fires), 8)  # 3 chain starters + 5 evening fires
        # Every evening fire lands in the IST run window [22:20, IST midnight) and
        # proceeds (assuming yesterday's upload): primary fires before the slot,
        # the rest catch-up. Starter fires are hours early: each starts the chain.
        last = utc(2026, 12, 2, 17, 0)
        for day in (WINTER, SUMMER):
            slot = publish_slot.slot_on(day)
            offsets = [((utc(day.year, day.month, day.day, h, m) - slot).total_seconds() / 60) for h, m in fires]
            evening = [x for x in offsets if -60 <= x <= 90]
            self.assertEqual(evening, [-10, -3, 7, 37, 67])
            for off in evening:
                self.assertTrue(
                    publish_slot.plan(slot + timedelta(minutes=off), last)["proceed"], (day, off)
                )
            for off in offsets:
                if off < -60:
                    self.assertGreater(publish_slot.early_wait_seconds(slot + timedelta(minutes=off)), 0)


class TestNoDoublePublish(_Env):
    def test_cron_then_slot_run_same_day_publishes_once(self):
        """Concurrency serialises the two runs; the second sees the first's history and skips."""
        slot = publish_slot.slot_on(WINTER)
        with tempfile.TemporaryDirectory() as tmp:
            hist = write_hist(tmp, slot - timedelta(days=1))
            state = Path(tmp) / "s.json"
            # Run A (primary cron) at slot-3: proceeds, waits for the slot, publishes.
            a = decide(history_path=hist, now=slot - timedelta(minutes=3), state_file=state)
            self.assertTrue(a["proceed"], a["reason"])
            clock = FakeClock(slot - timedelta(minutes=2))
            with redirect_stdout(io.StringIO()):
                ok, why = publish_slot.wait_for_slot(hist, now_fn=clock, sleep_fn=clock.sleep)
            self.assertTrue(ok, why)
            write_hist(tmp, slot - timedelta(days=1), clock.now)  # the clipper records the publish

            # Run B (catch-up fire) later the same night: every entry point now refuses.
            for t in (slot - timedelta(minutes=3), slot + timedelta(minutes=5), slot + timedelta(minutes=37)):
                b = decide(history_path=hist, now=t, state_file=state)
                self.assertFalse(b["proceed"], t)
            self.assertIsNotNone(wait_for_run_window(hist, now_fn=lambda: slot - timedelta(hours=2)))
            ok2, why2 = publish_slot.wait_for_slot(hist, now_fn=lambda: slot + timedelta(minutes=2),
                                                   sleep_fn=lambda s: None)
            self.assertFalse(ok2)
            self.assertIn("one upload per IST day", why2)

    def test_next_day_slot_run_still_allowed(self):
        slot = publish_slot.slot_on(WINTER)
        with tempfile.TemporaryDirectory() as tmp:
            hist = write_hist(tmp, slot - timedelta(days=1, minutes=-2))
            self.assertTrue(decide(history_path=hist, now=slot - timedelta(minutes=3),
                                   state_file=Path(tmp) / "s.json")["proceed"])


if __name__ == "__main__":
    unittest.main()
