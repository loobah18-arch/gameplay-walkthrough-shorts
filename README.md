# Gameplay Walkthrough Shorts Clipper

Turns long gameplay walkthroughs (from your Google Drive folder) into vertical (9:16) cutscene-style YouTube Shorts. Rendering runs on GitHub Actions (not on your phone).

## What it does now (current)
- **Two on-screen styles for clip renders** (`render-cloud-job --style`, `render_walkthrough_short.yml` input `short_style`): `anidoc` (default: question hook + karaoke pop captions) or `gta` (GTA 6 heist-reference look: blurred-fill frame, running yellow GTA number, keyword pops, plain game-style subtitles, bottom progress bar, statement hook). The daily workflow renders narrated mission explainers with AniDoc-style captions and a progress bar.
- **Source: Google Drive folder only** (no YouTube source download/cookies for the daily pipeline).
- Finds a good cinematic/hook moment, then **fetches/cuts only that needed section** (range-seek via authenticated rclone) — it does **not** download the whole video when range-seek works (falls back to authenticated download+cut only if needed).
- Renders a 1080x1920 letterbox Short with styled subtitles/question hook and quality checks (skips frozen/end-screen/menu/overlay/low-dialogue clips).
- **No extra background music added by the repo** (original game audio is kept).
- Uploads to YouTube when upload is enabled and YouTube OAuth secrets are valid.
- Safety gates: fixed **10:30 PM IST** slot (render release 9:00 PM IST, upload held to 10:30 PM), one-per-IST-day / >=20h spacing, preflight/candle checks. Copied from roblox-auto-shorts/anidoc-ai-automation: cheap check-ups every 2h and every 10 min through the evening, a 12-hour late grace (a run GitHub delivers hours late still uploads that day instead of being rejected), and an exact-due timer job that sleeps until the release and relaunches the pipeline — so dropped/late GitHub timers don't lose the day.
- The slot is fixed by owner choice; `core/upload_tuner.py` only records observations and no longer changes the slot.

## Setup (GitHub)
- Repo variable: `GDRIVE_FOLDER_ID` = your Drive folder ID (folder shared as “Anyone with the link can view” is enough for listing; authenticated access is recommended for big files).
- Repo secret: `RCLONE_CONFIG` = rclone config content for a Google Drive remote named `gdrive` (used for authenticated range-seek/cut of only the needed section; avoids big-file public download limits).
- Upload secrets (only if publishing): `YOUTUBE_CLIENT_ID`, `YOUTUBE_CLIENT_SECRET`, `YOUTUBE_REFRESH_TOKEN` (or CLIENT_ID/SECRET/REFRESH_TOKEN).

## Run
- Workflow: `.github/workflows/daily_walkthrough_short.yml`
- Manual: Actions → “Daily 10:30 PM IST Walkthrough Cutscene Shorts Pipeline” → Run workflow
  - `publish_to_youtube`: `true` to publish, `false` for artifact-only
  - `force_run`: `true` to bypass the spacing preflight for a manual test

## Local (for dev)
```bash
python3 -m py_compile cli.py core/gdrive_source.py core/video_renderer.py
```

## Notes / limits
- “Good moment” selection is cinematic/hook/dialogue-scoring (heuristic) — not a perfect fight/funny detector.
- The repo does not add BGM; it cannot remove music already baked into the source video.
