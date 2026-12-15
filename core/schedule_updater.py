#!/usr/bin/env python3
"""
Daily Slot Schedule Reporter & Workflow Cron Keeper.

Shorts publish at a fixed slot, 10:30 PM Asia/Kolkata (17:00 UTC every day;
IST has no DST). This reports the next eligible slot from upload_history.json
(one upload per IST day, never two within 20h). The workflow crons fire at
22:20/22:27 IST plus catch-up fires at 22:37/23:07/23:37 IST; the pre-flight
gate lets through the first run at/after the render release or within the 12h
late grace, and its exact_due_timer job relaunches a run at the release, so
the cron never needs rewriting or drifts.
"""
import argparse
import json
import os
import re
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Optional

try:
    from core.preflight_gate import _last_valid_upload, _parse_timestamp
    from core import publish_slot
except ImportError:
    from preflight_gate import _last_valid_upload, _parse_timestamp
    import publish_slot

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_HISTORY = ROOT / "upload_history.json"
DEFAULT_WORKFLOW = ROOT / ".github" / "workflows" / "daily_walkthrough_short.yml"
FALLBACK_HOURLY_CRON = publish_slot.WORKFLOW_CRON  # fixed half-hourly gate check


def calculate_next_schedule(
    history_path: Path = DEFAULT_HISTORY,
    min_spacing_hours: float = publish_slot.MIN_GAP_HOURS,
    buffer_minutes: int = 0,
    now: Optional[datetime] = None,
) -> Dict[str, Any]:
    """
    Computes the next eligible daily slot (10:30 PM IST) as UTC, plus the fixed workflow cron.
    `cron` is always the evening check-up cluster; `slot_cron_utc` is that slot's UTC
    minute/hour for reference only (always 17:00 UTC; IST has no DST).
    buffer_minutes is kept for call compatibility and ignored: the slot is fixed.
    """
    now = now or datetime.now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)

    try:
        records = json.loads(Path(history_path).read_text(encoding="utf-8")) if Path(history_path).exists() else []
    except Exception:
        records = []

    rec, raw_ts = _last_valid_upload(records)
    published_at = None
    has_prior = rec is not None and bool(raw_ts)
    if has_prior:
        try:
            published_at = _parse_timestamp(raw_ts)
        except Exception:
            published_at = None

    due_at = publish_slot.next_eligible_slot(now, published_at, min_spacing_hours)
    # Upload is due once the run window before this slot opens.
    run_opens = due_at - timedelta(minutes=publish_slot.earliest_lead_minutes())
    remaining_seconds = max(int(round((run_opens - now).total_seconds())), 0)
    due_ist = due_at.astimezone(publish_slot.IST)

    out = {
        "has_prior_upload": has_prior,
        "due_at": due_at.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "due_at_ist": due_ist.strftime("%Y-%m-%d %H:%M %Z"),
        "due_at_et": due_ist.strftime("%Y-%m-%d %H:%M %Z"),  # legacy alias
        "remaining_seconds": remaining_seconds,
        "is_due": now >= run_opens,
        "cron": FALLBACK_HOURLY_CRON,
        "slot_cron_utc": f"{due_at.minute} {due_at.hour} * * *",
        "reason": (
            f"Next upload slot {due_ist:%Y-%m-%d %H:%M %Z} = {due_at:%Y-%m-%d %H:%M UTC}; "
            f"checked by the fixed crons '{publish_slot.BACKSTOP_CRON}', "
            f"'{publish_slot.WORKFLOW_CRON}' plus the exact-due timer."
        ),
    }
    if published_at is not None:
        out["last_upload_at"] = published_at.isoformat()
    elif has_prior:
        out["reason"] = "Unparseable last-upload timestamp; " + out["reason"]
    return out


def update_workflow_cron(workflow_path: Path = DEFAULT_WORKFLOW, cron_expr: str = FALLBACK_HOURLY_CRON) -> bool:
    """
    Updates the `- cron: '...'` trigger inside daily_walkthrough_short.yml in-place.
    Returns True if file contents changed, False otherwise.
    """
    path = Path(workflow_path)
    if not path.is_file():
        return False

    original = path.read_text(encoding="utf-8")
    pattern = re.compile(r"(on:\s*\n\s*schedule:\s*\n(?:[ \t]*#.*\n)*[ \t]*-\s*cron:\s*)'[^']*'")
    if not pattern.search(original):
        return False

    updated = pattern.sub(rf"\g<1>'{cron_expr}'", original, count=1)
    if updated == original:
        return False

    path.write_text(updated, encoding="utf-8")
    return True


def main() -> int:
    parser = argparse.ArgumentParser(description="Calculate exact next upload cron from upload_history.json")
    parser.add_argument("--history", default=str(DEFAULT_HISTORY), help="Path to upload_history.json")
    parser.add_argument("--workflow", default=str(DEFAULT_WORKFLOW), help="Path to workflow YAML")
    parser.add_argument("--apply", action="store_true", help="Write calculated cron back to workflow YAML")
    args = parser.parse_args()

    info = calculate_next_schedule(history_path=Path(args.history))
    print(f"📅 {info['reason']}")

    changed = False
    if args.apply:
        changed = update_workflow_cron(Path(args.workflow), info["cron"])
        status = f"updated workflow cron to '{info['cron']}'" if changed else f"workflow cron already '{info['cron']}'"
        print(f"📝 {status}")

    gh_out = os.environ.get("GITHUB_OUTPUT")
    if gh_out:
        with open(gh_out, "a", encoding="utf-8") as f:
            f.write(f"cron={info['cron']}\n")
            f.write(f"due_at={info.get('due_at') or ''}\n")
            f.write(f"changed={'true' if changed else 'false'}\n")

    return 0


if __name__ == "__main__":
    sys.exit(main())
