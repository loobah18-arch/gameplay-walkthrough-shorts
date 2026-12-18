import os
import tempfile
import unittest

from core.gameplay_montage import pick_cuts, pick_windows
from core.subtitle_builder import SubtitleBuilder


class TestGameplayMontage(unittest.TestCase):
    def test_pick_windows_evenly_spaced(self):
        windows = pick_windows(600.0, cuts=[], chapters=5, seg_seconds=11.0)
        self.assertEqual(len(windows), 5)
        for a, b in windows:
            self.assertGreaterEqual(a, 0.0)
            self.assertLessEqual(b, 600.0)
            self.assertAlmostEqual(b - a, 11.0, places=2)
        starts = [a for a, _ in windows]
        self.assertEqual(starts, sorted(starts))

    def test_pick_windows_snaps_to_scene_cut(self):
        # First ideal start is (600-55)/2 = 272.5; a cut at 275 is within half a beat.
        windows = pick_windows(600.0, cuts=[275.0, 400.0], chapters=5, seg_seconds=11.0)
        self.assertEqual(windows[0][0], 275.0)

    def test_pick_windows_short_source(self):
        windows = pick_windows(30.0, cuts=[], chapters=5, seg_seconds=11.0)
        self.assertEqual(len(windows), 5)
        self.assertAlmostEqual(sum(b - a for a, b in windows), 30.0, places=1)

    def test_pick_cuts_fast_rhythm(self):
        windows = pick_cuts(600.0, cuts=[], cut_seconds=2.0, max_cuts=30)
        self.assertEqual(len(windows), 30)
        for a, b in windows:
            self.assertGreaterEqual(a, 0.0)
            self.assertLessEqual(b, 600.0)
            self.assertAlmostEqual(b - a, 2.0, places=2)
        # Cuts span the whole source (explainer montage), not one spot.
        self.assertLess(windows[0][0], 30.0)
        self.assertGreater(windows[-1][1], 570.0)

    def test_pick_cuts_short_source(self):
        windows = pick_cuts(20.0, cuts=[], cut_seconds=2.0, max_cuts=32)
        self.assertEqual(len(windows), 10)

    def test_gta_ass_square_positions(self):
        with tempfile.TemporaryDirectory() as td:
            out_path = os.path.join(td, "square.ass")
            words = [{"w": "VAULT", "s": 1.0, "e": 1.4}, {"w": "LOOT", "s": 1.5, "e": 1.9}]
            SubtitleBuilder.generate_gta_ass(
                words, out_path, aspect_ratio_key="vertical_blurred_square",
                max_duration=10.0, hook=None,
            )
            with open(out_path, encoding="utf-8") as f:
                content = f.read()
            self.assertIn("{\\pos(540,1330)}", content)
            self.assertIn("{\\pos(540,1460)}", content)
            self.assertIn("{\\pos(70,170)\\an7}1", content)


if __name__ == "__main__":
    unittest.main()
