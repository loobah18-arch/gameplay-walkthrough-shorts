import os
import unittest
from unittest.mock import patch

from core import pacing
from core.video_renderer import VideoRenderer

CLEAN = {k: v for k, v in os.environ.items() if not k.startswith(("YT_", "YTDLP_"))}


class TestPacing(unittest.TestCase):
    def setUp(self):
        self._env = patch.dict(os.environ, CLEAN, clear=True)
        self._env.start()

    def tearDown(self):
        self._env.stop()

    def test_default_bounds_and_jitter(self):
        lo, hi = pacing.delay_bounds()
        self.assertEqual((lo, hi), (2.0, 6.0))
        self.assertEqual(pacing.request_delay_seconds(rng=lambda a, b: a), 2.0)
        self.assertEqual(pacing.request_delay_seconds(rng=lambda a, b: b), 6.0)

    def test_pacing_can_be_disabled(self):
        with patch.dict(os.environ, {"YT_REQUEST_DELAY_MIN": "0", "YT_REQUEST_DELAY_MAX": "0"}):
            self.assertEqual(pacing.request_delay_seconds(), 0.0)
            slept = []
            self.assertEqual(pacing.pause("x", sleep_fn=slept.append, log=lambda m: None), 0.0)
            self.assertEqual(slept, [])

    def test_inverted_bounds_are_clamped(self):
        with patch.dict(os.environ, {"YT_REQUEST_DELAY_MIN": "9", "YT_REQUEST_DELAY_MAX": "1"}):
            self.assertEqual(pacing.delay_bounds(), (9.0, 9.0))

    def test_backoff_grows_then_caps(self):
        self.assertEqual(pacing.backoff_seconds(0), 0.0)
        self.assertEqual(pacing.backoff_seconds(1), 30.0)
        self.assertEqual(pacing.backoff_seconds(2), 60.0)
        self.assertEqual(pacing.backoff_seconds(3), 120.0)
        self.assertEqual(pacing.backoff_seconds(10), 300.0)  # capped

    def test_backoff_respects_env_and_sleeps(self):
        with patch.dict(os.environ, {"YT_BLOCK_BACKOFF_SECONDS": "5", "YT_BLOCK_BACKOFF_CAP_SECONDS": "12"}):
            self.assertEqual(pacing.backoff_seconds(1), 5.0)
            self.assertEqual(pacing.backoff_seconds(2), 10.0)
            self.assertEqual(pacing.backoff_seconds(3), 12.0)
            slept, logs = [], []
            self.assertEqual(pacing.backoff(2, sleep_fn=slept.append, log=logs.append), 10.0)
            self.assertEqual(slept, [10.0])
            self.assertTrue(logs and "10s" in logs[0])

    def test_bad_env_values_fall_back_to_defaults(self):
        with patch.dict(os.environ, {"YT_REQUEST_DELAY_MIN": "abc", "YT_BLOCK_BACKOFF_SECONDS": ""}):
            self.assertEqual(pacing.delay_bounds()[0], 2.0)
            self.assertEqual(pacing.backoff_seconds(1), 30.0)


class TestImpersonation(unittest.TestCase):
    def setUp(self):
        self._env = patch.dict(os.environ, CLEAN, clear=True)
        self._env.start()

    def tearDown(self):
        self._env.stop()

    def test_disabled_by_env(self):
        with patch.dict(os.environ, {"YT_IMPERSONATE": "false"}):
            self.assertEqual(VideoRenderer.impersonate_args(), [])

    def test_skipped_when_curl_cffi_missing(self):
        with patch.dict(os.environ, {"YT_IMPERSONATE": "true"}):
            try:
                import curl_cffi  # noqa: F401
            except Exception:
                self.assertEqual(VideoRenderer.impersonate_args(), [])

    def test_args_are_added_when_available(self):
        with patch.dict(os.environ, {"YT_IMPERSONATE": "true", "YT_IMPERSONATE_TARGET": "chrome"}):
            try:
                import curl_cffi  # noqa: F401
            except Exception:
                self.skipTest("curl_cffi not installed")
            self.assertEqual(VideoRenderer.impersonate_args(), ["--impersonate", "chrome"])
            cmd = VideoRenderer.build_ytdlp_download_cmd(video_url="https://youtu.be/x")
            self.assertIn("--impersonate", cmd)

    def test_politeness_args_present_in_command(self):
        cmd = VideoRenderer.build_ytdlp_download_cmd(video_url="https://youtu.be/x")
        self.assertIn("--retries", cmd)
        self.assertIn("--sleep-requests", cmd)
        self.assertIn("--retry-sleep", cmd)


if __name__ == "__main__":
    unittest.main()
