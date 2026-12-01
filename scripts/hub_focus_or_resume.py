#!/usr/bin/env python3
"""Focus an existing Hyprland terminal window for Claude Code, Antigravity, or Codex sessions, or launch a new terminal.

Prevents duplicate terminal processes and lock contention when a session is already open
in another workspace or window.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
from typing import Any

_ADDR_RE = re.compile(r"^0x[0-9a-fA-F]+$")
_AGENT_BINS = ("claude", "agy", "antigravity", "codex")


def get_ppid(pid: int) -> int | None:
    try:
        with open(f"/proc/{pid}/stat", "r", encoding="utf-8", errors="replace") as f:
            raw = f.read()
        idx = raw.rfind(")")
        if idx != -1:
            fields = raw[idx + 1:].split()
            if len(fields) >= 2:
                return int(fields[1])
    except Exception:
        pass
    return None


def focus_hyprland_window(address: str, pid: int | None = None) -> bool:
    """Focus Hyprland window via Lua eval or classic dispatcher."""
    addr = str(address or "").strip()
    if addr and _ADDR_RE.fullmatch(addr):
        # 1. Modern Hyprland (v0.47+ / 0.56+) Lua eval (address strictly validated as hex)
        lua_code = (
            f'local a = "{addr}"; '
            'for _, w in ipairs(hl.get_windows()) do '
            'if tostring(w.address) == a then '
            'hl.dispatch(hl.dsp.focus({ window = w })); return "ok" '
            'end end'
        )
        try:
            res = subprocess.run(["hyprctl", "eval", lua_code], capture_output=True, text=True, timeout=2)
            if res.returncode == 0 and "ok" in res.stdout:
                return True
        except Exception:
            pass

        # 2. Classic dispatcher
        try:
            res = subprocess.run(
                ["hyprctl", "dispatch", "focuswindow", f"address:{addr}"],
                capture_output=True, text=True, timeout=2,
            )
            if res.returncode == 0 and res.stdout.strip().lower() == "ok":
                return True
        except Exception:
            pass

    # 3. PID dispatcher
    if pid and pid > 1:
        try:
            res = subprocess.run(
                ["hyprctl", "dispatch", "focuswindow", f"pid:{int(pid)}"],
                capture_output=True, text=True, timeout=2,
            )
            if res.returncode == 0 and res.stdout.strip().lower() == "ok":
                return True
        except Exception:
            pass

    return False


def _pick_client_for_pid(
    candidates: list[dict[str, Any]],
    cid: str,
    clean_title: str,
) -> dict[str, Any] | None:
    if not candidates:
        return None
    if len(candidates) == 1:
        return candidates[0]
    if cid:
        for c in candidates:
            if cid in str(c.get("title") or ""):
                return c
    if len(clean_title) >= 6:
        low = clean_title.lower()
        for c in candidates:
            if low in str(c.get("title") or "").lower():
                return c
    return candidates[0]


def _focus_by_ancestor_pid(
    start_pid: int,
    client_pids: dict[int, list[dict[str, Any]]],
    cid: str,
    clean_title: str,
) -> bool:
    cur: int | None = start_pid
    visited: set[int] = set()
    while cur and cur > 1 and cur not in visited:
        if cur in client_pids:
            client = _pick_client_for_pid(client_pids[cur], cid, clean_title)
            if client and focus_hyprland_window(str(client.get("address") or ""), client.get("pid")):
                return True
        visited.add(cur)
        cur = get_ppid(cur)
    return False


def find_and_focus_window(cid: str, title: str = "", pid: int | None = None) -> bool:
    """Find and focus an active Hyprland window hosting the target session."""
    try:
        raw = subprocess.check_output(["hyprctl", "clients", "-j"], timeout=2)
        clients = json.loads(raw)
    except Exception:
        return False

    if not isinstance(clients, list) or not clients:
        return False

    # Map PID -> list of clients (single-instance terminals share one PID across windows)
    client_pids: dict[int, list[dict[str, Any]]] = {}
    for c in clients:
        cpid = c.get("pid")
        if isinstance(cpid, int) and cpid > 1:
            client_pids.setdefault(cpid, []).append(c)

    clean_title = (title or "").strip()

    # 1. Match by session PID ancestor tree
    if pid and pid > 1:
        if _focus_by_ancestor_pid(pid, client_pids, cid, clean_title):
            return True

    # 2. Match by running processes whose NUL-delimited argv contains the conversationId
    if cid:
        self_pid = os.getpid()
        parent_pid = os.getppid()
        try:
            with os.scandir("/proc") as entries:
                for entry in entries:
                    if not entry.name.isdigit():
                        continue
                    p_num = int(entry.name)
                    if p_num == self_pid or p_num == parent_pid:
                        continue
                    try:
                        with open(f"/proc/{entry.name}/cmdline", "rb") as f:
                            argv = [a.decode("utf-8", errors="ignore") for a in f.read().split(b"\x00") if a]
                    except Exception:
                        continue
                    if not argv:
                        continue
                    # Avoid matching another focus helper invocation
                    if any("hub_focus_or_resume.py" in a for a in argv[:2]):
                        continue
                    has_cid = any(cid == a or a.endswith(f"={cid}") for a in argv)
                    has_agent = any(os.path.basename(a) in _AGENT_BINS or any(b in a.lower() for b in _AGENT_BINS) for a in argv[:2])
                    if has_cid and has_agent:
                        if _focus_by_ancestor_pid(p_num, client_pids, cid, clean_title):
                            return True
        except OSError:
            pass

    # 3. Match window title containing conversationId or session title
    if cid:
        for c in clients:
            w_title = str(c.get("title") or "")
            if cid in w_title:
                if focus_hyprland_window(str(c.get("address") or ""), c.get("pid")):
                    return True

    if len(clean_title) >= 10:
        low = clean_title.lower()
        for c in clients:
            w_title = str(c.get("title") or "")
            if low in w_title.lower():
                if focus_hyprland_window(str(c.get("address") or ""), c.get("pid")):
                    return True

    return False


def main() -> None:
    parser = argparse.ArgumentParser(description="Focus open Hyprland window or launch terminal for Claude/Antigravity/Codex")
    parser.add_argument("--cid", default="", help="Conversation ID")
    parser.add_argument("--title", default="", help="Session title")
    parser.add_argument("--pid", type=int, default=0, help="Process PID if known")
    parser.add_argument("fallback", nargs=argparse.REMAINDER, help="Terminal launch command")
    args = parser.parse_args()

    fallback_cmd = args.fallback
    if fallback_cmd and fallback_cmd[0] == "--":
        fallback_cmd = fallback_cmd[1:]

    # Attempt to focus existing Hyprland window
    if args.cid or args.pid or args.title:
        if find_and_focus_window(args.cid, args.title, args.pid or None):
            sys.exit(0)

    # No existing window found — launch terminal cleanly detached
    if fallback_cmd:
        try:
            subprocess.Popen(
                fallback_cmd,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                close_fds=True,
                start_new_session=True,
            )
        except Exception as e:
            sys.stderr.write(f"Failed to launch terminal: {e}\n")
            sys.exit(1)


if __name__ == "__main__":
    main()
