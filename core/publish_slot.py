#!/usr/bin/env python3
"""
Fixed daily publish slot: 10:30 PM Asia/Kolkata (IST), every day of the year.

IST has no daylight-saving changes, so the slot is always 17:00 UTC.
The scheduled run starts at 10:20 PM IST (10 minutes before the slot) and
the clipper holds the upload until 10:30 PM IST.

Catch-up (owner-approved 2026-12-13): GitHub frequently delivers scheduled
runs hours late or drops them. If a scheduled run arrives after 10:30 PM IST
but before IST midnight, and no video has been published on that IST day yet,
it proceeds and uploads as soon as the render is ready. A render that crosses
IST midnight may still publish up to 20 minutes past midnight.

Rules (shared by the pre-flight gate, the candle gate's Layer 0, the schedule
reporter and the clipper's wait-before-upload):
  * at most one published upload per IST calendar day;
  * never two published uploads within MIN_GAP_HOURS (20h) of each other;
  * a scheduled run proceeds only when it starts inside the run window
    [slot - earliest_lead, slot + catchup] (22:20 IST to IST midnight);
  * the clipper renders first, then waits until the slot before uploading
    (catch-up renders publish immediately, up to slot + catchup + tolerance).

Workflow crons (UTC): primary fires at 16:50/16:57 (22:20/22:27 IST), then
catch-up fires at 17:07/17:37 and 18:07 (22:37/23:07/23:37 IST). Starter
fires at 02:57/08:57/14:57 UTC (08:27/14:27/20:27 IST) exist because GitHub
sometimes drops scheduled runs for days (observed Dec 12-14, 2026: no evening
run arrived at all): a slot run that arrives before the window waits in the
pre-flight gate for up to SLOT_EARLY_WAIT_MAX_MINUTES, then dispatches its own
successor (workflow_dispatch, slot_run=true) and exits, chaining forward
until a run lands in the window and proceeds.
"""

import json
import math
import os
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Optional, Tuple

from zoneinfo import ZoneInfo

IST = ZoneInfo("Asia/Kolkata")
ET = IST  # legacy alias (the slot used to be noon America/New_York)
WORKFLOW_CRON = "50,57 16 * * *"  # 22:20 / 22:27 IST primary fires
CATCHUP_CRON = "7,37 17 * * *"  # 22:37 / 23:07 IST catch-up fires
LAST_CATCHUP_CRON = "7 18 * * *"  # 23:37 IST final catch-up fire
STARTER_CRON = "57 2,8,14 * * *"  # 08:27 / 14:27 / 20:27 IST chain starters
EXTRA_CRON = CATCHUP_CRON  # legacy alias
ALL_CRONS = (WORKFLOW_CRON, CATCHUP_CRON, LAST_CATCHUP_CRON, STARTER_CRON)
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


def tolerance_minutes() -> int:
    """Grace after the catch-up start deadline for a render to finish."""
    return _env_int("SLOT_TOLERANCE_MINUTES", 20)


def earliest_lead_minutes() -> int:
    """How long before the slot a scheduled run may start (10:20 PM IST)."""
    return _env_int("SLOT_EARLIEST_LEAD_MINUTES", 10)


def catchup_start_minutes() -> int:
    """A scheduled run may still start this long after the slot (till IST midnight)."""
    return _env_int("SLOT_CATCHUP_MINUTES", 90)


def publish_late_minutes() -> int:
    """Latest publish time relative to the slot: catch-up start + tolerance."""
    return catchup_start_minutes() + tolerance_minutes()


def early_wait_max_minutes() -> int:
    """One wait chunk: how long an early slot run sleeps in the gate before
    either the window opens or it chains a successor run. The pre-flight gate
    job's timeout-minutes (330) must stay comfortably above this."""
    return max(_env_int("SLOT_EARLY_WAIT_MAX_MINUTES", 240), 0)


def early_wait_seconds(now: datetime) -> int:
    """
    Seconds an early slot run sleeps in the gate on this chunk: until the run
    window opens, capped at one chunk (early_wait_max_minutes). 0 when the
    window is already open.
    """
    now = _utc(now)
    opens = slot_for(now) - timedelta(minutes=earliest_lead_minutes())
    if now >= opens:
        return 0
    left = (opens - now).total_seconds()
    return int(math.ceil(min(left, early_wait_max_minutes() * 60)))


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
    """First slot whose start/catch-up window is still reachable and spacing allows."""
    now = _utc(now)
    day = ist_date(now)
    if now > slot_on(day) + timedelta(minutes=catchup_start_minutes()):
        day = day + timedelta(days=1)
    for i in range(0, 5):
        cand = slot_on(day + timedelta(days=i))
        ok, _ = spacing_ok(last_published_at, max(now, cand), min_gap_hours)
        if ok:
            return cand
    return slot_on(day + timedelta(days=5))


def plan(now: datetime, last_published_at: Optional[datetime], min_gap_hours: float = MIN_GAP_HOURS) -> Dict[str, Any]:
    """
    Decides whether a scheduled run starting at `now` should render for today's slot.
    Normal window: [22:20, 22:30] IST. Catch-up: after the slot until IST midnight.
    Spacing is judged at the planned publish time (the slot, or now if catch-up).
    """
    now = _utc(now)
    slot = slot_for(now)
    opens = slot - timedelta(minutes=earliest_lead_minutes())
    closes = slot + timedelta(minutes=catchup_start_minutes())
    publish_at = max(now, slot)
    in_window = opens <= now <= closes
    ok, why = spacing_ok(last_published_at, publish_at, min_gap_hours)
    slot_ist = slot.astimezone(IST)

    if in_window and ok:
        if now < slot:
            reason = (
                f"✅ Slot run: today's slot is {slot_ist:%Y-%m-%d %H:%M %Z} ({slot:%H:%M} UTC), "
                f"{(slot - now).total_seconds() / 60:.0f} min away; {why}. Render now, publish at the slot."
            )
        else:
            reason = (
                f"✅ Late catch-up run: today's {slot_ist:%H:%M %Z} slot already passed "
                f"and nothing is published on this IST day yet; {why}. Render now, publish as soon as ready."
            )
        return {
            "proceed": True,
            "slot_at": slot,
            "due_at": slot,
            "remaining_seconds": 0,
            "reason": reason,
        }

    nxt = next_eligible_slot(now, last_published_at, min_gap_hours)
    run_opens = nxt - timedelta(minutes=earliest_lead_minutes())
    if in_window:
        reason = f"🛑 Inside today's run window but {why}."
    elif now < opens:
        reason = f"⏳ Not yet: today's run window opens {opens.astimezone(IST):%H:%M %Z}."
    else:
        reason = f"⏳ Today's run window closed at {closes.astimezone(IST):%H:%M %Z}."
    reason += f" Next slot {nxt.astimezone(IST):%Y-%m-%d %H:%M %Z} ({nxt:%Y-%m-%d %H:%M} UTC)."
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
    Called after the render, right before the upload step. Sleeps until today's
    22:30 IST slot, then re-checks spacing against fresh history. Catch-up
    renders (finished after the slot, up to slot+catchup+tolerance) publish
    immediately instead of being refused.
    """
    now = _utc(now_fn())
    slot = slot_for(now)
    late = timedelta(minutes=publish_late_minutes())
    # A render finishing just after IST midnight belongs to yesterday's slot.
    if now < slot - timedelta(minutes=earliest_lead_minutes() + 60):
        prev = slot - timedelta(days=1)
        if now <= prev + late:
            slot = prev
        else:
            return False, f"render finished {now.astimezone(IST):%H:%M %Z}, too early for today's slot"
    if now > slot + late:
        return False, (
            f"render finished {now.astimezone(IST):%H:%M %Z}, after the publish window "
            f"for the {slot.astimezone(IST):%H:%M %Z} slot closed"
        )
    while now < slot:
        left = (slot - now).total_seconds()
        print(f"⏰ Rendered. Waiting {left / 60:.1f} min for the {slot.astimezone(IST):%H:%M %Z} slot ({slot:%H:%M} UTC)...", flush=True)
        sleep_fn(min(left, 300.0))
        now = _utc(now_fn())
    if now > slot + late:
        return False, f"woke at {now.astimezone(IST):%H:%M %Z}, after the publish window closed"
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
    slot = slot_for(now)
    margin = _env_int("SLOT_RENDER_MARGIN_MINUTES", 10)
    end = slot + timedelta(minutes=publish_late_minutes() - margin)
    return (end - now).total_seconds()
