#!/usr/bin/env python3
"""Query Antigravity CLI/IDE state, sqlite database, history, and transcripts to emit usage stats."""

from __future__ import annotations

import argparse
import contextlib
import datetime as dt
import fcntl
import glob
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import time
from collections import Counter
from pathlib import Path
from typing import Any

try:
    import pricing
    import scanner_common
except ImportError:
    from scripts import pricing, scanner_common  # type: ignore[no-redef]


def default_base_dir() -> Path:
    return Path(os.environ.get("ANTIGRAVITY_DATA_DIR") or os.path.expanduser("~/.gemini/antigravity-cli"))


def expand_path(value: str) -> Path:
    return Path(os.path.expandvars(os.path.expanduser(value))).resolve()


def date_string(value: dt.date) -> str:
    return scanner_common.date_string(value)


def sanitize_plain_text(val: Any, max_len: int = 250) -> str:
    """Sanitize arbitrary strings to safe plain-text by stripping control chars and truncating."""
    return scanner_common.sanitize_plain_text(val, max_len=max_len)


def recent_date_strings() -> list[str]:
    return scanner_common.recent_date_strings(7)


def normalize_timestamp_seconds(value: Any) -> float:
    """Normalize a timestamp value (epoch seconds or ms) to epoch seconds."""
    sec = scanner_common.normalize_timestamp_seconds(value)
    return sec if sec is not None else 0.0


def local_date_from_timestamp(value: Any) -> str:
    return scanner_common.local_date_from_timestamp(value)


def read_configured_model(base_dir: Path | None = None) -> str:
    """Read the user's default configured model from settings.json if available."""
    if base_dir:
        settings_file = base_dir / "settings.json"
        if settings_file.exists():
            try:
                with open(settings_file, "r", encoding="utf-8", errors="replace") as f:
                    data = json.load(f)
                    if isinstance(data, dict):
                        m = data.get("model")
                        if m and isinstance(m, str) and m.strip():
                            return sanitize_plain_text(m.strip(), 80)
            except Exception:
                pass
    return "Gemini 3.8 Flash (High)"


_MODEL_SELECTION = re.compile(
    r"<(?:USER_)?SETTINGS_CHANGE>\s+The user changed setting `Model Selection` from [^\n]*? to ([^\n]+?)\.\s*(?:No need|$)",
    re.MULTILINE,
)
_VALID_MODEL_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 ._()/+:-]*$")


def model_from_step_content(content: Any) -> str:
    """Model named by a transcript step that records a `Model Selection` change, else ""."""
    if not isinstance(content, str) or "SETTINGS_CHANGE>" not in content or "Model Selection" not in content:
        return ""
    match = _MODEL_SELECTION.search(content)
    if not match:
        return ""
    m = sanitize_plain_text(match.group(1).strip().replace("`", ""), 80)
    if (
        m
        and len(m) < 60
        and not m.lower().startswith("comment")
        and m.lower() != "none"
        and _VALID_MODEL_NAME.match(m)
    ):
        return m
    return ""


def estimate_antigravity_token_cost(
    model: str,
    input_tokens: int,
    output_tokens: int,
    cache_read: int = 0,
    cache_create: int = 0
) -> float:
    """API-equivalent cost in USD. Prices come from the shared pricing module."""
    return pricing.cost(model, input_tokens, output_tokens, cache_read, cache_create)


def empty_result(base_dir: Path | None = None) -> dict[str, Any]:
    recent_dates = recent_date_strings()
    current_model = read_configured_model(base_dir)
    return {
        "schemaVersion": 1,
        "id": "antigravity",
        "name": "Antigravity",
        "ready": False,
        "active": False,
        "activeStatus": "Idle",
        "hasActiveSession": False,
        "hasLocalStats": False,
        "tierLabel": "Google DeepMind",
        "currentModel": current_model,
        "todayPrompts": 0,
        "todaySessions": 0,
        "todaySteps": 0,
        "todayTotalTokens": 0,
        "todayTokenCost": 0.0,
        "todayTokensByModel": {},
        "todayCacheReadTokens": 0,
        "todayCacheCreationTokens": 0,
        "todayInputTokens": 0,
        "todayOutputTokens": 0,
        "todayCacheHitRate": 0.0,
        "recentDays": [{"date": day, "messageCount": 0, "prompts": 0, "steps": 0} for day in recent_dates],
        "totalPrompts": 0,
        "totalSessions": 0,
        "totalSteps": 0,
        "activeSessions": [],
        "recentSessions": [],
        "toolUsage": {},
        "modelUsage": {},
        "modelList": [],
        "quotaGroups": [],
        "limits": [],
        "recentWorkspaces": [],
        "updatedAt": dt.datetime.now(dt.timezone.utc).isoformat(),
        "quotaUpdatedAt": "",
        "quotaUpdatedMs": 0,
        "lastFullRefreshMs": 0,
        "usageStatusText": "No Antigravity data found",
        "authHelpText": "Run `agy` to start a session."
    }



def parse_history_file(history_path: Path, recent_dates: list[str]) -> tuple[dict[str, int], int, list[dict[str, Any]], Counter]:
    daily_prompts = {day: 0 for day in recent_dates}
    total_prompts = 0
    recent_prompts: list[dict[str, Any]] = []
    workspace_counter: Counter = Counter()

    if not history_path.exists():
        return daily_prompts, total_prompts, recent_prompts, workspace_counter

    try:
        with open(history_path, "r", encoding="utf-8", errors="replace") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    entry = json.loads(line)
                    total_prompts += 1
                    ts = entry.get("timestamp")
                    day = local_date_from_timestamp(ts)
                    if day in daily_prompts:
                        daily_prompts[day] += 1
                    
                    ws = sanitize_plain_text(entry.get("workspace") or "", 300)
                    if ws:
                        workspace_counter[ws] += 1

                    recent_prompts.append({
                        "display": sanitize_plain_text(entry.get("display", ""), 200),
                        "workspace": ws,
                        "conversationId": sanitize_plain_text(entry.get("conversationId", ""), 100),
                        "type": sanitize_plain_text(entry.get("type", "prompt"), 50),
                        "timestamp": ts or 0,
                        "date": day
                    })
                except Exception:
                    continue
    except Exception:
        pass

    return daily_prompts, total_prompts, recent_prompts, workspace_counter


def get_flocked_inodes() -> set[int] | None:
    """Return set of inodes that have active FLOCK advisory write locks in /proc/locks."""
    try:
        locked = set()
        with open("/proc/locks", "r") as f:
            for line in f:
                parts = line.split()
                # Format: 24: FLOCK ADVISORY WRITE <pid> 00:1e:<inode> 0 EOF
                if len(parts) >= 6 and parts[1] == "FLOCK" and parts[3] == "WRITE":
                    dev_ino = parts[5].split(":")
                    if len(dev_ino) == 3:
                        locked.add(int(dev_ino[2]))
        return locked
    except Exception:
        return None


_STALE_LOCK_THRESHOLD_SECS = 48 * 3600  # 48 hours


def prune_stale_locks(presence_dir: Path) -> None:
    """Remove lock files older than 48h that are not held by any process (housekeeping)."""
    if not presence_dir.exists():
        return
    now = time.time()
    for p in presence_dir.glob("*.lock"):
        try:
            if now - p.stat().st_mtime < _STALE_LOCK_THRESHOLD_SECS:
                continue
            with open(p, "rb") as f:
                try:
                    fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    try:
                        # Verify inode identity before unlinking to prevent TOCTOU race
                        if os.fstat(f.fileno()).st_ino == p.stat().st_ino:
                            p.unlink(missing_ok=True)
                    finally:
                        fcntl.flock(f.fileno(), fcntl.LOCK_UN)
                except (BlockingIOError, OSError):
                    pass
        except (FileNotFoundError, OSError):
            pass


def parse_presence(presence_dir: Path) -> set[str]:
    """Return set of conversation IDs whose presence locks are actively held by running processes."""
    active_ids = set()
    if not presence_dir.exists():
        return active_ids

    for p in presence_dir.glob("*.lock"):
        cid = sanitize_plain_text(p.stem, 100)
        if not cid:
            continue
        try:
            with open(p, "rb") as f:
                try:
                    # Running agy processes hold an exclusive write lock (LOCK_EX),
                    # so LOCK_SH fails with BlockingIOError iff an active process holds it.
                    fcntl.flock(f.fileno(), fcntl.LOCK_SH | fcntl.LOCK_NB)
                    fcntl.flock(f.fileno(), fcntl.LOCK_UN)
                except BlockingIOError:
                    active_ids.add(cid)
                except (PermissionError, OSError):
                    pass
        except OSError:
            pass
    return active_ids


def is_antigravity_process(pid: int) -> bool:
    """Verify that process exists and belongs to Antigravity/AGY (fails closed without /proc)."""
    if pid <= 0 or pid == os.getpid():
        return False
    try:
        os.kill(pid, 0)
    except Exception:
        return False

    if not Path("/proc").exists():
        return False

    try:
        exe_name = os.path.basename(os.readlink(f"/proc/{pid}/exe")).lower()
        if exe_name in ("agy", "antigravity", "antigravity-cli", "gemini") or exe_name.startswith(("agy-", "antigravity-")):
            return True
    except Exception:
        pass

    try:
        raw_args = Path(f"/proc/{pid}/cmdline").read_bytes().split(b"\x00")
        argv = [a.decode("utf-8", "replace") for a in raw_args if a]
        if argv:
            arg0 = os.path.basename(argv[0]).lower()
            if arg0 in ("agy", "antigravity", "antigravity-cli", "gemini") or arg0.startswith(("agy-", "antigravity-")):
                return True
            if arg0 in ("node", "bun", "deno", "python", "python3") and len(argv) >= 2:
                arg1_low = argv[1].lower()
                script_name = os.path.basename(arg1_low)
                if script_name in ("agy", "antigravity", "antigravity-cli", "gemini") or "/antigravity" in arg1_low:
                    return True
    except Exception:
        pass

    return False


def kill_session(cid: str, base_dir: Path) -> bool:
    """Find process holding lock for conversationId, verify identity, and terminate it cleanly."""
    import signal
    safe_cid = scanner_common.validate_session_id(cid)
    if not safe_cid:
        return False
    presence_dir = (base_dir / "presence").resolve()
    lock_file = (presence_dir / f"{safe_cid}.lock").resolve()
    if lock_file.parent != presence_dir:
        return False

    pids: set[int] = set()

    # 1. Fast O(1) PID resolution from /proc/locks by (dev_major, dev_minor, inode)
    if lock_file.exists():
        key = scanner_common.stat_dev_ino(lock_file)
        if key:
            flock_map = scanner_common.read_flock_pids_by_dev_ino()
            for p in flock_map.get(key, ()):
                if p != os.getpid() and is_antigravity_process(p):
                    pids.add(p)

    # 2. Fallback to /proc/*/fd/* exact resolved path match
    if not pids and lock_file.exists():
        target_str = str(lock_file)
        for fd_path in glob.glob("/proc/[0-9]*/fd/*"):
            try:
                if os.readlink(fd_path) == target_str:
                    p = int(fd_path.split("/")[2])
                    if p != os.getpid() and is_antigravity_process(p):
                        pids.add(p)
            except Exception:
                pass

    killed_any = False
    for pid in pids:
        try:
            os.kill(pid, signal.SIGTERM)
            killed_any = True
        except Exception:
            pass

    return killed_any


def _read_last_jsonl_line(path: Path) -> str:
    """Read the last non-empty line of a JSONL file using expanding tail chunks (handles lines >4 KB)."""
    size = path.stat().st_size
    if size <= 0:
        return ""
    with open(path, "rb") as f:
        for chunk_size in (4096, 65536, 524288):
            start = max(0, size - chunk_size)
            f.seek(start)
            data = f.read(size - start)
            lines = [ln.strip() for ln in data.splitlines() if ln.strip()]
            if not lines:
                return ""
            candidate = lines[-1]
            # If we started at byte 0 or found a newline before candidate, it's a complete line
            if start == 0 or len(lines) > 1 or data.startswith(b"\n"):
                return candidate.decode("utf-8", errors="replace")
            if start == 0:
                break
        return ""


def check_session_working(cid: str, base_dir: Path) -> bool:
    """Check whether a session is actively executing/thinking or waiting for user input."""
    safe_cid = scanner_common.validate_session_id(cid)
    if not safe_cid:
        return False
    # 1. Check sqlite database steps status (properly closed via contextlib.closing + URI-encoded path)
    db_path = base_dir / "conversations" / f"{safe_cid}.db"
    if db_path.exists():
        try:
            uri = f"{db_path.resolve().as_uri()}?mode=ro"
            with contextlib.closing(sqlite3.connect(uri, uri=True, timeout=0.3)) as conn:
                cur = conn.cursor()
                cur.execute("SELECT status FROM steps ORDER BY idx DESC LIMIT 1")
                row = cur.fetchone()
                if row and row[0] == 2:
                    return True
        except Exception:
            pass

    # 2. Check transcript.jsonl tail (supports lines >4 KB)
    tpath = base_dir / "brain" / safe_cid / ".system_generated" / "logs" / "transcript.jsonl"
    if tpath.exists():
        try:
            last_line = _read_last_jsonl_line(tpath)
            if last_line:
                data = json.loads(last_line)
                step_type = data.get("type", "")
                if step_type in ("USER_INPUT", "GENERIC"):
                    return True
                if step_type == "PLANNER_RESPONSE" and data.get("tool_calls"):
                    return True
        except Exception:
            pass

    return False


def parse_transcripts(
    brain_dir: Path,
    today_str: str = "",
    recent_dates: list[str] | None = None,
    default_model: str = "Gemini 3.8 Flash (High)",
    base_dir: Path | None = None,
    extra_brain_dirs: list[Path] | None = None,
) -> tuple[Counter, dict[str, dict[str, Any]], list[dict[str, Any]], str, dict[str, float], dict[str, Any]]:
    tool_counter: Counter = Counter()
    models_stats: dict[str, dict[str, Any]] = {}
    latest_model = default_model
    today_tokens_by_model: dict[str, float] = {}
    today_cache_read_tokens: int = 0
    today_input_tokens: int = 0
    today_output_tokens: int = 0
    today_token_cost: float = 0.0
    transcript_prompts_by_conv: dict[str, dict[str, int]] = {}
    daily_steps_total: Counter = Counter()

    all_brain_dirs: list[Path] = []
    seen_bd: set[str] = set()
    for bd in [brain_dir] + list(extra_brain_dirs or []):
        try:
            key = str(bd.resolve())
        except OSError:
            key = str(bd)
        if key not in seen_bd and bd.exists():
            seen_bd.add(key)
            all_brain_dirs.append(bd)

    if not all_brain_dirs:
        extra_empty = {
            "todayCacheReadTokens": 0,
            "todayCacheHitRate": 0.0,
            "todayInputTokens": 0,
            "todayOutputTokens": 0,
            "todayTokenCost": 0.0,
            "transcriptPromptsByConv": {},
            "dailySteps": {},
        }
        return tool_counter, models_stats, [], latest_model, today_tokens_by_model, extra_empty

    recent_dates_set = set(recent_dates) if recent_dates else set()

    # Load incremental transcript stats cache (versioned to invalidate on parser fixes)
    cache_file = (base_dir / "cache" / "transcript_stats_cache.json") if base_dir else None
    cache: dict[str, Any] = {}
    if cache_file and cache_file.exists():
        try:
            with open(cache_file, "r", encoding="utf-8") as f:
                loaded = json.load(f)
                if isinstance(loaded, dict) and loaded.get("_version") == 3 and isinstance(loaded.get("files"), dict):
                    cache = loaded["files"]
        except Exception:
            cache = {}

    cache_dirty = False

    try:
        file_entries: list[tuple[float, int, Path]] = []
        for bd in all_brain_dirs:
            for p in bd.glob("*/.system_generated/logs/transcript.jsonl"):
                try:
                    st = p.stat()
                    file_entries.append((st.st_mtime, st.st_size, p))
                except OSError:
                    continue
        file_entries.sort(key=lambda item: item[0], reverse=True)

        found_latest_model = False
        seen_conv_ids: set[str] = set()

        for mtime, size, p in file_entries:
            conv_id = sanitize_plain_text(p.parent.parent.parent.name, 100)
            if conv_id in seen_conv_ids:
                continue
            seen_conv_ids.add(conv_id)
            file_key = str(p)

            cached_entry = cache.get(file_key)
            if (
                cached_entry
                and cached_entry.get("mtime") == mtime
                and cached_entry.get("size") == size
                and "cache_read_by_date" in cached_entry
            ):
                entry_tools = cached_entry.get("tools", {})
                entry_model = cached_entry.get("model", default_model)
                steps_by_date = cached_entry.get("steps_by_date", {})
                prompts_by_date = cached_entry.get("prompts_by_date", {})
                tokens_by_date = cached_entry.get("tokens_by_date", {})
                cache_read_by_date = cached_entry.get("cache_read_by_date", {})
                input_by_date = cached_entry.get("input_by_date", {})
                output_by_date = cached_entry.get("output_by_date", {})
                total_steps = cached_entry.get("total_steps", 0)
                total_prompts = cached_entry.get("total_prompts", 0)
                total_tokens = cached_entry.get("total_tokens", 0)
                entry_input_tokens = cached_entry.get("input_tokens", 0)
                entry_output_tokens = cached_entry.get("output_tokens", 0)
            else:
                entry_tools = Counter()
                entry_model = default_model
                steps_by_date = Counter()
                prompts_by_date = Counter()
                tokens_by_date = Counter()
                cache_read_by_date = Counter()
                input_by_date = Counter()
                output_by_date = Counter()
                total_steps = 0
                total_prompts = 0
                total_tokens = 0
                entry_input_tokens = 0
                entry_output_tokens = 0

                try:
                    with open(p, "r", encoding="utf-8", errors="replace") as f:
                        for line in f:
                            line = line.strip()
                            if not line:
                                continue
                            try:
                                step = json.loads(line)
                            except Exception:
                                continue

                            content = step.get("content") or ""
                            created_at = step.get("created_at") or ""
                            step_day = local_date_from_timestamp(created_at)

                            # Model detection (only on user/system settings-change steps, never tool output)
                            step_type = step.get("type")
                            if step_type in ("USER_INPUT", "SYSTEM_MESSAGE"):
                                m = model_from_step_content(content)
                                if m:
                                    entry_model = m

                            total_steps += 1
                            steps_by_date[step_day] += 1

                            # Token extraction from PLANNER_RESPONSE or steps with token metrics
                            tok_in = int(step.get("input_tokens") or 0)
                            tok_out = int(step.get("output_tokens") or 0)
                            tok_cache = int(step.get("cache_read_tokens") or 0)
                            turn_tokens = tok_in + tok_out + tok_cache
                            if turn_tokens > 0:
                                total_tokens += turn_tokens
                                entry_input_tokens += tok_in
                                entry_output_tokens += tok_out
                                tokens_by_date[step_day] += turn_tokens
                                cache_read_by_date[step_day] += tok_cache
                                input_by_date[step_day] += tok_in
                                output_by_date[step_day] += tok_out

                            if step.get("type") == "USER_INPUT":
                                total_prompts += 1
                                prompts_by_date[step_day] += 1

                            # Tool call detection
                            for tc in step.get("tool_calls", []):
                                fn_name = ""
                                if isinstance(tc, dict):
                                    fn_name = tc.get("function", {}).get("name") or tc.get("name") or ""
                                fn_name = sanitize_plain_text(fn_name, 80)
                                if fn_name:
                                    entry_tools[fn_name] += 1
                except Exception:
                    continue

                cache[file_key] = {
                    "mtime": mtime,
                    "size": size,
                    "model": entry_model,
                    "tools": dict(entry_tools),
                    "steps_by_date": dict(steps_by_date),
                    "prompts_by_date": dict(prompts_by_date),
                    "tokens_by_date": dict(tokens_by_date),
                    "cache_read_by_date": dict(cache_read_by_date),
                    "input_by_date": dict(input_by_date),
                    "output_by_date": dict(output_by_date),
                    "total_steps": total_steps,
                    "total_prompts": total_prompts,
                    "total_tokens": total_tokens,
                    "input_tokens": entry_input_tokens,
                    "output_tokens": entry_output_tokens,
                }
                cache_dirty = True

            today_c_read = cache_read_by_date.get(today_str, 0)
            today_c_in = input_by_date.get(today_str, 0)
            today_c_out = output_by_date.get(today_str, 0)
            today_cache_read_tokens += today_c_read
            today_input_tokens += today_c_in
            today_output_tokens += today_c_out
            today_token_cost += estimate_antigravity_token_cost(
                entry_model, today_c_in, today_c_out, today_c_read
            )

            # Track latest model from most recently modified file
            if not found_latest_model and entry_model:
                latest_model = entry_model
                found_latest_model = True

            # Aggregate tool counts
            for fn_name, cnt in entry_tools.items():
                tool_counter[fn_name] += cnt

            # Aggregate model stats
            if entry_model not in models_stats:
                models_stats[entry_model] = {
                    "name": entry_model,
                    "prompts": 0,
                    "steps": 0,
                    "tokens": 0,
                    "inputTokens": 0,
                    "outputTokens": 0,
                    "todayPrompts": 0,
                    "todaySteps": 0,
                    "todayTokens": 0,
                    "weekPrompts": 0,
                    "weekSteps": 0,
                    "weekTokens": 0,
                    "sessions": set(),
                    "todaySessions": set(),
                    "weekSessions": set()
                }

            models_stats[entry_model]["steps"] += total_steps
            today_s = steps_by_date.get(today_str, 0)
            models_stats[entry_model]["todaySteps"] += today_s
            week_s = sum(steps_by_date.get(d, 0) for d in recent_dates_set)
            models_stats[entry_model]["weekSteps"] += week_s

            models_stats[entry_model]["prompts"] += total_prompts
            today_p = prompts_by_date.get(today_str, 0)
            models_stats[entry_model]["todayPrompts"] += today_p
            week_p = sum(prompts_by_date.get(d, 0) for d in recent_dates_set)
            models_stats[entry_model]["weekPrompts"] += week_p

            models_stats[entry_model]["tokens"] += total_tokens
            models_stats[entry_model]["inputTokens"] += entry_input_tokens
            models_stats[entry_model]["outputTokens"] += entry_output_tokens
            today_tok = tokens_by_date.get(today_str, 0)
            models_stats[entry_model]["todayTokens"] += today_tok
            week_tok = sum(tokens_by_date.get(d, 0) for d in recent_dates_set)
            models_stats[entry_model]["weekTokens"] += week_tok

            models_stats[entry_model]["sessions"].add(conv_id)
            if today_s > 0 or today_p > 0 or today_tok > 0:
                models_stats[entry_model]["todaySessions"].add(conv_id)
            if week_s > 0 or week_p > 0 or week_tok > 0:
                models_stats[entry_model]["weekSessions"].add(conv_id)

            if today_tok > 0:
                today_tokens_by_model[entry_model] = today_tokens_by_model.get(entry_model, 0) + today_tok

            if prompts_by_date:
                transcript_prompts_by_conv[conv_id] = {str(k): int(v) for k, v in prompts_by_date.items() if k and int(v) > 0}
            for d_key, s_cnt in steps_by_date.items():
                if d_key and int(s_cnt) > 0:
                    daily_steps_total[str(d_key)] += int(s_cnt)

    except Exception:
        pass

    # Save cache if updated
    if cache_dirty and cache_file:
        try:
            scanner_common.ensure_private_dir(cache_file.parent)
            scanner_common.atomic_write_json(cache_file, {"_version": 3, "files": cache}, mode=0o600, allow_nan=False)
        except Exception:
            pass

    # Convert sets to counts and sort models
    formatted_models: dict[str, dict[str, Any]] = {}
    model_list: list[dict[str, Any]] = []
    total_model_prompts = sum(d["prompts"] for d in models_stats.values()) or 1

    for m, data in sorted(models_stats.items(), key=lambda item: item[1]["prompts"] + item[1]["steps"], reverse=True):
        clean_model_name = sanitize_plain_text(m, 80)
        p_count = data["prompts"]
        s_count = data["steps"]
        share_frac = round(p_count / max(1, total_model_prompts), 4)
        share_pct = round(share_frac * 100, 1)

        m_lower = clean_model_name.lower()
        if "claude" in m_lower:
            m_color = "#D97757"
        elif "gpt" in m_lower:
            m_color = "#10A37F"
        elif "pro" in m_lower or "high" in m_lower:
            m_color = "#A855F7"
        else:
            m_color = "#38BDF8"

        entry = {
            "name": clean_model_name,
            "prompts": p_count,
            "steps": s_count,
            "tokens": data.get("tokens", 0),
            "todayPrompts": data.get("todayPrompts", 0),
            "todaySteps": data.get("todaySteps", 0),
            "todayTokens": data.get("todayTokens", 0),
            "todaySessions": len(data.get("todaySessions", set())),
            "weekPrompts": data.get("weekPrompts", 0),
            "weekSteps": data.get("weekSteps", 0),
            "weekTokens": data.get("weekTokens", 0),
            "weekSessions": len(data.get("weekSessions", set())),
            "sessions": len(data["sessions"]),
            "shareFraction": share_frac,
            "sharePercent": share_pct,
            "color": m_color,
            "inputTokens": data.get("inputTokens", 0),
            "outputTokens": data.get("outputTokens", 0),
        }
        formatted_models[clean_model_name] = entry
        model_list.append(entry)

    denom = today_cache_read_tokens + today_input_tokens
    today_cache_hit_rate = round((today_cache_read_tokens / denom) * 100.0, 1) if denom > 0 else 0.0
    extra_stats = {
        "todayCacheReadTokens": today_cache_read_tokens,
        "todayCacheHitRate": today_cache_hit_rate,
        "todayInputTokens": today_input_tokens,
        "todayOutputTokens": today_output_tokens,
        "todayTokenCost": round(today_token_cost, 4),
        "transcriptPromptsByConv": transcript_prompts_by_conv,
        "dailySteps": dict(daily_steps_total),
    }

    return tool_counter, formatted_models, model_list, latest_model, today_tokens_by_model, extra_stats


def read_presence_pids(presence_dir: Path) -> dict[str, int]:
    """Map active conversation IDs to process PIDs via /proc/locks (major, minor, inode)."""
    flock_map = scanner_common.read_flock_pids_by_dev_ino()
    cid_pids: dict[str, int] = {}
    if presence_dir.exists():
        for p in presence_dir.glob("*.lock"):
            cid = p.stem
            key = scanner_common.stat_dev_ino(p)
            if key and key in flock_map:
                pids = sorted(pid for pid in flock_map[key] if pid != os.getpid())
                if pids:
                    cid_pids[cid] = pids[0]
    return cid_pids


def discover_acp_data_dirs() -> tuple[list[Path], dict[Path, list[int]]]:
    """Discover T3 Code / ACP Antigravity data dirs and any running `agy acp` PIDs."""
    extra_dirs: list[Path] = []
    seen_dirs: set[Path] = set()
    acp_pids_by_dir: dict[Path, list[int]] = {}

    def _register_dir(d: Path) -> Path | None:
        try:
            rd = d.resolve()
        except OSError:
            return None
        if not rd.exists() or not rd.is_dir():
            return None
        if rd not in seen_dirs:
            seen_dirs.add(rd)
            extra_dirs.append(rd)
        return rd

    # 1. Running `agy acp --gemini-dir <G> [--app-data-dir <A>]` processes
    if Path("/proc").exists():
        self_pid = os.getpid()
        try:
            with os.scandir("/proc") as entries:
                for entry in entries:
                    if not entry.name.isdigit():
                        continue
                    pid = int(entry.name)
                    if pid == self_pid:
                        continue
                    try:
                        raw = Path(f"/proc/{entry.name}/cmdline").read_bytes()
                    except OSError:
                        continue
                    if not raw:
                        continue
                    argv = [a.decode("utf-8", errors="ignore") for a in raw.split(b"\x00") if a]
                    if len(argv) < 2:
                        continue
                    exe0 = os.path.basename(argv[0]).lower()
                    if not (exe0 in ("agy", "antigravity", "antigravity-cli") or exe0.startswith(("agy-", "antigravity-"))):
                        continue
                    if "acp" not in argv[1:4]:
                        continue

                    gemini_dir = ""
                    app_data_dir = "antigravity-acp"
                    i = 1
                    while i < len(argv):
                        arg = argv[i]
                        if arg == "--gemini-dir" and i + 1 < len(argv):
                            gemini_dir = argv[i + 1]
                            i += 2
                            continue
                        if arg.startswith("--gemini-dir="):
                            gemini_dir = arg.split("=", 1)[1]
                        elif arg == "--app-data-dir" and i + 1 < len(argv):
                            app_data_dir = argv[i + 1]
                            i += 2
                            continue
                        elif arg.startswith("--app-data-dir="):
                            app_data_dir = arg.split("=", 1)[1]
                        i += 1

                    if gemini_dir:
                        g_path = Path(os.path.expanduser(gemini_dir))
                        a_path = Path(app_data_dir)
                        cand = a_path if a_path.is_absolute() else (g_path / app_data_dir)
                        rd = _register_dir(cand)
                        if rd is not None:
                            acp_pids_by_dir.setdefault(rd, []).append(pid)
        except OSError:
            pass

    # 2. Persisted T3 Code Antigravity ACP directories (even when T3 Code is idle/closed)
    t3_root = Path(os.environ.get("T3_USERDATA_DIR") or (Path.home() / ".t3" / "userdata"))
    t3_agy_root = t3_root / "providers" / "antigravity"
    if t3_agy_root.exists():
        try:
            for cand in t3_agy_root.glob("*/antigravity-acp"):
                _register_dir(cand)
        except OSError:
            pass

    return extra_dirs, acp_pids_by_dir


def _open_summaries_readonly(db_path: Path) -> sqlite3.Connection:
    """Open conversation_summaries.db read-only, preferring live WAL view over immutable."""
    try:
        uri = f"{db_path.resolve().as_uri()}?mode=ro"
        return sqlite3.connect(uri, uri=True, timeout=0.5)
    except sqlite3.OperationalError:
        uri = f"{db_path.resolve().as_uri()}?mode=ro&immutable=1"
        return sqlite3.connect(uri, uri=True, timeout=0.5)


def detect_acp_active_sessions(
    acp_pids_by_dir: dict[Path, list[int]],
    now: float | None = None,
    idle_open_window_s: float = 900.0,
) -> tuple[set[str], set[str], dict[str, int]]:
    """Detect active/working Antigravity ACP conversations hosted by running `agy acp` daemons."""
    active_ids: set[str] = set()
    working_ids: set[str] = set()
    acp_pids: dict[str, int] = {}
    now_ts = time.time() if now is None else now

    for data_dir, pids in acp_pids_by_dir.items():
        if not pids or not data_dir.exists():
            continue
        primary_pid = pids[0]
        subagent_cids: set[str] = set()
        killed_cids: set[str] = set()

        # 1. Read live conversation_summaries.db (including WAL) for running/waiting status
        sum_db = data_dir / "conversation_summaries.db"
        if sum_db.exists():
            try:
                with contextlib.closing(_open_summaries_readonly(sum_db)) as conn:
                    conn.row_factory = sqlite3.Row
                    cur = conn.cursor()
                    cur.execute("PRAGMA table_info(conversation_summaries)")
                    cols = {r[1] for r in cur.fetchall()}
                    select_cols = ["conversation_id"]
                    for opt in ("status", "not_fully_idle", "killed", "parent_conversation_id", "nesting_depth"):
                        if opt in cols:
                            select_cols.append(opt)
                    cur.execute(f"SELECT {', '.join(select_cols)} FROM conversation_summaries")
                    for row in cur:
                        cid = sanitize_plain_text(row["conversation_id"], 100)
                        if not cid:
                            continue
                        is_killed = bool(row["killed"]) if "killed" in cols else False
                        if is_killed:
                            killed_cids.add(cid)
                            continue
                        parent_cid = str(row["parent_conversation_id"] or "") if "parent_conversation_id" in cols else ""
                        nesting = int(row["nesting_depth"] or 0) if "nesting_depth" in cols else 0
                        if parent_cid or nesting > 0:
                            subagent_cids.add(cid)
                        status_val = str(row["status"] or "") if "status" in cols else ""
                        not_idle = bool(row["not_fully_idle"]) if "not_fully_idle" in cols else False
                        if status_val == "CASCADE_RUN_STATUS_RUNNING" or not_idle:
                            active_ids.add(cid)
                            working_ids.add(cid)
                            acp_pids[cid] = primary_pid
                        elif "WAITING" in status_val.upper():
                            active_ids.add(cid)
                            acp_pids[cid] = primary_pid
            except Exception:
                pass

        # 2. Check open conversations/<cid>.db fds held by running `agy acp` process(es)
        conv_prefix = str((data_dir / "conversations").resolve()) + os.sep
        for pid in pids:
            fd_dir = Path(f"/proc/{pid}/fd")
            if not fd_dir.exists():
                continue
            try:
                with os.scandir(fd_dir) as fds:
                    for fd_entry in fds:
                        try:
                            target = os.readlink(fd_entry.path)
                        except OSError:
                            continue
                        if not target.startswith(conv_prefix):
                            continue
                        fname = os.path.basename(target)
                        cid = ""
                        if fname.endswith(".db"):
                            cid = fname[:-3]
                        elif fname.endswith(".db-wal"):
                            cid = fname[:-7]
                        else:
                            continue
                        cid = sanitize_plain_text(cid, 100)
                        if not cid or cid in killed_cids:
                            continue
                        if check_session_working(cid, data_dir):
                            active_ids.add(cid)
                            working_ids.add(cid)
                            acp_pids[cid] = pid
                        elif cid not in subagent_cids:
                            # Recently-active top-level conversation still open in agy acp -> Waiting
                            try:
                                db_p = data_dir / "conversations" / f"{cid}.db"
                                wal_p = data_dir / "conversations" / f"{cid}.db-wal"
                                latest_m = 0.0
                                if db_p.exists():
                                    latest_m = max(latest_m, db_p.stat().st_mtime)
                                if wal_p.exists():
                                    latest_m = max(latest_m, wal_p.stat().st_mtime)
                                if latest_m > 0 and 0 <= now_ts - latest_m <= idle_open_window_s:
                                    active_ids.add(cid)
                                    acp_pids.setdefault(cid, pid)
                            except OSError:
                                pass
            except OSError:
                continue

    return active_ids, working_ids, acp_pids


def group_session_hierarchy(sessions: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Group subagent sessions hierarchically directly under their parent sessions."""
    return scanner_common.group_session_hierarchy(sessions)


def format_hours_duration(hours: float) -> str:
    """Format duration in hours to compact human readable string (e.g. 45m, 2.5h, 1d 4h)."""
    if hours <= 0:
        return "0m"
    if hours < 1.0:
        return f"{max(1, round(hours * 60))}m"
    if hours < 24.0:
        return f"{hours:.1f}h"
    days = int(hours // 24)
    rem_h = int(round(hours % 24))
    if rem_h >= 24:
        days += 1
        rem_h = 0
    return f"{days}d {rem_h}h" if rem_h > 0 else f"{days}d"


def compute_bucket_forecast(rem_pct: float, burn_rate: float, reset_time_str: str) -> tuple[str, str, str]:
    """Compute (burn_rate_text, forecast_text, forecast_status) for a quota bucket.

    forecast_status: 'stable', 'safe', 'warning', 'critical'
    """
    burn_text = f"{burn_rate:.1f}%/h" if burn_rate >= 0.1 else ""

    hours_until_reset = None
    if reset_time_str:
        try:
            reset_dt = dt.datetime.fromisoformat(reset_time_str.replace("Z", "+00:00"))
            if reset_dt.tzinfo is None:
                reset_dt = reset_dt.replace(tzinfo=dt.timezone.utc)
            now_dt = dt.datetime.now(dt.timezone.utc)
            hours_until_reset = max(0.0, (reset_dt - now_dt).total_seconds() / 3600.0)
        except Exception:
            hours_until_reset = None

    # If quota consumption is negligible (< 0.1%/hour)
    if burn_rate < 0.1:
        return "", "Paced to reset", "stable"

    hours_to_depletion = rem_pct / max(0.01, burn_rate)

    if hours_until_reset is not None:
        projected_at_reset = rem_pct - (burn_rate * hours_until_reset)
        if projected_at_reset >= 15.0:
            forecast_text = f"On pace · ~{round(projected_at_reset)}% at reset"
            status = "safe"
        elif projected_at_reset > 0.0:
            forecast_text = f"Tight pace · ~{round(projected_at_reset)}% at reset"
            status = "warning"
        else:
            forecast_text = f"Depletes in ~{format_hours_duration(hours_to_depletion)} (before reset)"
            status = "critical"
    else:
        if hours_to_depletion > 12.0:
            forecast_text = f"~{format_hours_duration(hours_to_depletion)} quota left"
            status = "safe"
        elif hours_to_depletion > 3.0:
            forecast_text = f"~{format_hours_duration(hours_to_depletion)} quota left"
            status = "warning"
        else:
            forecast_text = f"Depletes in ~{format_hours_duration(hours_to_depletion)}"
            status = "critical"

    return burn_text, forecast_text, status


def update_quota_snapshots(base_dir: Path, raw_groups: list[dict[str, Any]], record_new: bool = False) -> dict[str, float]:
    """Read timestamped quota snapshots, optionally record a fresh sample, and calculate hourly burn rates."""
    now = time.time()
    snapshots_path = base_dir / "cache" / "quota_snapshots.json"

    current_snapshot = {}
    for g in raw_groups:
        for b in g.get("buckets", []):
            b_id = sanitize_plain_text(b.get("id", ""), 50)
            if b_id:
                rem_frac = scanner_common.safe_float(b.get("remaining_fraction"), 1.0)
                if rem_frac is None:
                    rem_frac = 1.0
                current_snapshot[b_id] = round(min(1.0, max(0.0, rem_frac)), 4)

    if not current_snapshot:
        return {}

    snapshots = []
    if snapshots_path.exists():
        try:
            with open(snapshots_path, "r", encoding="utf-8") as f:
                data = json.load(f)
                if isinstance(data, list):
                    cutoff = now - 48 * 3600
                    snapshots = [s for s in data if isinstance(s, dict) and float(s.get("timestamp", 0)) > cutoff]
        except Exception:
            snapshots = []

    if record_new or not snapshots:
        if snapshots and (0 <= now - float(snapshots[-1].get("timestamp", 0)) < 60):
            snapshots[-1]["buckets"] = current_snapshot
        else:
            snapshots.append({"timestamp": now, "buckets": current_snapshot})
        try:
            scanner_common.ensure_private_dir(snapshots_path.parent)
            scanner_common.atomic_write_json(snapshots_path, snapshots[-120:], mode=0o600, allow_nan=False)
        except Exception:
            pass

    burn_rates: dict[str, float] = {}
    for b_id, current_frac in current_snapshot.items():
        baseline_snap = None
        best_delta_t = 0.0

        for s in reversed(snapshots):
            t_diff = now - float(s.get("timestamp", 0))
            if t_diff < 180:
                continue
            prev_frac = (s.get("buckets") or {}).get(b_id)
            if prev_frac is None:
                continue
            if prev_frac < current_frac - 0.05:
                break
            baseline_snap = s
            best_delta_t = t_diff
            if t_diff >= 3600:
                break

        burn_rate = 0.0
        if baseline_snap and best_delta_t >= 300:
            prev_frac = baseline_snap.get("buckets", {}).get(b_id, current_frac)
            frac_used = max(0.0, prev_frac - current_frac)
            hours = best_delta_t / 3600.0
            if hours > 0:
                burn_rate = round((frac_used * 100.0) / hours, 2)

        burn_rates[b_id] = burn_rate

    return burn_rates


def get_quota_backoff(base_dir: Path) -> tuple[bool, float]:
    """Check if quota polling is currently throttled due to recent failures.
    
    Returns (in_backoff: bool, seconds_remaining: float).
    """
    backoff_file = base_dir / "cache" / "quota_backoff.json"
    if not backoff_file.exists():
        return False, 0.0
    try:
        with open(backoff_file, "r", encoding="utf-8") as f:
            data = json.load(f)
        next_allowed = float(data.get("next_allowed", 0))
        now = time.time()
        if now < next_allowed:
            return True, max(0.0, next_allowed - now)
    except Exception:
        pass
    return False, 0.0


def record_quota_failure(base_dir: Path, error_msg: str = "") -> float:
    """Record a failed quota query and compute next allowed timestamp with exponential backoff."""
    backoff_file = base_dir / "cache" / "quota_backoff.json"
    now = time.time()
    count = 1
    if backoff_file.exists():
        try:
            with open(backoff_file, "r", encoding="utf-8") as f:
                prev = json.load(f)
            # If last failure was within the last 15 minutes, increment failure count
            if now - float(prev.get("last_failure", 0)) < 900:
                count = int(prev.get("failure_count", 0)) + 1
        except Exception:
            pass

    # Exponential backoff: 30s, 60s, 120s, up to max 300s (5 minutes)
    backoff_seconds = min(300.0, 30.0 * (2.0 ** min(count - 1, 4)))
    next_allowed = now + backoff_seconds
    try:
        scanner_common.ensure_private_dir(backoff_file.parent)
        scanner_common.atomic_write_json(
            backoff_file,
            {
                "last_failure": now,
                "failure_count": count,
                "backoff_seconds": backoff_seconds,
                "next_allowed": next_allowed,
                "last_error": sanitize_plain_text(error_msg, 120),
            },
            mode=0o600,
            allow_nan=False,
        )
    except Exception:
        pass
    return backoff_seconds


def record_quota_success(base_dir: Path) -> None:
    """Clear failure backoff state upon successful quota query."""
    backoff_file = base_dir / "cache" / "quota_backoff.json"
    try:
        backoff_file.unlink(missing_ok=True)
    except Exception:
        pass


def prune_cli_logs(base_dir: Path, max_logs: int = 30, throttle_seconds: int = 21600) -> int:
    """Prune obsolete agy CLI log files in base_dir/log, keeping the newest max_logs.
    
    Throttled to run at most once per throttle_seconds (default 6 hours).
    """
    log_dir = base_dir / "log"
    if not log_dir.is_dir():
        return 0

    timestamp_file = base_dir / "cache" / "last_log_prune.timestamp"
    now = time.time()
    if timestamp_file.exists():
        try:
            if now - timestamp_file.stat().st_mtime < throttle_seconds:
                return 0
        except Exception:
            pass

    try:
        timestamp_file.parent.mkdir(parents=True, exist_ok=True)
        timestamp_file.touch()
    except Exception:
        pass

    # Preserve the currently linked active log
    active_log = ""
    cli_symlink = base_dir / "cli.log"
    if cli_symlink.is_symlink():
        try:
            active_log = cli_symlink.resolve().name
        except Exception:
            pass

    try:
        logs = sorted(log_dir.glob("cli-*.log"), key=lambda p: p.stat().st_mtime)
        if len(logs) <= max_logs:
            return 0

        to_keep = set(p.name for p in logs[-max_logs:])
        if active_log:
            to_keep.add(active_log)

        deleted = 0
        for p in logs:
            if p.name not in to_keep:
                try:
                    p.unlink()
                    deleted += 1
                except Exception:
                    pass
        return deleted
    except Exception:
        return 0


def trigger_bg_quota_refresh(base_dir: Path, agy_bin: str) -> None:
    """Launch detached background process to refresh quota cache without stalling scans."""
    in_backoff, _ = get_quota_backoff(base_dir)
    if in_backoff:
        return

    flag_file = base_dir / "cache" / "quota_refresh.flag"
    now = time.time()
    if flag_file.exists():
        try:
            if now - flag_file.stat().st_mtime < 30:
                return
        except Exception:
            pass

    try:
        flag_file.parent.mkdir(parents=True, exist_ok=True)
        flag_file.touch()
        script_path = str(Path(__file__).resolve())
        subprocess.Popen(
            [sys.executable, script_path, "--refresh-quota-bg", str(base_dir)],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True
        )
    except Exception:
        pass


def bg_refresh_quota(base_dir: Path) -> None:
    """Worker function executed in background to fetch quota and update snapshots."""
    cache_path = base_dir / "cache" / "quota_usage_cache.json"
    flag_file = base_dir / "cache" / "quota_refresh.flag"
    agy_bin = shutil.which("agy") or str(Path.home() / ".local/bin/agy")
    try:
        res = subprocess.run(
            [agy_bin, "-p", "/usage", "--output-format", "json", "--log-file", "/dev/null"],
            capture_output=True,
            text=True,
            timeout=15
        )
        if res.returncode == 0 and res.stdout.strip():
            payload = json.loads(res.stdout)
            cmd_data = payload.get("command", {}).get("data", {})
            if isinstance(cmd_data, dict) and "groups" in cmd_data and len(cmd_data["groups"]) > 0:
                scanner_common.ensure_private_dir(cache_path.parent)
                scanner_common.atomic_write_json(cache_path, cmd_data, mode=0o600, allow_nan=False)
                update_quota_snapshots(base_dir, cmd_data.get("groups", []), record_new=True)
                record_quota_success(base_dir)
                return
        record_quota_failure(base_dir, res.stderr or res.stdout or f"exit {res.returncode}")
    except Exception as e:
        record_quota_failure(base_dir, str(e))
    finally:
        try:
            flag_file.unlink(missing_ok=True)
        except Exception:
            pass


def fetch_agy_usage_quota(base_dir: Path, force: bool = False) -> dict[str, Any]:
    """Fetch real-time quota information via `agy -p /usage --output-format json` with caching and failure backoff."""
    cache_path = base_dir / "cache" / "quota_usage_cache.json"
    cache_path.parent.mkdir(parents=True, exist_ok=True)
    agy_bin = shutil.which("agy") or str(Path.home() / ".local/bin/agy")

    # 1. Read from cache if not forcing refresh
    if not force and cache_path.exists():
        try:
            mtime = cache_path.stat().st_mtime
            age = time.time() - mtime
            with open(cache_path, "r", encoding="utf-8") as f:
                data = json.load(f)
                if isinstance(data, dict) and "groups" in data and len(data["groups"]) > 0:
                    # If cache is older than 180s, trigger detached background refresh (respects backoff)
                    if age > 180:
                        trigger_bg_quota_refresh(base_dir, agy_bin)
                    return data
        except Exception:
            pass

    # 2. If in backoff period and not forcing refresh, do not run synchronous query
    if not force:
        in_backoff, _ = get_quota_backoff(base_dir)
        if in_backoff:
            if cache_path.exists():
                try:
                    with open(cache_path, "r", encoding="utf-8") as f:
                        data = json.load(f)
                        if isinstance(data, dict) and "groups" in data:
                            return data
                except Exception:
                    pass
            return {}

    # 3. Synchronous query (when user explicitly requests force refresh, or cache missing and not in backoff)
    try:
        res = subprocess.run(
            [agy_bin, "-p", "/usage", "--output-format", "json", "--log-file", "/dev/null"],
            capture_output=True,
            text=True,
            timeout=12
        )
        if res.returncode == 0 and res.stdout.strip():
            payload = json.loads(res.stdout)
            cmd_data = payload.get("command", {}).get("data", {})
            if isinstance(cmd_data, dict) and "groups" in cmd_data and len(cmd_data["groups"]) > 0:
                try:
                    scanner_common.ensure_private_dir(cache_path.parent)
                    scanner_common.atomic_write_json(cache_path, cmd_data, mode=0o600, allow_nan=False)
                    update_quota_snapshots(base_dir, cmd_data.get("groups", []), record_new=True)
                    record_quota_success(base_dir)
                except Exception:
                    pass
                return cmd_data
        record_quota_failure(base_dir, res.stderr or res.stdout or f"exit {res.returncode}")
    except Exception as e:
        record_quota_failure(base_dir, str(e))

    # 4. Fallback to stale cache if present
    if cache_path.exists():
        try:
            with open(cache_path, "r", encoding="utf-8") as f:
                data = json.load(f)
                if isinstance(data, dict) and "groups" in data:
                    return data
        except Exception:
            pass

    return {}


def format_quota_groups(raw_data: dict[str, Any], base_dir: Path | None = None) -> list[dict[str, Any]]:
    """Format agy /usage group and bucket metrics for QML consumption with burn rate and forecast."""
    groups = raw_data.get("groups", [])
    burn_rates = {}
    if base_dir and groups:
        burn_rates = update_quota_snapshots(base_dir, groups)

    if not groups:
        # Graceful default structure when offline / before first query
        return [
            {
                "name": "Gemini Models",
                "description": "Models within this group: Gemini Flash, Gemini Pro",
                "color": "#38BDF8",
                "placeholder": True,
                "buckets": [
                    {
                        "id": "gemini-weekly",
                        "name": "Weekly Limit Remaining",
                        "label": "Weekly Limit",
                        "window": "weekly",
                        "placeholder": True,
                        "remainingFraction": 1.0,
                        "remainingPercent": 100,
                        "usedPercent": 0,
                        "resetTime": "",
                        "description": "Weekly rolling quota",
                        "color": "#38BDF8",
                        "burnRatePerHour": 0.0,
                        "burnRateText": "",
                        "forecastText": "Waiting on first check…",
                        "forecastStatus": "stable"
                    },
                    {
                        "id": "gemini-5h",
                        "name": "Five Hour Limit Remaining",
                        "label": "5-Hour Limit",
                        "window": "5h",
                        "placeholder": True,
                        "remainingFraction": 1.0,
                        "remainingPercent": 100,
                        "usedPercent": 0,
                        "resetTime": "",
                        "description": "5-hour burst window",
                        "color": "#38BDF8",
                        "burnRatePerHour": 0.0,
                        "burnRateText": "",
                        "forecastText": "Waiting on first check…",
                        "forecastStatus": "stable"
                    }
                ]
            },
            {
                "name": "Claude and GPT models",
                "description": "Models within this group: Claude Opus, Claude Sonnet, GPT-OSS",
                "color": "#D97757",
                "placeholder": True,
                "buckets": [
                    {
                        "id": "3p-weekly",
                        "name": "Weekly Limit Remaining",
                        "label": "Weekly Limit",
                        "window": "weekly",
                        "placeholder": True,
                        "remainingFraction": 1.0,
                        "remainingPercent": 100,
                        "usedPercent": 0,
                        "resetTime": "",
                        "description": "Weekly rolling quota",
                        "color": "#D97757",
                        "burnRatePerHour": 0.0,
                        "burnRateText": "",
                        "forecastText": "Waiting on first check…",
                        "forecastStatus": "stable"
                    },
                    {
                        "id": "3p-5h",
                        "name": "Five Hour Limit Remaining",
                        "label": "5-Hour Limit",
                        "window": "5h",
                        "placeholder": True,
                        "remainingFraction": 1.0,
                        "remainingPercent": 100,
                        "usedPercent": 0,
                        "resetTime": "",
                        "description": "5-hour burst window",
                        "color": "#D97757",
                        "burnRatePerHour": 0.0,
                        "burnRateText": "",
                        "forecastText": "Waiting on first check…",
                        "forecastStatus": "stable"
                    }
                ]
            }
        ]

    formatted = []
    for g in groups:
        g_name = sanitize_plain_text(g.get("name", "Model Group"), 80)
        is_claude = "claude" in g_name.lower() or "gpt" in g_name.lower()
        g_color = "#D97757" if is_claude else "#38BDF8"

        buckets = []
        for b in g.get("buckets", []):
            b_id = sanitize_plain_text(b.get("id", ""), 50)
            b_name = sanitize_plain_text(b.get("name", "Limit"), 100)
            b_win = sanitize_plain_text(b.get("window", ""), 20)
            rem_frac = scanner_common.safe_float(b.get("remaining_fraction"), 1.0)
            if rem_frac is None:
                rem_frac = 1.0
            rem_frac = min(1.0, max(0.0, rem_frac))
            rem_pct = min(100, max(0, round(rem_frac * 100)))
            used_pct = 100 - rem_pct
            reset_time = sanitize_plain_text(b.get("reset_time", ""), 60)

            win_low = (b_win + " " + b_name).lower()
            if "week" in win_low:
                label = "Weekly Limit"
            elif "month" in win_low:
                label = "Monthly Limit"
            elif "day" in win_low or "24h" in win_low:
                label = "Daily Limit"
            elif "5h" in win_low or "five hour" in win_low or "5-hour" in win_low or "session" in win_low:
                label = "5-Hour Limit"
            else:
                label = b_name or "Limit"

            burn_rate = burn_rates.get(b_id, 0.0)
            burn_text, forecast_text, forecast_status = compute_bucket_forecast(rem_pct, burn_rate, reset_time)

            buckets.append({
                "id": b_id,
                "name": b_name,
                "label": label,
                "window": b_win,
                "remainingFraction": round(rem_frac, 4),
                "remainingPercent": rem_pct,
                "usedPercent": used_pct,
                "resetTime": reset_time,
                "description": sanitize_plain_text(b.get("description", ""), 250),
                "color": g_color,
                "burnRatePerHour": burn_rate,
                "burnRateText": burn_text,
                "forecastText": forecast_text,
                "forecastStatus": forecast_status
            })

        formatted.append({
            "name": g_name,
            "description": sanitize_plain_text(g.get("description", ""), 250),
            "color": g_color,
            "buckets": buckets
        })
    return formatted


def check_and_send_quota_notifications(
    base_dir: Path,
    quota_groups: list[dict[str, Any]],
    threshold_pct: int = 15,
) -> None:
    """Send unified desktop notification when model quota drops below threshold.

    Guarantees:
    1. Concurrency-safe: Uses non-blocking flock on a dedicated lock file so only ONE
       monitor process can check or send at a time; concurrent monitor bars exit immediately.
    2. No recurring spam: Tracks quota state on disk. Once notified for a low-quota event,
       does NOT re-notify every 2 hours while quota sits at 0%. Only re-notifies if:
       - Quota replenished above threshold and drops again, OR
       - Quota escalates from warning (>5%) to critical (<=5%) with at least 1h separation.
    3. Multi-bucket consolidation: Consolidates all low buckets in the same model group
       into a single notification.
    """
    if not quota_groups:
        return

    cache_dir = base_dir / "cache"
    cache_dir.mkdir(parents=True, exist_ok=True)
    lock_path = cache_dir / "quota_notification.lock"
    state_path = cache_dir / "quota_notification_state.json"

    # Non-blocking lock: if another monitor process is currently in this critical section, exit immediately
    lock_fd = None
    try:
        lock_fd = open(lock_path, "w")
        fcntl.flock(lock_fd.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except (BlockingIOError, OSError):
        if lock_fd:
            try:
                lock_fd.close()
            except Exception:
                pass
        return

    try:
        now = time.time()
        state_data: dict[str, dict[str, Any]] = {}
        if state_path.exists():
            try:
                with open(state_path, "r", encoding="utf-8") as f:
                    d = json.load(f)
                    if isinstance(d, dict):
                        state_data = d
            except Exception:
                state_data = {}

        modified = False

        for group in quota_groups:
            g_name = group.get("name") or "Model Group"
            buckets = group.get("buckets") or []
            if not buckets:
                continue

            low_buckets = []
            min_pct = 100
            for b in buckets:
                rem_pct = b.get("remainingPercent")
                if rem_pct is None:
                    rem_frac = b.get("remainingFraction", 1.0)
                    rem_pct = round(rem_frac * 100)
                if rem_pct <= threshold_pct:
                    label = b.get("label") or b.get("name") or "Limit"
                    low_buckets.append(f"{label} ({rem_pct}%)")
                    min_pct = min(min_pct, rem_pct)

            group_state = state_data.get(g_name, {})
            was_low = bool(group_state.get("alert_active", False))
            last_notified_pct = group_state.get("last_notified_pct", 100)
            last_notified_time = float(group_state.get("last_notified_time", 0.0))

            if not low_buckets:
                # Quota is healthy (above threshold)
                if was_low:
                    # Quota replenished! Notify the user and reset state so future drops trigger an alert
                    headline = f"Antigravity Quota Replenished ({g_name})"
                    details = f"{g_name} limits have reset and are ready to use."
                    cmd = [
                        "omarchy-notification-send",
                        "--app-name", "antigravity-usage",
                        "-u", "normal",
                        "-g", "󰊚",
                        headline,
                        details
                    ]
                    try:
                        subprocess.run(cmd, capture_output=True, timeout=4)
                    except Exception:
                        pass
                    group_state["alert_active"] = False
                    group_state["last_notified_pct"] = 100
                    state_data[g_name] = group_state
                    modified = True
                continue

            # Quota is currently low
            should_notify = False
            if not was_low:
                # First time dropping below threshold
                should_notify = True
            elif min_pct <= 5 and last_notified_pct > 5 and (now - last_notified_time > 3600):
                # Escalation from warning (>5%) to critical (<=5%)
                should_notify = True

            if should_notify:
                headline = f"Antigravity Quota Low ({min_pct}% remaining)"
                details = f"{g_name}: {', '.join(low_buckets)} remaining."
                urgency = "critical" if min_pct <= 5 else "normal"

                cmd = [
                    "omarchy-notification-send",
                    "--app-name", "antigravity-usage",
                    "-u", urgency,
                    "-g", "󰢌",
                    "--",
                    headline,
                    details,
                ]

                delivered = False
                try:
                    delivered = subprocess.run(cmd, capture_output=True, timeout=4).returncode == 0
                except Exception:
                    delivered = False
                group_state["alert_active"] = True
                if delivered:
                    group_state["last_notified_pct"] = min_pct
                    group_state["last_notified_time"] = now
                state_data[g_name] = group_state
                modified = True

        if modified:
            try:
                scanner_common.ensure_private_dir(state_path.parent)
                scanner_common.atomic_write_json(state_path, state_data, mode=0o600, allow_nan=False, indent=2)
            except Exception:
                pass
    finally:
        try:
            fcntl.flock(lock_fd.fileno(), fcntl.LOCK_UN)
            lock_fd.close()
        except Exception:
            pass


def scan(
    base_dir: Path,
    force: bool = False,
    alert_threshold: int | None = None,
    extra_dirs: list[Path] | None = None,
) -> dict[str, Any]:
    acp_pids_by_dir: dict[Path, list[int]] = {}
    if extra_dirs is None:
        is_default_base = False
        try:
            is_default_base = base_dir.resolve() == default_base_dir().resolve()
        except OSError:
            is_default_base = False
        if is_default_base:
            discovered_extra, acp_pids_by_dir = discover_acp_data_dirs()
            extra_data_dirs = [d for d in discovered_extra if d != base_dir.resolve()]
        else:
            extra_data_dirs = []
    else:
        extra_data_dirs = [d for d in extra_dirs if d.exists()]

    if not base_dir.exists() and not extra_data_dirs:
        return empty_result(base_dir)

    all_data_dirs = ([base_dir] if base_dir.exists() else []) + extra_data_dirs

    # Deduplicate concurrent scans across multi-monitor setups (TTL: 1.5s)
    scan_cache_path = base_dir / "cache" / "scanner_cache.json"
    if not force and scan_cache_path.exists():
        try:
            mtime = scan_cache_path.stat().st_mtime
            if 0 <= time.time() - mtime < 1.5:
                with open(scan_cache_path, "r", encoding="utf-8") as f:
                    cached = json.load(f)
                    if isinstance(cached, dict) and cached.get("ready"):
                        if alert_threshold is not None:
                            check_and_send_quota_notifications(base_dir, scanner_common.real_quota_groups(cached.get("quotaGroups", [])), threshold_pct=alert_threshold)
                        return cached
        except Exception:
            pass

    history_path = base_dir / "history.jsonl"
    presence_dir = base_dir / "presence"
    brain_dir = base_dir / "brain"

    today_date = dt.datetime.now().date()
    today_str = date_string(today_date)
    recent_dates = recent_date_strings()

    # 0. Read user configured default model from settings.json
    configured_model = read_configured_model(base_dir)

    # 1. Housekeeping: prune stale presence locks and obsolete CLI logs
    prune_stale_locks(presence_dir)
    prune_cli_logs(base_dir)
    active_lock_ids = parse_presence(presence_dir)
    presence_pids = read_presence_pids(presence_dir)

    # Also detect active/working Antigravity ACP conversations (e.g. T3 Code)
    acp_active_ids, acp_working_ids, acp_pids = detect_acp_active_sessions(acp_pids_by_dir)
    active_lock_ids |= acp_active_ids
    for cid, pid in acp_pids.items():
        presence_pids.setdefault(cid, pid)

    # 2. Parse History JSONL (across primary and any extra dirs that have history.jsonl)
    daily_prompts: dict[str, int] = {d: 0 for d in recent_dates}
    total_prompts_hist = 0
    recent_prompts: list[dict[str, Any]] = []
    ws_counter: Counter = Counter()
    history_conv_ids: set[str] = set()
    for d_root in all_data_dirs:
        h_path = d_root / "history.jsonl"
        if not h_path.exists():
            continue
        dp, tp, rp, wc = parse_history_file(h_path, recent_dates)
        for day_k, cnt in dp.items():
            daily_prompts[day_k] = daily_prompts.get(day_k, 0) + cnt
        total_prompts_hist += tp
        recent_prompts.extend(rp)
        ws_counter.update(wc)
        for p_item in rp:
            cid_h = p_item.get("conversationId", "")
            if cid_h:
                history_conv_ids.add(cid_h)

    # 3. Parse Transcripts for Tool Calls, Models & Model List (cached & incremental)
    extra_brain_dirs = [d / "brain" for d in extra_data_dirs if (d / "brain").exists()]
    tool_counter, model_usage_dict, model_list, latest_model, today_tokens_by_model, extra_stats = parse_transcripts(
        brain_dir, today_str, recent_dates, default_model=configured_model, base_dir=base_dir,
        extra_brain_dirs=extra_brain_dirs,
    )

    # Merge transcript-derived USER_INPUT prompt counts for conversations not in history.jsonl (e.g., T3 Code ACP)
    for conv_id, p_by_date in (extra_stats.get("transcriptPromptsByConv") or {}).items():
        if conv_id in history_conv_ids:
            continue
        for day_k, cnt in p_by_date.items():
            total_prompts_hist += int(cnt)
            if day_k in daily_prompts:
                daily_prompts[day_k] += int(cnt)

    # 4. Fetch real quota data from agy CLI /usage
    raw_quota = fetch_agy_usage_quota(base_dir, force=force)
    quota_groups = format_quota_groups(raw_quota, base_dir=base_dir)

    if alert_threshold is not None:
        check_and_send_quota_notifications(base_dir, quota_groups, threshold_pct=alert_threshold)

    # 5. Build Unified Session Registry
    conv_map: dict[str, dict[str, Any]] = {}
    cid_base_dir: dict[str, Path] = {}

    # (a) Build conv_map from already-parsed history prompts (avoids re-reading history.jsonl)
    for prompt in recent_prompts:
        cid = prompt.get("conversationId", "")
        if not cid:
            continue
        # Normalize all timestamps to epoch seconds for consistent comparisons
        ts_sec = normalize_timestamp_seconds(prompt.get("timestamp", 0))
        display = prompt.get("display", "")
        ws = prompt.get("workspace", "")
        if cid not in conv_map:
            conv_map[cid] = {
                "conversationId": cid,
                "firstPrompt": display,
                "lastPrompt": display,
                "workspace": ws,
                "timestamp": ts_sec,
                "stepCount": 0,
                "agentName": "Antigravity"
            }
        else:
            if display:
                conv_map[cid]["lastPrompt"] = display
                if not conv_map[cid].get("firstPrompt"):
                    conv_map[cid]["firstPrompt"] = display
            conv_map[cid]["timestamp"] = max(conv_map[cid]["timestamp"], ts_sec)
            if ws:
                conv_map[cid]["workspace"] = ws

    # (b) Inspect conversations/*.db across all data dirs (cached by mtime+size, connections closed cleanly)
    step_cache_path = base_dir / "cache" / "conv_steps_cache.json"
    step_cache: dict[str, Any] = {}
    try:
        if step_cache_path.exists():
            with open(step_cache_path, "r", encoding="utf-8") as sf:
                loaded_sc = json.load(sf)
                if isinstance(loaded_sc, dict):
                    step_cache = loaded_sc
    except Exception:
        step_cache = {}
    step_cache_dirty = False
    seen_db_keys: set[str] = set()

    for d_root in all_data_dirs:
        conv_dir = d_root / "conversations"
        if not conv_dir.exists():
            continue
        try:
            for db_file in conv_dir.glob("*.db"):
                cid = sanitize_plain_text(db_file.stem, 100)
                if not cid:
                    continue
                try:
                    st = db_file.stat()
                    mtime, size = st.st_mtime, st.st_size
                except OSError:
                    continue
                wal_p = db_file.with_name(db_file.name + "-wal")
                if wal_p.exists():
                    try:
                        mtime = max(mtime, wal_p.stat().st_mtime)
                    except OSError:
                        pass
                dkey = str(db_file)
                seen_db_keys.add(dkey)
                c_ent = step_cache.get(dkey)
                if isinstance(c_ent, dict) and c_ent.get("mtime") == mtime and c_ent.get("size") == size:
                    step_count = int(c_ent.get("steps", 0))
                else:
                    step_count = 0
                    try:
                        uri = f"{db_file.resolve().as_uri()}?mode=ro"
                        with contextlib.closing(sqlite3.connect(uri, uri=True, timeout=0.2)) as conn:
                            cur = conn.cursor()
                            cur.execute("SELECT count(*) FROM steps")
                            row = cur.fetchone()
                            if row:
                                step_count = int(row[0] or 0)
                    except Exception:
                        pass
                    step_cache[dkey] = {"mtime": mtime, "size": size, "steps": step_count}
                    step_cache_dirty = True

                cid_base_dir.setdefault(cid, d_root)
                if cid not in conv_map:
                    conv_map[cid] = {
                        "conversationId": cid,
                        "firstPrompt": f"Session {cid[:8]}",
                        "lastPrompt": "Session",
                        "workspace": "",
                        "timestamp": mtime,
                        "stepCount": step_count,
                        "agentName": "Antigravity"
                    }
                else:
                    conv_map[cid]["stepCount"] = max(conv_map[cid].get("stepCount", 0), step_count)
                conv_map[cid]["mtime"] = max(conv_map[cid].get("mtime", conv_map[cid].get("timestamp", 0)), mtime)
        except Exception:
            pass

    stale_dbs = [k for k in step_cache if k not in seen_db_keys]
    if stale_dbs:
        for k in stale_dbs:
            step_cache.pop(k, None)
        step_cache_dirty = True
    if step_cache_dirty:
        try:
            scanner_common.ensure_private_dir(step_cache_path.parent)
            scanner_common.atomic_write_json(step_cache_path, step_cache, mode=0o600, allow_nan=False)
        except Exception:
            pass

    # (c) Check conversation_summaries.db across all data dirs (live WAL first)
    for d_root in all_data_dirs:
        sum_db_path = d_root / "conversation_summaries.db"
        if not sum_db_path.exists():
            continue
        try:
            with contextlib.closing(_open_summaries_readonly(sum_db_path)) as conn:
                conn.row_factory = sqlite3.Row
                cursor = conn.cursor()
                cursor.execute("""
                    SELECT conversation_id, title, preview, step_count, last_modified_time,
                           workspace_uris, agent_name, parent_conversation_id, nesting_depth
                    FROM conversation_summaries
                """)
                for row in cursor:
                    c_id = sanitize_plain_text(row["conversation_id"], 100)
                    if not c_id:
                        continue
                    cid_base_dir.setdefault(c_id, d_root)
                    row_keys = row.keys()
                    parent_cid = sanitize_plain_text(row["parent_conversation_id"] or "", 100) if "parent_conversation_id" in row_keys else ""
                    nesting = int(row["nesting_depth"] or 0) if "nesting_depth" in row_keys else 0
                    is_sub = bool(parent_cid or nesting > 0)
                    row_ts = normalize_timestamp_seconds(row["last_modified_time"]) if "last_modified_time" in row_keys else 0.0

                    # Decode workspace_uris cleanly (may be JSON list or file:// URI)
                    raw_ws = row["workspace_uris"] or ""
                    clean_ws_uri = ""
                    if isinstance(raw_ws, str) and raw_ws.strip():
                        ws_val = raw_ws.strip()
                        if ws_val.startswith("["):
                            try:
                                parsed_uris = json.loads(ws_val)
                                if isinstance(parsed_uris, list) and parsed_uris:
                                    ws_val = str(parsed_uris[0])
                            except Exception:
                                pass
                        if ws_val.startswith("file://"):
                            from urllib.parse import unquote
                            ws_val = unquote(ws_val[7:])
                        clean_ws_uri = sanitize_plain_text(ws_val, 300)

                    if c_id not in conv_map:
                        conv_map[c_id] = {
                            "conversationId": c_id,
                            "firstPrompt": sanitize_plain_text(row["title"] or f"Session {c_id[:8]}", 150),
                            "lastPrompt": sanitize_plain_text(row["preview"] or "Session", 250),
                            "workspace": clean_ws_uri,
                            "timestamp": row_ts,
                            "mtime": row_ts,
                            "stepCount": int(row["step_count"] or 0),
                            "agentName": sanitize_plain_text(row["agent_name"] or "Antigravity", 80),
                            "isSubagent": is_sub,
                            "parentConversationId": parent_cid
                        }
                    else:
                        if row["title"]:
                            conv_map[c_id]["firstPrompt"] = sanitize_plain_text(row["title"], 150)
                        if row["preview"]:
                            conv_map[c_id]["lastPrompt"] = sanitize_plain_text(row["preview"], 250)
                        if clean_ws_uri and not conv_map[c_id].get("workspace"):
                            conv_map[c_id]["workspace"] = clean_ws_uri
                        if row_ts > 0:
                            conv_map[c_id]["timestamp"] = max(conv_map[c_id].get("timestamp", 0), row_ts)
                            conv_map[c_id]["mtime"] = max(conv_map[c_id].get("mtime", 0), row_ts)
                        if row["agent_name"]:
                            conv_map[c_id]["agentName"] = sanitize_plain_text(row["agent_name"], 80)
                        conv_map[c_id]["isSubagent"] = is_sub
                        conv_map[c_id]["parentConversationId"] = parent_cid
        except Exception:
            pass

    # (d) Ensure active_lock_ids are included
    for cid in active_lock_ids:
        if cid not in conv_map:
            now_sec = dt.datetime.now().timestamp()
            conv_map[cid] = {
                "conversationId": cid,
                "firstPrompt": f"Session {cid[:8]}",
                "lastPrompt": "Active Session",
                "workspace": "",
                "timestamp": now_sec,
                "mtime": now_sec,
                "stepCount": 0,
                "agentName": "Antigravity"
            }

    # Sort sessions: active sessions first, then most recent modification time
    def session_sort_key(c: dict[str, Any]) -> tuple[int, float]:
        cid = c["conversationId"]
        is_act = 1 if cid in active_lock_ids else 0
        mtime = c.get("mtime") or c.get("timestamp", 0)
        return (is_act, mtime)

    sorted_convs = sorted(conv_map.values(), key=session_sort_key, reverse=True)

    all_sessions: list[dict[str, Any]] = []
    active_sessions: list[dict[str, Any]] = []
    any_session_working = False

    for item in sorted_convs:
        cid = item["conversationId"]
        is_active = cid in active_lock_ids
        is_working = False
        if is_active:
            is_working = (cid in acp_working_ids) or check_session_working(cid, cid_base_dir.get(cid, base_dir))
            if is_working:
                any_session_working = True

        clean_ws = sanitize_plain_text(item.get("workspace", ""), 300)
        ws_name = Path(clean_ws).name if clean_ws else "Workspace"
        mtime_sec = item.get("mtime") or item.get("timestamp", 0)
        date_str = local_date_from_timestamp(mtime_sec)
        iso_mod = dt.datetime.fromtimestamp(mtime_sec, tz=dt.timezone.utc).isoformat() if mtime_sec else ""

        first_p = item.get("firstPrompt", "").strip()
        last_p = item.get("lastPrompt", "").strip()
        title = first_p or last_p or f"Session {cid[:8]}"
        preview = last_p or first_p or title
        if len(last_p) < 12 and len(first_p) > len(last_p):
            preview = first_p

        is_sub = bool(item.get("isSubagent", False))
        parent_cid = item.get("parentConversationId", "")
        pid_val = presence_pids.get(cid)

        s_item = {
            "conversationId": cid,
            "title": sanitize_plain_text(title, 150),
            "preview": sanitize_plain_text(preview, 250),
            "stepCount": item.get("stepCount", 0),
            "lastModified": iso_mod,
            "date": date_str,
            "workspace": clean_ws,
            "workspaceName": ws_name,
            "status": "active" if is_active else "idle",
            "agentName": item.get("agentName", "Antigravity"),
            "notFullyIdle": is_working,
            "killed": False,
            "isActive": is_active,
            "pid": pid_val,
            "isSubagent": is_sub,
            "parentConversationId": parent_cid,
            "indent": 0
        }
        all_sessions.append(s_item)
        if is_active:
            active_sessions.append(s_item)

    all_sessions = group_session_hierarchy(all_sessions)

    has_active_session = len(active_lock_ids) > 0
    if has_active_session:
        active_status = "Working" if any_session_working else "Waiting"
    else:
        active_status = "Idle"

    # Step and Session counts from real activity
    today_steps_from_models = sum(m.get("todaySteps", 0) for m in model_list)
    total_steps_from_models = sum(m.get("steps", 0) for m in model_list)
    today_db_steps = today_steps_from_models or sum(s["stepCount"] for s in all_sessions if s["date"] == today_str)
    total_db_steps = total_steps_from_models or sum(s["stepCount"] for s in all_sessions)
    today_db_sessions = len(set(s["conversationId"] for s in all_sessions if s["date"] == today_str)) or (1 if has_active_session else 0)
    total_db_sessions = len(all_sessions)

    # 6. Build recent days breakdown
    recent_days_data = []
    weekly_prompts = 0
    # Pre-compute per-day step counts from session data
    daily_steps: dict[str, int] = {}
    for s in all_sessions:
        d = s.get("date", "")
        if d in recent_dates:
            daily_steps[d] = daily_steps.get(d, 0) + s.get("stepCount", 0)
    for day in recent_dates:
        p_count = daily_prompts.get(day, 0)
        weekly_prompts += p_count
        recent_days_data.append({
            "date": day,
            "messageCount": p_count,
            "prompts": p_count,
            "steps": daily_steps.get(day, 0)
        })

    # 7. Convert quota groups into legacy limits array for backward compatibility
    limits = []
    for g in quota_groups:
        for b in g.get("buckets", []):
            limits.append({
                "group": b.get("id", ""),
                "groupName": g.get("name", ""),
                "title": f"{g.get('name', '')} {b.get('label', '')}",
                "icon": "",
                "color": b.get("color", "#38BDF8"),
                "used": b.get("usedPercent", 0),
                "allowance": 100,
                "percent": round(1.0 - b.get("remainingFraction", 1.0), 3),
                "resetsAt": b.get("resetTime", ""),
                "burnRatePerHour": b.get("burnRatePerHour", 0.0),
                "burnRateText": b.get("burnRateText", ""),
                "forecastText": b.get("forecastText", ""),
                "forecastStatus": b.get("forecastStatus", "stable")
            })

    # 8. Workspaces list (sorted by frequency)
    recent_workspaces = [
        {"path": sanitize_plain_text(ws, 300), "name": sanitize_plain_text(Path(ws).name, 100), "count": count}
        for ws, count in ws_counter.most_common(5)
    ]

    # Tools usage dict
    tools_dict = {sanitize_plain_text(k, 80): v for k, v in tool_counter.most_common(10)}

    clean_latest_model = sanitize_plain_text(latest_model, 80)
    today_total_tokens = int(sum(today_tokens_by_model.values()))
    today_tokens_by_model_clean = {sanitize_plain_text(k, 80): int(v) for k, v in today_tokens_by_model.items()}

    quota_cache_path = base_dir / "cache" / "quota_usage_cache.json"
    quota_updated_at = ""
    quota_updated_ms = 0
    if quota_cache_path.exists():
        try:
            quota_mtime = quota_cache_path.stat().st_mtime
            quota_updated_at = dt.datetime.fromtimestamp(quota_mtime, tz=dt.timezone.utc).isoformat()
            quota_updated_ms = int(quota_mtime * 1000)
        except Exception:
            pass

    result = {
        "schemaVersion": 1,
        "id": "antigravity",
        "name": "Antigravity",
        "ready": True,
        "active": has_active_session,
        "activeStatus": active_status,
        "hasActiveSession": has_active_session,
        "hasLocalStats": True,
        "tierLabel": "Google DeepMind",
        "currentModel": clean_latest_model,
        "todayPrompts": daily_prompts.get(today_str, 0),
        "todaySessions": today_db_sessions or (1 if has_active_session else 0),
        "todaySteps": today_db_steps,
        "todayTotalTokens": today_total_tokens,
        "todayTokenCost": round(float(extra_stats.get("todayTokenCost", 0.0)), 2),
        "todayTokensByModel": today_tokens_by_model_clean,
        "todayCacheReadTokens": extra_stats.get("todayCacheReadTokens", 0),
        "todayCacheCreationTokens": 0,
        "todayInputTokens": extra_stats.get("todayInputTokens", 0),
        "todayOutputTokens": extra_stats.get("todayOutputTokens", 0),
        "todayCacheHitRate": extra_stats.get("todayCacheHitRate", 0.0),
        "recentDays": recent_days_data,
        "totalPrompts": total_prompts_hist,
        "totalSessions": total_db_sessions,
        "totalSteps": total_db_steps,
        "activeSessions": active_sessions,
        "recentSessions": all_sessions[:10],
        "toolUsage": tools_dict,
        "modelUsage": model_usage_dict,
        "modelList": model_list,
        "quotaGroups": quota_groups,
        "limits": limits,
        "recentWorkspaces": recent_workspaces,
        "updatedAt": dt.datetime.now(dt.timezone.utc).isoformat(),
        "quotaUpdatedAt": quota_updated_at,
        "quotaUpdatedMs": quota_updated_ms,
        "lastFullRefreshMs": quota_updated_ms or int(time.time() * 1000),
        "usageStatusText": active_status,
        "authHelpText": ""
    }

    # Save to short-lived cache for concurrent monitor deduplication
    try:
        scanner_common.ensure_private_dir(scan_cache_path.parent)
        scanner_common.atomic_write_json(scan_cache_path, result, mode=0o600, allow_nan=False)
    except Exception:
        pass

    return result


scan_antigravity = scan


def main() -> None:
    parser = argparse.ArgumentParser(description="Antigravity Usage Scanner")
    parser.add_argument("path", nargs="?", default=None, help="Path to ~/.gemini/antigravity-cli")
    parser.add_argument("--json", action="store_true", help="Emit JSON output")
    parser.add_argument("--force", action="store_true", help="Bypass cache and force refresh from agy /usage")
    parser.add_argument("--kill", type=str, default=None, help="Kill the running session by conversation ID")
    parser.add_argument("--refresh-quota-bg", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--notify-low-quota", type=int, nargs="?", const=15, default=None, help=argparse.SUPPRESS)
    args = parser.parse_args()

    base_dir = expand_path(args.path) if args.path else default_base_dir()

    if args.refresh_quota_bg:
        bg_refresh_quota(base_dir)
        return

    if args.kill:
        success = kill_session(args.kill, base_dir)
        print(json.dumps({"success": success, "conversationId": args.kill}))
        return

    result = scan(base_dir, force=args.force, alert_threshold=args.notify_low_quota)
    print(json.dumps(result, indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()
