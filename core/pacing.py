#!/usr/bin/env python3
"""
Request pacing and backoff for YouTube calls.

GitHub-hosted runners share datacenter IPs that YouTube scores as automated. A burst
of searches and download probes is what turns a slow day into a hard bot wall, so
every request is spaced out slightly and a block triggers an exponential cooldown
instead of an immediate retry from the same address.

Everything is configurable and safe to disable:
  YT_REQUEST_DELAY_MIN   seconds, default 2
  YT_REQUEST_DELAY_MAX   seconds, default 6 (0 disables pacing)
  YT_BLOCK_BACKOFF_SECONDS  first cooldown after a block, default 30
  YT_BLOCK_BACKOFF_CAP_SECONDS  cooldown ceiling, default 300
"""

import os
import random
import time
from typing import Callable

DEFAULT_DELAY_MIN = 2.0
DEFAULT_DELAY_MAX = 6.0
DEFAULT_BACKOFF_BASE = 30.0
DEFAULT_BACKOFF_CAP = 300.0


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name, "") or default)
    except ValueError:
        return default


def delay_bounds() -> tuple:
    """(min, max) delay in seconds, clamped so min never exceeds max."""
    lo = max(_env_float("YT_REQUEST_DELAY_MIN", DEFAULT_DELAY_MIN), 0.0)
    hi = max(_env_float("YT_REQUEST_DELAY_MAX", DEFAULT_DELAY_MAX), lo)
    return lo, hi


def request_delay_seconds(rng: Callable[[float, float], float] = random.uniform) -> float:
    """Random delay between requests; 0 when pacing is disabled."""
    lo, hi = delay_bounds()
    if hi <= 0:
        return 0.0
    return rng(lo, hi)


def backoff_seconds(consecutive_blocks: int, base: float = None, cap: float = None) -> float:
    """Exponential cooldown after N blocks in a row (30s, 60s, 120s... capped)."""
    n = max(int(consecutive_blocks), 0)
    base = _env_float("YT_BLOCK_BACKOFF_SECONDS", DEFAULT_BACKOFF_BASE) if base is None else base
    cap = _env_float("YT_BLOCK_BACKOFF_CAP_SECONDS", DEFAULT_BACKOFF_CAP) if cap is None else cap
    if n <= 0 or base <= 0 or cap <= 0:
        return 0.0
    return min(base * (2 ** (n - 1)), cap)


def pause(
    reason: str = "",
    sleep_fn: Callable[[float], None] = time.sleep,
    log: Callable[[str], None] = print,
    rng: Callable[[float, float], float] = random.uniform,
) -> float:
    """Sleeps a short random interval so consecutive requests look human."""
    secs = request_delay_seconds(rng)
    if secs > 0:
        if reason:
            log(f"⏸️ Pacing {secs:.1f}s {reason} so YouTube does not see a burst...")
        sleep_fn(secs)
    return secs


def backoff(
    consecutive_blocks: int,
    sleep_fn: Callable[[float], None] = time.sleep,
    log: Callable[[str], None] = print,
) -> float:
    """Sleeps an exponential cooldown after a YouTube block; returns the seconds slept."""
    secs = backoff_seconds(consecutive_blocks)
    if secs > 0:
        log(f"🧊 Cooling down {secs:.0f}s after {consecutive_blocks} YouTube block(s)...")
        sleep_fn(secs)
    return secs
