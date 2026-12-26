import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import MagicMock

from core.candle_gate import CandleGate
from core.preflight_gate import decide
from core.schedule_updater import calculate_next_schedule, update_workflow_cron
from core.youtube_uploader import _resolve_oauth_env


class TestSafetyAndSchedule(unittest.TestCase):
    def test_preflight_blocks_within_20h_with_zero_sleep(self):
        with tempfile.TemporaryDirectory() as tmp:
            hist = Path(tmp) / "upload_history.json"
            now = datetime(2026, 11, 26, 12, 0, 0, tzinfo=timezone.utc)
            last_upload = now - timedelta(hours=10)
            hist.write_text(json.dumps([{
                "timestamp": last_upload.isoformat(),
                "youtube_id": "yt123",
                "published": True,
                "status": "published",
            }]))

            res = decide(history_path=hist, now=now, slot_mode=False)
            self.assertFalse(res["proceed"])
            self.assertEqual(res["elapsed_hours"], 10.0)
            self.assertGreater(res["remaining_seconds"], 0)
            # The cron is the fixed evening check; it never drifts with the last upload.
            self.assertEqual(res["next_cron"], "7,17,27,37,47,57 16,17,18 * * *")
            # Last upload 02:00 UTC (07:30 IST 11-26); today's slot is the same IST day -> next slot 11-27
            self.assertEqual(res["due_at"], "2026-11-27T17:00:00Z")

    def test_preflight_clears_after_20h_unless_live_velocity_blocks(self):
        with tempfile.TemporaryDirectory() as tmp:
            hist = Path(tmp) / "upload_history.json"
            now = datetime(2026, 11, 26, 12, 0, 0, tzinfo=timezone.utc)
            last_upload = now - timedelta(hours=25)
            hist.write_text(json.dumps([{
                "timestamp": last_upload.isoformat(),
                "youtube_id": "yt123",
                "published": True,
                "status": "published",
            }]))

            # Without live client -> cleared
            res = decide(history_path=hist, now=now, slot_mode=False)
            self.assertTrue(res["proceed"])

            # With mock client reporting viral velocity (>2500/hr) -> blocked by Layer 2
            mock_yt = MagicMock()
            mock_yt.videos().list().execute.return_value = {
                "items": [{
                    "snippet": {"title": "Cutscene", "publishedAt": last_upload.isoformat()},
                    "statistics": {"viewCount": "100000"},
                }]
            }
            state_path = Path(tmp) / "candle_state.json"
            res_live = decide(history_path=hist, now=now, youtube_client=mock_yt, state_file=state_path, slot_mode=False)
            self.assertFalse(res_live["proceed"])

    def test_schedule_updater_reports_slot_and_keeps_fixed_cron(self):
        with tempfile.TemporaryDirectory() as tmp:
            hist = Path(tmp) / "upload_history.json"
            wf = Path(tmp) / "daily.yml"
            now = datetime(2026, 11, 26, 10, 0, 0, tzinfo=timezone.utc)
            last_upload = datetime(2026, 11, 25, 14, 40, 0, tzinfo=timezone.utc)
            hist.write_text(json.dumps([{
                "timestamp": last_upload.isoformat(),
                "youtube_id": "yt999",
                "published": True,
                "status": "published",
            }]))
            wf.write_text("on:\n  schedule:\n    - cron: '0 * * * *'\n")

            info = calculate_next_schedule(history_path=hist, now=now)
            self.assertEqual(info["cron"], "7,17,27,37,47,57 16,17,18 * * *")
            self.assertEqual(info["due_at"], "2026-11-26T17:00:00Z")   # 22:30 IST
            self.assertEqual(info["slot_cron_utc"], "0 17 * * *")
            self.assertTrue(update_workflow_cron(wf, info["cron"]))
            self.assertIn("- cron: '7,17,27,37,47,57 16,17,18 * * *'", wf.read_text())
            self.assertFalse(update_workflow_cron(wf, info["cron"]))

    def test_candle_gate_layers(self):
        gate = CandleGate()
        l1 = gate.evaluate_early_momentum(total_views=2500, elapsed_hours=10.0)
        self.assertFalse(l1["can_upload"])
        l2 = gate.evaluate_hourly_candles([1000, 3000] + [1500] * 24)
        self.assertTrue(l2["can_upload"])

    def test_published_record_keeps_published_status(self):
        import os
        from core.youtube_uploader import YouTubeUploader
        with tempfile.TemporaryDirectory() as tmp:
            up = YouTubeUploader(history_path=os.path.join(tmp, "upload_history.json"))
            rec = up.record_upload(
                video_file="x.mp4", title="t", game_name="G", source_video_id="id",
                cutscene_title="m", published=True, youtube_id="yt1",
                extra={"status": "explainer_artifact"},
            )
            self.assertEqual(rec["status"], "published")

    def test_resolve_oauth_env_supports_bare_and_prefixed_keys(self):
        with patch_env({"CLIENT_ID": "cid_bare", "CLIENT_SECRET": "sec_bare", "REFRESH_TOKEN": "ref_bare"}):
            oauth = _resolve_oauth_env()
            self.assertEqual(oauth["client_id"], "cid_bare")
            self.assertEqual(oauth["client_secret"], "sec_bare")
            self.assertEqual(oauth["refresh_token"], "ref_bare")


def patch_env(mapping):
    import os
    from unittest.mock import patch
    clean = {k: v for k, v in os.environ.items() if not k.startswith(("YOUTUBE_CLIENT_", "YOUTUBE_REFRESH_", "CLIENT_", "REFRESH_"))}
    clean.update(mapping)
    return patch.dict(os.environ, clean, clear=True)


if __name__ == "__main__":
    unittest.main()
