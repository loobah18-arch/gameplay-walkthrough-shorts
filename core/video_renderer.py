"""
Video Renderer & FFmpeg Pipeline Builder.
Handles selective segment downloading via yt-dlp and builds professional filtergraphs
for 1:1 Square (Detroit Connor reference style) and 9:16 Vertical video.
"""
import os
import time
import re
import shlex
import subprocess
import uuid
from typing import Dict, Any, List, Optional
from config.settings import (
    ASPECT_RATIOS,
    AUDIO_NORM_SETTINGS,
    VIDEO_FILTER_ENHANCE,
    OUTPUT_DIR,
    TEMP_DIR,
    DEFAULT_BGM_PATH,
    DEFAULT_BGM_VOLUME,
)


class YouTubeBlockedError(RuntimeError):
    """YouTube answered every download attempt with a bot check / 403 (runner IP or cookies refused)."""


class LowResolutionSourceError(RuntimeError):
    """Only a source below MIN_SOURCE_HEIGHT could be downloaded."""


class VideoRenderer:
    """Orchestrates cloud-side FFmpeg rendering and yt-dlp section downloads."""

    def __init__(self, output_dir: str = OUTPUT_DIR, temp_dir: str = TEMP_DIR):
        self.output_dir = output_dir
        self.temp_dir = temp_dir
        os.makedirs(self.output_dir, exist_ok=True)
        os.makedirs(self.temp_dir, exist_ok=True)

    @staticmethod
    def _redact_cmd_for_log(cmd: List[str]) -> str:
        """Redacts proxy credentials, PO tokens, and visitor data from command logs."""
        redacted = []
        mask_next = False
        for token in cmd:
            if mask_next:
                redacted.append("***REDACTED***")
                mask_next = False
            elif token == "--proxy":
                redacted.append(token)
                mask_next = True
            elif token.startswith("youtube:po_token=") or token.startswith("youtube:visitor_data="):
                key = token.split("=", 1)[0]
                redacted.append(f"{key}=***REDACTED***")
            else:
                redacted.append(shlex.quote(token) if " " in token else token)
        return " ".join(redacted)

    @staticmethod
    def _format_hms(seconds: float) -> str:
        """Formats non-negative seconds as HH:MM:SS (preserving .mmm when fractional)."""
        total_ms = int(round(max(0.0, float(seconds)) * 1000))
        h, rem = divmod(total_ms, 3600000)
        m, rem = divmod(rem, 60000)
        s, ms = divmod(rem, 1000)
        if ms == 0:
            return f"{h:02d}:{m:02d}:{s:02d}"
        return f"{h:02d}:{m:02d}:{s:02d}.{ms:03d}"

    @staticmethod
    def _escape_ffmpeg_ass_path(path: str) -> str:
        """Escapes ASS path across both libavfilter filtergraph and av_get_token option levels."""
        normalized = path.replace("\\", "/")
        s1 = re.sub(r"([\\:'])", r"\\\1", normalized)
        return re.sub(r"([\\:'\[\],; ])", r"\\\1", s1)

    @staticmethod
    def impersonate_args() -> List[str]:
        """Browser TLS-fingerprint impersonation, only when curl_cffi is installed.

        YouTube can refuse media URLs that do not look like a real browser's TLS
        handshake. curl_cffi makes yt-dlp present Chrome's fingerprint. Disabled with
        YT_IMPERSONATE=false; silently skipped when the library is missing.
        """
        if os.environ.get("YT_IMPERSONATE", "true").strip().lower() in {"0", "false", "no", "off"}:
            return []
        try:
            import curl_cffi  # noqa: F401
        except Exception:
            return []
        return ["--impersonate", os.environ.get("YT_IMPERSONATE_TARGET", "chrome")]

    @staticmethod
    def politeness_args() -> List[str]:
        """Modest retry/backoff so one 429 does not fail the whole tier."""
        return [
            "--retries", os.environ.get("YTDLP_RETRIES", "5"),
            "--fragment-retries", "5",
            "--retry-sleep", "http:10",
            "--sleep-requests", os.environ.get("YTDLP_SLEEP_REQUESTS", "1"),
        ]

    @staticmethod
    def build_ytdlp_download_cmd(
        video_url: str,
        start_time: Optional[float] = None,
        end_time: Optional[float] = None,
        output_filepath: str = "temp/clip.mp4",
        cookies_path: Optional[str] = None,
        proxy: Optional[str] = None,
        client_override: str = "web,mweb",
        use_cookies: bool = True,
        po_token: Optional[str] = None,
        visitor_data: Optional[str] = None,
        format_spec: str = "bestvideo[height<=1080]+bestaudio/best[height<=1080]/22/18/b",
        use_download_sections: bool = True,
    ) -> List[str]:
        """
        Builds yt-dlp command using --download-sections or full file ingestion.
        Enforces IPv4, Node.js runtime, native downloader, and web PO tokens.
        """
        cmd = [
            "yt-dlp",
            "-4",
            "--js-runtimes", "node",
            "--remote-components", "ejs:github",
            "--no-playlist",
            "--socket-timeout", "45",
        ]
        # Politeness + browser fingerprint first, so every tier benefits.
        cmd.extend(VideoRenderer.politeness_args())
        cmd.extend(VideoRenderer.impersonate_args())

        if use_download_sections and start_time is not None and end_time is not None:
            section = f"*{VideoRenderer._format_hms(start_time)}-{VideoRenderer._format_hms(end_time)}"
            cmd.extend(["--download-sections", section])

        if client_override:
            cmd.extend(["--extractor-args", f"youtube:player_client={client_override}"])

        is_web_client = "web" in (client_override or "")
        pot = po_token if po_token is not None else (os.environ.get("YT_PO_TOKEN") if is_web_client else None)
        vis = visitor_data if visitor_data is not None else (os.environ.get("YT_VISITOR_DATA") if is_web_client else None)
        if pot:
            cmd.extend(["--extractor-args", f"youtube:po_token=web.gvs+{pot}"])
        if vis:
            cmd.extend(["--extractor-args", f"youtube:visitor_data={vis}"])

        if is_web_client and not pot:
            bgutil_url = os.environ.get("BGUTIL_BASE_URL", "http://127.0.0.1:4416")
            cmd.extend(["--extractor-args", f"youtubepot-bgutilhttp:base_url={bgutil_url}"])

        if use_cookies and cookies_path:
            cmd.extend(["--cookies", cookies_path])
        elif not use_cookies:
            cmd.append("--no-cookies")

        cmd.extend(["--format", format_spec])
        cmd.extend(["-o", output_filepath])

        p = proxy or os.environ.get("YOUTUBE_PROXY")
        if p:
            cmd.extend(["--proxy", p])

        cmd.append(video_url)
        return cmd

    @staticmethod
    def check_file_exists(path: str) -> bool:
        """Returns True if the output file or a common media extension variant exists and is non-empty."""
        return VideoRenderer.find_existing_media_file(path) is not None

    @staticmethod
    def find_existing_media_file(path: str) -> Optional[str]:
        """Returns the actual filepath on disk if the output file or an extension variant exists."""
        if os.path.isfile(path) and os.path.getsize(path) > 10000:
            return path
        base, _ = os.path.splitext(path)
        for cand in [
            path + ".webm",
            path + ".mp4",
            path + ".mkv",
            base + ".webm",
            base + ".mp4",
            base + ".mkv",
        ]:
            if os.path.isfile(cand) and os.path.getsize(cand) > 10000:
                return cand
        return None

    # Messages yt-dlp prints when YouTube refuses the runner's IP or the cookies.
    # A rate-limited runner is usually answered with "Video unavailable. This content
    # isn't available." — with a CURLY apostrophe (U+2019) — and often without any 429
    # line at all (observed: 58 of them, the first attempt had no 429). Such attempts
    # must count as blocks, otherwise the consecutive-block counter resets and the job
    # hammers YouTube for minutes while already throttled.
    BLOCK_PATTERNS = (
        "sign in to confirm you",
        "only images are available for download",
        "http error 403",
        "http error 429",
        "failed to extract any player response",
        "this content isn",  # matches both ' and ’ apostrophes
        "video unavailable",
    )

    # Genuinely gone videos say so; those must not be mistaken for a block, or two dead
    # candidates in a row would abort the whole run.
    UNAVAILABLE_PATTERNS = (
        "removed by the uploader",
        "private video",
        "has been terminated",
        "does not exist",
        "account associated with this video has been terminated",
    )

    @staticmethod
    def looks_blocked(output: str) -> bool:
        """True when yt-dlp output shows a YouTube refusal (bot check, 429/403, throttled).

        Genuinely removed/private videos are excluded: they are not a runner block, and
        counting them would abort a run that should simply move to the next candidate.
        """
        low = (output or "").lower()
        if not any(pat in low for pat in VideoRenderer.BLOCK_PATTERNS):
            return False
        return not any(pat in low for pat in VideoRenderer.UNAVAILABLE_PATTERNS)

    @staticmethod
    def probe_video_height(path: str) -> int:
        """Returns the height of the first video stream (0 when unknown)."""
        try:
            res = subprocess.run(
                ["ffprobe", "-v", "error", "-select_streams", "v:0",
                 "-show_entries", "stream=height", "-of", "csv=p=0", path],
                capture_output=True, text=True, timeout=30,
            )
            return int((res.stdout or "0").strip().splitlines()[0] or 0)
        except Exception:
            return 0

    # Phone route state: whether downloads currently go through the phone, and how much
    # of the one-per-job phone wait (PHONE_WAIT_MINUTES, default 10) is left.
    _phone_on = False
    _phone_wait_left: Optional[float] = None

    @classmethod
    def _phone_ready(cls, node: str) -> bool:
        """True when the exit node is online, waiting for it (once per job) up to the budget."""
        from core import phone_route
        if cls._phone_wait_left is None:
            cls._phone_wait_left = phone_route.wait_budget_seconds()
        t0 = time.monotonic()
        ok = phone_route.wait_until_online(node, cls._phone_wait_left)
        cls._phone_wait_left = max(cls._phone_wait_left - (time.monotonic() - t0), 0.0)
        if not ok:
            print(f"⚠️ Phone exit node {node} still offline; downloading via cookies + PO token instead.", flush=True)
        return ok

    @classmethod
    def _phone_route(cls, on: bool) -> bool:
        """Send traffic through the user's phone (Tailscale exit node) only while downloading.
        Never routes to an offline node (that would cut the runner off): waits for it first."""
        node = os.environ.get("PHONE_EXIT_NODE", "").strip()
        if not node:
            cls._phone_on = False
            return False
        if on and not cls._phone_ready(node):
            cls._phone_on = False
            return False
        if not on and not cls._phone_on:
            return False
        cmd = ["sudo", "tailscale", "set", f"--exit-node={node if on else ''}"]
        if on:
            cmd.append("--exit-node-allow-lan-access=true")
        try:
            res = subprocess.run(cmd, capture_output=True, timeout=30)
            if on and res.returncode != 0:
                print(f"⚠️ Could not switch phone route on (exit {res.returncode}); using cookies + PO token.")
                cls._phone_on = False
                return False
            if on:
                time.sleep(2)
            cls._phone_on = on
            print(f"📱 Phone route {'ON' if on else 'off'}")
            return on
        except Exception as exc:
            print(f"⚠️ Could not switch phone route: {exc}")
            cls._phone_on = False
            return False

    @classmethod
    def download_video_section(cls, *args, **kwargs) -> str:
        cls._phone_route(True)
        try:
            return cls._download_video_section(*args, **kwargs)
        finally:
            cls._phone_route(False)

    @classmethod
    def _download_video_section(
        cls,
        video_url: str,
        start_time: float,
        end_time: float,
        output_filepath: str,
        cookies_path: Optional[str] = None,
        proxy: Optional[str] = None,
        po_token: Optional[str] = None,
        visitor_data: Optional[str] = None,
    ) -> str:
        """
        Multi-tier cascading downloader that prefers HD sources.

        Tier 1: residential proxy (YOUTUBE_PROXY) when configured.
        Tier 2: cookies + PO token across tv, web_safari, mweb, web (HD adaptive/HLS formats).
        Tier 3: cookie-less mobile clients (visionos, ios, android_vr).
        Tier 4: progressive 720p/360p formats.
        Tier 5: direct ffmpeg stream seek.

        A result below HD_SOURCE_HEIGHT (default 720) is kept only as a fallback while
        the later tiers try for HD; it is used at the end when its height is at least
        MIN_SOURCE_HEIGHT (default 360). When every attempt hit a YouTube bot wall,
        YouTubeBlockedError is raised so the caller can stop instead of looping.
        """
        if end_time <= start_time:
            raise ValueError(f"end_time ({end_time}) must be greater than start_time ({start_time})")

        hd_height = int(os.environ.get("HD_SOURCE_HEIGHT", "720") or 720)
        min_height = int(os.environ.get("MIN_SOURCE_HEIGHT", "360") or 360)
        stats = {"attempts": 0, "blocked": 0}
        fallback: Dict[str, Any] = {"path": None, "height": 0}

        def run_ytdlp(cmd: List[str]) -> bool:
            print(f"▶️ Executing: {cls._redact_cmd_for_log(cmd)}")
            try:
                res = subprocess.run(
                    cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                    timeout=int(os.environ.get("YTDLP_ATTEMPT_TIMEOUT", "300")),
                )
                out, code = res.stdout or "", res.returncode
            except subprocess.TimeoutExpired as exc:
                out, code = (exc.stdout or "") if isinstance(exc.stdout, str) else "", 1
                print("⏱️ yt-dlp attempt timed out.")
            if out:
                print(out)
            stats["attempts"] += 1
            ok = code == 0 and cls.check_file_exists(output_filepath)
            if not ok and cls.looks_blocked(out):
                stats["blocked"] += 1
            return ok

        def accept(label: str) -> Optional[str]:
            found = cls.find_existing_media_file(output_filepath)
            if not found:
                return None
            height = cls.probe_video_height(found)
            if height >= hd_height or height == 0:
                print(f"✅ [{label}] Downloaded {height or '?'}p source: {found}")
                return found
            print(f"⚠️ [{label}] Only {height}p available; keeping as fallback and trying for HD...")
            if height > fallback["height"]:
                root, ext = os.path.splitext(found)
                keep = f"{root}.lowres{ext}"
                os.replace(found, keep)
                if fallback["path"] and os.path.isfile(fallback["path"]):
                    os.remove(fallback["path"])
                fallback.update(path=keep, height=height)
            else:
                os.remove(found)
            return None

        has_cookies = bool(cookies_path and os.path.isfile(cookies_path))

        # Tier 0: through the phone's home/mobile IP the cookie-less visionos client
        # serves real HD (1080p) while tv/web_safari tend to stall: try it first.
        if cls._phone_on:
            print("📱 [Tier 0] Phone route active: trying visionos for HD first...")
            cmd0 = cls.build_ytdlp_download_cmd(
                video_url=video_url, start_time=start_time, end_time=end_time,
                output_filepath=output_filepath, cookies_path=None, proxy=proxy,
                client_override="visionos", use_cookies=False,
                format_spec="bestvideo[height<=1080]+bestaudio/best[height<=1080]/18/b",
                use_download_sections=True,
            )
            if run_ytdlp(cmd0) and (got := accept("Tier 0 phone visionos")):
                return got

        # Tier 1: Residential Proxy Routing (if configured)
        p = proxy or os.environ.get("YOUTUBE_PROXY")
        if p:
            print("🌐 [Tier 1] Attempting download via YOUTUBE_PROXY (residential IP)...")
            for client in ["tv,web_safari,mweb", "web,mweb"]:
                cmd1 = cls.build_ytdlp_download_cmd(
                    video_url=video_url, start_time=start_time, end_time=end_time,
                    output_filepath=output_filepath, cookies_path=cookies_path, proxy=p,
                    client_override=client, use_cookies=has_cookies,
                    po_token=po_token, visitor_data=visitor_data,
                    format_spec="bestvideo[height<=1080]+bestaudio/best[height<=1080]/18/b",
                    use_download_sections=True,
                )
                if run_ytdlp(cmd1) and (got := accept("Tier 1")):
                    return got

        # Tier 2: cookies + PO token (bgutil) across HD-capable clients
        print("🎟️ [Tier 2] Trying HD clients (tv, web_safari, mweb, web) with cookies + PO token...")
        cookie_options = [True, False] if has_cookies else [False]
        for use_c in cookie_options:
            client = "tv,web_safari,mweb,web" if use_c else "web_safari,mweb,web"
            cmd2 = cls.build_ytdlp_download_cmd(
                video_url=video_url, start_time=start_time, end_time=end_time,
                output_filepath=output_filepath, cookies_path=cookies_path if use_c else None,
                proxy=proxy, client_override=client, use_cookies=use_c,
                po_token=po_token, visitor_data=visitor_data,
                format_spec="bestvideo[height<=1080]+bestaudio/best[height<=1080]/18/b",
                use_download_sections=True,
            )
            if run_ytdlp(cmd2) and (got := accept(f"Tier 2 cookies={use_c}")):
                return got

        # Tier 3: Apple VisionOS / iOS / Android VR (no cookies)
        print("🍎 [Tier 3] Trying Apple VisionOS / iOS / Android VR clients (no cookies)...")
        for client in ["visionos", "ios", "android_vr"]:
            cmd3 = cls.build_ytdlp_download_cmd(
                video_url=video_url, start_time=start_time, end_time=end_time,
                output_filepath=output_filepath, cookies_path=None, proxy=proxy,
                client_override=client, use_cookies=False,
                format_spec="bestvideo[height<=1080]+bestaudio/best[height<=1080]/18/b",
                use_download_sections=True,
            )
            if run_ytdlp(cmd3) and (got := accept(f"Tier 3 {client}")):
                return got

        # Only bot walls so far: skip the low-res tiers, they hit the same wall.
        if stats["attempts"] and stats["blocked"] == stats["attempts"] and not fallback["path"]:
            raise YouTubeBlockedError(
                f"YouTube refused every download attempt for {video_url} "
                f"({stats['blocked']}/{stats['attempts']} bot-check/403 responses)."
            )

        if not fallback["path"]:
            # Tier 4: Progressive 720p/360p formats with --download-sections
            print("🛡️ [Tier 4] Fallback: Progressive 720p/360p download with --download-sections...")
            cmd4 = cls.build_ytdlp_download_cmd(
                video_url=video_url, start_time=start_time, end_time=end_time,
                output_filepath=output_filepath,
                cookies_path=cookies_path if has_cookies else None, proxy=proxy,
                client_override="android,web,mweb", use_cookies=has_cookies,
                format_spec="22/18/best[height<=720]/b", use_download_sections=True,
            )
            if run_ytdlp(cmd4) and (got := accept("Tier 4")):
                return got

        if not fallback["path"]:
            # Tier 5: Direct FFmpeg stream seek
            print("⚡ [Tier 5] Fallback: Direct FFmpeg stream seek...")
            cmd5 = [
                "yt-dlp", "-4", "--js-runtimes", "node", "--no-playlist", "--socket-timeout", "45",
                "--downloader", "ffmpeg",
                "--downloader-args", f"ffmpeg_i:-ss {cls._format_hms(start_time)} -to {cls._format_hms(end_time)}",
                "--format", "18/best[height<=720]/b", "-o", output_filepath,
            ]
            cmd5.extend(cls.impersonate_args())
            cmd5.extend(["--cookies", cookies_path] if has_cookies else ["--no-cookies"])
            p5 = proxy or os.environ.get("YOUTUBE_PROXY")
            if p5:
                cmd5.extend(["--proxy", p5])
            cmd5.append(video_url)
            if run_ytdlp(cmd5) and (got := accept("Tier 5")):
                return got

        if fallback["path"] and fallback["height"] >= min_height:
            root, ext = os.path.splitext(output_filepath)
            final = f"{root}{os.path.splitext(fallback['path'])[1] or ext or '.mp4'}"
            os.replace(fallback["path"], final)
            print(f"⚠️ Using {fallback['height']}p fallback (no HD source reachable): {final}")
            return final
        if fallback["path"]:
            raise LowResolutionSourceError(
                f"Best source for {video_url} was {fallback['height']}p, below MIN_SOURCE_HEIGHT={min_height}."
            )
        if stats["attempts"] and stats["blocked"] == stats["attempts"]:
            raise YouTubeBlockedError(
                f"YouTube refused every download attempt for {video_url} "
                f"({stats['blocked']}/{stats['attempts']} bot-check/403 responses)."
            )
        raise RuntimeError(f"All section download tiers failed for {video_url} [{start_time}s-{end_time}s]")

    _source_height: int = 0

    @staticmethod
    def output_size(base_w: int, base_h: int) -> tuple:
        """Final render size for the letterbox Short (OUTPUT_HEIGHT env, default 2560)."""
        try:
            out_h = int(os.environ.get("OUTPUT_HEIGHT", "2560") or base_h)
        except ValueError:
            out_h = base_h
        out_h = max(base_h, out_h)
        out_w = int(round(base_w * out_h / base_h / 2.0)) * 2
        return out_w, out_h

    @staticmethod
    def probe_height(path: str) -> int:
        try:
            out = subprocess.run(
                ["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",
                 "stream=height", "-of", "csv=p=0", path],
                capture_output=True, text=True, timeout=30,
            ).stdout.strip()
            return int(out.splitlines()[0]) if out else 0
        except Exception:
            return 0

    @classmethod
    def build_ffmpeg_filtergraph(
        cls,
        aspect_ratio: str = "square",
        ass_subtitle_path: Optional[str] = None,
        apply_enhancements: bool = True,
    ) -> str:
        """
        Generates FFmpeg filter_complex for:
        - 1:1 Square (crops widescreen/portrait safely to centered square)
        - 9:16 Vertical Center-Crop
        - 9:16 Vertical Blurred Background
        """
        preset = ASPECT_RATIOS.get(aspect_ratio, ASPECT_RATIOS["vertical_letterbox"])
        target_w = preset["width"]
        target_h = preset["height"]

        if aspect_ratio == "vertical_letterbox":
            # Professional vertical composition (replaces the old black-bar letterbox):
            # blurred+darkened gameplay fills the full 9:16 canvas as background,
            # and the sharp original gameplay sits on top, as large as possible
            # without stretching or cropping important content.
            out_w, out_h = cls.output_size(target_w, target_h)
            src_h = getattr(cls, "_source_height", 0) or 0
            bg = (
                f"[0:v]scale={out_w}:{out_h}:force_original_aspect_ratio=increase,"
                f"crop={out_w}:{out_h},setsar=1,"
                f"boxblur=28:6,"
                # Lift the blurred background's shadows so dark scenes never
                # read as leftover black bars, and mute it to keep focus on gameplay.
                f"eq=brightness=0.04:contrast=1.06:saturation=0.85,"
                f"colorlevels=rimin=0.03:gimin=0.03:bimin=0.03[bg]"
            )
            fg_filters = []
            if apply_enhancements and 0 < src_h < 600:
                fg_filters.append("hqdn3d=1.5:1.2:4:4")
            fg_filters.append(f"scale={out_w}:-2:flags=lanczos:force_original_aspect_ratio=decrease")
            fg_filters.append("setsar=1")
            if apply_enhancements:
                fg_filters.append(VIDEO_FILTER_ENHANCE)
                if 0 < src_h < 600:
                    fg_filters.append("cas=0.45")
            fg_filters.append("pad=iw+8:ih+8:4:4:color=black@0.55")
            fg = f"[0:v]{','.join(fg_filters)}[fg]"
            overlay = "[bg][fg]overlay=(W-w)/2:(H-h)/2-40[base]"
            if ass_subtitle_path and os.path.isfile(ass_subtitle_path):
                escaped_sub = cls._escape_ffmpeg_ass_path(ass_subtitle_path)
                return f"{bg};{fg};{overlay};[base]ass={escaped_sub}[v]"
            return f"{bg};{fg};{overlay};[base]copy[v]"

        elif aspect_ratio == "vertical_letterbox_classic":
            # Legacy pure-black-bar layout kept for A/B comparison.
            out_w, out_h = cls.output_size(target_w, target_h)
            src_h = getattr(cls, "_source_height", 0) or 0
            filters = []
            if apply_enhancements and 0 < src_h < 600:
                filters.append("hqdn3d=1.5:1.2:4:4")
            filters += [
                f"scale={out_w}:-2:flags=lanczos:force_original_aspect_ratio=decrease",
                "setsar=1",
            ]
            if apply_enhancements:
                filters.append(VIDEO_FILTER_ENHANCE)
                if 0 < src_h < 600:
                    filters.append("cas=0.45")
            filters.append(f"pad={out_w}:{out_h}:(ow-iw)/2:(oh-ih)/2:black")
            if ass_subtitle_path and os.path.isfile(ass_subtitle_path):
                escaped_sub = cls._escape_ffmpeg_ass_path(ass_subtitle_path)
                filters.append(f"ass={escaped_sub}")
            return ",".join(filters)

        elif aspect_ratio == "square_letterbox":
            # 1:1 square cutscene centered on 1080x1920 with pure black bars on top and bottom
            filters = [
                f"scale={target_w}:{target_w}:force_original_aspect_ratio=increase",
                f"crop={target_w}:{target_w}",
                "setsar=1",
            ]
            if apply_enhancements:
                filters.append(VIDEO_FILTER_ENHANCE)
            filters.append(f"pad={target_w}:{target_h}:(ow-iw)/2:(oh-ih)/2:black")
            if ass_subtitle_path and os.path.isfile(ass_subtitle_path):
                escaped_sub = cls._escape_ffmpeg_ass_path(ass_subtitle_path)
                filters.append(f"ass={escaped_sub}")
            return ",".join(filters)

        if aspect_ratio == "vertical_blurred":
            bg_filter = (
                f"[0:v]scale={target_w}:{target_h}:force_original_aspect_ratio=increase,"
                f"setsar=1,crop={target_w}:{target_h},boxblur=25:5,eq=brightness=-0.08:contrast=1.05[bg]"
            )
            fg_enhance = f",{VIDEO_FILTER_ENHANCE}" if apply_enhancements else ""
            fg_filter = f"[0:v]scale={target_w}:{target_h}:force_original_aspect_ratio=decrease,setsar=1{fg_enhance}[fg]"
            overlay_filter = "[bg][fg]overlay=(W-w)/2:(H-h)/2[base]"
            if ass_subtitle_path and os.path.isfile(ass_subtitle_path):
                escaped_sub = cls._escape_ffmpeg_ass_path(ass_subtitle_path)
                sub_filter = f";[base]ass={escaped_sub}[v]"
            else:
                sub_filter = ";[base]copy[v]"
            return f"{bg_filter};{fg_filter};{overlay_filter}{sub_filter}"

        filters = [
            f"scale={target_w}:{target_h}:force_original_aspect_ratio=increase",
            "setsar=1",
            f"crop={target_w}:{target_h}",
        ]

        if apply_enhancements:
            filters.append(VIDEO_FILTER_ENHANCE)

        if ass_subtitle_path and os.path.isfile(ass_subtitle_path):
            escaped_sub = cls._escape_ffmpeg_ass_path(ass_subtitle_path)
            filters.append(f"ass={escaped_sub}")

        return ",".join(filters)

    @classmethod
    def build_ffmpeg_render_cmd(
        cls,
        raw_input: str,
        output_file: str,
        aspect_ratio: str = "square",
        ass_subtitle_path: Optional[str] = None,
        apply_enhancements: bool = True,
        normalize_audio: bool = True,
        bgm_path: Optional[str] = None,
        bgm_volume: float = DEFAULT_BGM_VOLUME,
    ) -> List[str]:
        """
        Builds full FFmpeg command for rendering, with optional looping background music.
        """
        has_bgm = bool(bgm_path and os.path.isfile(bgm_path))

        if has_bgm:
            cmd = ["ffmpeg", "-y", "-i", raw_input, "-stream_loop", "-1", "-i", bgm_path]

            vf = cls.build_ffmpeg_filtergraph(
                aspect_ratio=aspect_ratio,
                ass_subtitle_path=ass_subtitle_path,
                apply_enhancements=apply_enhancements,
            )

            if aspect_ratio in ("vertical_blurred", "vertical_letterbox"):
                v_filter = vf
            else:
                v_filter = f"[0:v]{vf}[v]"

            if normalize_audio:
                norm_filter = (
                    f",loudnorm=I={AUDIO_NORM_SETTINGS['integrated_lufs']}:"
                    f"TP={AUDIO_NORM_SETTINGS['true_peak']}:"
                    f"LRA={AUDIO_NORM_SETTINGS['loudness_range']},alimiter=limit=0.95"
                )
            else:
                norm_filter = ""

            a_filter = (
                f"[0:a]highpass=f=60,lowpass=f=15000,aresample=async=1[a0];"
                f"[1:a]volume={bgm_volume:.2f}[abgm];"
                f"[abgm][a0]sidechaincompress=threshold=0.08:ratio=8:attack=20:release=300[ducked_bgm];"
                f"[a0][ducked_bgm]amix=inputs=2:duration=first:dropout_transition=2{norm_filter}[a]"
            )

            filter_complex = f"{v_filter};{a_filter}"
            cmd.extend(["-filter_complex", filter_complex, "-map", "[v]", "-map", "[a]"])
        else:
            cmd = ["ffmpeg", "-y", "-i", raw_input]

            if aspect_ratio in ("vertical_blurred", "vertical_letterbox"):
                filter_complex = cls.build_ffmpeg_filtergraph(
                    aspect_ratio=aspect_ratio,
                    ass_subtitle_path=ass_subtitle_path,
                    apply_enhancements=apply_enhancements,
                )
                cmd.extend(["-filter_complex", filter_complex, "-map", "[v]", "-map", "0:a?"])
            else:
                vf = cls.build_ffmpeg_filtergraph(
                    aspect_ratio=aspect_ratio,
                    ass_subtitle_path=ass_subtitle_path,
                    apply_enhancements=apply_enhancements,
                )
                cmd.extend(["-vf", vf])

            if normalize_audio:
                af = (
                    "highpass=f=60,lowpass=f=15000,"
                    f"loudnorm=I={AUDIO_NORM_SETTINGS['integrated_lufs']}:"
                    f"TP={AUDIO_NORM_SETTINGS['true_peak']}:"
                    f"LRA={AUDIO_NORM_SETTINGS['loudness_range']},alimiter=limit=0.95"
                )
                cmd.extend(["-af", af])

        cmd.extend([
            "-c:v", "libx264",
            "-preset", os.environ.get("RENDER_PRESET", "medium"),
            "-crf", os.environ.get("RENDER_CRF", "17"),
            "-profile:v", "high",
            "-c:a", "aac",
            "-b:a", "192k",
            "-pix_fmt", "yuv420p",
            "-movflags", "+faststart",
            output_file,
        ])
        return cmd

    def render_short(
        self,
        raw_video_path: str,
        output_filename: str,
        aspect_ratio: str = "square",
        ass_subtitle_path: Optional[str] = None,
        bgm_path: Optional[str] = None,
    ) -> str:
        """
        Executes FFmpeg locally in cloud runner environment.
        """
        if bgm_path is None and os.path.isfile(DEFAULT_BGM_PATH):
            bgm_path = DEFAULT_BGM_PATH

        final_output = os.path.join(self.output_dir, output_filename)
        VideoRenderer._source_height = self.probe_height(raw_video_path)
        print(f"🖼️ Source height {VideoRenderer._source_height}p → rendering "
              f"{'x'.join(map(str, self.output_size(1080, 1920)))}")
        cmd = self.build_ffmpeg_render_cmd(
            raw_input=raw_video_path,
            output_file=final_output,
            aspect_ratio=aspect_ratio,
            ass_subtitle_path=ass_subtitle_path,
            bgm_path=bgm_path,
        )

        subprocess.run(cmd, check=True)
        return final_output
