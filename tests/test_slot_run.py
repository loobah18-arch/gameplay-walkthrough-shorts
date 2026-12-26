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
from core.preflight_gate import decide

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


class TestGateMain(_Env):
    def _run_main(self, env, decide_result):
        out = Path(tempfile.mkdtemp()) / "out"
        env = {**env, "GITHUB_OUTPUT": str(out)}
        with patch.dict(os.environ, env), \
                patch.object(preflight_gate, "decide", return_value=decide_result) as d, \
                patch.object(preflight_gate, "build_youtube_client", None), \
                patch.object(preflight_gate, "_recent_download_block", return_value=None), \
                patch("sys.argv", ["preflight_gate.py"]), redirect_stdout(io.StringIO()) as buf:
            preflight_gate.main()
        return out.read_text(), d, buf.getvalue()

    SKIP = {"proceed": False, "elapsed_hours": 1.0, "last_video_id": "x", "remaining_seconds": 60,
            "due_at": "", "next_cron": "7,17,27,37,47,57 16,17,18 * * *", "reason": "⏳ Not yet"}

    def test_slot_run_is_never_bypassed(self):
        # Even if PREFLIGHT_BYPASS were somehow true, a slot run gets the full gate.
        out, d, _ = self._run_main({"SLOT_RUN": "true", "PREFLIGHT_BYPASS": "true"}, self.SKIP)
        self.assertIn("proceed=false", out)
        d.assert_called_once()

    def test_plain_manual_dispatch_still_bypasses(self):
        out, d, text = self._run_main({"SLOT_RUN": "false", "PREFLIGHT_BYPASS": "true"}, self.SKIP)
        self.assertIn("proceed=true", out)
        self.assertIn("PREFLIGHT_BYPASS", text)
        d.assert_not_called()

    def test_slot_run_honours_download_backoff(self):
        ok = {**self.SKIP, "proceed": True, "reason": "ok"}
        out = Path(tempfile.mkdtemp()) / "out"
        with patch.dict(os.environ, {"SLOT_RUN": "true", "PREFLIGHT_BYPASS": "false", "GITHUB_OUTPUT": str(out)}), \
                patch.object(preflight_gate, "decide", return_value=ok), \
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
        cls.clip_env = next(s for s in steps if "cli.py mission-explainer" in s.get("run", ""))["env"]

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

    def test_crons_are_backstop_plus_evening_checkups(self):
        # Copied from roblox-auto-shorts/anidoc: every-2h backstop plus
        # every-10-min evening check-ups. Cheap gate exits keep them harmless.
        crons = [c["cron"] for c in self.on["schedule"]]
        self.assertEqual(crons, ["37 */2 * * *", "7,17,27,37,47,57 16,17,18 * * *"])
        last = utc(2026, 12, 2, 17, 0)
        for day in (WINTER, SUMMER):
            slot = publish_slot.slot_on(day)
            # Evening check-ups all land in release/grace and proceed.
            for h in (16, 17, 18):
                for m in (7, 17, 27, 37, 47, 57):
                    t = utc(day.year, day.month, day.day, h, m)
                    self.assertTrue(publish_slot.plan(t, last)["proceed"], t)
            # At least one backstop fire per day also lands in release/grace,
            # so even if every evening cron is dropped the day is covered.
            backstop_ok = any(
                publish_slot.plan(utc(day.year, day.month, day.day, h, 37), last)["proceed"]
                for h in range(24)
            )
            self.assertTrue(backstop_ok, day)

    def test_exact_due_timer_job_relaunches_pipeline(self):
        timer = self.wf["jobs"]["exact_due_timer"]
        self.assertEqual(timer["needs"], "preflight_gate")
        self.assertIn("remaining_seconds", timer["if"])
        self.assertIn("proceed == 'false'", timer["if"])
        self.assertEqual(timer["timeout-minutes"], 360)
        self.assertEqual(timer["concurrency"]["group"], "gameplay-exact-due-timer")
        self.assertIs(timer["concurrency"]["cancel-in-progress"], True)
        body = "\n".join(step.get("run", "") for step in timer["steps"])
        self.assertIn("MAX_SLEEP=20400", body)
        self.assertIn("gh workflow run daily_walkthrough_short.yml", body)
        self.assertIn("-f slot_run=true", body)
        gate = self.wf["jobs"]["preflight_gate"]
        self.assertIn("remaining_seconds", gate["outputs"])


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
