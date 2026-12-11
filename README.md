# 🎮 Gameplay Walkthrough Shorts Clipper

> Turn long-form 4K gameplay walkthroughs and game movie cutscenes into high-retention, cinematic YouTube Shorts like [SaisenGames' Detroit Connor Short](https://youtube.com/shorts/kepvkxTGqVM).

Built with a **zero-phone-load architecture**: all metadata inspection and dialogue scoring run surgically on lightweight environments (e.g. Termux on Android), while heavy multi-gigabyte video slicing, 60fps rendering, and ASS subtitle burning are fully offloaded to GitHub Actions cloud runners.

---

## 🌟 Key Features

- **Cinematic 1:1 Square & 9:16 Layouts**:
  - `square` (1080x1080 / 2160x2160): Exactly matches SaisenGames reference layout — center-crops widescreen cutscenes into high-resolution square framing focusing on dramatic character faces and action.
  - `vertical_crop` (1080x1920): Direct 9:16 vertical crop.
  - `vertical_blurred` (1080x1920): Centered gameplay with blurred background letterboxing.
- **Google Drive Source (No YouTube Source Cookies Required)**:
  - **Daily production reads walkthrough videos from a public Google Drive folder**, not YouTube.
  - Nothing renders on your phone; all rendering happens on GitHub-hosted runners.
  - No Tailscale, paid proxy, recurring cookie export, or phone exit node is required.
- **Targeted Slicing (`--download-sections`)**:
  - Never downloads multi-hour 50GB walkthrough videos. It downloads **only** the requested 30–60 second cutscene window.
- **Dynamic Dialogue Tension Analyzer**:
  - Scans subtitle transcripts to detect emotional dialogue (keywords like `machine`, `living being`, `deviant`, `betray`, `sacrifice`, `alive`, `choice`).
- **High-Retention ASS Subtitles**:
  - Generates ASS subtitles with centered bold typography, drop shadows, and automatic gold keyword highlights.
- **Broadcast Audio Loudnorm**:
  - Masters game dialogue and sound effects to YouTube Shorts EBU R128 standard (-14 LUFS, -1.5 dB True Peak).

---

## 🏗️ Architecture

```
                                  [ Lightweight Client (Termux Phone) ]
                                    │
                                    ├──> python3 cli.py analyze <url> (Extracts text cues only)
                                    └──> python3 cli.py dispatch <url> --start ... --end ...
                                                │
                                                ▼ (Dispatches via gh workflow run)
[ Cloud Runner (GitHub Actions ubuntu-latest) ]
  ├── 🍪 Decode YOUTUBE_COOKIES secret -> cookies.txt
  ├── 🛡️ Connect to bgutil PO token service (port 4416)
  ├── 📥 yt-dlp --download-sections "*START-END" (Downloads ONLY 45s clip)
  ├── 📝 Generate stylized ASS subtitles
  ├── 🎬 FFmpeg render (1:1 Square / 9:16 Vertical + EBU R128 audio)
  └── 📦 Export Short as downloadable artifact & optional YouTube upload
```

---

## 📁 Setting Up Google Drive Source

Daily rendering does **not** require `YOUTUBE_COOKIES`, `YOUTUBE_COOKIES_2`, YouTube PO tokens, Tailscale, paid proxies, or rendering on your phone.

1. Create/pick a **Google Drive folder** containing gameplay walkthrough videos (`.mp4`, `.mkv`, `.webm`, `.mov`, `.m4v`).
2. Upload source videos to that folder from your phone or any other device. Rendering still happens on GitHub Actions.
3. Share the folder as **Anyone with the link can view** (source videos only; no private secrets).
4. Copy the folder ID from its link (`https://drive.google.com/drive/folders/FOLDER_ID`).
5. In GitHub repository **Settings → Secrets and variables → Actions → Variables**, add/update:
   - **Name**: `GDRIVE_FOLDER_ID`
   - **Value**: `FOLDER_ID`
6. Optional source-choice controls remain handled by `GDRIVE_FOLDER_ID`; no repeated re-exporting cookies.

**YouTube upload authorization is separate.** To actually publish, configure `YOUTUBE_CLIENT_ID`, `YOUTUBE_CLIENT_SECRET`, `YOUTUBE_REFRESH_TOKEN`. Those authorize uploads; they are not source-download cookies.

**Separate legacy/manual YouTube rendering:** `render_walkthrough_short` can render a YouTube source URL, but that optional path may need cookies if YouTube blocks cloud downloads. The scheduled Drive-only `daily_walkthrough_short` pipeline does not.

---

## 🚀 Quickstart & Usage

### 1. Inspect Walkthrough Metadata
Check title, duration, 60fps support, and story chapters without downloading:
```bash
python3 cli.py fetch-info "https://www.youtube.com/watch?v=WALKTHROUGH_ID"
```

### 2. Discover Viral Cutscene Moments
Automatically scan the transcript for high-tension dialogue and get recommended clip timestamps:
```bash
python3 cli.py analyze "https://www.youtube.com/watch?v=WALKTHROUGH_ID" \
  --game "Detroit: Become Human" \
  --aspect-ratio square
```

### 3. Dispatch Cloud Render
Send the job to GitHub Actions to render in the cloud:
```bash
# Preview command first (dry-run):
python3 cli.py dispatch "https://www.youtube.com/watch?v=WALKTHROUGH_ID" \
  --start 1240 \
  --end 1295 \
  --title "Connor: Just a Machine or Living Being?" \
  --aspect-ratio square \
  --dry-run

# Run live on GitHub Actions:
python3 cli.py dispatch "https://www.youtube.com/watch?v=WALKTHROUGH_ID" \
  --start 1240 \
  --end 1295 \
  --title "Connor: Just a Machine or Living Being?" \
  --aspect-ratio square
```

### 4. Trigger Directly from GitHub Actions Web UI
You can also manually trigger the pipeline directly from GitHub:
1. Go to the **Actions** tab on GitHub.
2. Select **Render Gameplay Walkthrough Short**.
3. Click **Run workflow**, paste the YouTube URL, start/end timestamps, and select `square` (1:1) or `vertical_crop` (9:16).
4. Download the completed `.mp4` file from the **Artifacts** section of the run.

---

## 🧪 Running Unit Tests

Run the full automated test suite:
```bash
python3 -m unittest discover -s tests -v
```

All 20 unit tests verify cookie parsing, VTT decoding, cutscene tension scoring, ASS subtitle formatting, and FFmpeg command generation.

---

## 📜 License
MIT License.

## 🔗 YouTube Studio Connection

This repo is connected to the **YT ABHINAV** YouTube channel (YouTube Studio) through Google OAuth, and uploads there automatically (daily slot: 12 PM ET, at most one upload per ET day).

- **Connected:** 2026-12-05. The channel's refresh token is stored encrypted in `analytics/token.enc`; the uploader uses it first and falls back to the `REFRESH_TOKEN` secret (set `IGNORE_STORED_TOKEN=1` to skip it).
- **Reconnect:** run the `yt_analytics_auth.yml` workflow with `mode=link`, open the consent link from its artifact, pick the **YT ABHINAV** channel, then run it again with `mode=exchange` and paste the full `http://localhost:8080/?code=...` address. Each code works once. Don't use the OAuth Playground.
- **Google verification pages:** home `https://loobah18-arch.github.io/`, privacy `https://loobah18-arch.github.io/privacy.html` (authorized domain `loobah18-arch.github.io`). The OAuth app should be **Published** (In production) so tokens don't expire after 7 days.
- Each repo posts to a different channel with its own Google Cloud project.
