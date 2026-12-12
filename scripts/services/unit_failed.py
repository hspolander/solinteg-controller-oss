#!/usr/bin/env python3
"""
Push one ntfy alert when a monitoring unit itself fails (exits non-zero or crashes).

Run by deploy/solinteg-unit-failed@.service, which the healthcheck and watchdog units name in
OnFailure=. Without it a healthcheck.py or watchdog.py that fails on every run stops all
alerting and nothing says so: the healthchecks.io ping runs on its own
timer and keeps succeeding.

Both monitored units run every 2-5 min, so a standing failure would fire every run. One push per
unit per UNIT_FAILED_COOLDOWN_S (default 4 h) is kept in a small state file.

Usage: unit_failed.py <unit name>
Environment: UNIT_FAILED_STATE_PATH (default /opt/solinteg/unit-failed-state.json),
             UNIT_FAILED_COOLDOWN_S (default 14400), plus notify.py's NTFY_* settings.
"""
import os
import sys
from datetime import datetime, timezone

import common
import notify  # sibling module (scripts/services/) — script dir is sys.path[0]

STATE_PATH = os.environ.get("UNIT_FAILED_STATE_PATH", "/opt/solinteg/unit-failed-state.json")
COOLDOWN_S = int(os.environ.get("UNIT_FAILED_COOLDOWN_S", "14400"))


def should_send(state: dict, unit: str, now: datetime) -> bool:
    last = state.get(unit)
    if not last:
        return True
    try:
        return (now - datetime.fromisoformat(last)).total_seconds() >= COOLDOWN_S
    except (TypeError, ValueError):
        return True  # malformed entry: alert rather than wedge


def main(argv: list[str]) -> int:
    unit = argv[1] if len(argv) > 1 else "unknown unit"
    now = datetime.now(timezone.utc)
    state = common.read_json(STATE_PATH) or {}
    if not should_send(state, unit, now):
        return 0
    sent = notify.send(
        f"Solinteg: {unit} failed",
        f"{unit} exited with an error. While it keeps failing, whatever it watches is not being "
        f"watched. On the NUC: journalctl -u {unit} -n 50. Repeats at most every "
        f"{COOLDOWN_S // 3600} h while it keeps failing.",
        priority=notify.PRIORITY_HIGH,
    )
    if sent:  # a failed push retries on the next failure instead of sitting out the cooldown
        state[unit] = now.isoformat()
        common.write_json_atomic(STATE_PATH, state)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
