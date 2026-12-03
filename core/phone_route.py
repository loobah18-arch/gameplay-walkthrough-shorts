#!/usr/bin/env python3
"""
Phone exit-node presence check (Tailscale).

Before the clipper downloads through the phone, the exit node must be online:
routing to an offline exit node black-holes all traffic. When it is offline we
poll `tailscale status --json` for up to PHONE_WAIT_MINUTES (default 10) once per
job, then fall back to the cookies + PO token path.

CLI (used by the workflow):
  python3 core/phone_route.py resolve [NODE]   -> prints "<node> <online|offline>" or nothing
"""

import json
import os
import subprocess
import sys
import time
from typing import Any, Callable, Dict, Optional


def tailscale_status() -> Optional[Dict[str, Any]]:
    try:
        res = subprocess.run(["tailscale", "status", "--json"], capture_output=True, text=True, timeout=20)
        if res.returncode != 0 or not res.stdout.strip():
            return None
        return json.loads(res.stdout)
    except Exception:
        return None


def _matches(peer: Dict[str, Any], node: str) -> bool:
    n = node.strip().lower().rstrip(".")
    if not n:
        return False
    ips = [str(ip).lower() for ip in (peer.get("TailscaleIPs") or [])]
    host = str(peer.get("HostName") or "").lower()
    dns = str(peer.get("DNSName") or "").lower().rstrip(".")
    return n in ips or n == host or n == dns or (bool(dns) and dns.split(".")[0] == n)


def find_peer(status: Optional[Dict[str, Any]], node: str) -> Optional[Dict[str, Any]]:
    for peer in ((status or {}).get("Peer") or {}).values():
        if isinstance(peer, dict) and _matches(peer, node):
            return peer
    return None


def is_online(status: Optional[Dict[str, Any]], node: str) -> bool:
    peer = find_peer(status, node)
    return bool(peer and peer.get("Online"))


def resolve_exit_node(status: Optional[Dict[str, Any]], preferred: str = "") -> Optional[str]:
    """The configured node, else an online exit node, else any (offline) exit-node peer."""
    if preferred.strip():
        return preferred.strip()
    peers = [p for p in ((status or {}).get("Peer") or {}).values() if isinstance(p, dict) and p.get("ExitNodeOption")]
    peers.sort(key=lambda p: not p.get("Online"))
    for p in peers:
        ips = p.get("TailscaleIPs") or []
        if ips:
            return str(ips[0])
    return None


def wait_until_online(
    node: str,
    max_wait_seconds: float,
    status_fn: Optional[Callable[[], Optional[Dict[str, Any]]]] = None,
    sleep_fn: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
    poll_seconds: float = 20.0,
) -> bool:
    """Polls until the node is online or max_wait_seconds passes. True when online."""
    status_fn = status_fn or (lambda: tailscale_status())
    start = clock()
    announced = False
    while True:
        if is_online(status_fn(), node):
            if announced:
                print(f"📱 Phone exit node {node} is online after {(clock() - start) / 60:.1f} min.", flush=True)
            return True
        left = max_wait_seconds - (clock() - start)
        if left <= 0:
            return False
        if not announced:
            print(f"📱 Phone exit node {node} is offline; waiting up to {max_wait_seconds / 60:.0f} min for it...", flush=True)
            announced = True
        sleep_fn(min(poll_seconds, left))


def wait_budget_seconds() -> float:
    try:
        return max(float(os.environ.get("PHONE_WAIT_MINUTES", "10") or 10), 0.0) * 60.0
    except ValueError:
        return 600.0


def main(argv) -> int:
    if len(argv) >= 2 and argv[1] == "resolve":
        status = tailscale_status()
        node = resolve_exit_node(status, argv[2] if len(argv) > 2 else os.environ.get("TS_EXIT_NODE", ""))
        if node:
            print(f"{node} {'online' if is_online(status, node) else 'offline'}")
        return 0
    print(__doc__)
    return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv))
