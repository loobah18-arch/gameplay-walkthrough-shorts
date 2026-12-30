#!/usr/bin/env python3
"""
Gameplay Walkthrough Shorts Clipper CLI.
Allows discovering cutscenes, analyzing dialogue moments, validating cookies,
and orchestrating cloud renders on GitHub Actions.
"""
import argparse
import hashlib
import json
import math
import os
import re
import subprocess
import sys
import time
from datetime import datetime, timezone
from typing import Optional

from config.settings import ASPECT_RATIOS, DEFAULT_ASPECT_RATIO, OUTPUT_DIR, TEMP_DIR
from core.cloud_dispatcher import CloudDispatcher
from core.cookie_manager import CookieManager
from core.cutscene_analyzer import CutsceneAnalyzer
from core.payoff_detector import ActualPayoffDetector
from core import pacing
from core.question_manager import QuestionManager
from core.subtitle_builder import SubtitleBuilder
from core.video_renderer import VideoRenderer, YouTubeBlockedError
from core.walkthrough_crawler import WalkthroughCrawler
from core.walkthrough_fetcher import WalkthroughFetcher
from core.youtube_uploader import YouTubeUploader


def parse_timestamp_arg(raw: str) -> float:
    """Parses float seconds or [HH:]MM:SS[.mmm] into non-negative float seconds."""
    text = str(raw).strip()
    if not text:
        raise argparse.ArgumentTypeError("Empty timestamp value")

    if ":" in text:
        parts = text.split(":")
        if len(parts) not in (2, 3):
            raise argparse.ArgumentTypeError(f"Invalid timestamp format: {raw}")
        try:
            nums = [float(p) for p in parts]
        except ValueError as exc:
            raise argparse.ArgumentTypeError(f"Invalid timestamp format: {raw}") from exc
        if any(not math.isfinite(n) or n < 0 for n in nums):
            raise argparse.ArgumentTypeError(f"Negative or non-finite timestamp not allowed: {raw}")
        if len(nums) == 2:
            val = nums[0] * 60.0 + nums[1]
        else:
            val = nums[0] * 3600.0 + nums[1] * 60.0 + nums[2]
        return val

    try:
        val = float(text)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"Invalid timestamp value: {raw}") from exc
    if not math.isfinite(val) or val < 0:
        raise argparse.ArgumentTypeError(f"Timestamp must be finite and >= 0 (got {raw})")
    return val


def _resolve_scene_title(
    explicit_scene: Optional[str], raw_title: Optional[str], raw_output_name: str
) -> str:
    """Prefers full untruncated scene title over filename slug before SEO/hook generation."""
    s = (explicit_scene or "").strip()
    if s:
        return s
    t = (raw_title or "").strip()
    if "|" in t:
        prefix = t.split("|", 1)[0].strip()
        if prefix:
            return prefix
    if t:
        return t
    stem = re.sub(r"_(?:letterbox|square)\.mp4$", "", raw_output_name or "", flags=re.I)
    return os.path.splitext(stem)[0].replace("_", " ").strip()


def _extract_video_key(video_url: str) -> str:
    """Extracts deterministic short video identifier for cache/staging isolation."""
    m = re.search(r"(?:v=|youtu\.be/|shorts/)([A-Za-z0-9_-]{6,15})", video_url or "")
    if m:
        return m.group(1)
    return hashlib.sha1((video_url or "").encode("utf-8")).hexdigest()[:10]


def cmd_validate_cookies(args):
    """Validates YouTube cookies from file, environment variable, or base64 argument."""
    data = ""
    if args.file:
        if not os.path.isfile(args.file):
            print(f"❌ Error: Cookie file not found: {args.file}")
            sys.exit(1)
        with open(args.file, "r", encoding="utf-8") as f:
            data = f.read()
    elif args.secret is not None:
        data = args.secret
    else:
        env_val = os.environ.get("YOUTUBE_COOKIES", "")
        if env_val:
            data = env_val
        elif os.path.isfile("cookies.txt"):
            with open("cookies.txt", "r", encoding="utf-8") as f:
                data = f.read()
        elif os.path.isfile("youtube_cookies.txt"):
            with open("youtube_cookies.txt", "r", encoding="utf-8") as f:
                data = f.read()

    if not data or not data.strip():
        print("❌ Error: No cookie data found. Provide a file with --file, raw string with --secret, or set YOUTUBE_COOKIES.")
        sys.exit(1)

    decoded = CookieManager.decode_cookie_data(data)
    info = CookieManager.validate_cookies_content(decoded)

    print("========================================")
    print("🍪 YouTube Cookies Validation Report")
    print("========================================")
    print(f"Status: {'✅ Valid' if info['valid'] else '⚠️ Invalid or Incomplete'}")
    print(f"Includes YouTube Domain: {'Yes' if info['has_youtube'] else 'No'}")
    print(f"Critical Auth Tokens Found: {', '.join(info['critical_found']) or 'None'}")
    print(f"Expired Cookies Detected: {info['expired_count']}")
    print(f"Total Lines: {info.get('total_lines', 0)}")
    print(f"Message: {info['message']}")
    print("========================================")

    if args.export:
        CookieManager.export_cookie_file(decoded, args.export)
        print(f"📁 Successfully exported cookies to {args.export} (chmod 600)")


def cmd_fetch_info(args):
    """Retrieves walkthrough video metadata and available qualities without downloading video."""
    fetcher = WalkthroughFetcher()
    print(f"🔍 Fetching metadata for: {args.url}")
    try:
        info = fetcher.fetch_video_info(args.url, cookies_path=args.cookies, proxy=args.proxy)
        dur = int(info.get("duration") or 0)
        print("\n========================================")
        print(f"🎬 Title: {info.get('title') or 'Unknown'}")
        print(f"📺 Channel: {info.get('channel') or 'Unknown'}")
        print(f"⏱️ Duration: {dur}s ({dur // 60} mins)")
        print(f"🌟 Max Resolution: {info.get('max_resolution') or 'Unknown'}")
        print(f"🎮 60 FPS Support: {'Yes' if info.get('has_60fps') else 'No'}")
        print(f"📑 Chapters Count: {len(info.get('chapters') or [])}")
        print("========================================")
        if info.get("chapters"):
            print("Top Chapters:")
            for c in info["chapters"][:5]:
                c_start = c.get("start_time")
                start_label = int(c_start) if c_start is not None else 0
                print(f"  - [{start_label}s] {c.get('title')}")
    except Exception as e:
        print(f"❌ Failed to fetch video info: {e}")
        sys.exit(1)


def cmd_analyze(args):
    """Downloads transcript (zero video bytes) and identifies top dramatic cutscene moments with payoffs."""
    fetcher = WalkthroughFetcher()
    analyzer = CutsceneAnalyzer()

    print(f"🔍 Fetching video info and transcript for: {args.url}")
    info = fetcher.fetch_video_info(args.url, cookies_path=args.cookies, proxy=args.proxy)
    video_id = info.get("id") or _extract_video_key(args.url)

    print("📥 Extracting dialogue cues from subtitles...")
    cues = fetcher.fetch_transcript(args.url, video_id=video_id, cookies_path=args.cookies, proxy=args.proxy)

    if not cues:
        print("⚠️ No subtitles found for this video. Analyzing chapters for physical action climaxes & payoffs...")
        chapters = info.get("chapters") or []
        if not chapters:
            print("❌ No subtitles or chapters found. Provide manual --start and --end timestamps to dispatch.")
            sys.exit(0)

        dramatic_chapter_keywords = [
            "climax", "resolution", "choice", "consequences", "test", "interrogation",
            "hostage", "rescue", "murder", "chase", "confrontation", "conversation",
            "fight", "standoff", "decision", "truth", "alive",
        ]

        scored_chapters = []
        for chap in chapters:
            c_start = chap.get("start_time")
            c_end = chap.get("end_time")
            if c_start is None or c_end is None:
                continue

            dur = c_end - c_start
            if dur < 25:
                continue

            title = chap.get("title") or "Cutscene Chapter"
            title_lower = title.lower()
            score = 5.0
            for kw in dramatic_chapter_keywords:
                if kw in title_lower:
                    score += 5.0

            window = ActualPayoffDetector.calculate_chapter_payoff_window(
                chapter_start=c_start,
                chapter_end=c_end,
                target_duration=55.0,
            )
            scored_chapters.append({
                "title": title,
                "score": score,
                "chapter_dur": dur,
                "window": window,
            })

        scored_chapters.sort(key=lambda x: x["score"], reverse=True)

        if not scored_chapters:
            print("❌ No eligible chapters >= 25s found. Provide manual --start and --end timestamps.")
            sys.exit(0)

        print("\n=======================================================")
        print(f"🎬 Top {min(5, len(scored_chapters))} Action Climax Chapters Found (Payoff-First Alignment):")
        print("=======================================================")
        for idx, item in enumerate(scored_chapters[:5], 1):
            w = item["window"]
            short_title = f"{item['title']} - Climax | {args.game}"
            print(f"\n#{idx} [Action Score: {item['score']}] Chapter: \"{item['title']}\"")
            print(f"   🎯 Payoff Window: {w['start']}s -> {w['end']}s ({w['duration']}s)")
            print(f"   Arc Phase: {w['arc_phase']} (Anchored to final action resolution)")
            print(f"   Proposed Title: \"{short_title}\"")

        top_w = scored_chapters[0]["window"]
        top_title = f"{scored_chapters[0]['title']} - Climax | {args.game}"
        print("\n💡 Recommended Cloud Dispatch Command (Anchored to Actual Payoff):")
        dispatcher = CloudDispatcher(repo=args.repo)
        spec = dispatcher.generate_clip_spec(
            video_url=args.url,
            start_time=top_w["start"],
            end_time=top_w["end"],
            title=top_title,
            game_name=args.game,
            aspect_ratio=args.aspect_ratio,
        )
        print(dispatcher.get_dispatch_command(spec))
        return

    require_payoff = not getattr(args, "allow_open_ended", False)
    print(f"✅ Found {len(cues)} dialogue cues. Scoring dramatic tension & payoffs (require_payoff={require_payoff})...")
    segments = analyzer.find_viral_segments(
        cues,
        min_duration=args.min_dur,
        max_duration=args.max_dur,
        require_payoff=require_payoff,
    )

    if not segments:
        print("⚠️ No cutscene segments met strict payoff criteria. Re-run with --allow-open-ended to inspect open-ended candidates.")
        sys.exit(0)

    print("\n=======================================================")
    print(f"🔥 Top {len(segments)} Dramatic Cutscene Moments Found:")
    print("=======================================================")
    for idx, seg in enumerate(segments, 1):
        title = analyzer.generate_short_title(
            args.game,
            seg["sample_dialogue"].split("|")[0],
            payoff_phrase=seg.get("payoff_line"),
        )
        print(f"\n#{idx} [Score: {seg['score']}]  {seg['start']}s -> {seg['end']}s ({seg['duration']}s)")
        print(f"   Proposed Title: \"{title}\"")
        print(f"   🎯 Payoff [{seg.get('payoff_type', 'none')}]: \"{seg.get('payoff_line', '')}\" (Beat: {seg.get('pause_after', 0)}s, Score: {seg.get('payoff_score', 0)})")
        print(f"   Dialogue: \"{seg['sample_dialogue']}\"")

    top = segments[0]
    print("\n💡 Recommended Cloud Dispatch Command:")
    dispatcher = CloudDispatcher(repo=args.repo)
    title = analyzer.generate_short_title(
        args.game,
        top["sample_dialogue"].split("|")[0],
        payoff_phrase=top.get("payoff_line"),
    )
    spec = dispatcher.generate_clip_spec(
        video_url=args.url,
        start_time=top["start"],
        end_time=top["end"],
        title=title,
        game_name=args.game,
        aspect_ratio=args.aspect_ratio,
    )
    print(dispatcher.get_dispatch_command(spec))


def cmd_dispatch(args):
    """Prepares clip spec and dispatches cloud rendering to GitHub Actions."""
    dispatcher = CloudDispatcher(repo=args.repo)
    try:
        spec = dispatcher.generate_clip_spec(
            video_url=args.url,
            start_time=args.start,
            end_time=args.end,
            title=args.title,
            game_name=args.game,
            aspect_ratio=args.aspect_ratio,
            enable_subtitles=not args.no_subs,
            upload_to_youtube=args.upload,
        )
    except ValueError as e:
        print(f"❌ Invalid time range: {e}")
        sys.exit(1)

    result = dispatcher.dispatch(spec, dry_run=args.dry_run)
    if args.dry_run:
        print("🚀 [Dry-Run] Cloud Dispatch Command Ready:")
        print(result["command"])
    else:
        print(f"✅ Dispatched cloud render to {args.repo}! Workflow is running.")


def cmd_render_cloud_job(args):
    """
    Executed inside GitHub Actions CI/CD runner.
    Downloads specific slice using cookies, builds ASS subtitles, and renders final MP4.
    """
    print("🎬 Starting Cloud-Side Render Job...")
    start_time = float(args.start)
    end_time = float(args.end)
    if end_time <= start_time:
        print(f"❌ Invalid clip range: end ({end_time}) must be > start ({start_time})")
        sys.exit(1)

    video_url = args.url
    gdrive_id = getattr(args, "gdrive_file_id", None) or (os.environ.get("GDRIVE_FILE_ID") or "").strip() or None
    vid_key = gdrive_id or _extract_video_key(video_url)
    clip_duration = end_time - start_time
    short_style = getattr(args, "style", "anidoc")
    aspect_ratio = args.aspect_ratio
    if short_style == "gta" and aspect_ratio != "vertical_blurred":
        print(f"🎮 GTA countdown style uses the blurred-fill vertical layout (was {aspect_ratio}).")
        aspect_ratio = "vertical_blurred"

    os.makedirs(TEMP_DIR, exist_ok=True)
    os.makedirs(OUTPUT_DIR, exist_ok=True)

    temp_stem = os.path.join(TEMP_DIR, f"raw_clip_{vid_key}_{int(start_time)}_{int(end_time)}")
    temp_raw = f"{temp_stem}.mp4"
    ass_path: Optional[str] = os.path.join(TEMP_DIR, f"subs_{vid_key}_{int(start_time)}_{int(end_time)}.ass")

    raw_output_name = os.path.basename(args.output) if args.output else f"short_{vid_key}_{int(start_time)}_{aspect_ratio}.mp4"
    if not raw_output_name.lower().endswith(".mp4"):
        raw_output_name += ".mp4"
    output_filename = re.sub(r"[^A-Za-z0-9._-]", "_", raw_output_name)

    # 1. Resolve source: local file / gdrive file, else (legacy) YouTube section download
    actual_raw = VideoRenderer.find_existing_media_file(temp_raw)
    gdrive_id = getattr(args, "gdrive_file_id", None) or (os.environ.get("GDRIVE_FILE_ID") or "").strip() or None
    gdrive_name = getattr(args, "gdrive_name", None) or (os.environ.get("GDRIVE_FILE_NAME") or "").strip() or None
    if not actual_raw and gdrive_id:
        # Cut ONLY the needed section. Prefer authenticated rclone serve (range-seek => fetches only needed bytes).
        rclone_proc = None
        cut = None
        try:
            from core.gdrive_source import rclone_config_path, start_rclone_serve, stop_rclone_serve
            cfg = rclone_config_path()
            src_url = ""
            # if caller already provided a local served URL, use it directly
            if str(getattr(args, "url", "") or "").startswith("http://127.0.0.1:"):
                src_url = args.url
            elif cfg:
                # resolve name if missing
                if not gdrive_name:
                    try:
                        from core.gdrive_source import list_folder_videos
                        for it in list_folder_videos():
                            if it.get("id") == gdrive_id:
                                gdrive_name = it.get("name"); break
                    except Exception:
                        gdrive_name = None
                rclone_proc, base = start_rclone_serve()
                if base and gdrive_name:
                    import urllib.parse
                    src_url = f"{base}/{urllib.parse.quote(gdrive_name)}"
            if src_url:
                print(f"✂️ Fetching only the needed section {start_time}s-{end_time}s via authenticated Drive range-seek (no full download)...")
                cut = subprocess.run(
                    ["ffmpeg", "-v", "error", "-y", "-ss", str(start_time), "-i", src_url,
                     "-t", str(max(0.1, end_time - start_time)), "-c:v", "libx264", "-preset", "veryfast", "-crf", "16",
                     "-c:a", "aac", "-b:a", "192k", temp_raw],
                    text=True, capture_output=True,
                )
        except Exception as e:
            print(f"⚠️ rclone range-seek unavailable ({e}); will try other methods.")
        finally:
            try:
                if rclone_proc: stop_rclone_serve(rclone_proc)
            except Exception:
                pass

        if cut and cut.returncode == 0 and os.path.isfile(temp_raw) and os.path.getsize(temp_raw) > 100000:
            actual_raw = temp_raw
        else:
            # Fallback: public remote URL (works for small/public files), then authenticated download+cut.
            gdrive_url = f"https://drive.usercontent.google.com/download?id={gdrive_id}&export=download&confirm=t"
            print(f"✂️ Fetching only the needed section {start_time}s-{end_time}s from Google Drive...")
            cut2 = subprocess.run(
                ["ffmpeg", "-v", "error", "-y", "-ss", str(start_time), "-i", gdrive_url,
                 "-t", str(max(0.1, end_time - start_time)), "-c:v", "libx264", "-preset", "veryfast", "-crf", "16",
                 "-c:a", "aac", "-b:a", "192k", temp_raw],
                text=True, capture_output=True,
            )
            if cut2.returncode == 0 and os.path.isfile(temp_raw) and os.path.getsize(temp_raw) > 100000:
                actual_raw = temp_raw
            else:
                from core.gdrive_source import download_file as _gdl
                gdrive_path = os.path.join(TEMP_DIR, f"gdrive_{vid_key}.mp4")
                err = (cut2.stderr or '').strip()[-160:] if cut2 else ((cut.stderr or '').strip()[-160:] if cut else '')
                print(f"⚠️ Remote section-cut failed ({err}); falling back to authenticated download+cut...")
                gdrive_path = _gdl(gdrive_id, gdrive_path)
                if not (os.path.isfile(gdrive_path) and os.path.getsize(gdrive_path) > 1_000_000):
                    raise RuntimeError("gdrive download produced no valid video")
                r = subprocess.run(
                    ["ffmpeg", "-v", "error", "-y", "-ss", str(start_time), "-i", gdrive_path,
                     "-t", str(max(0.1, end_time - start_time)), "-c:v", "libx264", "-preset", "veryfast", "-crf", "16",
                     "-c:a", "aac", "-b:a", "192k", temp_raw],
                    text=True, capture_output=True,
                )
                if r.returncode != 0 or not (os.path.isfile(temp_raw) and os.path.getsize(temp_raw) > 100000):
                    raise RuntimeError(f"download+cut failed: {(r.stderr or '').strip()[-200:]}")
                actual_raw = temp_raw
    if not actual_raw:
        print(f"📥 Downloading section {start_time}s to {end_time}s for {vid_key}...")
        downloaded_path = VideoRenderer.download_video_section(
            video_url=video_url,
            start_time=start_time,
            end_time=end_time,
            output_filepath=temp_raw,
            cookies_path=args.cookies,
            proxy=args.proxy,
            po_token=getattr(args, "po_token", None),
            visitor_data=getattr(args, "visitor_data", None),
        )
        actual_raw = downloaded_path if os.path.isfile(downloaded_path) else temp_raw
        if not os.path.isfile(actual_raw):
            found = VideoRenderer.find_existing_media_file(temp_raw)
            if found:
                actual_raw = found
    else:
        print(f"📦 Pre-staged raw video slice detected: {actual_raw}")

    # 1b. Look at the pictures: trim end screens / promo cards / black off the clip edges,
    # reject clips that are mostly frozen, and recognise fast action (fights, chases).
    from core import clip_quality
    span = clip_quality.live_span(actual_raw)
    clip_class = span.get("class", "unknown")
    clip_stats = span.get("stats", {})
    trimmed = False
    if span:
        print(f"👀 Visual check: class={clip_class}, stats={clip_stats}, live {span['keep_start']}s-{span['keep_end']}s, dead_share={span['dead_share']}")
        if span["dead_share"] > 0.3 or clip_class == "static":
            raise RuntimeError(f"clip is mostly frozen frames (end screen, menu, promo or credits): {span}")
        if span["keep_start"] > 0 or span["keep_end"] < clip_duration - 2.5:
            new_len = span["keep_end"] - span["keep_start"]
            if new_len < 25:
                raise RuntimeError(f"only {new_len:.0f}s of live footage after trimming end screens/promos")
            trimmed_path = f"{temp_stem}_live.mp4"
            subprocess.run(
                ["ffmpeg", "-v", "error", "-y", "-ss", str(span["keep_start"]), "-i", actual_raw,
                 "-t", str(new_len), "-c:v", "libx264", "-preset", "veryfast", "-crf", "16",
                 "-c:a", "aac", "-b:a", "192k", trimmed_path],
                check=True,
            )
            print(f"✂️ Trimmed dead frames: kept {span['keep_start']}s-{span['keep_end']}s ({new_len:.0f}s)")
            actual_raw = trimmed_path
            start_time += span["keep_start"]
            end_time = start_time + new_len
            clip_duration = new_len
            trimmed = True

    # 1c. Streamer facecam / picture-in-picture overlay -> not a clean cutscene.
    ov = clip_quality.overlay_box(actual_raw)
    if ov:
        print(f"🧑‍💻 Overlay check: {ov}")
        if ov.get("found") and os.environ.get("REJECT_FACECAM", "true").lower() != "false":
            raise RuntimeError(f"source has a streamer facecam/overlay box ({ov['corner']}); not a clean cutscene")

    # 2. Extract transcript and generate ASS subtitles with AniDoc top question
    top_question = getattr(args, "top_question", None)
    game_name = getattr(args, "game", "Epic Game Cutscene")

    words_to_burn = []
    if args.enable_subtitles:
        try:
            print("🎙️ Transcribing cutscene audio for frame-accurate word-level subtitles...")
            words_to_burn = SubtitleBuilder.transcribe_audio_words(actual_raw, temp_dir=TEMP_DIR)
            if words_to_burn:
                print(f"✅ Transcribed {len(words_to_burn)} words directly from cutscene audio.")
        except Exception as e_w:
            print(f"⚠️ Audio transcription notice ({e_w}); checking VTT fallback...")

        if not words_to_burn:
            try:
                print("📝 Fetching transcript fallback cues...")
                fetcher = WalkthroughFetcher()
                cues = fetcher.fetch_transcript(video_url, video_id=vid_key, cookies_path=args.cookies, proxy=args.proxy)
                cues_to_burn = [c for c in cues if c["end"] > start_time and c["start"] < end_time]
                words_to_burn = SubtitleBuilder.cues_to_words(cues_to_burn, time_offset=start_time)
            except Exception as e:
                print(f"⚠️ Subtitle generation error ({e}); rendering without burned dialogue.")

    # A real story cutscene has dialogue. Almost no words means we grabbed an outro,
    # a credits roll, a menu or silent traversal: reject it so the next candidate is tried.
    hits = clip_quality.outro_hits(words_to_burn)
    strong = [h for h in hits if h in clip_quality.STRONG_OUTRO_PHRASES]
    if strong or len(hits) >= 2:
        raise RuntimeError(f"clip contains the uploader's outro/promo talk: {hits}")

    min_words = int(os.environ.get("MIN_DIALOGUE_WORDS", "20") or 0)
    is_action = (
        clip_class == "action" and not trimmed and span.get("dead_share", 1) <= 0.1
        and clip_stats.get("cuts_per_min", 99) <= 40
        # Fights and chases still have shouts and lines; 0-5 words is a silent montage or travel.
        and len(words_to_burn) >= int(os.environ.get("ACTION_MIN_WORDS", "6") or 6)
    )
    if is_action and len(words_to_burn) < min_words:
        print(f"⚔️ Low dialogue ({len(words_to_burn)} words) but sustained action on screen: keeping it as a fight/chase scene.")
    elif args.enable_subtitles and min_words and len(words_to_burn) < min_words:
        raise RuntimeError(
            f"clip has only {len(words_to_burn)} spoken words (< MIN_DIALOGUE_WORDS={min_words}); "
            "likely an outro, credits or gameplay, not a cutscene"
        )

    # Hook written from what is actually said/shown in this clip (after it passed every check).
    transcript = " ".join(str(w.get("w", "")) for w in words_to_burn)
    raw_title = getattr(args, "title", None) or raw_output_name
    scene_name = _resolve_scene_title(getattr(args, "scene_title", None), getattr(args, "title", None), raw_output_name)
    if not top_question:
        from core.hook_writer import write_hook
        top_question = write_hook(
            game_name, scene_name, transcript, clip_class,
            style="statement" if short_style == "gta" else "question",
        )
    if not top_question:
        qm = QuestionManager()
        game_slug = re.sub(r"[^a-zA-Z0-9]+", "_", game_name.lower())
        top_question = qm.generate_question(game_key=game_slug, game_name=game_name, cutscene_title=scene_name)
    print(f"💡 Top Hook: \"{top_question}\"")

    if words_to_burn or top_question:
        if short_style == "gta":
            SubtitleBuilder.generate_gta_ass(
                words=words_to_burn,
                output_path=ass_path,
                aspect_ratio_key=aspect_ratio,
                max_duration=clip_duration,
                hook=top_question,
            )
            print(f"✅ Generated GTA-style ASS (number, keyword pops, plain subs, progress bar) at {ass_path}")
        else:
            SubtitleBuilder.generate_anidoc_ass(
                words=words_to_burn,
                output_path=ass_path,
                aspect_ratio_key=aspect_ratio,
                max_duration=clip_duration,
                top_question=top_question,
            )
            print(f"✅ Generated AniDoc-style ASS with top engaging question at {ass_path}")
    else:
        ass_path = None

    # 3. Inspect audio payoff peak/drop telemetry safely
    audio_events = ActualPayoffDetector.detect_audio_climax(actual_raw, start_offset=start_time)
    if audio_events:
        top_ev = audio_events[0]
        print(f"🎯 Top audio beat detected: {top_ev['type']} at {top_ev['timestamp']}s (peak={top_ev.get('pre_peak_db')}dB)")

    # 4. Render final output with FFmpeg
    print(f"🎥 Rendering final Short (Aspect Ratio: {aspect_ratio})...")
    renderer = VideoRenderer(output_dir=OUTPUT_DIR, temp_dir=TEMP_DIR)
    final_path = renderer.render_short(
        raw_video_path=actual_raw,
        output_filename=output_filename,
        aspect_ratio=aspect_ratio,
        ass_subtitle_path=ass_path,
    )
    print(f"🎉 Short successfully rendered: {final_path}")

    # 5. Persist to upload history and publish only when --upload is enabled
    uploader = YouTubeUploader()
    from core.seo_optimizer import build_seo_metadata
    seo_preview = build_seo_metadata(
        title=raw_title,
        game_name=game_name,
        source_video_id=vid_key,
        cutscene_title=scene_name,
        top_question=top_question or "",
        transcript=transcript,
        history_records=uploader.load_history(),
    )
    print(f"🔎 SEO Title: {seo_preview['title']}")
    print(f"🏷️ SEO Hashtags: {' '.join(seo_preview['hashtags'])}")

    publish = bool(getattr(args, "upload", False))
    slot_reason = ""
    if publish and _slot_wait_enabled():
        # Scheduled runs: render first, then hold the upload for the 10:30 PM IST slot.
        from core import publish_slot
        publish, slot_reason = publish_slot.wait_for_slot(uploader.history_path)
        print(("🕛 " if publish else "⛔ Not publishing: ") + slot_reason, flush=True)
    if publish:
        record = uploader.publish_short(
            video_path=final_path,
            title=raw_title,
            game_name=game_name,
            source_video_id=vid_key,
            cutscene_title=scene_name,
            top_question=top_question or "",
            duration=clip_duration,
            transcript=transcript,
            extra={"gdrive_file_id": getattr(args, "gdrive_file_id", None), "source_url": getattr(args, "url", "")},
        )
        if not record.get("published"):
            # publish_short catches upload errors and records the render unpublished; treat
            # that as a failed attempt so the same-day retry loop tries again.
            raise RuntimeError(
                "YouTube upload did not complete (see the upload error above). "
                "The render is saved as an artifact."
            )
    else:
        if not slot_reason:
            print("ℹ️ YouTube upload disabled (--no-upload). Artifact saved only.")
        uploader.record_upload(
            video_file=final_path,
            title=seo_preview["title"],
            game_name=game_name,
            source_video_id=vid_key,
            cutscene_title=scene_name,
            top_question=top_question or "",
            published=False,
            duration=clip_duration,
            extra={"gdrive_file_id": getattr(args, "gdrive_file_id", None), "source_url": getattr(args, "url", "")},
        )
        if slot_reason:
            raise SlotMissedError(slot_reason)


class SlotMissedError(RuntimeError):
    """The Short rendered but its daily publish slot could not be used; it was kept unpublished."""


def _slot_wait_enabled() -> bool:
    """SLOT_WAIT is set by the workflow for slot runs only: scheduled runs and workflow_dispatch with
    slot_run=true. Other manual and forced runs publish at once."""
    return os.environ.get("SLOT_WAIT", "").strip().lower() in {"1", "true", "yes"}


def _select_verified_cutscene(candidate, fetcher, analyzer, crawler, cookies_path=None, proxy=None):
    """
    Validates that a walkthrough candidate is >= 180s and contains either a verified
    cutscene chapter or dense cutscene dialogue with a real payoff climax.
    Returns None instead of guessing an arbitrary timestamp window.
    """
    vid_url = candidate["url"]
    vid_id = candidate["video_id"]
    game_name = candidate["game_name"]

    try:
        info = fetcher.fetch_video_info(vid_url, cookies_path=cookies_path, proxy=proxy)
    except Exception as e:
        print(f"⚠️ Could not fetch metadata for '{candidate['title']}' ({vid_id}): {e}")
        info = {}

    duration = info.get("duration") or candidate.get("duration") or 0
    age_limit = info.get("age_limit") or candidate.get("age_limit") or 0
    chapters = info.get("chapters") or candidate.get("chapters") or []

    print(f"  ℹ️ [Candidate Stats] dur={duration}s, age_limit={age_limit}, chapters={len(chapters)}")

    if duration and duration < 180:
        print(f"⏭️ Rejecting '{candidate['title']}' ({vid_id}): duration {duration}s < 180s (Short/too short).")
        return None

    if duration and duration > 28800:
        print(f"⏭️ Rejecting '{candidate['title']}' ({vid_id}): duration {duration}s > 8 hours (oversized movie).", flush=True)
        return None

    t_low = (candidate.get("title") or "").lower()
    if "no commentary" not in t_low and any(k in t_low for k in (
        "reaction", "reacts", "let's play", "lets play", "first time playing", "blind playthrough",
        "commentary", "livestream", "live stream", "funny moments compilation", "rage",
    )):
        print(f"⏭️ Rejecting '{candidate['title']}' ({vid_id}): commentary/reaction upload, not a clean cutscene source.")
        return None

    if age_limit >= 18:
        print(f"⏭️ Rejecting '{candidate['title']}' ({vid_id}): age-restricted (age_limit={age_limit}).")
        return None
    # Long uploads end with the channel's outro / end screen and often open with an
    # intro card: never let a clip touch the first INTRO_GUARD or last OUTRO_GUARD seconds.
    intro_guard = float(os.environ.get("INTRO_GUARD_SECONDS", "30") or 30)
    outro_guard = float(os.environ.get("OUTRO_GUARD_SECONDS", "120") or 120)
    usable_end = (duration - outro_guard) if duration else None
    guarded = []
    for chap in chapters:
        c = dict(chap)
        c["start_time"] = max(float(c.get("start_time") or 0), intro_guard)
        if usable_end is not None:
            c["end_time"] = min(float(c.get("end_time") or 0), usable_end)
        guarded.append(c)
    chapters = guarded

    eligible_chapters = []
    for chap in chapters:
        c_title = chap.get("title", "")
        affinity = CutsceneAnalyzer.score_chapter_cutscene_affinity(c_title)
        if affinity < 0:
            continue
        dur = (chap.get("end_time") or 0) - (chap.get("start_time") or 0)
        if dur >= 25 and not crawler.is_previously_clipped(vid_id, c_title):
            eligible_chapters.append((chap, affinity))

    heatmap = info.get("heatmap") or []

    if eligible_chapters:
        # Prefer the chapter holding the most-replayed moment; keyword affinity breaks ties.
        best = None
        for chap, affinity in eligible_chapters:
            hw = ActualPayoffDetector.heatmap_window(
                heatmap, chap["start_time"], chap["end_time"], target_duration=55.0
            )
            score = affinity + (40.0 * hw["heat"] if hw else 0.0)
            if best is None or score > best[0]:
                best = (score, chap, hw)
        _, best_chap, window = best
        if window:
            print(f"🔥 Using YouTube 'Most replayed' peak at {window['payoff_timestamp']}s (heat={window['heat']}).")
        else:
            window = ActualPayoffDetector.calculate_chapter_payoff_window(
                chapter_start=best_chap["start_time"],
                chapter_end=best_chap["end_time"],
                target_duration=55.0,
            )
        scene_title = best_chap.get("title", candidate["title"])
        print(f"🎬 Selected Cutscene Chapter: '{scene_title}' ({window['start']}s -> {window['end']}s)")
        return {"start": window["start"], "end": window["end"], "scene_title": scene_title}

    if heatmap and duration and not chapters:
        # No chapters: use the video's most-replayed moment, away from intro and credits.
        hw = ActualPayoffDetector.heatmap_window(
            heatmap, 60.0, max(60.0, duration - 120.0), target_duration=55.0, min_peak=0.5
        )
        if hw and hw["duration"] >= 25:
            from core.seo_optimizer import clean_scene_title
            scene_title = clean_scene_title(candidate["title"], game_name) or "Climax Cutscene"
            if not crawler.is_previously_clipped(vid_id, scene_title):
                print(f"🔥 Selected most-replayed moment: {hw['start']}s -> {hw['end']}s (heat={hw['heat']})")
                return {"start": hw["start"], "end": hw["end"], "scene_title": scene_title}

    try:
        cues = fetcher.fetch_transcript(vid_url, video_id=vid_id, cookies_path=cookies_path, proxy=proxy)
    except Exception as exc:
        print(f"⏭️ Rejecting '{candidate['title']}' ({vid_id}): no chapters and transcript unavailable ({exc}).")
        return None

    segments = analyzer.find_viral_segments(cues, min_duration=25, max_duration=58, require_payoff=True)
    for seg in segments:
        scene_title = analyzer.generate_short_title(
            game_name, seg["sample_dialogue"], payoff_phrase=seg.get("payoff_line")
        )
        if not crawler.is_previously_clipped(vid_id, scene_title):
            print(f"🎬 Selected Dialogue Cutscene Climax: '{scene_title}' ({seg['start']}s -> {seg['end']}s)", flush=True)
            return {"start": seg["start"], "end": seg["end"], "scene_title": scene_title}

    print(f"⏭️ Rejecting '{candidate['title']}' ({vid_id}): no verified cutscene chapters or payoff dialogue found (cues={len(cues)}, segs={len(segments)}).", flush=True)
    return None


BLOCK_STATE_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "download_block_state.json")


def _gh_error(msg: str) -> None:
    """Prints a GitHub Actions error annotation and adds it to the run summary."""
    print(f"::error title=Walkthrough Short not uploaded::{msg}", flush=True)
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        try:
            with open(summary, "a", encoding="utf-8") as f:
                f.write(f"### ❌ No Short uploaded\n\n{msg}\n")
        except Exception:
            pass


def _clear_block_state() -> None:
    if os.path.isfile(BLOCK_STATE_PATH):
        os.remove(BLOCK_STATE_PATH)


def _abort_blocked(count: int, detail: str) -> None:
    """Stops the job early when YouTube refuses the runner, instead of burning the timeout."""
    state = {
        "blocked_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "candidates_blocked": count,
        "detail": detail[:300],
    }
    try:
        with open(BLOCK_STATE_PATH, "w", encoding="utf-8") as f:
            json.dump(state, f, indent=2)
    except Exception:
        pass
    _gh_error(
        "YouTube is refusing downloads from the GitHub runner (bot check / HTTP 403) on "
        f"{count} candidates in a row. Refresh the YOUTUBE_COOKIES secret (export from a private "
        "window, then close it) or add a residential YOUTUBE_PROXY secret. The hourly schedule "
        "retries automatically after the back-off."
    )
    sys.exit(2)


def _probe_duration_seconds(path_or_url: str) -> float:
    try:
        out = subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", path_or_url],
            capture_output=True, text=True, timeout=60,
        ).stdout.strip()
        return float(out.splitlines()[0]) if out else 0.0
    except Exception:
        return 0.0


def _pick_window_from_local_video(video_path: str, analyzer: CutsceneAnalyzer, min_dur: int = 30, max_dur: int = 58):
    """Transcribe short sampled windows from a local/remote video and pick the best cinematic payoff window."""
    os.makedirs(TEMP_DIR, exist_ok=True)
    duration = _probe_duration_seconds(video_path)
    if duration < 120:
        return None
    # sample a few windows across the middle (avoid intros/outros)
    start_points = []
    for frac in (0.25, 0.4, 0.55, 0.7):
        s = max(30.0, duration * frac)
        if s + max_dur + 10 < duration - 30:
            start_points.append(s)
    if not start_points:
        start_points = [max(30.0, duration * 0.35)]
    best = None
    for s in start_points:
        tmp = os.path.join(TEMP_DIR, f"probe_{int(s)}_{os.getpid()}.mp4")
        try:
            r = subprocess.run(
                ["ffmpeg", "-v", "error", "-y", "-ss", str(s), "-i", video_path, "-t", "75",
                 "-c:v", "libx264", "-preset", "veryfast", "-crf", "20", "-c:a", "aac", "-b:a", "128k", tmp],
                capture_output=True, text=True, timeout=180,
            )
            if r.returncode != 0 or not os.path.isfile(tmp):
                continue
            words = SubtitleBuilder.transcribe_audio_words(tmp, temp_dir=TEMP_DIR)
            if not words:
                continue
            cues = [{"start": w["start"] + s, "end": w["end"] + s, "text": w["word"]} for w in words]
            segs = analyzer.find_viral_segments(cues, min_duration=min_dur, max_duration=max_dur, require_payoff=False)
            if segs:
                seg = segs[0]
                score = float(seg.get("score") or 0)
                if (best is None) or score > best["score"]:
                    best = {"start": float(seg["start"]), "end": float(seg["end"]), "score": score,
                            "sample_dialogue": seg.get("sample_dialogue", ""), "scene_title": seg.get("sample_dialogue", "Cinematic moment")[:80]}
        except Exception:
            continue
        finally:
            try:
                if os.path.isfile(tmp): os.remove(tmp)
            except Exception:
                pass
    return best


def cmd_daily_job(args):
    """Autonomous 24-hour cloud runner entrypoint (Drive-only source)."""
    from core.preflight_gate import check_preflight_gate
    if not check_preflight_gate() and not getattr(args, "force", False):
        print("⏸️ Pre-flight spacing gate not satisfied (one upload per IST day, >= 20h apart). Exiting daily job.")
        sys.exit(0)

    from core.gdrive_source import list_folder_files, FOLDER_ID_DEFAULT
    folder_id = getattr(args, "gdrive_folder_id", None) or os.environ.get("GDRIVE_FOLDER_ID") or FOLDER_ID_DEFAULT
    analyzer = CutsceneAnalyzer()

    print(f"📁 Drive-only source: listing folder {folder_id}", flush=True)
    files = list_folder_files(folder_id)
    if not files:
        _gh_error("No source videos found in the Google Drive folder. Upload walkthrough videos to the folder.")
        print("❌ No Drive source videos found.", flush=True)
        sys.exit(1)

    # Track which Drive files were already used (from upload_history.json / state if present)
    used = set()
    history_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "upload_history.json")
    try:
        with open(history_path, "r", encoding="utf-8") as f:
            history = json.load(f)
    except Exception:
        history = []
    entries = history if isinstance(history, list) else history.get("entries", []) if isinstance(history, dict) else []
    for e in entries:
        if isinstance(e, dict):
            for k in ("gdrive_file_id", "source_video_id", "video_id", "source_name"):
                v = e.get(k)
                if v: used.add(str(v))

    candidates = [f for f in files if f["id"] not in used and f["name"] not in used] or files
    print(f"🎯 {len(candidates)} Drive candidate(s) (of {len(files)} total).", flush=True)

    rendered_successfully = False
    for candidate in candidates:
        fid = candidate["id"]
        name = candidate.get("name") or fid
        gdrive_url = f"https://drive.usercontent.google.com/download?id={fid}&export=download&confirm=t"
        print(f"🎬 Inspecting Drive source: {name} ({fid})", flush=True)
        picked = _pick_window_from_local_video(gdrive_url, analyzer)
        if not picked:
            # fallback: middle 45s window (or a safe default when duration probe fails on remote URL)
            dur = _probe_duration_seconds(gdrive_url)
            if dur >= 60:
                mid = max(30.0, dur * 0.4)
                picked = {"start": mid, "end": min(dur - 10, mid + 45), "scene_title": os.path.splitext(name)[0]}
            else:
                print(f"⚠️ Could not read duration for {name}; trying a default middle window.", flush=True)
                picked = {"start": 300.0, "end": 345.0, "scene_title": os.path.splitext(name)[0]}
        start_sec = picked["start"]
        end_sec = picked["end"]
        scene_title = re.sub(r"[^A-Za-z0-9 ]+", " ", picked.get("scene_title") or os.path.splitext(name)[0]).strip() or "Cinematic moment"
        game_name = re.sub(r"[_\\-]+", " ", os.path.splitext(name)[0]).strip()[:60] or "Gameplay"
        render_args = argparse.Namespace(
            url=gdrive_url,
            gdrive_file_id=fid,
            start=start_sec,
            end=end_sec,
            aspect_ratio="vertical_letterbox",
            style=getattr(args, "style", "anidoc"),
            enable_subtitles=True,
            cookies=None,
            proxy=None,
            po_token=None,
            visitor_data=None,
            output=f"{re.sub(r'[^A-Za-z0-9]+', '_', scene_title)[:40]}_{'gta' if getattr(args, 'style', 'anidoc') == 'gta' else 'letterbox'}.mp4",
            top_question=None,
            game=game_name,
            scene_title=scene_title,
            title=f"{scene_title} | {game_name}",
            upload=getattr(args, "upload", False),
        )
        try:
            cmd_render_cloud_job(render_args)
            rendered_successfully = True
            _clear_block_state()
            break
        except SlotMissedError as e:
            _gh_error(f"Rendered, but not published: {e}. The Short is kept as an artifact.")
            sys.exit(1)
        except Exception as e:
            err = str(e)
            if "too short/unreadable" in err.lower() or "duration" in err.lower():
                # shouldn't happen here, but keep safe
                pass
            print(f"⚠️ Render failed for Drive source '{name}': {e}. Trying next...", flush=True)
            # If the chosen window was bad (e.g. beyond duration / no stream), retry once with a safe early window.
            if "No such file" not in err and start_sec > 120:
                try:
                    print(f"↩️ Retrying {name} with a safe early window...", flush=True)
                    render_args.start = 120.0
                    render_args.end = 165.0
                    cmd_render_cloud_job(render_args)
                    rendered_successfully = True
                    _clear_block_state()
                    break
                except Exception as e2:
                    print(f"⚠️ Retry also failed for '{name}': {e2}", flush=True)

    if not rendered_successfully:
        print("❌ Could not render any Drive source. Aborting.")
        sys.exit(1)


def cmd_gameplay_montage(args):
    """Build a GTA-reference-style gameplay montage Short from one long video."""
    from core.gameplay_montage import build_montage
    captions = [c.strip() for c in (getattr(args, "captions", "") or "").split(";") if c.strip()] or None
    out = build_montage(
        args.source, args.output,
        chapters=args.chapters, cut_seconds=args.cut_seconds,
        max_cuts=args.max_cuts, captions=captions,
    )
    print(f"✅ Gameplay montage rendered: {out}")


def cmd_mission_explainer(args):
    """Build a narrated one-mission explainer Short (reference format)."""
    from core.mission_explainer import build_explainer
    script = getattr(args, "script", "") or ""
    if getattr(args, "script_file", ""):
        with open(args.script_file, encoding="utf-8") as f:
            script = f.read()
    transcript = ""
    if getattr(args, "transcript_file", ""):
        with open(args.transcript_file, encoding="utf-8") as f:
            transcript = f.read()
    source_words = None
    if getattr(args, "source_words_json", ""):
        import json as _json
        with open(args.source_words_json, encoding="utf-8") as f:
            source_words = _json.load(f)
    window = None
    start, end = getattr(args, "start", None), getattr(args, "end", None)
    if (start is None) != (end is None):
        print("❌ --start and --end must be provided together")
        sys.exit(1)
    if start is not None and end is not None:
        window = (start, end)
    source = getattr(args, "source", "") or ""
    drive_video = None
    drive_file = getattr(args, "drive_file", "") or ""
    if not source and not drive_file:
        drive_file = "auto"  # fully automatic: rotate unused Drive video
    if drive_file:
        from core.mission_explainer import fetch_drive_window_ex
        fetched = os.path.join(os.environ.get("TMPDIR", "temp"), "drive_mission_source.mp4")
        source, drive_video = fetch_drive_window_ex(drive_file, fetched)
    if drive_video and getattr(args, "game", "") in ("auto", ""):
        args.game = re.sub(r"[_\-]+", " ", re.sub(r"\.[^.]+$", "", drive_video.get("name", "game"))).strip().title() or "Gameplay"
    if str(getattr(args, "mission", "") or "").strip().lower() in ("", "mission", "the mission"):
        args.mission = "main story"
    from core.mission_explainer import _video_use_count, pick_script_variant
    variant = pick_script_variant(
        args.game, args.mission, transcript,
        _video_use_count(drive_video) if drive_video else 0,
    )
    out, explainer_script = build_explainer(
        source, args.output, script=script or None, transcript=transcript,
        game=args.game, mission=args.mission, voice=args.voice, mission_window=window,
        source_words=source_words, engine=getattr(args, "engine", "auto"),
        tail_seconds=getattr(args, "tail_seconds", 18.0), script_variant=variant,
    )
    if getattr(args, "upload", False):
        from core.gameplay_montage import probe_duration as _probe_dur
        from core.mission_explainer import explainer_title
        from core.youtube_uploader import YouTubeUploader

        uploader = YouTubeUploader()
        publish = True
        slot_reason = ""
        if _slot_wait_enabled():
            from core import publish_slot

            publish, slot_reason = publish_slot.wait_for_slot(uploader.history_path)
            print(("🕛 " if publish else "⛔ Not publishing: ") + slot_reason, flush=True)
        extra = {
            "drive_file": (drive_video or {}).get("name", ""),
            "gdrive_file_id": (drive_video or {}).get("id", ""),
            "window": (drive_video or {}).get("_window", ""),
        }
        if publish:
            record = uploader.publish_short(
                video_path=out,
                title=explainer_title(explainer_script, args.game, args.mission),
                game_name=args.game,
                source_video_id=(drive_video or {}).get("id", ""),
                cutscene_title=args.mission,
                top_question="",
                duration=_probe_dur(out),
                transcript=explainer_script,
                extra=extra,
            )
            if not record.get("published"):
                raise RuntimeError("YouTube upload did not complete (see the upload error above). "
                                   "The render is saved as an artifact.")
        else:
            uploader.record_upload(
                video_file=out,
                title=explainer_title(explainer_script, args.game, args.mission),
                game_name=args.game,
                source_video_id=(drive_video or {}).get("id", ""),
                cutscene_title=args.mission,
                top_question="",
                published=False,
                duration=_probe_dur(out),
                extra={**extra, "status": "explainer_artifact"},
            )
            if slot_reason:
                raise SlotMissedError(slot_reason)
    elif drive_video:
        from core.mission_explainer import record_explainer_use
        record_explainer_use(drive_video, os.path.basename(out), args.game, args.mission)
    print(f"✅ Mission explainer rendered: {out}")

def main():
    parser = argparse.ArgumentParser(
        description="Gameplay Walkthrough Shorts Clipper (Termux + GitHub Actions)"
    )
    subparsers = parser.add_subparsers(dest="subcommand", required=True)

    # validate-cookies
    p_cookie = subparsers.add_parser("validate-cookies", help="Validate YouTube cookies")
    p_cookie.add_argument("--file", help="Path to cookies.txt file")
    p_cookie.add_argument("--secret", help="Raw or base64 cookie string")
    p_cookie.add_argument("--export", help="Export clean cookies.txt to given path")
    p_cookie.set_defaults(func=cmd_validate_cookies)

    # fetch-info
    p_info = subparsers.add_parser("fetch-info", help="Fetch walkthrough video metadata")
    p_info.add_argument("url", help="YouTube video URL")
    p_info.add_argument("--cookies", help="Path to cookies.txt")
    p_info.add_argument("--proxy", help="HTTP/HTTPS/SOCKS5 proxy URL")
    p_info.set_defaults(func=cmd_fetch_info)

    # analyze
    p_analyze = subparsers.add_parser("analyze", help="Analyze cutscene dialogue and find viral clips")
    p_analyze.add_argument("url", help="YouTube video URL")
    p_analyze.add_argument("--game", default="Detroit: Become Human", help="Game title")
    p_analyze.add_argument("--aspect-ratio", default=DEFAULT_ASPECT_RATIO, choices=list(ASPECT_RATIOS.keys()))
    p_analyze.add_argument("--min-dur", type=int, default=25, help="Minimum clip duration in seconds")
    p_analyze.add_argument("--max-dur", type=int, default=58, help="Maximum clip duration in seconds")
    p_analyze.add_argument("--cookies", help="Path to cookies.txt")
    p_analyze.add_argument("--proxy", help="HTTP/HTTPS/SOCKS5 proxy URL")
    p_analyze.add_argument("--repo", default="loobah18-arch/gameplay-walkthrough-shorts", help="GitHub repo")
    p_analyze.add_argument("--allow-open-ended", action="store_true", default=False, help="Allow clips without a decisive payoff/climax")
    p_analyze.set_defaults(func=cmd_analyze)

    # dispatch
    p_disp = subparsers.add_parser("dispatch", help="Dispatch cloud render job to GitHub Actions")
    p_disp.add_argument("url", help="YouTube video URL")
    p_disp.add_argument("--start", required=True, type=parse_timestamp_arg, help="Start time in seconds or HH:MM:SS")
    p_disp.add_argument("--end", required=True, type=parse_timestamp_arg, help="End time in seconds or HH:MM:SS")
    p_disp.add_argument("--title", default="Epic Game Cutscene Moment", help="Short Title")
    p_disp.add_argument("--game", default="Detroit: Become Human", help="Game Name")
    p_disp.add_argument("--aspect-ratio", default=DEFAULT_ASPECT_RATIO, choices=list(ASPECT_RATIOS.keys()))
    p_disp.add_argument("--no-subs", action="store_true", help="Disable burned subtitles")
    p_disp.add_argument("--upload", action="store_true", help="Upload to YouTube Shorts")
    p_disp.add_argument("--dry-run", action="store_true", default=False, help="Print command without running")
    p_disp.add_argument("--repo", default="loobah18-arch/gameplay-walkthrough-shorts", help="Target GitHub repo")
    p_disp.set_defaults(func=cmd_dispatch)

    # render-cloud-job
    p_cloud = subparsers.add_parser("render-cloud-job", help="Internal cloud runner job")
    p_cloud.add_argument("--url", required=True, help="YouTube video URL (or source label when using --gdrive-file-id)")
    p_cloud.add_argument("--gdrive-file-id", dest="gdrive_file_id", help="Google Drive file id to use as source video (skips YouTube download; cuts only the needed section)")
    p_cloud.add_argument("--start", required=True, type=parse_timestamp_arg, help="Start time in seconds or HH:MM:SS")
    p_cloud.add_argument("--end", required=True, type=parse_timestamp_arg, help="End time in seconds or HH:MM:SS")
    p_cloud.add_argument("--aspect-ratio", default=DEFAULT_ASPECT_RATIO, choices=list(ASPECT_RATIOS.keys()))
    p_cloud.add_argument(
        "--style", choices=["anidoc", "gta"], default="anidoc",
        help="On-screen style: anidoc (question hook + karaoke captions) or gta (running yellow number, keyword pops, plain subtitles, progress bar on a blurred-fill frame)",
    )
    p_cloud.add_argument("--enable-subtitles", action="store_true", default=False, help="Burn styled ASS subtitles")
    p_cloud.add_argument("--no-subtitles", dest="enable_subtitles", action="store_false", help="Disable ASS subtitles")
    p_cloud.add_argument("--top-question", help="AniDoc-style top engaging question header")
    p_cloud.add_argument("--game", default="Epic Game Cutscene", help="Game Name")
    p_cloud.add_argument("--title", help="Cutscene Short title")
    p_cloud.add_argument("--scene-title", dest="scene_title", help="Untruncated cutscene chapter or scene title")
    p_cloud.add_argument("--cookies", help="Path to cookies.txt")
    p_cloud.add_argument("--proxy", help="HTTP/HTTPS/SOCKS5 proxy URL")
    p_cloud.add_argument("--po-token", help="YouTube PO Token")
    p_cloud.add_argument("--visitor-data", help="YouTube Visitor Data")
    p_cloud.add_argument("--output", help="Output filename")
    p_cloud.add_argument("--upload", action="store_true", default=False, help="Upload rendered Short to YouTube")
    p_cloud.add_argument("--no-upload", dest="upload", action="store_false", help="Skip YouTube upload")
    p_cloud.set_defaults(func=cmd_render_cloud_job)

    # daily-job (autonomous 24-hour pipeline)
    p_daily = subparsers.add_parser("daily-job", help="Autonomous 24-hour walkthrough cutscene clipper (Drive-only source)")
    p_daily.add_argument("--game", help="Optional game override (default: auto-rotate catalog)")
    p_daily.add_argument("--gdrive-folder-id", dest="gdrive_folder_id", help="Google Drive folder id containing source walkthrough videos")
    p_daily.add_argument("--force", action="store_true", help="Bypass the pre-flight spacing gate and slot wait")
    p_daily.add_argument("--style", choices=["anidoc", "gta"], default="anidoc", help="On-screen style for the rendered Short")
    p_daily.add_argument("--upload", action="store_true", default=True, help="Upload rendered Short to YouTube (default: True)")
    p_daily.add_argument("--no-upload", dest="upload", action="store_false", help="Skip YouTube upload")
    p_daily.add_argument("--cookies", help="Path to cookies.txt")
    p_daily.add_argument("--proxy", help="HTTP/HTTPS/SOCKS5 proxy URL")
    p_daily.add_argument("--po-token", help="YouTube PO Token")
    p_daily.add_argument("--visitor-data", help="YouTube Visitor Data")
    p_daily.set_defaults(func=cmd_daily_job)

    # gameplay-montage (GTA reference style: gameplay beats, numbered chapters)
    p_montage = subparsers.add_parser(
        "gameplay-montage",
        help="Stitch gameplay beats across a long video into a numbered-chapter vertical montage Short",
    )
    p_montage.add_argument("source", help="Long gameplay/walkthrough video file")
    p_montage.add_argument("--output", default="output/gameplay_montage.mp4", help="Output MP4 path")
    p_montage.add_argument("--chapters", type=int, default=5, help="Number of numbered chapters (caption grouping)")
    p_montage.add_argument("--cut-seconds", type=float, default=1.8, help="Seconds per fast cut")
    p_montage.add_argument("--max-cuts", type=int, default=32, help="Maximum number of cuts")
    p_montage.add_argument("--captions", default="", help="Semicolon-separated phrases: per cut if enough, else per chapter")
    p_montage.set_defaults(func=cmd_gameplay_montage)

    # mission-explainer (reference format: narrated one-mission explanation)
    p_exp = subparsers.add_parser(
        "mission-explainer",
        help="Narrate one auto-detected mission with an AI voice over quiet game audio (no added music)",
    )
    p_exp.add_argument("source", nargs="?", default="", help="Long gameplay video (omit when --drive-file is used)")
    p_exp.add_argument("--output", default="output/mission_explainer.mp4", help="Output MP4 path")
    p_exp.add_argument("--voice", default="en-US-ChristopherNeural", help="Edge TTS voice id (edge engine)")
    p_exp.add_argument("--engine", default="auto", choices=["auto", "kokoro", "elevenlabs", "piper", "edge"], help="Narration engine")
    p_exp.add_argument("--script", default="", help="Explanation script text (else auto-written)")
    p_exp.add_argument("--script-file", default="", help="File containing the script")
    p_exp.add_argument("--transcript-file", default="", help="Mission transcript file for auto-script")
    p_exp.add_argument("--source-words-json", default="", help="Timed source dialogue JSON for scene matching")
    p_exp.add_argument("--game", default="Epic Game")
    p_exp.add_argument("--mission", default="mission")
    p_exp.add_argument("--start", type=float, default=None, help="Mission start override")
    p_exp.add_argument("--end", type=float, default=None, help="Mission end override")
    p_exp.add_argument("--drive-file", default="", help="Mission source file in the linked Drive folder (name/id)")
    p_exp.add_argument("--tail-seconds", type=float, default=18.0, help="Seconds of original-audio clips after narration")
    p_exp.add_argument("--upload", action="store_true", default=False, help="Publish to YouTube (slot-gated when SLOT_WAIT set)")
    p_exp.add_argument("--no-upload", dest="upload", action="store_false", help="Artifact only (default)")
    p_exp.set_defaults(func=cmd_mission_explainer)

    args = parser.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
