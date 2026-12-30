import unittest
from core.seo_optimizer import ascii_fold, build_seo_metadata, clean_scene_title, slug_tag


class TestSEOOptimizer(unittest.TestCase):
    def test_ascii_fold_fixes_diacritics_in_tags(self):
        self.assertEqual(ascii_fold("God of War Ragnarök"), "God of War Ragnarok")
        self.assertEqual(slug_tag("God of War Ragnarök"), "godofwarragnarok")

    def test_clean_scene_title_strips_full_movie_boilerplate(self):
        raw = "DETROIT: BECOME HUMAN All Cutscenes (Full Game Movie) PS4 PRO 1080p HD | Detroit: Become Human"
        self.assertEqual(clean_scene_title(raw, "Detroit: Become Human"), "")
        self.assertEqual(
            clean_scene_title("Devin Weston Cliff Cutscene Ending", "Grand Theft Auto V"),
            "Devin Weston Cliff Cutscene Ending",
        )

    def test_build_seo_metadata_replaces_generic_titles_and_builds_rich_tags(self):
        seo = build_seo_metadata(
            title="DETROIT: BECOME HUMAN All Cutscenes (Full Game Movie) PS4 PRO 1080p HD | Detroit: Become Human",
            game_name="Detroit: Become Human",
            source_video_id="NaI7Y3X0T9M",
            cutscene_title="DETROIT_BECOME_HUMAN_All_Cutscenes_letterbox.mp4",
            top_question="WOULD YOU HAVE PULLED THE TRIGGER?",
            transcript="Connor wait don't shoot him Hank told you to stand down",
        )
        self.assertNotIn("Full Game Movie", seo["title"])
        self.assertNotIn("PS4 PRO", seo["title"])
        self.assertIn("Connor", seo["title"])
        self.assertIn("Detroit: Become Human", seo["title"])
        self.assertLessEqual(len(seo["title"]), 100)
        self.assertIn("NaI7Y3X0T9M", seo["description"])
        self.assertIn("#DetroitBecomeHuman", seo["hashtags"])
        self.assertIn("connor", seo["tags"])
        self.assertGreaterEqual(len(seo["tags"]), 10)

    def test_placeholder_main_story_treated_as_generic(self):
        self.assertEqual(clean_scene_title("main story", "Gta V"), "")
        self.assertEqual(clean_scene_title("the main story", "Gta V"), "")

    def test_placeholder_mission_uses_script_title(self):
        seo = build_seo_metadata(
            title="Never take the obvious way through this mission",
            game_name="Cyberpunk 2077",
            cutscene_title="the mission",
            transcript="Never take the obvious way through this mission.",
        )
        self.assertTrue(seo["title"].startswith("Never take the obvious way"))
        self.assertNotIn("the mission |", seo["title"])

    def test_build_seo_metadata_handles_generic_chapter_and_ragnarok_tags(self):
        seo = build_seo_metadata(
            title="The final decision | Cyberpunk 2077",
            game_name="Cyberpunk 2077",
            source_video_id="FxcnoRBwknY",
            cutscene_title="The_final_decision_letterbox.mp4",
            top_question="WOULD YOU SEND SONGBIRD TO THE MOON?",
            transcript="V listen to me Reed is lying about Songbird",
        )
        self.assertIn("Songbird", seo["title"])
        self.assertNotEqual(seo["title"], "The final decision | Cyberpunk 2077")
        self.assertIn("phantom liberty", " ".join(seo["tags"]))

        gow = build_seo_metadata(
            title="Uncovering Jötunheim truths | God of War Ragnarök",
            game_name="God of War Ragnarök",
            source_video_id="IbN3wvcBH_0",
            cutscene_title="Uncovering_J_tunheim_truths_letterbox.mp4",
            top_question="CAN ANYONE TRULY CHANGE THEIR FATE?",
            transcript="Kratos and Atreus look at the prophecy",
        )
        self.assertIn("godofwarragnarok", gow["tags"])
        self.assertNotIn("godofwarragnark", gow["tags"])
        self.assertIn("#GodOfWarRagnarok", gow["hashtags"])

    def test_drive_id_is_not_linked_as_youtube_video(self):
        seo = build_seo_metadata(
            title="Never take the obvious way through this mission",
            game_name="Cyberpunk 2077",
            source_video_id="1MJzoaJYus048_wMR672147VhXsbiuc7k",
            cutscene_title="the mission",
            transcript="Never take the obvious way through this mission.",
        )
        self.assertNotIn("youtube.com/watch", seo["description"])
        self.assertNotIn("Source walkthrough", seo["description"])

    def test_build_seo_metadata_avoids_duplicate_history_title(self):
        first = build_seo_metadata(
            title="The final decision | Detroit: Become Human",
            game_name="Detroit: Become Human",
            cutscene_title="The_final_decision_letterbox.mp4",
            top_question="WOULD YOU TRUST CONNOR?",
            transcript="Connor you have a choice",
        )
        second = build_seo_metadata(
            title="The final decision | Detroit: Become Human",
            game_name="Detroit: Become Human",
            cutscene_title="The_final_decision_letterbox.mp4",
            top_question="WHAT WOULD YOU CHOOSE HERE?",
            transcript="Connor you have a choice",
            history_records=[{"title": first["title"]}],
        )
        self.assertNotEqual(first["title"], second["title"])

        third = build_seo_metadata(
            title="Climax Cutscene | Grand Theft Auto V",
            game_name="Grand Theft Auto V",
            cutscene_title="Climax Cutscene",
            top_question="",
            history_records=[{"title": "Unforgettable Story Cutscene | Grand Theft Auto V #Shorts"}],
        )
        self.assertNotEqual(third["title"], "Unforgettable Story Cutscene | Grand Theft Auto V #Shorts")


if __name__ == "__main__":
    unittest.main()
