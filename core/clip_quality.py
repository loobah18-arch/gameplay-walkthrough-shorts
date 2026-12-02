"""
Content checks on a downloaded clip, before it is rendered:
- outro / promo speech ("subscribe", "thanks for watching", ...) -> reject
- static frames (end screens, menus, loading, credits)            -> reject
- action (fights, chases): lots of motion and cuts, few words     -> allowed even with little dialogue
Pure Python + ffmpeg (no numpy), so it runs anywhere.
"""
import re
import subprocess
from typing import Dict, List, Optional

# Any one of these means the uploader is talking to the audience, not the game.
STRONG_OUTRO_PHRASES = [
    "subscribe", "subscribed", "thanks for watching", "thank you for watching",
    "thank you guys for watching", "thanks for watching guys", "see you in the next",
    "see you guys in the next", "next video", "next episode", "hit the bell",
    "notification bell", "like button", "smash that like", "leave a like", "drop a like",
    "comment below", "comments below", "let me know in the comments",
    "link in the description", "links in the description", "patreon", "use code",
    "in this video", "my channel", "what's up guys", "hey guys",
]
# Two or more of these together also count.
WEAK_OUTRO_PHRASES = [
    "the channel", "merch", "sponsor", "sponsored", "stream", "twitch", "follow me",
    "welcome back", "today we", "in the description", "next part", "hello everyone",
    "guys", "chat",
]
OUTRO_PHRASES = STRONG_OUTRO_PHRASES + WEAK_OUTRO_PHRASES

FRAME_W, FRAME_H, FPS = 32, 18, 4


def outro_hits(words: List[Dict]) -> List[str]:
    """Outro/promo phrases spoken in the clip (words as [{'w': 'WORD', ...}])."""
    text = " " + re.sub(r"[^a-z' ]+", " ", " ".join(str(w.get("w", "")) for w in words).lower()) + " "
    text = re.sub(r"\s+", " ", text)
    return [p for p in OUTRO_PHRASES if f" {p} " in text]


def _frames(path: str, crop: Optional[str] = None) -> List[bytes]:
    vf = f"fps={FPS},scale={FRAME_W}:{FRAME_H},format=gray"
    if crop:
        vf = f"{crop},{vf}"
    try:
        raw = subprocess.run(
            ["ffmpeg", "-v", "error", "-i", path, "-vf", vf, "-f", "rawvideo", "-"],
            capture_output=True, timeout=120,
        ).stdout
    except Exception:
        return []
    size = FRAME_W * FRAME_H
    return [raw[i:i + size] for i in range(0, len(raw) - size + 1, size)]


def _stats(frames: List[bytes]) -> Dict[str, float]:
    size = FRAME_W * FRAME_H
    if len(frames) < 4:
        return {}
    diffs = [sum(abs(x - y) for x, y in zip(a, b)) / size for a, b in zip(frames, frames[1:])]
    n = len(diffs)
    minutes = len(frames) / FPS / 60.0
    return {
        "motion": round(sum(diffs) / n, 2),
        "cuts_per_min": round(sum(1 for d in diffs if d > 30) / max(minutes, 1e-6), 1),
        "static_ratio": round(sum(1 for d in diffs if d < 0.8) / n, 2),
        "brightness": round(sum(sum(f) / size for f in frames) / len(frames), 1),
    }


def motion_stats(path: str, crop: Optional[str] = None) -> Dict[str, float]:
    """
    motion: mean absolute luma change between frames sampled at 4 fps (0-255 scale).
    cuts_per_min: hard scene changes per minute. static_ratio: share of near-frozen frames.
    """
    return _stats(_frames(path, crop))


def is_dead(st: Dict[str, float]) -> bool:
    """End screen, promo slideshow, menu, credits card or black: mostly frozen frames."""
    return bool(st) and (st["static_ratio"] >= 0.5 or st["brightness"] < 8 or st["motion"] < 1.0)


def classify(stats: Dict[str, float]) -> str:
    """'static' (end screen/menu/credits), 'action' (fight/chase), or 'normal'."""
    if not stats:
        return "unknown"
    if is_dead(stats) or stats["static_ratio"] >= 0.45:
        return "static"
    if stats["static_ratio"] < 0.3 and (stats["motion"] >= 8 or stats["cuts_per_min"] >= 18):
        return "action"
    return "normal"


def live_span(path: str, crop: Optional[str] = None, window_s: float = 5.0) -> Dict:
    """
    Splits the clip into 5s windows and finds dead ones (end screens, promos, black).
    Returns keep_start/keep_end (seconds) trimming dead windows off both ends,
    the dead share of what remains, and stats of the kept part.
    """
    frames = _frames(path, crop)
    if len(frames) < 8:
        return {}
    per = int(window_s * FPS)
    wins = [frames[i:i + per + 1] for i in range(0, len(frames) - 1, per)]
    dead = [is_dead(_stats(w)) if len(w) >= 4 else False for w in wins]
    first = next((i for i, d in enumerate(dead) if not d), len(dead))
    last = next((i for i in range(len(dead) - 1, -1, -1) if not dead[i]), -1)
    if last < first:
        return {"keep_start": 0.0, "keep_end": 0.0, "dead_share": 1.0, "stats": {}, "class": "static"}
    kept = frames[first * per: (last + 1) * per + 1]
    st = _stats(kept)
    inner = dead[first:last + 1]
    return {
        "keep_start": first * window_s,
        "keep_end": min(len(frames) / FPS, (last + 1) * window_s),
        "dead_share": round(sum(inner) / max(len(inner), 1), 2),
        "stats": st,
        "class": classify(st),
    }


def overlay_box(path: str, crop: Optional[str] = None) -> Dict:
    """
    Finds a persistent picture-in-picture overlay (streamer facecam, big logo/watermark box):
    edges that stay put across many different shots. Returns {} if the clip has too few
    shot changes to judge, else {'found': bool, 'corner': name, 'score': share}.
    """
    W, H, fps = 96, 54, 2
    vf = f"fps={fps},scale={W}:{H},format=gray"
    if crop:
        vf = f"{crop},{vf}"
    try:
        raw = subprocess.run(["ffmpeg", "-v", "error", "-i", path, "-vf", vf, "-f", "rawvideo", "-"],
                             capture_output=True, timeout=120).stdout
    except Exception:
        return {}
    size = W * H
    frames = [raw[i:i + size] for i in range(0, len(raw) - size + 1, size)]
    if len(frames) < 20:
        return {}
    # The picture must actually change for "persistent" to mean anything.
    changes = sum(1 for a, b in zip(frames, frames[1:]) if sum(abs(x - y) for x, y in zip(a, b)) / size > 12)
    if changes < 6:
        return {}
    counts = [0] * size
    for f in frames:
        for y in range(1, H - 1):
            row = y * W
            for x in range(1, W - 1):
                i = row + x
                if abs(f[i + 1] - f[i - 1]) + abs(f[i + W] - f[i - W]) > 40:
                    counts[i] += 1
    need = 0.8 * len(frames)
    persist = [c >= need for c in counts]
    best = ("", 0.0)
    qw, qh = W // 3, H // 3
    corners = {"top-left": (0, 0), "top-right": (W - qw, 0), "bottom-left": (0, H - qh), "bottom-right": (W - qw, H - qh),
               "mid-right": (W - qw, qh), "mid-left": (0, qh)}
    for name, (x0, y0) in corners.items():
        n = sum(persist[y * W + x] for y in range(y0, y0 + qh) for x in range(x0, x0 + qw))
        share = n / float(qw * qh)
        if share > best[1]:
            best = (name, share)
    centre = sum(persist[y * W + x] for y in range(qh, 2 * qh) for x in range(qw, 2 * qw)) / float(qw * qh)
    return {"found": best[1] >= 0.06 and best[1] > 3 * centre, "corner": best[0],
            "score": round(best[1], 3), "centre": round(centre, 3), "changes": changes}
