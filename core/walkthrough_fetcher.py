"""
Lightweight walkthrough and cutscene metadata & transcript fetcher.
Designed to run with minimal CPU and memory on Termux (zero video downloading).
"""
import os
import re
import glob
import html
import json
import uuid
import subprocess
from typing import Dict, Any, List, Optional
from config.settings import TEMP_DIR
from core.cookie_manager import CookieManager


class WalkthroughFetcher:
    """Fetches YouTube walkthrough metadata and transcripts using yt-dlp."""

    def __init__(self, temp_dir: str = TEMP_DIR):
        self.temp_dir = temp_dir
        os.makedirs(self.temp_dir, exist_ok=True)

    @staticmethod
    def get_proxy_args(proxy: Optional[str] = None) -> List[str]:
        """Returns yt-dlp arguments for proxy if provided or present in environment."""
        p = proxy or os.environ.get("YOUTUBE_PROXY") or os.environ.get("HTTP_PROXY") or os.environ.get("HTTPS_PROXY")
        if p:
            return ["--proxy", p]
        return []

    @classmethod
    def parse_chapters_from_description(
        cls, description: str, total_duration: float = 0.0
    ) -> List[Dict[str, Any]]:
        """Extracts timestamped chapters from a video description if yt-dlp omitted chapters."""
        if not description:
            return []
        pattern = re.compile(
            r"^\s*(?:[\[\(\-\*•]*\s*)?(\d{1,2}:\d{2}(?::\d{2})?)(?:[\]\)]*\s*[-–—:|]*\s+)(.+?)\s*$"
        )
        entries = []
        for line in description.splitlines():
            m = pattern.match(line)
            if not m:
                continue
            ts_str, title = m.group(1), m.group(2).strip(" -–—:|")
            if not title or len(title) < 2:
                continue
            try:
                sec = cls.parse_timestamp(ts_str)
            except Exception:
                continue
            entries.append((sec, title))

        if len(entries) < 2:
            return []
        entries.sort(key=lambda x: x[0])
        chapters: List[Dict[str, Any]] = []
        for idx, (start_sec, title) in enumerate(entries):
            end_sec = entries[idx + 1][0] if idx + 1 < len(entries) else float(total_duration or (start_sec + 60.0))
            if end_sec > start_sec:
                chapters.append({
                    "start_time": round(start_sec, 2),
                    "end_time": round(end_sec, 2),
                    "title": title,
                })
        return chapters

    def fetch_video_info(
        self, url: str, cookies_path: Optional[str] = None, proxy: Optional[str] = None
    ) -> Dict[str, Any]:
        """
        Retrieves video metadata, chapters, and available resolutions without downloading media.
        """
        bgutil_url = os.environ.get("BGUTIL_BASE_URL", "http://127.0.0.1:4416")
        base_cmd = [
            "yt-dlp",
            "-4",
            "--js-runtimes", "node",
            "--extractor-args", "youtube:player_client=ios,android_vr,mweb,web",
            "--extractor-args", f"youtubepot-bgutilhttp:base_url={bgutil_url}",
            "--ignore-no-formats-error",
            "--dump-json",
            "--skip-download",
            "--no-playlist",
            "--socket-timeout", "30",
        ]
        proxy_args = self.get_proxy_args(proxy)
        # Primary attempt: Public multi-client without cookies (uses bgutil :4416 if present, bypasses bot blocks)
        cmd = [*base_cmd, "--no-cookies", *proxy_args, url]

        res = None
        stdout = ""
        try:
            res = subprocess.run(cmd, capture_output=True, text=True, check=True)
            stdout = (res.stdout or "").strip()
        except subprocess.CalledProcessError as e:
            res = e
            stdout = (getattr(e, "stdout", "") or "").strip()

        ran_fallback = False
        cookie_args = CookieManager.get_ytdlp_cookie_args(cookies_path)

        def _run_web_fallback():
            cmd_fallback = [
                "yt-dlp",
                "-4",
                "--js-runtimes", "node",
                "--remote-components", "ejs:github",
                "--extractor-args", "youtube:player_client=web,mweb",
                "--extractor-args", f"youtubepot-bgutilhttp:base_url={bgutil_url}",
                "--ignore-no-formats-error",
                "--dump-json",
                "--skip-download",
                "--no-playlist",
                "--socket-timeout", "30",
                *cookie_args,
                *proxy_args,
                url,
            ]
            try:
                r = subprocess.run(cmd_fallback, capture_output=True, text=True, check=True)
                return r, (r.stdout or "").strip()
            except subprocess.CalledProcessError as e2:
                return e2, (getattr(e2, "stdout", "") or "").strip()

        if not stdout:
            ran_fallback = True
            res, stdout = _run_web_fallback()

        if not stdout:
            err_msg = str(getattr(res, "stderr", "") or res or "").strip().replace("\n", " ")[:200]
            print(f"⚠️ [fetch_video_info] Failed for {url}: {err_msg}")
            return {}

        try:
            data = json.loads(stdout)
        except Exception as e:
            print(f"⚠️ [fetch_video_info] JSON decode error for {url}: {e}")
            return {}

        dur = data.get("duration") or 0
        chapters = data.get("chapters") or self.parse_chapters_from_description(data.get("description") or "", dur)

        # If unauthenticated ios/android_vr returned JSON without webpage chapters and cookies exist, check web fallback
        if not chapters and not ran_fallback and cookie_args:
            _r2, fb_stdout = _run_web_fallback()
            if fb_stdout:
                try:
                    fb_data = json.loads(fb_stdout)
                    fb_chapters = fb_data.get("chapters") or self.parse_chapters_from_description(
                        fb_data.get("description") or "", fb_data.get("duration") or dur
                    )
                    if fb_chapters:
                        data = fb_data
                        chapters = fb_chapters
                except Exception:
                    pass

        # Extract max available height and 60fps flag
        formats = data.get("formats") or []
        max_height = 0
        has_60fps = False
        for f in formats:
            h = f.get("height") or 0
            fps = f.get("fps") or 0
            if h > max_height:
                max_height = h
            if fps >= 50:
                has_60fps = True

        return {
            "id": data.get("id"),
            "title": data.get("title"),
            "channel": data.get("channel") or data.get("uploader"),
            "duration": data.get("duration") or 0,
            "view_count": data.get("view_count") or 0,
            "description": data.get("description") or "",
            "max_resolution": f"{max_height}p" + ("60" if has_60fps else ""),
            "max_height": max_height,
            "has_60fps": has_60fps,
            "age_limit": data.get("age_limit") or 0,
            "chapters": chapters,
            "heatmap": data.get("heatmap") or [],
            "url": f"https://www.youtube.com/watch?v={data.get('id')}",
        }

    def fetch_transcript(
        self,
        url: str,
        video_id: str,
        cookies_path: Optional[str] = None,
        proxy: Optional[str] = None,
        lang: str = "en",
    ) -> List[Dict[str, Any]]:
        """
        Downloads VTT subtitles and parses them into timestamped cue dicts.
        Does not download video streams.
        """
        job_tag = uuid.uuid4().hex[:8]
        safe_vid = re.sub(r"[^A-Za-z0-9_-]", "", video_id or "vid") or "vid"
        prefix = f"sub_{safe_vid}_{job_tag}"
        out_template = os.path.join(self.temp_dir, f"{prefix}_%(id)s")
        sub_langs = lang if ("," in lang or "*" in lang) else f"{lang}.*,{lang}"

        # YouTube's player challenge needs the same runtime/impersonation used
        # for media downloads, otherwise subtitle extraction fails with opaque
        # errors (e.g. UnboundLocalError: new_player_ytcfg) on datacenter IPs.
        impersonate_args: List[str] = []
        if os.environ.get("YT_IMPERSONATE", "true").strip().lower() not in {"0", "false", "no", "off"}:
            try:
                import curl_cffi  # noqa: F401
                impersonate_args = ["--impersonate", os.environ.get("YT_IMPERSONATE_TARGET", "chrome")]
            except Exception:
                impersonate_args = []

        base_cmd = [
            "yt-dlp",
            "-4",
            "--js-runtimes", "node",
            "--remote-components", "ejs:github",
            *impersonate_args,
            "--retries", "3",
            "--retry-sleep", "http:5",
            "--ignore-no-formats-error",
            "--no-playlist",
            "--socket-timeout", "30",
            "--write-auto-sub",
            "--write-sub",
            "--sub-format", "vtt",
            "--sub-lang", sub_langs,
            "--skip-download",
            "-o", out_template,
        ]
        proxy_args = self.get_proxy_args(proxy)
        bgutil_url = os.environ.get("BGUTIL_BASE_URL", "http://127.0.0.1:4416")
        pattern = os.path.join(self.temp_dir, f"{prefix}*.vtt")
        last_stderr = ""

        def run_tier(label: str, extra: List[str]) -> List[str]:
            nonlocal last_stderr
            result = subprocess.run(
                [*base_cmd, *extra, *proxy_args, url],
                capture_output=True,
                text=True,
                check=False,
            )
            found = glob.glob(pattern)
            if not found:
                last_stderr = (result.stderr or "").strip().replace("\n", " ")
                tail = last_stderr[:160]
                print(f"   ↳ {label}: no subtitles{(' — ' + tail) if tail else ''}")
            return found

        try:
            # Tier 1: Public mobile clients (do not require subtitle PO tokens).
            matched = run_tier(
                "ios/android_vr",
                ["--extractor-args", "youtube:player_client=visionos,ios,android_vr", "--no-cookies"],
            )

            # Tier 2: HD clients with the bgutil PO token provider (no cookies).
            if not matched:
                matched = run_tier(
                    "tv/web_safari/mweb/web + POT",
                    [
                        "--extractor-args", "youtube:player_client=tv,web_safari,mweb,web",
                        "--extractor-args", f"youtubepot-bgutilhttp:base_url={bgutil_url}",
                        "--no-cookies",
                    ],
                )

            # Tier 3: Retry with cookies if unauthenticated requests yielded no subtitles.
            cookie_args = CookieManager.get_ytdlp_cookie_args(cookies_path)
            if not matched and cookie_args:
                matched = run_tier(
                    "tv/web_safari/mweb/web + cookies",
                    [
                        "--extractor-args", "youtube:player_client=tv,web_safari,mweb,web",
                        "--extractor-args", f"youtubepot-bgutilhttp:base_url={bgutil_url}",
                        *cookie_args,
                    ],
                )

            if not matched:
                if last_stderr:
                    print(f"⚠️ [fetch_transcript] No subtitles retrieved for {video_id}: {last_stderr[:180]}")
                return []

            vtt_file = sorted(matched, key=os.path.getmtime, reverse=True)[0]
            with open(vtt_file, "r", encoding="utf-8") as f:
                content = f.read()
            return self.parse_vtt_content(content)
        finally:
            for leftover in glob.glob(os.path.join(self.temp_dir, f"{prefix}*")):
                try:
                    os.remove(leftover)
                except OSError:
                    pass

    @staticmethod
    def parse_timestamp(ts: str) -> float:
        """Parses VTT timestamp format (HH:MM:SS.mmm or MM:SS.mmm) into seconds."""
        cleaned = ts.strip().replace(",", ".")
        parts = cleaned.split(":")
        if len(parts) == 3:
            h, m, s = parts
            return int(h) * 3600 + int(m) * 60 + float(s)
        elif len(parts) == 2:
            m, s = parts
            return int(m) * 60 + float(s)
        return float(cleaned)

    @classmethod
    def parse_vtt_content(cls, vtt_text: str) -> List[Dict[str, Any]]:
        """
        Parses raw WebVTT content, stripping formatting tags/entities and removing rolling duplicates.
        """
        if not vtt_text:
            return []

        cues = []
        time_pattern = re.compile(
            r"(\d{1,3}:\d{2}:\d{2}[.,]\d{3}|\d{1,3}:\d{2}[.,]\d{3})\s*-->\s*(\d{1,3}:\d{2}:\d{2}[.,]\d{3}|\d{1,3}:\d{2}[.,]\d{3})"
        )

        normalized = vtt_text.replace("\r\n", "\n").replace("\r", "\n")
        blocks = re.split(r"\n\s*\n", normalized.strip())
        last_text = ""

        for block in blocks:
            lines = [l.strip() for l in block.splitlines() if l.strip()]
            if not lines:
                continue

            head = lines[0]
            if head.startswith(("WEBVTT", "NOTE", "STYLE", "REGION")):
                continue

            time_match = None
            text_lines = []

            for line in lines:
                if time_match is None:
                    m = time_pattern.search(line)
                    if m:
                        time_match = m
                    # Ignore cue identifiers appearing before timestamp line
                    continue

                clean_line = html.unescape(re.sub(r"<[^>]+>", "", line)).strip()
                if clean_line:
                    text_lines.append(clean_line)

            if time_match and text_lines:
                start_sec = cls.parse_timestamp(time_match.group(1))
                end_sec = cls.parse_timestamp(time_match.group(2))
                raw_text = " ".join(text_lines)

                # Skip identical consecutive lines or tiny transition flash cues
                if raw_text == last_text:
                    continue
                if cues and (end_sec - start_sec) <= 0.05 and raw_text in last_text:
                    continue

                cues.append({
                    "start": round(start_sec, 2),
                    "end": round(end_sec, 2),
                    "text": raw_text,
                })
                last_text = raw_text

        return cues

    def search_walkthroughs(
        self,
        query: str,
        max_results: int = 5,
        cookies_path: Optional[str] = None,
        proxy: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        """
        Searches YouTube for gameplay walkthroughs / game movies.
        """
        search_query = f"ytsearch{max_results}:{query} 4K 60fps walkthrough cutscenes"
        cmd = [
            "yt-dlp",
            "-4",
            "--js-runtimes", "node",
            "--dump-json",
            "--flat-playlist",
            "--skip-download",
            search_query,
        ]
        cmd.extend(CookieManager.get_ytdlp_cookie_args(cookies_path))
        cmd.extend(self.get_proxy_args(proxy))

        res = subprocess.run(cmd, capture_output=True, text=True, check=False)
        results = []
        for line in res.stdout.splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                item = json.loads(line)
                results.append({
                    "id": item.get("id"),
                    "title": item.get("title"),
                    "channel": item.get("channel") or item.get("uploader"),
                    "duration": item.get("duration") or 0,
                    "url": f"https://www.youtube.com/watch?v={item.get('id')}",
                })
            except json.JSONDecodeError:
                pass
        return results
