#!/usr/bin/env python3
"""
Fixed daily publish slot: 10:30 PM Asia/Kolkata (IST), every day of the year.

Copied from the proven roblox-auto-shorts / anidoc-ai-automation pattern:

  * Cheap check-up runs fire frequently (every 2h backstop + every 10 min
    through the evening). The pre-flight gate is a pure, instant decision:
    a run proceeds only when today's slot is within EARLY_LEAD_MINUTES
    (render now, hold the upload until 22:30 IST) or when the slot has
    already passed within LATE_GRACE_MINUTES (12h catch-up: GitHub delivers
    scheduled runs hours late, so a late run uploads instead of losing the
    day). Anything else skips in seconds.
  * When a check-up skips because the slot is still ahead, its
    ``remaining_seconds`` output drives the workflow's exact_due_timer job,
    which sleeps until the release and dispatches a fresh slot run.
  * Spacing always applies, including catch-ups: at most one published
    upload per IST day and never two within MIN_GAP_HOURS (20h).

IST has no daylight-saving changes, so the slot is always 17:00 UTC.
"""

import json
import os
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Optional, Tuple

from zoneinfo import ZoneInfo

IST = ZoneInfo("Asia/Kolkata")
ET = IST  # legacy alias (the slot used to be noon America/New_York)
WORKFLOW_CRON = "7,17,27,37,47,57 16,17,18 * * *"  # evening check-ups, 22:07-00:57 IST
BACKSTOP_CRON = "37 */2 * * *"  # every-2h backstop check-up
EXTRA_CRON = BACKSTOP_CRON  # legacy alias
ALL_CRONS = (BACKSTOP_CRON, WORKFLOW_CRON)
MIN_GAP_HOURS = 20.0
DEFAULT_SLOT = (22, 30)  # 10:30 PM IST


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, "") or default)
    except ValueError:
        return default


def slot_time_ist() -> Tuple[int, int]:
    """Fixed owner-chosen slot: 10:30 PM IST (no self-tuning drift)."""
    raw = (os.environ.get("PUBLISH_SLOT_IST", "") or "").strip()
    if raw:
        try:
            hh, mm = raw.split(":", 1)
            h, m = int(hh), int(mm)
            if 0 <= h < 24 and 0 <= m < 60:
                return h, m
        except ValueError:
            pass
    return DEFAULT_SLOT


slot_time_et = slot_time_ist  # legacy alias


def earliest_lead_minutes() -> int:
    """Render release: a run this long before the slot renders now and holds."""
    return _env_int("SLOT_EARLIEST_LEAD_MINUTES", 90)


def late_grace_minutes() -> int:
    """How long after the slot a late-delivered run may still catch up (12h)."""
    return _env_int("SLOT_LATE_GRACE_MINUTES", 720)


# Legacy names kept for callers that imported them.
def catchup_start_minutes() -> int:
    return late_grace_minutes()


def publish_late_minutes() -> int:
    return late_grace_minutes()


def _utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def ist_date(dt: datetime) -> date:
    return _utc(dt).astimezone(IST).date()


et_date = ist_date  # legacy alias


def slot_on(day: date) -> datetime:
    """The slot on an IST calendar day, as an aware UTC datetime."""
    h, m = slot_time_ist()
    return datetime(day.year, day.month, day.day, h, m, tzinfo=IST).astimezone(timezone.utc)


def slot_for(now: datetime) -> datetime:
    """The slot on now's IST calendar day."""
    return slot_on(ist_date(now))


def target_slot(now: datetime) -> datetime:
    """
    The slot this run belongs to (roblox-auto-shorts compute_upload_slot):
    the most recent slot still inside its late grace, otherwise today's slot.
    """
    now = _utc(now)
    today = slot_for(now)
    yesterday = today - timedelta(days=1)
    if now <= yesterday + timedelta(minutes=late_grace_minutes()):
        return yesterday
    return today


def spacing_ok(last_published_at: Optional[datetime], at: datetime, min_gap_hours: float = MIN_GAP_HOURS) -> Tuple[bool, str]:
    """One published upload per IST day, and never two within min_gap_hours."""
    if last_published_at is None:
        return True, "no prior published upload"
    last = _utc(last_published_at)
    at = _utc(at)
    gap_h = (at - last).total_seconds() / 3600.0
    if ist_date(last) >= ist_date(at):
        return False, (
            f"already published on IST day {ist_date(last).isoformat()} "
            f"({last.astimezone(IST):%H:%M %Z}); one upload per IST day"
        )
    if gap_h < min_gap_hours:
        return False, f"only {gap_h:.1f}h since the last upload at publish time (< {min_gap_hours:.0f}h minimum)"
    return True, f"{gap_h:.1f}h since the last upload, previous IST day {ist_date(last).isoformat()}"


def next_eligible_slot(now: datetime, last_published_at: Optional[datetime], min_gap_hours: float = MIN_GAP_HOURS) -> datetime:
    """First slot (from yesterday's catch-up onward) still reachable with spacing OK."""
    now = _utc(now)
    day = ist_date(now) - timedelta(days=1)
    for i in range(0, 7):
        cand = slot_on(day + timedelta(days=i))
        if now > cand + timedelta(minutes=late_grace_minutes()):
            continue
        ok, _ = spacing_ok(last_published_at, max(now, cand), min_gap_hours)
        if ok:
            return cand
    return slot_on(day + timedelta(days=7))


def plan(now: datetime, last_published_at: Optional[datetime], min_gap_hours: float = MIN_GAP_HOURS) -> Dict[str, Any]:
    """
    Pure gate decision (roblox-auto-shorts slot_run_precheck shape):
      * slot within earliest_lead ahead  -> proceed (render now, hold to slot)
      * slot passed within late grace    -> proceed (catch-up, publish ASAP)
      * otherwise                        -> skip cheaply; remaining_seconds
        counts down to the render release so the workflow timer can relaunch.
    Spacing is judged at the planned publish time (slot, or now for catch-up).
    """
    now = _utc(now)
    slot = target_slot(now)
    release = slot - timedelta(minutes=earliest_lead_minutes())
    publish_at = max(now, slot)
    ok, why = spacing_ok(last_published_at, publish_at, min_gap_hours)
    slot_ist = slot.astimezone(IST)
    remaining = max(int((release - now).total_seconds()), 0)

    if now >= release and ok:
        if now < slot:
            reason = (
                f"✅ Slot run: today's slot is {slot_ist:%Y-%m-%d %H:%M %Z} ({slot:%H:%M} UTC), "
                f"{(slot - now).total_seconds() / 60:.0f} min away; {why}. Render now, publish at the slot."
            )
        else:
            reason = (
                f"✅ Late catch-up run: slot {slot_ist:%Y-%m-%d %H:%M %Z} passed "
                f"{(now - slot).total_seconds() / 60:.0f} min ago (within {late_grace_minutes() // 60}h grace); {why}. "
                f"Render now, publish as soon as ready."
            )
        return {"proceed": True, "slot_at": slot, "due_at": slot, "remaining_seconds": 0, "reason": reason}

    nxt = next_eligible_slot(now, last_published_at, min_gap_hours)
    nxt_release = nxt - timedelta(minutes=earliest_lead_minutes())
    if now >= release:
        reason = f"🛑 Inside today's slot window but {why}."
        remaining = max(int((nxt_release - now).total_seconds()), 0)
    elif ok or nxt == slot:
        reason = f"⏳ Not yet: render release opens {release.astimezone(IST):%H:%M %Z}."
        remaining = max(int((release - now).total_seconds()), 0)
    else:
        reason = f"⏳ Not yet: {why}."
        remaining = max(int((nxt_release - now).total_seconds()), 0)
    reason += f" Next slot {nxt.astimezone(IST):%Y-%m-%d %H:%M %Z} ({nxt:%Y-%m-%d %H:%M} UTC)."
    return {
        "proceed": False,
        "slot_at": slot,
        "due_at": nxt,
        "remaining_seconds": remaining,
        "reason": reason,
    }


def last_published_from_history(history_path) -> Optional[datetime]:
    """Timestamp of the latest real published upload in upload_history.json (None when none)."""
    try:
        from core.preflight_gate import _last_valid_upload, _parse_timestamp
    except ImportError:  # pragma: no cover - script-dir import
        from preflight_gate import _last_valid_upload, _parse_timestamp
    p = Path(history_path)
    records = json.loads(p.read_text(encoding="utf-8")) if p.exists() else []
    rec, raw = _last_valid_upload(records)
    return _parse_timestamp(raw) if rec is not None and raw else None


def has_published_today(history_path, now: Optional[datetime] = None) -> bool:
    """True when upload_history.json already holds a published Short for today's IST date."""
    try:
        last = last_published_from_history(history_path)
    except Exception:
        return False
    if last is None:
        return False
    return ist_date(last) == ist_date(now or datetime.now(timezone.utc))


def wait_for_slot(
    history_path,
    now_fn: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
    sleep_fn: Callable[[float], None] = time.sleep,
) -> Tuple[bool, str]:
    """
    After the render, right before upload (roblox-auto-shorts wait_for_upload_slot):
    hold until the target slot if it is still ahead, publish immediately on a
    late catch-up, then re-check spacing against fresh history.
    """
    now = _utc(now_fn())
    slot = target_slot(now)
    grace_end = slot + timedelta(minutes=late_grace_minutes())
    if now > grace_end:
        return False, f"render finished {now.astimezone(IST):%H:%M %Z}, after the catch-up window closed"
    if now < slot - timedelta(minutes=earliest_lead_minutes() + 60):
        return False, f"render finished {now.astimezone(IST):%H:%M %Z}, too early for today's slot"
    while now < slot:
        left = (slot - now).total_seconds()
        print(f"⏰ Rendered. Waiting {left / 60:.1f} min for the {slot.astimezone(IST):%H:%M %Z} slot ({slot:%H:%M} UTC)...", flush=True)
        sleep_fn(min(left, 300.0))
        now = _utc(now_fn())
    if now > grace_end:
        return False, f"woke at {now.astimezone(IST):%H:%M %Z}, after the catch-up window closed"
    try:
        last = last_published_from_history(history_path)
    except Exception as exc:
        return False, f"could not re-read upload history before publishing ({exc})"
    ok, why = spacing_ok(last, now)
    if not ok:
        return False, why
    return True, f"publishing at {now.astimezone(IST):%H:%M %Z} (slot {slot.astimezone(IST):%H:%M %Z}); {why}"


def render_deadline_seconds(now: Optional[datetime] = None) -> Optional[float]:
    """Seconds left for the candidate search so a render can still publish in time."""
    now = _utc(now or datetime.now(timezone.utc))
    slot = target_slot(now)
    margin = _env_int("SLOT_RENDER_MARGIN_MINUTES", 10)
    end = slot + timedelta(minutes=late_grace_minutes() - margin)
    return (end - now).total_seconds()
