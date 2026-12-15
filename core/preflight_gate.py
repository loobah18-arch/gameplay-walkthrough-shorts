#!/usr/bin/env python3
"""
Algorithm Safety Pre-flight Gate (Layer 0, Layer 1 & Layer 2).

Uses CandleGate to evaluate upload readiness cleanly with ZERO runner sleeping:
  - Daily slot: Shorts publish at a fixed 10:30 PM Asia/Kolkata. A scheduled run
    proceeds only when it starts in the run window (10:20 PM IST to IST midnight,
    catch-up; see core/publish_slot.py); the clipper renders, then waits for the
    slot before uploading (catch-up renders publish as soon as ready).
  - Layer 0 (Daily Slot Spacing): at most one published upload per IST day, never two
    within 20h, judged at the planned publish time.
  - Layer 1 & Layer 2 (Live Channel Telemetry): when YouTube OAuth credentials exist,
    blocks if the latest Short crossed >= 2k views in 24h or >= 2.5k views/hr velocity.
  - Fail-open on missing history / unconfigured credentials so initial runs proceed.

Slot runs (scheduled, or workflow_dispatch with slot_run=true) get the full gate. A slot run
that arrives up to 3h before the slot waits here until the run window opens (wait_for_run_window).
Other manual workflow_dispatch runs set PREFLIGHT_BYPASS to always proceed.
Exit code is always 0; `proceed` and `next_cron` are exported via GITHUB_OUTPUT.
"""

import json
import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

try:
    from core.candle_gate import CandleGate
    from core import publish_slot
    from core.youtube_uploader import build_youtube_client
except ImportError:
    from candle_gate import CandleGate
    import publish_slot
    build_youtube_client = None

DEFAULT_HISTORY = Path(__file__).resolve().parent.parent / "upload_history.json"
DEFAULT_MIN_SPACING_HOURS = publish_slot.MIN_GAP_HOURS
FIXED_CRON = publish_slot.WORKFLOW_CRON


def _parse_timestamp(raw: str) -> datetime:
    ts = raw.strip()
    if ts.endswith("Z"):
        ts = ts[:-1] + "+00:00"
    dt = datetime.fromisoformat(ts)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def _last_valid_upload(records: Any) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    """Returns the latest entry representing an actual published YouTube upload."""
    for rec in reversed(records if isinstance(records, list) else []):
        if not isinstance(rec, dict):
            continue
        vid = str(rec.get("video_id") or rec.get("youtube_id") or "")
        if not vid or vid.startswith("dry_run"):
            if not rec.get("published", False) and rec.get("status") not in {"uploaded", "published"}:
                continue
        elif rec.get("status") not in {"uploaded", "published"} and not rec.get("published", False):
            continue
        raw_ts = rec.get("timestamp")
        if not raw_ts or not isinstance(raw_ts, str):
            continue
        return rec, raw_ts
    return None, None


def check_preflight_gate(history_file=DEFAULT_HISTORY, min_hours: float = DEFAULT_MIN_SPACING_HOURS) -> bool:
    """Convenience wrapper returning boolean for CLI callers."""
    res = decide(history_path=history_file, min_spacing_hours=min_hours, slot_mode=False)
    return bool(res.get("proceed", True))


def decide(
    history_path=DEFAULT_HISTORY,
    now: Optional[datetime] = None,
    min_spacing_hours: float = DEFAULT_MIN_SPACING_HOURS,
    youtube_client=None,
    state_file: Optional[Path] = None,
    slot_mode: bool = True,
) -> Dict[str, Any]:
    """
    Pure zero-sleep decision function evaluating the daily slot window, Layer 0
    spacing (one per IST day, >= 20h apart) and optional Layer 1/2 live channel velocity.

    slot_mode=True (scheduled runs): proceed only inside today's run window
    (10:20 PM IST to IST midnight catch-up), with spacing judged at the publish
    time. slot_mode=False (the clipper's own re-check, manual non-forced runs):
    spacing rule only, judged at `now`.
    """
    now = now or datetime.now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)

    try:
        history = Path(history_path)
        records = json.loads(history.read_text(encoding="utf-8")) if history.exists() else []
    except Exception as exc:
        # Fail open on spacing only; scheduled runs still keep to the daily slot window.
        sp = publish_slot.plan(now, None) if slot_mode else None
        return {
            "proceed": sp["proceed"] if sp else True,
            "elapsed_hours": None,
            "last_video_id": None,
            "remaining_seconds": sp["remaining_seconds"] if sp else 0,
            "due_at": sp["due_at"].strftime("%Y-%m-%dT%H:%M:%SZ") if sp else "",
            "next_cron": FIXED_CRON,
            "reason": f"fail-open: unreadable history ({exc})" + (f"; {sp['reason']}" if sp else ""),
        }

    rec, raw_ts = _last_valid_upload(records)
    published_at = None
    vid = None
    if rec is not None and raw_ts:
        vid = rec.get("video_id") or rec.get("youtube_id")
        try:
            published_at = _parse_timestamp(raw_ts)
        except Exception as exc:
            if not slot_mode:
                return {
                    "proceed": True,
                    "elapsed_hours": None,
                    "last_video_id": vid,
                    "remaining_seconds": 0,
                    "due_at": "",
                    "next_cron": FIXED_CRON,
                    "reason": f"fail-open: unparseable timestamp {raw_ts!r} ({exc})",
                }
            # Slot mode still keeps the slot window; spacing fails open.
            published_at = None

    if slot_mode:
        slot_plan = publish_slot.plan(now, published_at, min_spacing_hours)
        publish_at = max(now, slot_plan["slot_at"])
        due_at_str = slot_plan["due_at"].strftime("%Y-%m-%dT%H:%M:%SZ")
    else:
        slot_plan = None
        publish_at = now
        due_at_str = ""

    if published_at is None:
        if slot_plan is not None and not slot_plan["proceed"]:
            return {
                "proceed": False,
                "elapsed_hours": None,
                "last_video_id": vid,
                "remaining_seconds": slot_plan["remaining_seconds"],
                "due_at": due_at_str,
                "next_cron": FIXED_CRON,
                "reason": slot_plan["reason"],
            }
        return {
            "proceed": True,
            "elapsed_hours": None,
            "last_video_id": vid,
            "remaining_seconds": 0,
            "due_at": due_at_str,
            "next_cron": FIXED_CRON,
            "reason": (slot_plan["reason"] + " " if slot_plan else "")
            + "No prior published upload found; pipeline cleared",
        }

    elapsed_hours = max((now - published_at).total_seconds() / 3600.0, 0.0)
    elapsed_at_publish = max((publish_at - published_at).total_seconds() / 3600.0, 0.0)
    gate = CandleGate(state_file=Path(state_file)) if state_file else CandleGate()

    # Zero-sleep evaluation: max_inline_wait_hours=0.0 prevents any runner sleep.
    spacing = gate.evaluate_upload_spacing(
        elapsed_at_publish, min_spacing_hours, max_inline_wait_hours=0.0,
        last_published_at=published_at, now=publish_at,
    )

    base = {
        "elapsed_hours": round(elapsed_hours, 2),
        "last_video_id": vid,
        "next_cron": FIXED_CRON,
    }

    if slot_plan is not None and not slot_plan["proceed"]:
        return {
            **base,
            "proceed": False,
            "remaining_seconds": slot_plan["remaining_seconds"],
            "due_at": due_at_str,
            "reason": slot_plan["reason"],
        }

    if not spacing["can_upload"]:
        if not slot_mode:
            nxt = publish_slot.next_eligible_slot(now, published_at, min_spacing_hours)
            due_at_str = nxt.strftime("%Y-%m-%dT%H:%M:%SZ")
        return {
            **base,
            "proceed": False,
            "remaining_seconds": max(int(round((min_spacing_hours - elapsed_at_publish) * 3600)), 0),
            "due_at": due_at_str,
            "reason": spacing["recommendation"],
        }

    # Layer 1 & Layer 2: check live YouTube telemetry when authenticated client is provided
    if youtube_client is not None:
        live = gate.evaluate_live_channel(youtube_client=youtube_client, history_path=Path(history_path), now=now)
        candle_eval = live.get("candle_evaluation", {})
        if candle_eval and not candle_eval.get("can_upload", True):
            return {
                **base,
                "proceed": False,
                "remaining_seconds": int(candle_eval.get("timer_seconds", 3600)),
                "due_at": (
                    publish_slot.next_eligible_slot(now + timedelta(hours=1), published_at, min_spacing_hours)
                    if slot_mode else now + timedelta(hours=1)
                ).strftime("%Y-%m-%dT%H:%M:%SZ"),
                "next_cron": FIXED_CRON,
                "reason": candle_eval.get("recommendation", "Blocked by Candle Gate Layer 1/2"),
            }

    return {
        **base,
        "proceed": True,
        "remaining_seconds": 0,
        "due_at": due_at_str,
        "reason": ((slot_plan["reason"] + " ") if slot_plan else "") + spacing["recommendation"],
    }


BLOCK_STATE = Path(__file__).resolve().parent.parent / "download_block_state.json"


def _recent_download_block(now: Optional[datetime] = None) -> Optional[str]:
    """
    After a run where YouTube refused every download, wait BLOCK_BACKOFF_HOURS
    (default 2) before the scheduled job tries again, so a blocked runner/cookie
    is not hammered every half hour. Manual dispatches ignore this.
    """
    if not BLOCK_STATE.exists():
        return None
    try:
        data = json.loads(BLOCK_STATE.read_text(encoding="utf-8"))
        blocked_at = _parse_timestamp(str(data.get("blocked_at", "")))
    except Exception:
        return None
    hours = float(os.environ.get("BLOCK_BACKOFF_HOURS", "2") or 2)
    now = now or datetime.now(timezone.utc)
    retry_at = blocked_at + timedelta(hours=hours)
    if now < retry_at:
        return (
            f"YouTube blocked downloads at {blocked_at:%Y-%m-%d %H:%M} UTC; backing off until "
            f"{retry_at:%H:%M} UTC. Refresh YOUTUBE_COOKIES or run the workflow manually to retry now."
        )
    return None


def _env_true(name: str, default: str = "") -> bool:
    return (os.environ.get(name, default) or default).strip().lower() in {"1", "true", "yes"}


def _dispatch_successor() -> bool:
    """Queue the next slot run (workflow_dispatch events triggered by the
    GITHUB_TOKEN are exempt from GitHub's no-new-runs rule for token events)."""
    import subprocess
    repo = os.environ.get("GITHUB_REPOSITORY", "") or "loobah18-arch/gameplay-walkthrough-shorts"
    ref = os.environ.get("GITHUB_REF_NAME", "") or "main"
    try:
        r = subprocess.run(
            ["gh", "workflow", "run", "daily_walkthrough_short.yml",
             "--repo", repo, "--ref", ref, "-f", "slot_run=true"],
            capture_output=True, text=True, timeout=120,
        )
        if r.returncode != 0:
            print(f"⚠️ Chain dispatch failed ({r.returncode}): {(r.stderr or r.stdout).strip()[:300]}", flush=True)
            return False
        print("🔗 Chained successor slot run dispatched.", flush=True)
        return True
    except Exception as exc:
        print(f"⚠️ Chain dispatch failed ({exc}); relying on cron starter fires.", flush=True)
        return False


def wait_for_run_window(
    history_path=DEFAULT_HISTORY,
    now_fn=lambda: datetime.now(timezone.utc),
    sleep_fn=None,
    dispatch_fn=None,
) -> Optional[Dict[str, Any]]:
    """
    Early slot run: sleep in the gate until the run window opens. One chunk is
    capped (SLOT_EARLY_WAIT_MAX_MINUTES, default 240) so the job stays well
    inside its timeout; if the window still has not opened after the chunk,
    dispatch a successor slot run (the chain) and skip, instead of dying like
    the old >125-min-early stray runs did. GitHub dropped every scheduled run
    for ~2 days in Dec 2026 — the chain makes any single delivered run
    (starter cron, stray, or manual dispatch) sufficient to guarantee tonight.
    Before waiting, spacing is checked as of the window opening: a run that
    could not proceed anyway (already published today) skips at once and ends
    the chain. Returns a skip result in those cases, else None (decide() runs).
    """
    import time as _time
    sleep_fn = sleep_fn or _time.sleep
    dispatch_fn = dispatch_fn or _dispatch_successor
    now = now_fn()
    wait_s = publish_slot.early_wait_seconds(now)
    if wait_s <= 0:
        return None
    opens = publish_slot.slot_for(now) - timedelta(minutes=publish_slot.earliest_lead_minutes())
    pre = decide(history_path=history_path, now=opens, youtube_client=None)
    if not pre.get("proceed"):
        return pre
    slot = publish_slot.slot_for(opens)
    chunk_end = now + timedelta(seconds=wait_s)
    print(
        f"⏳ Early slot run: waiting {wait_s / 60:.1f} min in the gate (window opens "
        f"{opens.astimezone(publish_slot.IST):%H:%M IST}, slot {slot.astimezone(publish_slot.IST):%H:%M IST}).",
        flush=True,
    )
    while True:
        now = now_fn()
        left = (chunk_end - now).total_seconds()
        if left <= 0:
            break
        sleep_fn(min(left, 300.0))
    if now_fn() < opens:
        dispatched = dispatch_fn()
        return {
            **pre,
            "proceed": False,
            "reason": (
                f"⏳ Chained: waited one chunk toward the {opens.astimezone(publish_slot.IST):%H:%M IST} "
                f"window; successor slot run {'dispatched' if dispatched else 'dispatch FAILED'} "
                f"to continue the chain. Next slot {pre.get('due_at', '')}."
            ),
        }
    return None


def main() -> int:
    slot_run = _env_true("SLOT_RUN")
    bypass = (
        os.environ.get("PREFLIGHT_BYPASS", "").strip().lower() in {"1", "true", "yes"}
        or "--bypass" in sys.argv
    ) and not slot_run  # a slot run is never a bypassed/forced run

    if bypass:
        result = {
            "proceed": True,
            "elapsed_hours": None,
            "last_video_id": None,
            "remaining_seconds": 0,
            "due_at": "",
            "next_cron": FIXED_CRON,
            "reason": "PREFLIGHT_BYPASS set (manual dispatch) — spacing gate bypassed",
        }
    else:
        early = None
        # No long sleeping runs (GitHub 6h limit / user preference): rely on
        # frequent cron check-ups. Set SLOT_EARLY_WAIT=true to restore waiting.
        if slot_run and _env_true("SLOT_EARLY_WAIT", "false"):
            try:
                early = wait_for_run_window()
            except Exception as exc:
                print(f"⚠️ Early-wait check failed ({exc}); evaluating the gate now.")
        yt_client = None
        if early is None and build_youtube_client is not None:
            try:
                yt_client = build_youtube_client()
            except Exception as exc:
                print(f"⚠️ Skipping live Layer 1/2 check ({exc}); evaluating Layer 0 history only.")
        try:
            result = early if early is not None else decide(youtube_client=yt_client)
        except Exception as exc:
            result = {
                "proceed": True,
                "elapsed_hours": None,
                "last_video_id": None,
                "remaining_seconds": 0,
                "due_at": "",
                "next_cron": FIXED_CRON,
                "reason": f"fail-open: unexpected gate error ({exc})",
            }

    if result.get("proceed") and not bypass:
        blocked = _recent_download_block()
        if blocked:
            result = {**result, "proceed": False, "reason": blocked}

    icon = "✅ PROCEED" if result["proceed"] else "🛑 SKIP"
    print(f"{icon} | elapsed={result['elapsed_hours']}h | last_upload={result['last_video_id']}")
    if not result["proceed"] and result.get("due_at"):
        print(f"⏰ Next slot {result['due_at']} (10:30 PM Asia/Kolkata); checked by cron '{result.get('next_cron')}'")
    print(result["reason"])

    # Catalogue: record the next planned slot/run decision (updated every check).
    try:
        plan_path = Path(__file__).resolve().parent.parent / "next_upload_plan.json"
        plan = {
            "updated_at_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "proceed": bool(result.get("proceed")),
            "reason": result.get("reason"),
            "next_due_at_utc": result.get("due_at", ""),
            "slot": "10:30 PM Asia/Kolkata",
            "last_upload_video_id": result.get("last_video_id"),
            "elapsed_hours_since_last_upload": result.get("elapsed_hours"),
        }
        plan_path.write_text(json.dumps(plan, indent=2) + "\n", encoding="utf-8")
    except Exception as exc:
        print(f"⚠️ Could not write next_upload_plan.json ({exc}); continuing.")

    out_file = os.environ.get("GITHUB_OUTPUT")
    if out_file:
        with open(out_file, "a", encoding="utf-8") as f:
            f.write(f"proceed={'true' if result['proceed'] else 'false'}\n")
            f.write(f"remaining_seconds={result.get('remaining_seconds', 0)}\n")
            f.write(f"due_at={result.get('due_at', '')}\n")
            f.write(f"next_cron={result.get('next_cron', FIXED_CRON)}\n")

    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a", encoding="utf-8") as f:
            f.write(
                f"### 🕯️ Algorithm Safety Pre-flight (Daily 10:30 PM IST slot)\n\n"
                f"{icon} — elapsed **{result['elapsed_hours']}h** since last upload "
                f"(`{result['last_video_id']}`)\n\n> {result['reason']}\n"
            )
    return 0


if __name__ == "__main__":
    sys.exit(main())
