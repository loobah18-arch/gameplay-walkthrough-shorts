import unittest

from core.mission_explainer import (
    detect_mission_window,
    group_words,
    words_from_sentences,
    write_mission_script,
)


class TestMissionExplainer(unittest.TestCase):
    def test_window_short_source_is_whole(self):
        self.assertEqual(detect_mission_window(74.0, cuts=[10.0, 20.0]), (0.0, 74.0))

    def test_window_picks_densest_span(self):
        cuts = [float(i) for i in range(0, 60)] + [500.0, 900.0]
        start, end = detect_mission_window(1200.0, cuts=cuts)
        self.assertLessEqual(start, 5.0)
        self.assertAlmostEqual(end - start, 75.0, places=1)

    def test_group_words_splits_on_gap(self):
        words = [
            {"w": "NEVER", "s": 0.0, "e": 0.3},
            {"w": "SAVE", "s": 0.4, "e": 0.7},
            {"w": "NICOLE", "s": 2.0, "e": 2.5},
        ]
        cues = group_words(words)
        self.assertEqual(len(cues), 2)
        self.assertEqual(cues[0][0]["w"], "NEVER")

    def test_words_from_sentences_monotonic(self):
        words = words_from_sentences([
            ("Never save Nicole during the heist.", 0.0, 2.0),
            ("This mission goes wrong fast.", 2.2, 1.8),
        ])
        self.assertTrue(words)
        times = [w["s"] for w in words]
        self.assertEqual(times, sorted(times))
        self.assertEqual(words[0]["w"], "NEVER")
        self.assertLessEqual(words[-1]["e"], 4.0)

    def test_fallback_script_mentions_mission(self):
        script = write_mission_script("Detroit: Become Human", "interrogation",
                                      "Connor interrogates the deviant android in the basement")
        self.assertIn("interrogation", script.lower())
        self.assertGreaterEqual(len(script.split()), 40)


if __name__ == "__main__":
    unittest.main()
