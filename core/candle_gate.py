#!/usr/bin/env python3
"""
Jack Craig "Tested&Proved" Candle Gate & Upload Cadence Engine.
Reference: https://youtu.be/sKejab-4Rmw ("I BLEW UP a Beginner's YouTube Channel in 7 Days")

Implements the 2-layer algorithmic rules governing when to upload the next video:
1. Layer 1 (Early Momentum Gate): If a video reaches >= 2,000 views in its first 24 hours,
   pause uploads to let early traction build. If near threshold (e.g. 1.8k-1.99k), sets a 1-hour timer.
2. Layer 2 (Viral Velocity Gate - 2k-3k views/hr): Once past early window, monitor hourly view candles.
   If hourly views exceed 2,000-3,000 views/hr (calibrated threshold: 2,500 views/hr), upload is blocked
   until views drop below this threshold for at least 24 consecutive hours.
3. The Swipe-Through Rate (STR) Gate: At least 80% of viewers must make it past the first 3 seconds.
4. Average View Duration (AVD) Gate: At least 80% average view retention (>= 48s for 60s Shorts).
"""

import sys
import json
import argparse
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, List, Any, Optional, Tuple

DEFAULT_STATE_FILE = Path(__file__).resolve().parent.parent / "candle_gate_state.json"

# Layer 2 Constants: Viral Velocity Gate (Calibrated to 2-3k views/hour)
VIEW_THRESHOLD_PER_HOUR = 2500  # Midpoint of 2k-3k views/hr velocity window
VIEW_THRESHOLD_MIN = 2000
VIEW_THRESHOLD_MAX = 3000
SUSTAINED_HOURS_REQUIRED = 24
MIN_SWIPE_THROUGH_RATE = 80.0
MIN_AVD_RATIO = 0.80

# Layer 1 Constants: Early Momentum Gate & Near-Threshold Recheck Timer
EARLY_HOURS_WINDOW = 24.0
EARLY_VIEWS_THRESHOLD = 2000
NEAR_THRESHOLD_PERCENT = 0.85  # 85% of threshold (e.g. >= 1,700 views when threshold is 2,000)
NEAR_THRESHOLD_VIEWS = int(EARLY_VIEWS_THRESHOLD * NEAR_THRESHOLD_PERCENT)
TIMER_DELAY_SECONDS = 3600     # 1 hour recheck timer

# Layer 0 Constants: daily-slot spacing guard (one published upload per IST day,
# never two within 20h). The slot itself (10:30 PM Asia/Kolkata) lives in publish_slot.
MIN_UPLOAD_SPACING_HOURS = 20.0

try:
    from core.publish_slot import ist_date as _ist_date
except ImportError:  # script-dir import
    from publish_slot import ist_date as _ist_date


class CandleGate:
    """Evaluates YouTube Shorts hourly candles and multi-layer engagement benchmarks."""

    def __init__(self, state_file: Path = DEFAULT_STATE_FILE):
        self.state_file = state_file

    def evaluate_upload_spacing(
        self,
        elapsed_hours: float,
        min_spacing_hours: float = MIN_UPLOAD_SPACING_HOURS,
        max_inline_wait_hours: float = 0.5,
        last_published_at: Optional[datetime] = None,
        now: Optional[datetime] = None,
    ) -> Dict[str, Any]:
        """
        Layer 0 - Daily-slot spacing gate:
        At most one published upload per Asia/Kolkata calendar day, and never two
        within min_spacing_hours (20h). The IST-day rule is applied when both
        last_published_at and now are given; elapsed_hours alone checks the 20h floor.
        If within max_inline_wait_hours of the 20h mark (and on a new IST day), an inline
        sleep is suggested; the pre-flight gate passes 0 so the runner never sleeps here.
        """
        same_ist_day = bool(
            last_published_at is not None and now is not None
            and _ist_date(last_published_at) >= _ist_date(now)
        )
        can_upload = elapsed_hours >= min_spacing_hours and not same_ist_day
        remaining_hours = max(min_spacing_hours - elapsed_hours, 0.0)
        requires_spacing_sleep = (
            (not can_upload) and not same_ist_day and (0 < remaining_hours <= max_inline_wait_hours)
        )
        spacing_sleep_seconds = int(remaining_hours * 3600.0) + 5 if requires_spacing_sleep else 0

        if same_ist_day:
            decision = "UPLOAD_BLOCKED_SAME_IST_DAY"
            recommendation = (
                f"⏳ Daily Slot Guard: a Short was already published on IST day "
                f"{_ist_date(last_published_at).isoformat()} ({elapsed_hours:.1f}h ago). "
                f"One upload per IST day; next upload at the next daily slot."
            )
        elif not can_upload and not requires_spacing_sleep:
            decision = "UPLOAD_BLOCKED_MIN_SPACING"
            recommendation = (
                f"⏳ Daily Slot Guard: Active video was uploaded {elapsed_hours:.1f}h ago "
                f"(< {min_spacing_hours:.0f}h minimum between uploads). "
                f"Next upload permitted in {remaining_hours:.1f}h."
            )
        elif requires_spacing_sleep:
            decision = "SPACING_WAIT_INLINE"
            recommendation = (
                f"⏱️ Daily Slot Guard: Active video was uploaded {elapsed_hours:.1f}h ago. "
                f"Remaining wait ({remaining_hours * 60:.1f} min) is within inline window ({max_inline_wait_hours * 60:.0f} min). "
                f"Waiting inline for {spacing_sleep_seconds // 60}m before upload."
            )
        else:
            decision = "SPACING_CLEARED"
            recommendation = (
                f"✅ Daily Slot Spacing Cleared: Active video has been up for {elapsed_hours:.1f}h "
                f"(>= {min_spacing_hours:.0f}h, new IST day). Evaluating performance under Layer 1 & Layer 2."
            )

        return {
            "layer": 0,
            "decision": decision,
            "can_upload": can_upload,
            "requires_spacing_sleep": requires_spacing_sleep,
            "spacing_sleep_seconds": spacing_sleep_seconds,
            "elapsed_hours": round(elapsed_hours, 2),
            "min_spacing_hours": min_spacing_hours,
            "remaining_hours": round(remaining_hours, 2),
            "same_ist_day": same_ist_day,
            "same_et_day": same_ist_day,  # legacy alias
            "recommendation": recommendation,
        }

    def evaluate_early_momentum(
        self,
        total_views: int,
        elapsed_hours: float,
        threshold_views: int = EARLY_VIEWS_THRESHOLD,
        window_hours: float = EARLY_HOURS_WINDOW,
        near_threshold_views: int = NEAR_THRESHOLD_VIEWS,
        timer_seconds: int = TIMER_DELAY_SECONDS,
    ) -> Dict[str, Any]:
        """
        Layer 1 - Early Momentum Gate:
        Checks if the video reaches >= 2,000 views within its first 12 hours.
        Also detects if a video is approaching 2k (e.g. 1.9k) before 12 hours,
        triggering an automatic 1-hour timer to re-evaluate before deciding to upload.
        """
        is_early_window = elapsed_hours <= window_hours
        has_early_momentum = is_early_window and total_views >= threshold_views
        is_near_threshold = is_early_window and (near_threshold_views <= total_views < threshold_views)

        if has_early_momentum:
            decision = "UPLOAD_BLOCKED_EARLY_MOMENTUM"
            can_upload = False
            requires_timer = False
            recommendation = (
                f"🚀 Layer 1 Triggered: Early momentum detected! Video has reached {total_views:,} views "
                f"in {elapsed_hours:.1f}h (>= {threshold_views:,} views in {window_hours:.0f}h). "
                f"Pausing upload to let early algorithmic traction perform before moving to Layer 2."
            )
        elif is_near_threshold:
            decision = "RETRY_TIMER_REQUIRED"
            can_upload = False
            requires_timer = True
            remaining_window = max(window_hours - elapsed_hours, 0.0)
            recommendation = (
                f"⏳ Video is at {total_views:,} views in {elapsed_hours:.1f}h (approaching {threshold_views:,} threshold "
                f"with {remaining_window:.1f}h remaining in the {window_hours:.0f}h window). "
                f"Automatically setting a 1-hour timer ({timer_seconds // 60}m) to re-check if it crosses 2k before uploading."
            )
        else:
            decision = "LAYER_1_CLEARED"
            can_upload = True
            requires_timer = False
            if is_early_window:
                recommendation = (
                    f"Video has {total_views:,} views in {elapsed_hours:.1f}h (< {threshold_views:,} threshold). "
                    f"Layer 1 cleared; evaluating under Layer 2."
                )
            else:
                recommendation = (
                    f"Video is past the initial {window_hours:.0f}h window ({elapsed_hours:.1f}h elapsed). "
                    f"Layer 1 passed; evaluating under Layer 2."
                )

        return {
            "layer": 1,
            "decision": decision,
            "can_upload": can_upload,
            "requires_timer": requires_timer,
            "timer_seconds": timer_seconds,
            "total_views": total_views,
            "elapsed_hours": round(elapsed_hours, 2),
            "threshold_views": threshold_views,
            "window_hours": window_hours,
            "is_early_window": is_early_window,
            "has_early_momentum": has_early_momentum,
            "is_near_threshold": is_near_threshold,
            "recommendation": recommendation,
        }

    def evaluate_hourly_candles(
        self,
        hourly_views: List[int],
        threshold: int = VIEW_THRESHOLD_PER_HOUR,
        required_hours: int = SUSTAINED_HOURS_REQUIRED,
    ) -> Dict[str, Any]:
        """
        Evaluates whether the active Short has stabilized below the 5k views/hour threshold.
        """
        if not hourly_views:
            return {
                "decision": "UPLOAD_BLOCKED_NO_DATA",
                "can_upload": False,
                "consecutive_hours_below": 0,
                "current_hourly_rate": 0,
                "peak_hourly_rate": 0,
                "recommendation": "No hourly candle data provided. Wait for initial 24h analytics.",
            }

        peak_rate = max(hourly_views)
        current_rate = hourly_views[-1]

        # Calculate consecutive hours below threshold looking backwards from latest candle
        consecutive_below = 0
        for rate in reversed(hourly_views):
            if rate < threshold:
                consecutive_below += 1
            else:
                break

        # If the video never breached the viral threshold, there is no active push to cool down
        if peak_rate < threshold:
            can_upload = True
            decision = "UPLOAD_CLEARED"
            recommendation = (
                f"Active Short velocity ({current_rate:,} views/hr, peak: {peak_rate:,}/hr) "
                f"is below {threshold:,} views/hr threshold. Cleared to upload next video."
            )
        else:
            can_upload = consecutive_below >= required_hours
            if can_upload:
                decision = "UPLOAD_CLEARED"
                recommendation = (
                    f"Active Short has stabilized below {threshold:,} views/hr for {consecutive_below} consecutive hours. "
                    f"Cleared to upload next video without cannibalizing active push."
                )
            else:
                decision = "UPLOAD_BLOCKED_ACTIVE_PUSH"
                recommendation = (
                    f"Active push in progress! Current rate: {current_rate:,} views/hr (Peak: {peak_rate:,}/hr). "
                    f"Only {consecutive_below}/{required_hours} hours below threshold. "
                    f"DO NOT upload yet — rushing now will flatline algorithm momentum."
                )

        return {
            "decision": decision,
            "can_upload": can_upload,
            "consecutive_hours_below": consecutive_below,
            "required_hours": required_hours,
            "threshold": threshold,
            "current_hourly_rate": current_rate,
            "peak_hourly_rate": peak_rate,
            "total_candles": len(hourly_views),
            "recommendation": recommendation,
        }

    def evaluate_engagement_metrics(
        self,
        swipe_through_rate: float,
        average_view_duration_seconds: float,
        video_duration_seconds: float = 60.0,
    ) -> Dict[str, Any]:
        """
        Scores a Short against Jack Craig's viral benchmarks (80% STR, 80% AVD).
        """
        avd_ratio = average_view_duration_seconds / video_duration_seconds if video_duration_seconds > 0 else 0.0
        avd_percent = avd_ratio * 100.0

        str_pass = swipe_through_rate >= MIN_SWIPE_THROUGH_RATE
        avd_pass = avd_ratio >= MIN_AVD_RATIO
        viral_potential = str_pass and avd_pass

        return {
            "swipe_through_rate": swipe_through_rate,
            "str_pass": str_pass,
            "str_target": MIN_SWIPE_THROUGH_RATE,
            "average_view_duration_seconds": average_view_duration_seconds,
            "video_duration_seconds": video_duration_seconds,
            "avd_percent": round(avd_percent, 1),
            "avd_pass": avd_pass,
            "avd_target_percent": MIN_AVD_RATIO * 100.0,
            "viral_benchmark_met": viral_potential,
            "status": "VIRAL_TIER" if viral_potential else "BELOW_BENCHMARK",
        }

    def save_state(self, state: Dict[str, Any]) -> None:
        self.state_file.parent.mkdir(parents=True, exist_ok=True)
        self.state_file.write_text(json.dumps(state, indent=2), encoding="utf-8")

    def load_state(self) -> Dict[str, Any]:
        if not self.state_file.exists():
            return {}
        try:
            return json.loads(self.state_file.read_text(encoding="utf-8"))
        except Exception:
            return {}

    def evaluate_live_channel(
        self, youtube_client=None, history_path: Path = None, now: Optional[datetime] = None
    ) -> Dict[str, Any]:
        """
        Polls YouTube Data API v3 for the channel's most recent video performance.
        Computes velocity and blocks uploads if an active push is in progress.
        """
        if youtube_client is None:
            return self.load_state()

        try:

            vid_id = None
            title = "Previous Short"
            published_at_str = None

            # First priority: check upload_history.json
            history_file = Path(history_path) if history_path else (Path(__file__).resolve().parent.parent / "upload_history.json")
            if history_file.exists():
                try:
                    records = json.loads(history_file.read_text(encoding="utf-8"))
                    if records and isinstance(records, list):
                        for rec in reversed(records):
                            raw_id = rec.get("video_id") or rec.get("youtube_id")
                            if raw_id and not str(raw_id).startswith("dry_run"):
                                vid_id = raw_id
                                title = rec.get("title", title)
                                published_at_str = rec.get("timestamp")
                                break
                except Exception:
                    pass

            # Second priority: query uploads playlist if vid_id not found in history
            if not vid_id:
                try:
                    channels_response = youtube_client.channels().list(mine=True, part="contentDetails").execute()
                    items = channels_response.get("items", [])
                    if items:
                        uploads_id = items[0]["contentDetails"]["relatedPlaylists"]["uploads"]
                        playlist_items = youtube_client.playlistItems().list(
                            playlistId=uploads_id, part="snippet", maxResults=1
                        ).execute()
                        video_items = playlist_items.get("items", [])
                        if video_items:
                            vid_id = video_items[0]["snippet"]["resourceId"]["videoId"]
                            title = video_items[0]["snippet"]["title"]
                            published_at_str = video_items[0]["snippet"]["publishedAt"]
                except Exception:
                    pass

            if not vid_id:
                return {"can_upload": True, "reason": "No prior uploads found; initial upload cleared"}

            vid_stats = youtube_client.videos().list(id=vid_id, part="statistics,snippet").execute()
            v_items = vid_stats.get("items", [])
            if not v_items:
                return {"can_upload": True, "reason": f"Could not fetch stats for video {vid_id}"}

            snippet = v_items[0].get("snippet", {})
            title = snippet.get("title", title)
            if not published_at_str or "publishedAt" in snippet:
                published_at_str = snippet.get("publishedAt", published_at_str)

            total_views = int(v_items[0]["statistics"].get("viewCount", 0))
            published_at = datetime.fromisoformat(published_at_str.replace("Z", "+00:00"))
            eval_now = now or datetime.now(timezone.utc)
            if eval_now.tzinfo is None:
                eval_now = eval_now.replace(tzinfo=timezone.utc)
            now = eval_now
            elapsed_hours = max((now - published_at).total_seconds() / 3600.0, 0.1)

            # Load previous snapshot from state
            state = self.load_state()
            history_candles = state.get("hourly_candles", [])
            last_snapshot = state.get("last_snapshot", {})

            # Calculate hourly delta
            if last_snapshot.get("video_id") == vid_id and "timestamp" in last_snapshot:
                prev_views = last_snapshot.get("total_views", 0)
                try:
                    prev_time = datetime.fromisoformat(last_snapshot["timestamp"])
                    delta_hours = max((now - prev_time).total_seconds() / 3600.0, 0.1)
                    hourly_velocity = max(int((total_views - prev_views) / delta_hours), 0)
                except Exception:
                    hourly_velocity = int(total_views / elapsed_hours)
            else:
                hourly_velocity = int(total_views / elapsed_hours)

            history_candles.append(hourly_velocity)
            history_candles = history_candles[-48:]

            # Layer 0: daily-slot spacing guard (one per IST day, never within 20h)
            spacing_eval = self.evaluate_upload_spacing(
                elapsed_hours, last_published_at=published_at, now=now
            )

            # Layer 1: Early Momentum Gate (>= 2,000 views within 12 hours)
            layer1_eval = self.evaluate_early_momentum(total_views, elapsed_hours)

            # Layer 2: 2k-3k views/hour sustained velocity candle monitoring
            layer2_eval = self.evaluate_hourly_candles(history_candles)
            if elapsed_hours <= 48 and hourly_velocity >= VIEW_THRESHOLD_PER_HOUR:
                layer2_eval["can_upload"] = False
                layer2_eval["decision"] = "UPLOAD_BLOCKED_ACTIVE_PUSH"
                layer2_eval["recommendation"] = (
                    f"🔥 Active Short '{title}' is performing well ({hourly_velocity:,} views/hr)! "
                    f"Letting it perform on the algorithm before uploading another."
                )

            requires_timer = layer1_eval.get("requires_timer", False)
            timer_seconds = layer1_eval.get("timer_seconds", 3600)

            # Precedence:
            # 1. Layer 0: daily-slot spacing guard (one per IST day, >= 20h apart)
            # 2. Layer 1: Early momentum gate (>=2k in 24h or 1h timer)
            # 3. Layer 2: Viral velocity gate (>=2.5k views/hr)
            requires_spacing_sleep = spacing_eval.get("requires_spacing_sleep", False)
            spacing_sleep_seconds = spacing_eval.get("spacing_sleep_seconds", 0)

            if not spacing_eval["can_upload"]:
                final_decision = spacing_eval["decision"]
                can_upload = False
                final_recommendation = spacing_eval["recommendation"]
                active_layer = "Layer 0 (Daily Slot Spacing: Inline Wait)" if requires_spacing_sleep else "Layer 0 (Daily Slot Spacing Guard)"
            elif not layer1_eval["can_upload"]:
                final_decision = layer1_eval["decision"]
                can_upload = False
                final_recommendation = layer1_eval["recommendation"]
                active_layer = "Layer 1 (Early Momentum: 1-Hour Timer)" if requires_timer else "Layer 1 (Early Momentum Gate: >=2k views in 24h)"
            elif not layer2_eval["can_upload"]:
                final_decision = layer2_eval["decision"]
                can_upload = False
                final_recommendation = layer2_eval["recommendation"]
                active_layer = f"Layer 2 (Viral Velocity Gate: >={VIEW_THRESHOLD_PER_HOUR:,} views/hr)"
            else:
                final_decision = "UPLOAD_CLEARED"
                can_upload = True
                final_recommendation = layer2_eval["recommendation"]
                active_layer = "All Layers Cleared"

            candle_eval = {
                "decision": final_decision,
                "can_upload": can_upload,
                "requires_timer": requires_timer,
                "timer_seconds": timer_seconds,
                "requires_spacing_sleep": requires_spacing_sleep,
                "spacing_sleep_seconds": spacing_sleep_seconds,
                "active_layer": active_layer,
                "recommendation": final_recommendation,
                "layer0": spacing_eval,
                "layer1": layer1_eval,
                "layer2": layer2_eval,
            }

            updated_state = {
                "candle_evaluation": candle_eval,
                "hourly_candles": history_candles,
                "last_snapshot": {
                    "video_id": vid_id,
                    "title": title,
                    "total_views": total_views,
                    "timestamp": now.isoformat(),
                    "hourly_velocity": hourly_velocity,
                    "elapsed_hours": round(elapsed_hours, 2),
                }
            }
            self.save_state(updated_state)
            return updated_state

        except Exception as e:
            return {"can_upload": True, "reason": f"Live query fallback ({e}); clearance granted"}


def main():
    """Prints current persisted CandleGate state."""
    parser = argparse.ArgumentParser(description="Candle Gate & Upload Cadence Status")
    parser.add_argument("--str", type=float, default=82.0, help="Swipe through rate percentage")
    parser.add_argument("--avd", type=float, default=52.0, help="Average view duration in seconds")
    parser.add_argument("--duration", type=float, default=60.0, help="Video duration in seconds")
    args = parser.parse_args()

    gate = CandleGate()
    saved = gate.load_state()
    if saved:
        print(json.dumps(saved, indent=2))
    else:
        metrics = gate.evaluate_engagement_metrics(args.str, args.avd, args.duration)
        print(json.dumps({"engagement_metrics": metrics}, indent=2))


if __name__ == "__main__":
    main()
