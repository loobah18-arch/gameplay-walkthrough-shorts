"""
Gameplay montage builder.

Unlike the daily cutscene pipeline (one dialogue scene, letterboxed), this
mode makes a vertical Short the way the GTA reference does: several gameplay
beats picked across a long source, stitched into chapters on a square
blurred-fill frame, with the running yellow number, keyword pops and the
bottom progress bar. HUD/objectives in the source are kept (they are part
of the gameplay look).

shortcut: beats are evenly spaced windows snapped to the next scene cut;
upgrade to motion/dialogue scoring when selection quality matters.
"""
import os
import re
import subprocess
from typing import List, Optional, Sequence, Tuple

from core.subtitle_builder import SubtitleBuilder
from core.video_renderer import VideoRenderer


def probe_duration(path: str) -> float:
    attempts = 3 if str(path).startswith(("http://", "https://")) else 1
    for attempt in range(attempts):
        out = subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries", "format=duration",
             "-of", "csv=p=0", path],
            capture_output=True, text=True, timeout=120,
        )
        try:
            return float((out.stdout or "0").strip().splitlines()[0])
        except Exception:
            if attempt + 1 >= attempts:
                return 0.0
            import time as _time

            _time.sleep(5)
    return 0.0


def black_spans(path: str, limit_seconds: Optional[float] = None,
                start_seconds: float = 0.0, min_black: float = 2.5) -> List[Tuple[float, float]]:
    """Long black spans (load screens / mission breaks) via ffmpeg blackdetect."""
    try:
        cmd = ["ffmpeg", "-hide_banner"]
        if start_seconds and start_seconds > 0:
            cmd += ["-ss", str(start_seconds)]
        cmd += ["-i", path]
        if limit_seconds:
            cmd += ["-t", str(limit_seconds)]
        cmd += ["-vf", f"blackdetect=d={min_black}:pix_th=0.10:pic_th=0.98", "-f", "null", "-"]
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=900)
        pairs = re.findall(r"black_start:([\d.]+).*?black_end:([\d.]+)", res.stderr or "")
        return sorted(set((round(float(s) + float(start_seconds or 0.0), 3),
                             round(float(e) + float(start_seconds or 0.0), 3)) for s, e in pairs))
    except Exception:
        return []


def scene_times(path: str, limit_seconds: Optional[float] = None,
                start_seconds: float = 0.0) -> List[float]:
    """Timestamps where ffmpeg detects a scene cut (empty when unavailable).

    With start_seconds, detection begins there (input seek) and returned
    times are absolute file times.
    """
    try:
        cmd = ["ffmpeg", "-hide_banner"]
        if start_seconds and start_seconds > 0:
            cmd += ["-ss", str(start_seconds)]
        cmd += ["-i", path]
        if limit_seconds:
            cmd += ["-t", str(limit_seconds)]
        cmd += ["-vf", "select='gt(scene,0.35)',showinfo", "-f", "null", "-"]
        res = subprocess.run(
            cmd,
            capture_output=True, text=True, timeout=600,
        )
        times = [float(m) for m in re.findall(r"pts_time:([0-9.]+)", res.stderr or "")]
        return sorted(set(round(t + float(start_seconds or 0.0), 3) for t in times))
    except Exception:
        return []


def pick_cuts(duration: float, cuts: Sequence[float], cut_seconds: float = 1.8,
              max_cuts: int = 32) -> List[Tuple[float, float]]:
    """Rapid montage cuts sampled across the whole source, snapped to scene cuts.

    This is the reference rhythm: a new shot every ~2 seconds illustrating
    the explanation, grouped by the ASS number into ~12s chapters.
    """
    duration = max(0.0, float(duration))
    cut_seconds = max(0.8, float(cut_seconds))
    if duration <= 0:
        return []
    n = max(1, min(int(max_cuts), int(duration / cut_seconds) or 1))
    step = duration / n
    windows: List[Tuple[float, float]] = []
    for i in range(n):
        ideal = i * step + step * 0.15
        start = ideal
        for c in cuts:
            if c >= ideal:
                if c - ideal <= step * 0.6:
                    start = c
                break
        end = min(duration, start + cut_seconds)
        if end - start >= 0.6:
            windows.append((round(start, 2), round(end, 2)))
    return windows


def build_montage(source: str, output: str, chapters: int = 5, cut_seconds: float = 1.8,
                  max_cuts: int = 32, captions: Optional[Sequence[str]] = None,
                  workdir: Optional[str] = None) -> str:
    """Cut rapid beats across `source`, stitch them, and render the square
    blurred-fill Short with GTA number/keyword/progress overlays.

    `captions` may be per-cut phrases (best) or per-chapter phrases, in
    which case each cut pops the next word of its chapter phrase.
    """
    if not os.path.isfile(source):
        raise FileNotFoundError(source)
    duration = probe_duration(source)
    if duration <= 0:
        raise RuntimeError(f"could not probe duration of {source}")
    windows = pick_cuts(duration, scene_times(source), cut_seconds, max_cuts)
    if not windows:
        raise RuntimeError("no montage windows could be picked")

    workdir = workdir or os.path.join(os.path.dirname(os.path.abspath(output)), "montage_work")
    os.makedirs(workdir, exist_ok=True)
    seg_paths = []
    for i, (a, b) in enumerate(windows):
        seg = os.path.join(workdir, f"beat_{i:02d}.mp4")
        subprocess.run(
            ["ffmpeg", "-v", "error", "-y", "-ss", str(a), "-i", source, "-t", str(b - a),
             "-c:v", "libx264", "-preset", "veryfast", "-crf", "18", "-pix_fmt", "yuv420p",
             "-c:a", "aac", "-ar", "48000", "-ac", "2", seg],
            check=True,
        )
        seg_paths.append(seg)

    list_path = os.path.join(workdir, "beats.txt")
    with open(list_path, "w", encoding="utf-8") as f:
        for seg in seg_paths:
            f.write(f"file '{seg.replace(chr(39), chr(39) + chr(92) + chr(39) + chr(39))}'\n")
    raw = os.path.join(workdir, "montage_raw.mp4")
    subprocess.run(
        ["ffmpeg", "-v", "error", "-y", "-f", "concat", "-safe", "0", "-i", list_path,
         "-c:v", "libx264", "-preset", "veryfast", "-crf", "18", "-pix_fmt", "yuv420p",
         "-c:a", "aac", "-ar", "48000", "-ac", "2", raw],
        check=True,
    )

    # Per-cut caption words -> keyword pops on nearly every cut.
    words = []
    offset = 0.0
    per_cut = bool(captions and len(captions) >= len(windows))
    for i, (a, b) in enumerate(windows):
        if captions:
            if per_cut:
                toks = captions[i].upper().split()
            else:
                chapter = min(int(i * max(1, chapters) / max(1, len(windows))), max(0, len(captions) - 1))
                phrase = captions[chapter].upper().split()
                toks = [phrase[i % len(phrase)]] if phrase else []
        else:
            toks = []
        t = offset + 0.15
        for tok in toks:
            words.append({"w": tok, "s": round(t, 2), "e": round(min(t + 0.3, offset + (b - a)), 2)})
            t += 0.35
        offset += b - a

    total = sum(b - a for a, b in windows)
    ass_path = os.path.join(workdir, "montage.ass")
    SubtitleBuilder.generate_gta_ass(
        words, ass_path, aspect_ratio_key="vertical_blurred_square",
        max_duration=total, hook=None, plain_subs=False,
    )

    out_dir = os.path.dirname(os.path.abspath(output)) or "."
    renderer = VideoRenderer(output_dir=out_dir, temp_dir=workdir)
    final = renderer.render_short(
        raw, os.path.basename(output),
        aspect_ratio="vertical_blurred_square", ass_subtitle_path=ass_path,
    )
    print(f"🎬 Gameplay montage: {len(windows)} beats "
          f"{[(a, b) for a, b in windows]} -> {final}")
    return final


def main(argv=None) -> int:
    import argparse

    p = argparse.ArgumentParser(description="Build a GTA-style gameplay montage Short")
    p.add_argument("source", help="Long gameplay/walkthrough video file")
    p.add_argument("--output", default="output/gameplay_montage.mp4")
    p.add_argument("--chapters", type=int, default=5)
    p.add_argument("--cut-seconds", type=float, default=1.8)
    p.add_argument("--max-cuts", type=int, default=32)
    p.add_argument("--captions", default="",
                   help="Semicolon-separated phrases: per cut if enough, else per chapter")
    args = p.parse_args(argv)
    captions = [c.strip() for c in args.captions.split(";") if c.strip()] or None
    out = build_montage(args.source, args.output, chapters=args.chapters,
                        cut_seconds=args.cut_seconds, max_cuts=args.max_cuts, captions=captions)
    print(f"✅ Montage rendered: {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
