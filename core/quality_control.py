"""
Automated quality checks for rendered Shorts.
Produces a JSON report and flags defects (black/frozen frames, clipping, bad layout, missing hook).
"""
from __future__ import annotations
import json, os, subprocess, re
from typing import Any, Dict, List

def _run(cmd: List[str], timeout: int = 120) -> str:
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        return (r.stdout or "") + "\n" + (r.stderr or "")
    except Exception as e:
        return str(e)

def _ffprobe(path: str) -> Dict[str, Any]:
    out = _run(["ffprobe","-v","error","-show_streams","-show_format","-of","json", path])
    try: return json.loads(out.splitlines()[0] if out.strip().startswith("{") else out)
    except Exception:
        m = re.search(r"\{.*\}", out, re.S)
        return json.loads(m.group(0)) if m else {}

def _probe_band_ymax(path: str, w: int, h: int, top: bool, at: float) -> float | None:
    """Peak luma in a 5%-tall strip at the very top/bottom of the canvas.

    A classic letterbox has near-black bars there; a proper fill composition
    always has some visible blurred background content.
    """
    band_h = max(8, h // 20)
    y = 0 if top else h - band_h
    out = _run([
        "ffmpeg", "-v", "error", "-ss", f"{max(0.0, at):.2f}", "-i", path,
        "-frames:v", "1", "-vf",
        f"crop={w}:{band_h}:0:{y},signalstats,metadata=print:file=-",
        "-f", "null", "-",
    ], timeout=60)
    vals = [float(m) for m in re.findall(r"lavfi\.signalstats\.YMAX=([0-9.]+)", out)]
    return max(vals) if vals else None


def evaluate_render(path: str, ass_path: str | None = None, expect_fill: bool = True) -> Dict[str, Any]:
    issues: List[str] = []
    recs: List[str] = []
    meta = _ffprobe(path)
    streams = meta.get("streams", [])
    v = next((s for s in streams if s.get("codec_type")=="video"), {})
    w, h = int(v.get("width") or 0), int(v.get("height") or 0)
    dur = float(v.get("duration") or meta.get("format",{}).get("duration") or 0)

    # 1) layout / screen utilization
    if w and h:
        if (w,h) != (1440,2560) and (w,h) != (1080,1920):
            issues.append(f"unexpected_dimensions:{w}x{h}")
            recs.append("Render at 1080x1920 or 1440x2560 vertical.")
        ar = h / max(w,1)
        if ar < 1.6:
            issues.append("not_vertical_aspect")
    else:
        issues.append("missing_video_stream")

    # 1b) old black-bar letterbox detection (the defect this layout replaces):
    # sample the extreme top/bottom strips; both near-black means bars are back.
    top_ymax = bottom_ymax = None
    if w and h and expect_fill:
        sample_times = [max(1.0, dur * f) for f in (0.10, 0.35, 0.65, 0.90)] if dur else [2.0]
        top_vals, bottom_vals = [], []
        for t in sample_times:
            tv = _probe_band_ymax(path, w, h, True, t)
            bv = _probe_band_ymax(path, w, h, False, t)
            if tv is not None:
                top_vals.append(tv)
            if bv is not None:
                bottom_vals.append(bv)
        top_ymax = max(top_vals) if top_vals else None
        bottom_ymax = max(bottom_vals) if bottom_vals else None
        if (top_ymax is not None and bottom_ymax is not None
                and top_ymax <= 24 and bottom_ymax <= 24):
            issues.append("letterbox_black_bars_detected")
            recs.append("Fill the canvas with blurred gameplay instead of black bars.")

    # 2) black/frozen frames (sampled)
    black = _run(["ffmpeg","-v","info","-i",path,"-vf","blackdetect=d=0.5:pix_th=0.10","-an","-f","null","-"], timeout=180)
    black_events = len(re.findall(r"black_start:", black))
    if black_events > 0:
        # allow tiny start/end; flag many
        if black_events > 2:
            issues.append(f"black_frames_detected:{black_events}")
            recs.append("Remove black gaps / ensure canvas is fully composed.")

    freeze = _run(["ffmpeg","-v","info","-i",path,"-vf","freezedetect=n=-50dB:d=1.0","-an","-f","null","-"], timeout=180)
    freeze_events = len(re.findall(r"freeze_start:", freeze))
    if freeze_events > 2:
        issues.append(f"frozen_frames_detected:{freeze_events}")
        recs.append("Trim frozen/static end screens or menus.")

    # 3) audio loudness/clipping
    vol = _run(["ffmpeg","-v","info","-i",path,"-af","volumedetect","-vn","-f","null","-"], timeout=180)
    max_vol = None
    m = re.search(r"max_volume:\s*(-?[0-9.]+)\s*dB", vol)
    if m:
        max_vol = float(m.group(1))
        if max_vol > -0.3:
            issues.append(f"audio_clipping_risk:max_volume_db={max_vol}")
            recs.append("Lower peaks / keep limiter active (target true peak <= -1.5 dBFS).")
    mean_vol = None
    m2 = re.search(r"mean_volume:\s*(-?[0-9.]+)\s*dB", vol)
    if m2:
        mean_vol = float(m2.group(1))
        if mean_vol < -35:
            issues.append(f"audio_too_quiet:mean_volume_db={mean_vol}")

    # 4) subtitle/hook presence
    hook_ok = False
    has_subs = False
    if ass_path and os.path.isfile(ass_path):
        txt = open(ass_path, encoding="utf-8", errors="ignore").read()
        has_subs = "Dialogue:" in txt
        # hook = HeaderQuestion line that is not the branding-only line
        hook_lines = [ln for ln in txt.splitlines() if ln.startswith("Dialogue:") and ",HeaderQuestion,," in ln and "GW SHORTS" not in ln]
        hook_ok = len(hook_lines) >= 1
        # ensure hook not full duration (end time small)
        for ln in hook_lines:
            # Dialogue: Layer,Start,End,...
            parts = ln.split(",", 9)
            if len(parts) > 3:
                end = parts[2].strip()
                # convert h:mm:ss.cc
                try:
                    hh,mm,ss = end.split(":"); end_s = int(hh)*3600+int(mm)*60+float(ss)
                    if dur and end_s > min(8.0, dur*0.5):
                        issues.append(f"hook_too_long:{end_s}s")
                        recs.append("Keep hook as a short intro (2-4s), not full video.")
                except Exception:
                    pass
        if not hook_ok:
            issues.append("missing_hook")
            recs.append("Add a short opening hook.")
    else:
        recs.append("No ASS provided for subtitle/hook checks.")

    report = {
        "file": path,
        "pass": len([i for i in issues if not i.startswith("hook_too_long")]) == 0,
        "issues": issues,
        "recommendations": recs,
        "metrics": {
            "width": w, "height": h, "duration_s": round(dur,2),
            "black_events": black_events, "freeze_events": freeze_events,
            "max_volume_db": max_vol, "mean_volume_db": mean_vol,
            "top_band_ymax": top_ymax, "bottom_band_ymax": bottom_ymax,
            "has_subtitles": has_subs, "hook_present": hook_ok,
        }
    }
    return report

def write_report(report: Dict[str, Any], out_path: str) -> str:
    os.makedirs(os.path.dirname(os.path.abspath(out_path)), exist_ok=True)
    with open(out_path, "w", encoding="utf-8") as f:
        json.dump(report, f, indent=2, ensure_ascii=False)
    return out_path
