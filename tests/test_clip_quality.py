import unittest
from core import clip_quality as cq
from core.cutscene_analyzer import CutsceneAnalyzer as C


class ClipQualityTests(unittest.TestCase):
    def words(self, text):
        return [{"w": w} for w in text.split()]

    def test_outro_detected(self):
        self.assertIn("thanks for watching", cq.outro_hits(self.words("Thanks for watching, see you!")))
        self.assertIn("subscribe", cq.outro_hits(self.words("don't forget to SUBSCRIBE")))

    def test_dialogue_not_outro(self):
        hits = cq.outro_hits(self.words("You lied to me. I trusted you, Connor."))
        self.assertEqual([h for h in hits if h in cq.STRONG_OUTRO_PHRASES], [])

    def test_classify(self):
        self.assertEqual(cq.classify({"motion": 0.5, "cuts_per_min": 0, "static_ratio": 0.9, "brightness": 40}), "static")
        self.assertEqual(cq.classify({"motion": 14, "cuts_per_min": 20, "static_ratio": 0.05, "brightness": 80}), "action")
        self.assertEqual(cq.classify({"motion": 3, "cuts_per_min": 4, "static_ratio": 0.2, "brightness": 50}), "normal")

    def test_chapter_scoring(self):
        self.assertLess(C.score_chapter_cutscene_affinity("Outro"), 0)
        self.assertLess(C.score_chapter_cutscene_affinity("End Credits"), 0)
        self.assertGreater(C.score_chapter_cutscene_affinity("Final Boss Fight"),
                           C.score_chapter_cutscene_affinity("Talking to Hank"))
        self.assertGreater(C.score_chapter_cutscene_affinity("Car Chase"), 0)


if __name__ == "__main__":
    unittest.main()
