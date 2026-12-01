#!/usr/bin/env python3
"""Desktop alerts for quota limits with warning/critical levels that re-arm.

State is tracked per bucket (``agent|group|bucket``) as one of ``ok``,
``warning`` or ``critical`` (percent *left*, whichever way the UI displays it):

* Crossing into a worse level fires one notification; staying there does not.
* Dropping back to ``ok`` (a reset or top-up) re-arms the bucket, optionally
  announcing the recovery, so the next drop alerts again.
* Easing from ``critical`` to ``warning`` stays quiet but keeps the bucket armed
  for another escalation.
* Alerts for the same agent found in one pass are merged into one notification.
"""

from __future__ import annotations

import fcntl
import html
import json
import math
import shutil
import subprocess
import time
from pathlib import Path
from typing import Any, Callable

try:
    from scripts.scanner_common import atomic_write_json, ensure_private_dir, is_placeholder_group
except ImportError:
    from scanner_common import atomic_write_json, ensure_private_dir, is_placeholder_group

STATE_FILE = "quota_alert_state.json"
LOCK_FILE = "quota_alert.lock"
LEVELS = {"ok": 0, "warning": 1, "critical": 2}
VALID_URGENCIES = {"low", "normal", "critical"}
HYSTERESIS_PCT = 2.0
STALE_ENTRY_S = 30 * 24 * 3600
AGENT_NAMES = {"claude": "Claude Code", "antigravity": "Google Antigravity", "codex": "OpenAI Codex"}

Notifier = Callable[[str, str, str], None]


def level_for(left_pct: float, warn_pct: float, crit_pct: float, current: str = "ok") -> str:
    """Level for ``left_pct``; recovery needs a 2-point margin to avoid flapping."""
    if not math.isfinite(left_pct):
        return current if current in LEVELS else "ok"
    if crit_pct > warn_pct:
        crit_pct = warn_pct
    if left_pct <= crit_pct:
        return "critical"
    if current == "critical" and left_pct <= crit_pct + HYSTERESIS_PCT:
        return "critical"
    if left_pct <= warn_pct:
        return "warning"
    if current != "ok" and left_pct <= warn_pct + HYSTERESIS_PCT:
        return "warning"
    return "ok"


def _prior_level(entry: Any) -> str:
    """Persisted level for a bucket; corrupt or unknown values count as ``ok``.

    ``ok`` means a bucket that is really low alerts again once, which is safer
    than silently skipping it.
    """
    level = entry.get("level") if isinstance(entry, dict) else None
    return level if isinstance(level, str) and level in LEVELS else "ok"


def bucket_left_pct(bucket: dict[str, Any]) -> float | None:
    if not isinstance(bucket, dict) or bucket.get("placeholder") is True:
        return None
    try:
        pct = bucket.get("remainingPercent")
        if pct is None and bucket.get("remainingFraction") is not None:
            pct = float(bucket["remainingFraction"]) * 100.0
        if pct is None and bucket.get("usedPercent") is not None:
            pct = 100.0 - float(bucket["usedPercent"])
        if pct is None or isinstance(pct, bool):
            return None
        val = float(pct)
        if not math.isfinite(val):
            return None
        return min(100.0, max(0.0, val))
    except (TypeError, ValueError):
        return None


def send_notification(urgency: str, headline: str, details: str) -> None:
    """Deliver via Omarchy's notifier, falling back to notify-send."""
    safe_urgency = urgency if urgency in VALID_URGENCIES else "normal"
    safe_headline = str(headline or "").strip()
    # Escape Pango markup characters in notification body for dunst/mako/swaync safety
    safe_details = html.escape(str(details or "").strip(), quote=False)
    candidates = []
    if shutil.which("omarchy-notification-send"):
        candidates.append([
            "omarchy-notification-send", "--app-name", "agent-hub",
            "-u", safe_urgency, "-g", "󰚩", "--", safe_headline, safe_details,
        ])
    if shutil.which("notify-send"):
        candidates.append([
            "notify-send", "-a", "agent-hub", "-u", safe_urgency,
            "--", safe_headline, safe_details,
        ])
    for cmd in candidates:
        try:
            if subprocess.run(cmd, capture_output=True, timeout=4).returncode == 0:
                return
        except Exception:
            continue


def check_alerts(
    cache_dir: Path,
    groups_by_agent: dict[str, list[dict[str, Any]]],
    warn_pct: float = 25,
    crit_pct: float = 10,
    notify_replenish: bool = True,
    notifier: Notifier | None = None,
    now: float | None = None,
) -> list[dict[str, str]]:
    """Evaluate every bucket, persist transitions, send notifications, and return what was sent."""
    notifier = notifier or send_notification
    now = time.time() if now is None else now
    if not math.isfinite(warn_pct) or warn_pct <= 0:
        return []
    warn_pct = min(95.0, max(1.0, float(warn_pct)))
    crit_pct = min(warn_pct, max(0.0, float(crit_pct))) if math.isfinite(crit_pct) else min(warn_pct, 10.0)

    cache_dir = Path(cache_dir)
    ensure_private_dir(cache_dir)

    lock_fd = None
    try:
        lock_fd = open(cache_dir / LOCK_FILE, "a+", encoding="utf-8")
        fcntl.flock(lock_fd.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except (BlockingIOError, OSError):
        if lock_fd:
            lock_fd.close()
        return []

    pending_notifications: list[tuple[str, str, str, dict[str, str]]] = []
    try:
        state: dict[str, dict[str, Any]] = {}
        try:
            with open(cache_dir / STATE_FILE, "r", encoding="utf-8") as f:
                loaded = json.load(f)
            if isinstance(loaded, dict):
                state = {
                    k: v for k, v in loaded.items()
                    if isinstance(v, dict) and (now - float(v.get("at", now))) <= STALE_ENTRY_S
                }
        except Exception:
            state = {}

        for agent_id, groups in groups_by_agent.items():
            worsened: list[tuple[str, float, str]] = []
            recovered: list[str] = []
            seen_keys: set[str] = set()
            for g_idx, group in enumerate(groups or []):
                if is_placeholder_group(group):
                    continue
                for b_idx, bucket in enumerate(group.get("buckets") or []):
                    left = bucket_left_pct(bucket)
                    if left is None:
                        continue
                    label = str(bucket.get("label") or bucket.get("name") or "Limit")
                    b_id = bucket.get("id") or bucket.get("name") or f"b{g_idx}_{b_idx}"
                    key = f"{agent_id}|{group.get('name', '')}|{b_id}"
                    if key in seen_keys:
                        continue
                    seen_keys.add(key)
                    prev = _prior_level(state.get(key))
                    new = level_for(left, warn_pct, crit_pct, prev)
                    if LEVELS[new] > LEVELS[prev]:
                        worsened.append((label, left, new))
                    elif new == "ok" and prev != "ok":
                        recovered.append(label)
                    state[key] = {"level": new, "left": round(left, 1), "at": now}

            name = AGENT_NAMES.get(agent_id, agent_id)
            if worsened:
                worst = min(w[1] for w in worsened)
                critical = any(w[2] == "critical" for w in worsened)
                headline = f"{name} quota {'critical' if critical else 'low'} ({int(round(worst))}% left)"
                details = ", ".join(f"{lbl} ({int(round(pct))}% left)" for lbl, pct, _ in worsened)
                urgency = "critical" if critical else "normal"
                pending_notifications.append((
                    urgency, headline, details,
                    {"agent": agent_id, "kind": "low", "headline": headline, "details": details},
                ))
            if recovered and notify_replenish:
                headline = f"{name} quota replenished"
                details = ", ".join(recovered) + " reset and ready to use."
                pending_notifications.append((
                    "normal", headline, details,
                    {"agent": agent_id, "kind": "recovered", "headline": headline, "details": details},
                ))

        # Persist state BEFORE dispatching slow external notification commands
        try:
            atomic_write_json(cache_dir / STATE_FILE, state, mode=0o600, allow_nan=False, indent=2)
        except Exception:
            # Avoid alert spam if state persistence fails
            return []
    finally:
        try:
            fcntl.flock(lock_fd.fileno(), fcntl.LOCK_UN)
            lock_fd.close()
        except Exception:
            pass

    sent: list[dict[str, str]] = []
    for urgency, headline, details, record in pending_notifications:
        try:
            notifier(urgency, headline, details)
            sent.append(record)
        except Exception:
            continue
    return sent
