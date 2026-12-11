#!/usr/bin/env python3
"""
Fixed daily publish slot: 12:00 PM America/New_York, ±20 minutes.

All slot maths goes through zoneinfo, so the slot stays at noon Eastern across
DST: 17:00 UTC in winter (EST), 16:00 UTC in summer (EDT).

Rules (shared by the pre-flight gate, the candle gate's Layer 0, the schedule
reporter and the clipper's wait-before-upload):
  * at most one published upload per ET calendar day;
  * never two published uploads within MIN_GAP_HOURS (20h) of each other;
  * a scheduled run proceeds only when it starts inside the run window
    [slot - SLOT_EARLIEST_LEAD_MINUTES, slot - SLOT_LATEST_LEAD_MINUTES];
  * the clipper renders first, then waits until the slot, and publishes only
    while now <= slot + SLOT_TOLERANCE_MINUTES.

The workflow cron is a fixed half-hourly '7,37 * * * *' plus EXTRA_CRON (odd minutes in the
2-3 hours before the slot under both EST and EDT, because GitHub drops scheduled runs);
nothing here rewrites it. A slot run (scheduled, or workflow_dispatch with slot_run=true)
that starts up to SLOT_EARLY_WAIT_MAX_MINUTES before the run window opens (i.e. up to 3h
before the slot) waits in the pre-flight gate for the window instead of skipping.
"""

import json
import math
import os
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Optional, Tuple

from zoneinfo import ZoneInfo

ET = ZoneInfo("America/New_York")
WORKFLOW_CRON = "7,37 * * * *"
# Extra fires 2-3h before the slot: 13:xx UTC (EDT) and 14:xx UTC (EST), never :00/:30.
EXTRA_CRON = "11,23,41,53 13,14 * * *"
MIN_GAP_HOURS = 20.0


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, "") or default)
    except ValueError:
        return default


def _tuned_slot() -> Tuple[int, int]:
    """Best-upload-time (self-tuning) slot. Falls back to fixed 12:00 ET unless confidently locked."""
    # Explicit env override wins.
    raw = (os.environ.get("PUBLISH_SLOT_ET", "") or "").strip()
    if raw:
        try:
            hh, mm = raw.split(":", 1)
            h, m = int(hh), int(mm)
            if 0 <= h < 24 and 0 <= m < 60:
                return h, m
        except ValueError:
            pass
    try:
        from core.upload_tuner import recommended_slot
        h, m = recommended_slot()
        if 0 <= int(h) < 24 and 0 <= int(m) < 60:
            return int(h), int(m)
    except Exception:
        pass
    return 12, 0


def slot_time_et() -> Tuple[int, int]:
    """Slot wall-clock time in ET (self-tuning when confident; default 12:00)."""
    return _tuned_slot()


def tolerance_minutes() -> int:
    return _env_int("SLOT_TOLERANCE_MINUTES", 20)


def earliest_lead_minutes() -> int:
    """How long before the slot a scheduled run may start and still proceed.
    55 lets the :07 run (53 min before the slot) through as well as the :37 run (23 min)."""
    return _env_int("SLOT_EARLIEST_LEAD_MINUTES", 55)


def latest_lead_minutes() -> int:
    """A run starting later than this many minutes before the slot is skipped (too little time to render)."""
    return _env_int("SLOT_LATEST_LEAD_MINUTES", 10)


def early_wait_max_minutes() -> int:
    """How long a slot run that arrives before the run window may wait in the gate for it to open.
    125 = 180 - 55: a run starting up to 3h before the slot waits; earlier ones skip.
    The pre-flight gate job's timeout-minutes (140) must stay above this."""
    return max(_env_int("SLOT_EARLY_WAIT_MAX_MINUTES", 125), 0)


def early_wait_seconds(now: datetime) -> int:
    """
    Seconds an early slot run should wait for today's run window to open.
    0 when the window is already open/closed, or opens more than early_wait_max_minutes away.
    """
    now = _utc(now)
    opens = slot_for(now) - timedelta(minutes=earliest_lead_minutes())
    if now >= opens:
        return 0
    left = (opens - now).total_seconds()
    if left > early_wait_max_minutes() * 60:
        return 0
    return int(math.ceil(left))


def _utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def et_date(dt: datetime) -> date:
    return _utc(dt).astimezone(ET).date()


def slot_on(day: date) -> datetime:
    """The slot on an ET calendar day, as an aware UTC datetime."""
    h, m = slot_time_et()
    return datetime(day.year, day.month, day.day, h, m, tzinfo=ET).astimezone(timezone.utc)


def slot_for(now: datetime) -> datetime:
    """The slot on now's ET calendar day."""
    return slot_on(et_date(now))


def spacing_ok(last_published_at: Optional[datetime], at: datetime, min_gap_hours: float = MIN_GAP_HOURS) -> Tuple[bool, str]:
    """One published upload per ET day, and never two within min_gap_hours."""
    if last_published_at is None:
        return True, "no prior published upload"
    last = _utc(last_published_at)
    at = _utc(at)
    gap_h = (at - last).total_seconds() / 3600.0
    if et_date(last) >= et_date(at):
        return False, (
            f"already published on ET day {et_date(last).isoformat()} "
            f"({last.astimezone(ET):%H:%M %Z}); one upload per ET day"
        )
    if gap_h < min_gap_hours:
        return False, f"only {gap_h:.1f}h since the last upload at publish time (< {min_gap_hours:.0f}h minimum)"
    return True, f"{gap_h:.1f}h since the last upload, previous ET day {et_date(last).isoformat()}"


def next_eligible_slot(now: datetime, last_published_at: Optional[datetime], min_gap_hours: float = MIN_GAP_HOURS) -> datetime:
    """First slot whose publish window is still reachable from now and that satisfies the spacing rule."""
    now = _utc(now)
    day = et_date(now)
    slot = slot_on(day)
    if now > slot - timedelta(minutes=latest_lead_minutes()):
        day = day + timedelta(days=1)
    for i in range(0, 5):
        cand = slot_on(day + timedelta(days=i))
        if spacing_ok(last_published_at, cand, min_gap_hours)[0]:
            return cand
    return slot_on(day + timedelta(days=5))


def plan(now: datetime, last_published_at: Optional[datetime], min_gap_hours: float = MIN_GAP_HOURS) -> Dict[str, Any]:
    """
    Decides whether a scheduled run starting at `now` should render for today's slot.
    Spacing is judged at the planned publish time (the slot, or now if already past it).
    """
    now = _utc(now)
    slot = slot_for(now)
    opens = slot - timedelta(minutes=earliest_lead_minutes())
    closes = slot - timedelta(minutes=latest_lead_minutes())
    publish_at = max(now, slot)
    in_window = opens <= now <= closes
    ok, why = spacing_ok(last_published_at, publish_at, min_gap_hours)
    slot_et = slot.astimezone(ET)

    if in_window and ok:
        return {
            "proceed": True,
            "slot_at": slot,
            "due_at": slot,
            "remaining_seconds": 0,
            "reason": (
                f"✅ Slot run: today's slot is {slot_et:%Y-%m-%d %H:%M %Z} ({slot:%H:%M} UTC), "
                f"{(slot - now).total_seconds() / 60:.0f} min away; {why}. Render now, publish at the slot."
            ),
        }

    nxt = next_eligible_slot(now, last_published_at, min_gap_hours)
    run_opens = nxt - timedelta(minutes=earliest_lead_minutes())
    if in_window:
        reason = f"🛑 Inside today's run window but {why}."
    elif now < opens:
        reason = f"⏳ Not yet: today's run window opens {opens.astimezone(ET):%H:%M %Z}."
    else:
        reason = f"⏳ Today's run window closed at {closes.astimezone(ET):%H:%M %Z}."
    reason += f" Next slot {nxt.astimezone(ET):%Y-%m-%d %H:%M %Z} ({nxt:%Y-%m-%d %H:%M} UTC)."
    return {
        "proceed": False,
        "slot_at": slot,
        "due_at": nxt,
        "remaining_seconds": max(int((run_opens - now).total_seconds()), 0),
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
    """True when upload_history.json already holds a published Short for today's ET date."""
    try:
        last = last_published_from_history(history_path)
    except Exception:
        return False
    if last is None:
        return False
    return et_date(last) == et_date(now or datetime.now(timezone.utc))


def wait_for_slot(
    history_path,
    now_fn: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
    sleep_fn: Callable[[float], None] = time.sleep,
) -> Tuple[bool, str]:
    """
    Called after the render, right before the upload step. Sleeps until today's slot,
    then re-checks the spacing rule against fresh history. Returns (publish?, reason).
    A render that finishes after slot + tolerance is not published.
    """
    now = _utc(now_fn())
    slot = slot_for(now)
    # A render finishing just after midnight ET belongs to no slot today: next one is far away.
    tol = timedelta(minutes=tolerance_minutes())
    if now > slot + tol:
        return False, (
            f"render finished {now.astimezone(ET):%H:%M %Z}, after the publish window "
            f"{slot.astimezone(ET):%H:%M %Z} ±{tolerance_minutes()} min closed"
        )
    if now < slot - timedelta(minutes=earliest_lead_minutes() + 60):
        return False, f"render finished {now.astimezone(ET):%H:%M %Z}, too early for today's slot"
    while now < slot:
        left = (slot - now).total_seconds()
        print(f"⏰ Rendered. Waiting {left / 60:.1f} min for the {slot.astimezone(ET):%H:%M %Z} slot ({slot:%H:%M} UTC)...", flush=True)
        sleep_fn(min(left, 300.0))
        now = _utc(now_fn())
    if now > slot + tol:
        return False, f"woke at {now.astimezone(ET):%H:%M %Z}, after the publish window closed"
    try:
        last = last_published_from_history(history_path)
    except Exception as exc:
        return False, f"could not re-read upload history before publishing ({exc})"
    ok, why = spacing_ok(last, now)
    if not ok:
        return False, why
    return True, f"publishing at {now.astimezone(ET):%H:%M %Z} (slot {slot.astimezone(ET):%H:%M %Z}); {why}"


def render_deadline_seconds(now: Optional[datetime] = None) -> Optional[float]:
    """Seconds left for the candidate search so a render can still publish by slot + tolerance."""
    now = _utc(now or datetime.now(timezone.utc))
    slot = slot_for(now)
    margin = _env_int("SLOT_RENDER_MARGIN_MINUTES", 10)
    end = slot + timedelta(minutes=tolerance_minutes() - margin)
    return (end - now).total_seconds()
