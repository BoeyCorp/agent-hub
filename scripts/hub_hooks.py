#!/usr/bin/env python3
"""Unified Live Hook Updates Manager for Agent Hub.

Installs and removes non-destructive hooks for both Claude Code (~/.claude/settings.json)
and Google Antigravity (~/.gemini/config/hooks.json) so the top-bar widget updates the
moment an agent starts, submits a prompt, executes a step, or completes a task.
"""

from __future__ import annotations

import argparse
import contextlib
import fcntl
import json
import os
import sys
from pathlib import Path
from typing import Any, Iterator

try:
    from scripts.scanner_common import atomic_write_json
except ImportError:
    from scanner_common import atomic_write_json

HOOK_COMMAND = "omarchy-shell -q boeycorp.agent-hub refresh"
CLAUDE_HOOK_COMMAND = f"{HOOK_COMMAND} >/dev/null 2>&1 || true"
HOOK_TIMEOUT = 5

CLAUDE_HOOK_EVENTS = [
    "SessionStart",
    "UserPromptSubmit",
    "Stop",
    "Notification",
    "PermissionRequest",
    "SessionEnd",
]

ANTIGRAVITY_HOOK_KEY = "agent-hub-sync"


def _is_our_claude_command(cmd: Any) -> bool:
    if not isinstance(cmd, str):
        return False
    return cmd == HOOK_COMMAND or cmd == CLAUDE_HOOK_COMMAND or HOOK_COMMAND in cmd


def default_claude_settings_path() -> Path:
    base = os.environ.get("CLAUDE_USAGE_DATA_DIR") or os.path.expanduser("~/.claude")
    return Path(base).expanduser() / "settings.json"


def default_antigravity_hooks_path() -> Path:
    base = os.environ.get("ANTIGRAVITY_CONFIG_DIR") or os.path.expanduser("~/.gemini/config")
    return Path(base).expanduser() / "hooks.json"


@contextlib.contextmanager
def _config_lock(path: Path) -> Iterator[None]:
    target = path.resolve() if path.is_symlink() else path
    target.parent.mkdir(parents=True, exist_ok=True)
    lock_path = target.with_suffix(target.suffix + ".agent-hub.lock")
    lock_fd = None
    try:
        lock_fd = open(lock_path, "a+", encoding="utf-8")
        fcntl.flock(lock_fd.fileno(), fcntl.LOCK_EX)
        yield
    finally:
        if lock_fd is not None:
            try:
                fcntl.flock(lock_fd.fileno(), fcntl.LOCK_UN)
                lock_fd.close()
            except Exception:
                pass


def load_json(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {}
    if not path.is_file():
        return {}
    text = path.read_text(encoding="utf-8")
    if not text.strip():
        raise ValueError(f"Corrupted or invalid JSON configuration in {path}: file is empty")
    try:
        data = json.loads(text)
    except Exception as e:
        raise ValueError(f"Corrupted or invalid JSON configuration in {path}: {e}") from e
    if not isinstance(data, dict):
        raise ValueError(f"Invalid JSON configuration in {path}: root must be an object/dict, got {type(data).__name__}")
    return data


def save_json(path: Path, data: dict[str, Any], bak_suffix: str = ".agent-hub.bak") -> None:
    atomic_write_json(
        path,
        data,
        mode=None,  # Preserve existing permissions; default umask for brand-new files
        allow_nan=False,
        indent=2,
        trailing_newline=True,
        preserve_symlink=True,
        backup_suffix=bak_suffix,
    )


# --- Claude Code Hooks ---

def claude_hooks_installed(settings: dict[str, Any]) -> bool:
    hooks = settings.get("hooks")
    if not isinstance(hooks, dict):
        return False
    for event in CLAUDE_HOOK_EVENTS:
        groups = hooks.get(event)
        if not isinstance(groups, list):
            continue
        for group in groups:
            if not isinstance(group, dict):
                continue
            entries = group.get("hooks")
            if not isinstance(entries, list):
                continue
            for entry in entries:
                if isinstance(entry, dict) and _is_our_claude_command(entry.get("command")):
                    return True
    return False


def install_claude_hooks(path: Path) -> bool:
    with _config_lock(path):
        settings = load_json(path)
        hooks = settings.get("hooks")
        if not isinstance(hooks, dict):
            hooks = {}
            settings["hooks"] = hooks
        changed = False

        for event in CLAUDE_HOOK_EVENTS:
            groups = hooks.get(event)
            if not isinstance(groups, list):
                groups = []
                hooks[event] = groups
            already = any(
                isinstance(g, dict) and isinstance(g.get("hooks"), list) and any(
                    isinstance(e, dict) and _is_our_claude_command(e.get("command"))
                    for e in g["hooks"]
                )
                for g in groups
            )
            if already:
                continue
            groups.append({
                "matcher": "*",
                "hooks": [{"type": "command", "command": CLAUDE_HOOK_COMMAND, "timeout": HOOK_TIMEOUT}],
            })
            changed = True

        if changed:
            save_json(path, settings)
        return changed


def remove_claude_hooks(path: Path) -> bool:
    with _config_lock(path):
        settings = load_json(path)
        hooks = settings.get("hooks")
        if not isinstance(hooks, dict):
            return False

        changed = False
        for event in CLAUDE_HOOK_EVENTS:
            groups = hooks.get(event)
            if not isinstance(groups, list):
                continue

            event_changed = False
            new_groups = []
            for group in groups:
                if not isinstance(group, dict):
                    new_groups.append(group)
                    continue
                entries = group.get("hooks")
                if not isinstance(entries, list):
                    new_groups.append(group)
                    continue
                kept = [e for e in entries if not (isinstance(e, dict) and _is_our_claude_command(e.get("command")))]
                if len(kept) != len(entries):
                    event_changed = True
                    changed = True
                if kept:
                    new_groups.append({**group, "hooks": kept})
                elif not event_changed:
                    # Preserve pre-existing empty groups untouched
                    new_groups.append(group)

            if event_changed:
                if new_groups:
                    hooks[event] = new_groups
                elif event in hooks:
                    del hooks[event]

        if changed and not hooks:
            settings.pop("hooks", None)

        if changed:
            save_json(path, settings)
        return changed


# --- Antigravity Hooks ---

def antigravity_hooks_installed(config: dict[str, Any]) -> bool:
    entry = config.get(ANTIGRAVITY_HOOK_KEY)
    if not isinstance(entry, dict) or entry.get("enabled") is False:
        return False
    for event in ("PreInvocation", "PostInvocation", "Stop"):
        handlers = entry.get(event)
        if not isinstance(handlers, list):
            continue
        if any(isinstance(h, dict) and HOOK_COMMAND in str(h.get("command", "")) for h in handlers):
            return True
    return False


def install_antigravity_hooks(path: Path) -> bool:
    with _config_lock(path):
        config = load_json(path)
        # Antigravity hooks command: execute refresh and return empty JSON object on stdout
        cmd = f"{HOOK_COMMAND} >/dev/null 2>&1 || true; echo '{{}}'"
        handler = {"type": "command", "command": cmd, "timeout": HOOK_TIMEOUT}

        entry = config.get(ANTIGRAVITY_HOOK_KEY)
        if not isinstance(entry, dict):
            entry = {}
            config[ANTIGRAVITY_HOOK_KEY] = entry

        changed = False
        if entry.get("enabled") is not True:
            entry["enabled"] = True
            changed = True

        for event in ("PreInvocation", "PostInvocation", "Stop"):
            handlers = entry.get(event)
            if not isinstance(handlers, list):
                handlers = []
                entry[event] = handlers

            already = any(
                isinstance(h, dict) and HOOK_COMMAND in str(h.get("command", ""))
                for h in handlers
            )
            if not already:
                handlers.append(handler)
                changed = True

        if changed:
            save_json(path, config)
        return changed


def remove_antigravity_hooks(path: Path) -> bool:
    with _config_lock(path):
        config = load_json(path)
        if ANTIGRAVITY_HOOK_KEY not in config:
            return False

        entry = config[ANTIGRAVITY_HOOK_KEY]
        if not isinstance(entry, dict):
            del config[ANTIGRAVITY_HOOK_KEY]
            save_json(path, config)
            return True

        changed = False
        for event in ("PreInvocation", "PostInvocation", "Stop"):
            handlers = entry.get(event)
            if not isinstance(handlers, list):
                continue

            kept = [
                h for h in handlers
                if not (isinstance(h, dict) and HOOK_COMMAND in str(h.get("command", "")))
            ]
            if len(kept) != len(handlers):
                changed = True
                if kept:
                    entry[event] = kept
                else:
                    del entry[event]

        # If no event lists or other custom settings remain in entry, remove the entry key cleanly
        remaining_custom_keys = [k for k in entry if k != "enabled"]
        if not remaining_custom_keys:
            del config[ANTIGRAVITY_HOOK_KEY]
            changed = True

        if changed:
            save_json(path, config)
        return changed


# --- Combined API ---

def discover_t3_antigravity_hooks_paths() -> list[Path]:
    """Return hooks.json paths for T3 Code's isolated Antigravity --gemini-dir instances."""
    t3_root = Path(os.environ.get("T3_USERDATA_DIR") or (Path.home() / ".t3" / "userdata"))
    agy_root = t3_root / "providers" / "antigravity"
    paths: list[Path] = []
    if not agy_root.exists():
        return paths
    try:
        for cfg_dir in sorted(agy_root.glob("*/config")):
            if cfg_dir.is_dir():
                paths.append(cfg_dir / "hooks.json")
    except OSError:
        pass
    return paths


def _resolve_agy_paths(agy_path: Path | None) -> list[Path]:
    if agy_path is not None:
        return [agy_path]
    paths = [default_antigravity_hooks_path()]
    seen = {str(paths[0])}
    for p in discover_t3_antigravity_hooks_paths():
        if str(p) not in seen:
            seen.add(str(p))
            paths.append(p)
    return paths


def get_status(claude_path: Path | None = None, agy_path: Path | None = None) -> dict[str, Any]:
    c_p = claude_path or default_claude_settings_path()
    a_paths = _resolve_agy_paths(agy_path)
    c_err = None
    a_err = None
    try:
        c_inst = claude_hooks_installed(load_json(c_p))
    except Exception as e:
        c_inst = False
        c_err = str(e)

    a_results: list[bool] = []
    for ap in a_paths:
        try:
            a_results.append(antigravity_hooks_installed(load_json(ap)))
        except Exception as e:
            a_results.append(False)
            if not a_err:
                a_err = str(e)
    a_inst = bool(a_results) and all(a_results)

    res: dict[str, Any] = {
        "claudeInstalled": c_inst,
        "antigravityInstalled": a_inst,
        "installed": c_inst or a_inst,
        "allInstalled": c_inst and a_inst,
    }
    if c_err or a_err:
        errors: dict[str, str] = {}
        if c_err:
            errors["claude"] = c_err
        if a_err:
            errors["antigravity"] = a_err
        res["errors"] = errors
    return res


def install_all(claude_path: Path | None = None, agy_path: Path | None = None) -> dict[str, Any]:
    c_p = claude_path or default_claude_settings_path()
    a_paths = _resolve_agy_paths(agy_path)
    # Validate all files before mutating any so a corrupted file never leaves partial state
    load_json(c_p)
    for ap in a_paths:
        load_json(ap)
    c_changed = install_claude_hooks(c_p)
    a_changed = False
    for ap in a_paths:
        if install_antigravity_hooks(ap):
            a_changed = True
    status = get_status(claude_path=claude_path, agy_path=agy_path)
    status.update({
        "changed": c_changed or a_changed,
        "claudeChanged": c_changed,
        "antigravityChanged": a_changed,
    })
    return status


def remove_all(claude_path: Path | None = None, agy_path: Path | None = None) -> dict[str, Any]:
    c_p = claude_path or default_claude_settings_path()
    a_paths = _resolve_agy_paths(agy_path)
    load_json(c_p)
    for ap in a_paths:
        load_json(ap)
    c_changed = remove_claude_hooks(c_p)
    a_changed = False
    for ap in a_paths:
        if remove_antigravity_hooks(ap):
            a_changed = True
    status = get_status(claude_path=claude_path, agy_path=agy_path)
    status.update({
        "changed": c_changed or a_changed,
        "claudeChanged": c_changed,
        "antigravityChanged": a_changed,
    })
    return status


def main() -> int:
    parser = argparse.ArgumentParser(description="Manage Live Refresh Hooks for Agent Hub")
    parser.add_argument("action", choices=["install", "remove", "status"])
    parser.add_argument("--agent", choices=["all", "claude", "antigravity"], default="all")
    parser.add_argument("--claude-path", default=None)
    parser.add_argument("--agy-path", default=None)
    args = parser.parse_args()

    c_arg = Path(args.claude_path).expanduser() if args.claude_path else None
    a_arg = Path(args.agy_path).expanduser() if args.agy_path else None
    c_path = c_arg or default_claude_settings_path()
    a_paths = _resolve_agy_paths(a_arg)

    try:
        if args.action == "status":
            print(json.dumps(get_status(c_arg, a_arg), indent=2))
            return 0

        if args.action == "install":
            if args.agent == "claude":
                changed = install_claude_hooks(c_path)
                res = get_status(c_arg, a_arg)
                res["changed"] = changed
            elif args.agent == "antigravity":
                for ap in a_paths:
                    load_json(ap)
                changed = False
                for ap in a_paths:
                    if install_antigravity_hooks(ap):
                        changed = True
                res = get_status(c_arg, a_arg)
                res["changed"] = changed
            else:
                res = install_all(c_arg, a_arg)
            print(json.dumps(res, indent=2))
            return 0

        if args.action == "remove":
            if args.agent == "claude":
                changed = remove_claude_hooks(c_path)
                res = get_status(c_arg, a_arg)
                res["changed"] = changed
            elif args.agent == "antigravity":
                for ap in a_paths:
                    load_json(ap)
                changed = False
                for ap in a_paths:
                    if remove_antigravity_hooks(ap):
                        changed = True
                res = get_status(c_arg, a_arg)
                res["changed"] = changed
            else:
                res = remove_all(c_arg, a_arg)
            print(json.dumps(res, indent=2))
            return 0
    except (ValueError, OSError) as e:
        print(json.dumps({"success": False, "error": str(e)}), file=sys.stderr)
        return 1

    return 0


if __name__ == "__main__":
    sys.exit(main())
