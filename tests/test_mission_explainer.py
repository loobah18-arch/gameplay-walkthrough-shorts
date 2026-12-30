import unittest

from core.mission_explainer import (
    build_explainer,
    detect_mission_window,
    explainer_title,
    group_words,
    kokoro_speeds,
    map_aligned_times,
    pace_tempo,
    pick_matched_start,
    pick_unused_video,
    plan_humanize_cuts,
    plan_tail_clips,
    plan_tail_clips_for,
    record_explainer_use,
    choose_mission_window,
    mission_blocks,
    windowless_use_count,
    words_from_alignment,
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

    def test_group_words_short_cues_for_fast_pops(self):
        words = [{"w": f"W{i}", "s": round(i * 0.4, 1), "e": round(i * 0.4 + 0.3, 1)} for i in range(12)]
        cues = group_words(words)
        self.assertGreaterEqual(len(cues), 2)
        for cue in cues:
            self.assertLessEqual(cue[-1]["e"] - cue[0]["s"], 3.2)

    def test_pick_matched_start_uses_dialogue(self):
        source_words = [
            {"w": "HELD", "s": 49.0, "e": 49.4},
            {"w": "BASEMENT", "s": 50.0, "e": 50.6},
            {"w": "MEMORY", "s": 51.0, "e": 51.5},
        ]
        cue = [{"w": "BASEMENT", "s": 0.0, "e": 0.8}, {"w": "MEMORY", "s": 0.9, "e": 1.5}]
        got = pick_matched_start(cue, source_words, cuts=[], w0=0.0, w1=74.0, fallback=10.0)
        self.assertAlmostEqual(got, 50.0, places=1)

    def test_pick_matched_start_fallback_when_no_match(self):
        got = pick_matched_start([{"w": "ZZZZZ", "s": 0.0, "e": 0.5}],
                                 [{"w": "HELLO", "s": 5.0, "e": 5.4}],
                                 cuts=[], w0=0.0, w1=74.0, fallback=10.0)
        self.assertEqual(got, 10.0)

    def test_plan_tail_clips_chronological_last_region(self):
        clips = plan_tail_clips(0.0, 100.0, cuts=[], count=6, clip_len=3.0)
        self.assertEqual(len(clips), 6)
        self.assertGreaterEqual(clips[0][0], 60.0)
        starts = [a for a, _ in clips]
        self.assertEqual(starts, sorted(starts))
        for a, b in clips:
            self.assertLessEqual(b, 100.0)
            self.assertAlmostEqual(b - a, 3.0, places=1)

    def test_plan_tail_clips_respects_tail_seconds_budget(self):
        default = plan_tail_clips_for(0.0, 100.0, cuts=[], tail_seconds=18.0)
        self.assertEqual(len(default), 6)
        self.assertAlmostEqual(default[0][1] - default[0][0], 3.0, places=1)
        custom = plan_tail_clips_for(0.0, 100.0, cuts=[], tail_seconds=7.0)
        total = sum(b - a for a, b in custom)
        self.assertLessEqual(total, 7.0 + 0.01)
        self.assertGreaterEqual(total, 6.5)
        self.assertEqual(plan_tail_clips_for(0.0, 100.0, cuts=[], tail_seconds=0), [])

    def test_build_explainer_rejects_invalid_mission_window(self):
        for bad in ((10.0, 10.0), (20.0, 10.0), (-1.0, 10.0)):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                build_explainer("unused.mp4", "out.mp4", mission_window=bad)

    def test_words_from_alignment_strips_tags(self):
        def align(text):
            chars, ss, ee = [], [], []
            t = 0.0
            for ch in text:
                chars.append(ch)
                ss.append(round(t, 3))
                t += 0.05
                ee.append(round(t, 3))
            return {"characters": chars,
                    "character_start_times_seconds": ss,
                    "character_end_times_seconds": ee}

        words = words_from_alignment(align("[whispers] Never save Nicole."))
        joined = " ".join(w["w"] for w in words)
        self.assertNotIn("whispers", joined)
        self.assertEqual(words[0]["w"], "Never")
        self.assertEqual(words[-1]["w"], "Nicole.")

    def test_plan_humanize_cuts_targets(self):
        words = [
            {"w": "Done.", "s": 0.0, "e": 0.5},
            {"w": "Next", "s": 1.5, "e": 1.8},
            {"w": "word", "s": 1.9, "e": 2.2},
        ]
        # 1.0s silence after a sentence end -> keep 0.09 + guards trimmed from middle.
        cuts = plan_humanize_cuts([(0.55, 1.45)], words)
        self.assertEqual(len(cuts), 1)
        removed = cuts[0][1] - cuts[0][0]
        self.assertAlmostEqual(removed, (1.45 - 0.02) - (0.55 + 0.02) - 0.09, places=2)
        # Short mid-sentence silence under target is untouched.
        self.assertEqual(plan_humanize_cuts([(1.82, 1.88)], words), [])

    def test_kokoro_midwest_pacing(self):
        speeds = kokoro_speeds(12)
        self.assertEqual(speeds[3], 1.10)   # rush peak from midwest SPEEDS
        self.assertEqual(speeds[10], 0.90)  # slower ending
        self.assertEqual(speeds[11], 0.97)  # DEFAULT_SPEED beyond the table

    def test_pace_tempo_targets_205_wpm(self):
        self.assertEqual(pace_tempo(74, 28.4), 1.18)   # 156 wpm -> capped speedup
        self.assertEqual(pace_tempo(100, 25.0), 1.0)   # 240 wpm already fast
        self.assertAlmostEqual(pace_tempo(90, 27.0), 1.025, places=3)  # 200 wpm

    def test_pick_unused_video_rotation(self):
        import json
        import os
        import tempfile

        videos = [
            {"id": "aaa", "name": "gta_6.mp4"},
            {"id": "bbb", "name": "cyberpunk_2077.mp4"},
        ]
        with tempfile.TemporaryDirectory() as td:
            hist = os.path.join(td, "upload_history.json")
            with open(hist, "w", encoding="utf-8") as f:
                json.dump([{"gdrive_file_id": "aaa", "source_name": "gta_6.mp4"}], f)
            picked = pick_unused_video(videos, history_path=hist)
            self.assertEqual(picked["id"], "bbb")
            with open(hist, "w", encoding="utf-8") as f:
                json.dump([{"source_video_id": "aaa"}, {"source_video_id": "bbb"}], f)
            self.assertEqual(pick_unused_video(videos, history_path=hist)["id"], "aaa")
            # With timestamps, all-used rotation recycles the least recently used file.
            with open(hist, "w", encoding="utf-8") as f:
                json.dump([{"source_video_id": "aaa", "timestamp": "2026-12-24T18:00:00+00:00"},
                           {"source_video_id": "bbb", "timestamp": "2026-12-25T18:00:00+00:00"}], f)
            self.assertEqual(pick_unused_video(videos, history_path=hist)["id"], "aaa")
            with open(hist, "w", encoding="utf-8") as f:
                json.dump([{"source_video_id": "aaa", "timestamp": "2026-12-25T18:00:00+00:00"},
                           {"source_video_id": "bbb", "timestamp": "2026-12-24T18:00:00+00:00"}], f)
            self.assertEqual(pick_unused_video(videos, history_path=hist)["id"], "bbb")

    def test_map_aligned_times_with_drop(self):
        script = [
            {"w": "NEVER", "s": 0.0, "e": 0.3},
            {"w": "WALK", "s": 0.4, "e": 0.7},
            {"w": "HOME", "s": 0.8, "e": 1.1},
            {"w": "ALONE", "s": 1.2, "e": 1.6},
        ]
        heard = [
            {"w": "never", "s": 0.05, "e": 0.35},
            {"w": "home", "s": 0.9, "e": 1.2},
            {"w": "alone", "s": 1.3, "e": 1.7},
        ]
        out = map_aligned_times(script, heard)
        self.assertEqual([w["w"] for w in out], ["NEVER", "WALK", "HOME", "ALONE"])
        self.assertAlmostEqual(out[0]["s"], 0.05, places=2)
        self.assertAlmostEqual(out[2]["s"], 0.9, places=2)
        # dropped WALK interpolated between neighbours, monotonic
        self.assertGreater(out[1]["s"], out[0]["s"])
        self.assertLess(out[1]["s"], out[2]["s"])
        times = [w["s"] for w in out]
        self.assertEqual(times, sorted(times))

    def test_mission_blocks_split_on_black(self):
        blocks = mission_blocks(1000.0, [(100.0, 105.0), (400.0, 410.0), (900.0, 901.0)])
        self.assertEqual(blocks, [(0.0, 100.0), (105.0, 400.0), (410.0, 900.0), (901.0, 1000.0)])

    def test_choose_mission_window_skips_used_block(self):
        # One long mission (0-400s) then a black break, then the next mission.
        # Even though the first mission runs far past 10 minutes, cycle 2 must
        # land in the NEXT block, not another slice of the same mission.
        cuts = [float(i) for i in range(0, 1000, 5)]
        blacks = [(400.0, 408.0)]
        first = choose_mission_window(1000.0, blacks, cuts, used_windows=[], window_seconds=85.0)
        second = choose_mission_window(1000.0, blacks, cuts, used_windows=[first], window_seconds=85.0)
        self.assertLess(first[1], 400.0)
        self.assertGreaterEqual(second[0], 408.0)

    def test_choose_skips_windowless_used_blocks(self):
        import json
        import os
        import tempfile

        cuts = [float(i) for i in range(0, 1000, 5)]
        blacks = [(400.0, 408.0)]
        video = {"id": "aaa", "name": "gta_6.mp4"}
        with tempfile.TemporaryDirectory() as td:
            hist = os.path.join(td, "upload_history.json")
            with open(hist, "w", encoding="utf-8") as f:
                json.dump([{"drive_file": "gta_6.mp4", "status": "explainer_artifact",
                            "window": None, "file": "mission_explainer.mp4"}], f)
            self.assertEqual(windowless_use_count(video, hist), 1)
            picked = choose_mission_window(1000.0, blacks, cuts, used_windows=[],
                                           window_seconds=85.0,
                                           skip_blocks=windowless_use_count(video, hist))
            self.assertGreaterEqual(picked[0], 408.0)

    def test_choose_mission_window_advances_inside_used_blocks(self):
        cuts = [float(i) for i in range(0, 1000, 5)]
        blacks = [(400.0, 408.0)]
        first = choose_mission_window(1000.0, blacks, cuts, used_windows=[], window_seconds=85.0)
        second = choose_mission_window(1000.0, blacks, cuts, used_windows=[first], window_seconds=85.0)
        third = choose_mission_window(1000.0, blacks, cuts, used_windows=[first, second], window_seconds=85.0)
        self.assertNotEqual(third, first)
        for used in (first, second):
            self.assertLessEqual(min(third[1], used[1]) - max(third[0], used[0]), 30.0)

    def test_choose_mission_window_advances_within_long_block(self):
        cuts = [float(i) for i in range(0, 1000, 5)]
        first = choose_mission_window(1000.0, [], cuts, used_windows=[], window_seconds=85.0)
        second = choose_mission_window(1000.0, [], cuts, used_windows=[first], window_seconds=85.0)
        overlap = min(first[1], second[1]) - max(first[0], second[0])
        self.assertLessEqual(overlap, 30.0)

    def test_record_dedupes_by_window(self):
        import json
        import os
        import tempfile

        video = {"id": "aaa", "name": "gta_6.mp4"}
        with tempfile.TemporaryDirectory() as td:
            hist = os.path.join(td, "upload_history.json")
            with open(hist, "w", encoding="utf-8") as f:
                json.dump([], f)
            record_explainer_use(video, "mission_explainer.mp4", "GTA 6", "heist",
                                 window="42-133", history_path=hist)
            record_explainer_use(video, "mission_explainer.mp4", "GTA 6", "heist",
                                 window="42-133", history_path=hist)
            with open(hist, encoding="utf-8") as f:
                self.assertEqual(len(json.load(f)), 1)
            record_explainer_use(video, "mission_explainer.mp4", "GTA 6", "heist",
                                 window="642-733", history_path=hist)
            with open(hist, encoding="utf-8") as f:
                self.assertEqual(len(json.load(f)), 2)

    def test_explainer_title_from_first_sentence(self):
        self.assertEqual(
            explainer_title("Never walk into a drug lab uninvited. More text here.", "GTA 6", "the heist"),
            "Never walk into a drug lab uninvited",
        )
        self.assertEqual(explainer_title("Too short.", "GTA 6", "the heist"), "the heist | GTA 6")

    def test_beat_pops_when_keyword_is_spoken(self):
        import os
        import tempfile
        from core.subtitle_builder import SubtitleBuilder

        words = [
            {"w": "HELD", "s": 0.0, "e": 0.3},
            {"w": "IN", "s": 0.35, "e": 0.45},
            {"w": "THE", "s": 0.5, "e": 0.7},
            {"w": "BASEMENT", "s": 0.8, "e": 1.4},
        ]
        with tempfile.TemporaryDirectory() as td:
            out_path = os.path.join(td, "sync.ass")
            SubtitleBuilder.generate_gta_ass(
                words, out_path, aspect_ratio_key="vertical_blurred_square",
                max_duration=5.0, hook=None, plain_subs=False,
            )
            with open(out_path, encoding="utf-8") as f:
                content = f.read()
        self.assertIn("Dialogue: 2,0:00:00.80", content)
        self.assertIn("}BASEMENT", content)

    def test_fallback_script_mentions_mission(self):
        script = write_mission_script("Detroit: Become Human", "interrogation",
                                      "Connor interrogates the deviant android in the basement")
        self.assertIn("interrogation", script.lower())
        self.assertGreaterEqual(len(script.split()), 40)

    def test_fallback_script_handles_placeholder_mission(self):
        script = write_mission_script("Cyberpunk 2077", "the mission", "")
        self.assertNotIn("the the mission mission", script.lower())
        self.assertIn("this mission", script.lower())
        script = write_mission_script("Cyberpunk 2077", "the heist", "")
        self.assertIn("the heist mission", script.lower())

    def test_fallback_script_and_title_vary_between_runs(self):
        script = write_mission_script("Gta V", "main story", "", variant=0)
        self.assertIn("this mission", script.lower())
        self.assertNotIn("main story mission", script.lower())
        titles = {
            explainer_title(write_mission_script("Gta V", "the mission", "", variant=v),
                            "Gta V", "the mission")
            for v in range(8)
        }
        self.assertEqual(len(titles), 8, titles)
        self.assertNotIn("the mission", titles)
        self.assertEqual(explainer_title("Too short.", "GTA 6", "the mission"),
                         "A Mission Worth Watching")

    def test_script_variant_skips_titles_already_uploaded(self):
        import json, tempfile, os
        from core.mission_explainer import pick_script_variant
        used_title = "Never take the obvious way through this mission | Detroit #Shorts"
        script = write_mission_script("Detroit", "the mission", "", variant=0)
        self.assertEqual(explainer_title(script, "Detroit", "the mission"),
                         "Never take the obvious way through this mission")
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as f:
            json.dump([{"title": used_title}], f)
            path = f.name
        try:
            v = pick_script_variant("Detroit", "the mission", "", 0, history_path=path)
            self.assertNotEqual(v, 0)
            new_title = explainer_title(
                write_mission_script("Detroit", "the mission", "", variant=v),
                "Detroit", "the mission",
            )
            self.assertNotEqual(new_title, "Never take the obvious way through this mission")
        finally:
            os.unlink(path)


    def test_humanize_take_end_to_end(self):
        import shutil
        import wave

        if not shutil.which("ffmpeg"):
            self.skipTest("ffmpeg not available")
        import numpy as np
        import tempfile, os
        from core.mission_explainer import fit_pace, humanize_take, probe_duration

        sr = 48000
        # two bursts with a long silence between (should shrink to ~0.09s)
        a = (np.sin(2 * np.pi * 220 * np.arange(int(sr * 0.8)) / sr) * 0.5).astype(np.float32)
        gap = np.zeros(int(sr * 0.9), dtype=np.float32)
        b = (np.sin(2 * np.pi * 330 * np.arange(int(sr * 0.8)) / sr) * 0.5).astype(np.float32)
        y = np.concatenate([a, gap, b])
        with tempfile.TemporaryDirectory() as td:
            src = os.path.join(td, "in.wav")
            with wave.open(src, "wb") as f:
                f.setnchannels(1); f.setsampwidth(2); f.setframerate(sr)
                f.writeframes((np.clip(y, -1, 1) * 32767).astype(np.int16).tobytes())
            words = [{"w": "FIRST", "s": 0.1, "e": 0.7}, {"w": "SECOND.", "s": 1.8, "e": 2.4}]
            out = os.path.join(td, "out.wav")
            remapped = humanize_take(src, words, out, tempo=1.0)
            self.assertLess(probe_duration(out), probe_duration(src) - 0.4)
            self.assertEqual([w["w"] for w in remapped], ["FIRST", "SECOND."])
            self.assertLess(remapped[1]["s"], 1.2)
            final = os.path.join(td, "final.wav")
            paced = fit_pace(out, remapped, final)
            self.assertTrue(os.path.isfile(final))
            self.assertLessEqual(paced[-1]["e"], probe_duration(final) + 0.05)


if __name__ == "__main__":
    unittest.main()
