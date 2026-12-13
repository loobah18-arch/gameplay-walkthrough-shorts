"""Passive best-upload-time tuner.

Collects upload performance and (only when confident) recommends a slot.
Default is the existing fixed slot, so regular uploads are not disturbed.

Safety:
- No recommendation unless tuner state is locked with enough evidence.
- Candidate slots stay inside the workflow's existing pre-slot/run window.
- Any error => fall back to the default slot.
"""
from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

ET = None  # set lazily (legacy name; the slot zone is now Asia/Kolkata)

def _et():
    global ET
    if ET is None:
        from zoneinfo import ZoneInfo
        ET = ZoneInfo('Asia/Kolkata')
    return ET

DEFAULT_STATE = Path(__file__).resolve().parent.parent / "upload_time_tuner.json"
# Fixed default (must match publish_slot default). Kept literal to avoid circular import.
# NOTE: publish_slot no longer consults the tuner — the owner fixed the slot at
# 10:30 PM IST. This module only records observations now.
DEFAULT_SLOT = (22, 30)
CANDIDATES = [(22, 30), (22, 50)]
MIN_SAMPLES_PER_CANDIDATE = 2
MIN_TOTAL = 4
LEAD_RATIO = 1.15  # winner must beat runner-up by 15%


def _load(path: Path = DEFAULT_STATE) -> Dict[str, Any]:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return {"version": 1, "locked": False, "default": list(DEFAULT_SLOT), "slots": {}}


def _save(state: Dict[str, Any], path: Path = DEFAULT_STATE) -> None:
    path.write_text(json.dumps(state, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def _score_entry(entry: Dict[str, Any]) -> Optional[float]:
    # Prefer analytics/retention metrics if present; else view_count; else skip.
    for k in ("avg_view_percentage", "average_view_percentage", "views_48h", "view_count", "views"):
        v = entry.get(k)
        if isinstance(v, (int, float)) and v >= 0:
            return float(v)
    return None


def record_observation(entry: Dict[str, Any], path: Path = DEFAULT_STATE) -> Dict[str, Any]:
    """Record one upload observation (safe no-op on bad data)."""
    state = _load(path)
    slots = state.setdefault("slots", {})
    try:
        ts = str(entry.get("timestamp") or entry.get("published_at") or "")
        if ts.endswith("Z"):
            ts = ts[:-1] + "+00:00"
        dt = datetime.fromisoformat(ts) if ts else None
        if dt is None:
            return state
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        local = dt.astimezone(_et())
        # bucket to nearest configured candidate
        cand = min(CANDIDATES, key=lambda c: abs((c[0] * 60 + c[1]) - (local.hour * 60 + local.minute)))
        key = f"{cand[0]:02d}:{cand[1]:02d}"
        score = _score_entry(entry)
        if score is None:
            return state
        bucket = slots.setdefault(key, {"samples": 0, "total_score": 0.0})
        bucket["samples"] = int(bucket.get("samples", 0)) + 1
        bucket["total_score"] = float(bucket.get("total_score", 0.0)) + score
        bucket["avg"] = bucket["total_score"] / max(bucket["samples"], 1)
        # lock only when clearly confident
        ready = [k for k, v in slots.items() if int(v.get("samples", 0)) >= MIN_SAMPLES_PER_CANDIDATE]
        total = sum(int(v.get("samples", 0)) for v in slots.values())
        state["locked"] = False
        state["recommended"] = None
        if len(ready) >= 2 and total >= MIN_TOTAL:
            ranked = sorted(slots.items(), key=lambda kv: float(kv[1].get("avg", 0.0)), reverse=True)
            best_k, best_v = ranked[0]
            second_avg = float(ranked[1][1].get("avg", 0.0))
            best_avg = float(best_v.get("avg", 0.0))
            if best_avg >= second_avg * LEAD_RATIO:
                state["locked"] = True
                state["recommended"] = best_k
        _save(state, path)
    except Exception:
        return state
    return state


def recommended_slot(path: Path = DEFAULT_STATE) -> tuple[int, int]:
    """Return (hour, minute) for upload slot. Defaults to current fixed slot."""
    # Hard opt-out or missing state => default.
    if os.environ.get("DISABLE_BEST_UPLOAD_TIME", "").strip().lower() in {"1", "true", "yes"}:
        return DEFAULT_SLOT
    try:
        state = _load(path)
        # Only change slot when confidently locked (prevents disturbing regular uploads).
        if not state.get("locked"):
            return DEFAULT_SLOT
        rec = str(state.get("recommended") or "")
        if ":" in rec:
            h, m = rec.split(":", 1)
            h, m = int(h), int(m)
            if (h, m) in CANDIDATES:
                return (h, m)
    except Exception:
        pass
    return DEFAULT_SLOT
