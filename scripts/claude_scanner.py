#!/usr/bin/env python3
"""Query Claude Code's local state, history, and session transcripts to emit usage stats."""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import re
import shutil
import signal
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
    return Path(os.environ.get("CLAUDE_USAGE_DATA_DIR") or os.path.expanduser("~/.claude"))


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
    return "Claude (Default)"


def estimate_claude_token_cost(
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
        "id": "claude",
        "name": "Claude Code",
        "ready": False,
        "active": False,
        "activeStatus": "Idle",
        "hasActiveSession": False,
        "hasLocalStats": False,
        "tierLabel": "Anthropic",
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
        "usageStatusText": "No Claude Code data found",
        "authHelpText": "Run `claude` to start a session."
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

                    ws = sanitize_plain_text(entry.get("project") or "", 300)
                    if ws:
                        workspace_counter[ws] += 1

                    recent_prompts.append({
                        "display": sanitize_plain_text(entry.get("display", ""), 200),
                        "workspace": ws,
                        "conversationId": sanitize_plain_text(entry.get("sessionId", ""), 100),
                        "type": "prompt",
                        "timestamp": ts or 0,
                        "date": day
                    })
                except Exception:
                    continue
    except Exception:
        pass

    return daily_prompts, total_prompts, recent_prompts, workspace_counter


def pid_alive(pid: Any) -> bool:
    """Check whether a process with the given pid is currently running."""
    try:
        pid_int = int(pid)
        if pid_int <= 0:
            return False
        os.kill(pid_int, 0)
        return True
    except ProcessLookupError:
        return False
    except (TypeError, ValueError):
        return False
    except PermissionError:
        # Process exists but is owned by someone else
        return True
    except Exception:
        return False


def get_proc_starttime(pid: int) -> str | None:
    """Read field 22 (starttime in clock ticks) from /proc/<pid>/stat on Linux."""
    try:
        stat_file = Path(f"/proc/{pid}/stat")
        if not stat_file.exists():
            return None
        text = stat_file.read_text(encoding="utf-8", errors="replace")
        rparen = text.rfind(")")
        if rparen == -1:
            return None
        fields = text[rparen + 2:].split()
        if len(fields) > 19:
            return fields[19]
    except Exception:
        pass
    return None


def is_claude_process(pid: Any, expected_proc_start: Any = None) -> bool:
    """Verify that a process is active, belongs to Claude Code, and has not recycled its PID."""
    try:
        pid_int = int(pid)
        if pid_int <= 0 or pid_int == os.getpid():
            return False
        # 1. Existence check
        os.kill(pid_int, 0)
    except Exception:
        return False

    # 2. Start time check against session file procStart
    if expected_proc_start is not None and str(expected_proc_start).strip():
        actual_start = get_proc_starttime(pid_int)
        if actual_start is None or actual_start != str(expected_proc_start).strip():
            # Process start time unavailable or does not match: PID reuse detected!
            return False

    # 3. Executable identity check
    exe_path = ""
    try:
        exe_path = os.readlink(f"/proc/{pid_int}/exe").lower()
        if "claude" in exe_path:
            return True
    except Exception:
        pass

    try:
        cmdline_bytes = Path(f"/proc/{pid_int}/cmdline").read_bytes()
        parts = cmdline_bytes.split(b"\x00")
        if parts and parts[0]:
            argv0 = parts[0].decode("utf-8", "replace").lower()
            if "claude" in argv0:
                return True
        cmdline_str = cmdline_bytes.replace(b"\x00", b" ").decode("utf-8", "replace").lower()
        if "claude" in cmdline_str and ("node" in exe_path or (parts and "node" in parts[0].decode("utf-8", "replace").lower())):
            return True
    except Exception:
        pass

    # Fallback for non-Linux or systems where /proc isn't mounted
    if not Path("/proc").exists():
        try:
            out = subprocess.check_output(
                ["ps", "-p", str(pid_int), "-o", "comm="],
                stderr=subprocess.DEVNULL, text=True, timeout=2.0,
            ).strip().lower()
            if "claude" in out:
                return True
        except Exception:
            pass

    return False


def _pid_definitely_dead(pid: Any) -> bool:
    try:
        pid_int = int(pid)
        if pid_int <= 0:
            return True
        os.kill(pid_int, 0)
        return False
    except ProcessLookupError:
        return True
    except (PermissionError, OSError, TypeError, ValueError):
        return False


def read_active_sessions(sessions_dir: Path) -> dict[str, dict[str, Any]]:
    """Read ~/.claude/sessions/*.json, pruning entries whose pid has definitely exited."""
    active: dict[str, dict[str, Any]] = {}
    if not sessions_dir.exists():
        return active

    for p in sessions_dir.glob("*.json"):
        try:
            with open(p, "r", encoding="utf-8", errors="replace") as f:
                data = json.load(f)
        except Exception:
            continue
        if not isinstance(data, dict):
            continue

        sid = sanitize_plain_text(data.get("sessionId", ""), 100)
        pid = data.get("pid")
        if not sid or pid is None:
            continue

        proc_start = data.get("procStart")
        if not is_claude_process(pid, proc_start):
            # Only unlink when the PID is definitely dead (never on PermissionError or unknown wrapper)
            if _pid_definitely_dead(pid):
                try:
                    p.unlink()
                except Exception:
                    pass
            continue

        active[sid] = data

    return active


def _claude_transcript_is_busy(tpath: Path, now_ts: float) -> bool:
    """Return True if the tail of a Claude JSONL transcript indicates an in-flight turn."""
    try:
        st = tpath.stat()
        if 0 <= now_ts - st.st_mtime <= 8.0:
            return True
        if st.st_size == 0:
            return False
        read_size = min(st.st_size, 65536)
        with open(tpath, "rb") as f:
            f.seek(st.st_size - read_size)
            chunk = f.read(read_size).decode("utf-8", errors="replace")
        for line in reversed(chunk.splitlines()):
            line = line.strip()
            if not line:
                continue
            try:
                entry = json.loads(line)
            except Exception:
                continue
            etype = entry.get("type")
            if etype == "user":
                return True
            if etype == "assistant":
                msg = entry.get("message") or {}
                if isinstance(msg, dict):
                    if msg.get("stop_reason") == "tool_use":
                        return True
                    content = msg.get("content")
                    if isinstance(content, list) and any(
                        isinstance(x, dict) and x.get("type") == "tool_use" for x in content
                    ):
                        return True
                return False
            if etype == "progress":
                return True
    except Exception:
        pass
    return False


def detect_running_claude_sdk_sessions(
    projects_dir: Path,
    existing_active: dict[str, dict[str, Any]],
) -> dict[str, dict[str, Any]]:
    """Detect active headless/SDK Claude processes (e.g. T3 Code) that don't write ~/.claude/sessions/*.json."""
    discovered: dict[str, dict[str, Any]] = {}
    if not Path("/proc").exists():
        return discovered

    known_pids: set[int] = set()
    for info in existing_active.values():
        try:
            known_pids.add(int(info.get("pid") or 0))
        except (TypeError, ValueError):
            pass

    self_pid = os.getpid()
    now_ts = time.time()
    skip_subcmds = {"auth", "doctor", "install", "update", "mcp", "config", "migrate-installer"}

    # Index recent project transcripts by sessionId for fast lookup
    transcript_by_sid: dict[str, Path] = {}
    if projects_dir.exists():
        try:
            for tf in projects_dir.glob("*/*.jsonl"):
                transcript_by_sid[tf.stem] = tf
        except OSError:
            pass

    try:
        with os.scandir("/proc") as entries:
            for entry in entries:
                if not entry.name.isdigit():
                    continue
                pid = int(entry.name)
                if pid == self_pid or pid in known_pids:
                    continue
                if not is_claude_process(pid):
                    continue
                try:
                    raw = Path(f"/proc/{entry.name}/cmdline").read_bytes()
                except OSError:
                    continue
                argv = [a.decode("utf-8", errors="ignore") for a in raw.split(b"\x00") if a]
                if not argv:
                    continue
                # Ignore one-shot utility/quota invocations like `claude -p /usage`, `--version`, `auth`, etc.
                args_low = [a.lower() for a in argv[1:]]
                if any(a in ("--version", "-v", "--help", "-h", "/usage") for a in args_low):
                    continue
                if args_low and args_low[0] in skip_subcmds:
                    continue
                is_stream_sdk = ("--output-format" in args_low and "stream-json" in args_low) or (
                    "--input-format" in args_low and "stream-json" in args_low
                )
                if not is_stream_sdk and ("-p" in args_low or "--print" in args_low):
                    continue

                sid = ""
                i = 1
                while i < len(argv):
                    a = argv[i]
                    if a in ("--resume", "-r", "--session-id") and i + 1 < len(argv):
                        cand = sanitize_plain_text(argv[i + 1], 100)
                        if cand and not cand.startswith("-"):
                            sid = cand
                        i += 2
                        continue
                    if a.startswith("--resume="):
                        sid = sanitize_plain_text(a.split("=", 1)[1], 100)
                    elif a.startswith("--session-id="):
                        sid = sanitize_plain_text(a.split("=", 1)[1], 100)
                    i += 1

                cwd = ""
                try:
                    cwd = sanitize_plain_text(os.readlink(f"/proc/{entry.name}/cwd"), 300)
                except OSError:
                    pass

                tpath = transcript_by_sid.get(sid) if sid else None
                if not sid:
                    sid = f"claude-pid-{pid}"
                if sid in existing_active or sid in discovered:
                    continue

                is_busy = _claude_transcript_is_busy(tpath, now_ts) if tpath else False
                discovered[sid] = {
                    "sessionId": sid,
                    "pid": pid,
                    "cwd": cwd,
                    "status": "busy" if is_busy else "idle",
                    "source": "sdk",
                }
    except OSError:
        pass

    return discovered


def kill_session(sid: str, base_dir: Path) -> bool:
    """Find the process backing a session ID, verify its identity, and terminate it cleanly."""
    sessions_dir = base_dir / "sessions"
    if not sessions_dir.exists():
        return False

    for p in sessions_dir.glob("*.json"):
        try:
            with open(p, "r", encoding="utf-8", errors="replace") as f:
                data = json.load(f)
        except Exception:
            continue
        if not isinstance(data, dict):
            continue
        if sanitize_plain_text(data.get("sessionId", ""), 100) != sid:
            continue

        pid = data.get("pid")
        proc_start = data.get("procStart")
        if pid is None or not is_claude_process(pid, proc_start):
            return False

        try:
            os.kill(int(pid), signal.SIGTERM)
            return True
        except Exception:
            return False

    return False


TRANSCRIPT_CACHE_VERSION = 3


def _extract_claude_user_prompt_text(content: Any) -> str:
    """Extract human prompt text from Claude user message content (ignoring tool_result blocks)."""
    if isinstance(content, str):
        return content.strip()
    if isinstance(content, list):
        parts: list[str] = []
        has_tool_result = False
        for item in content:
            if isinstance(item, dict):
                itype = item.get("type")
                if itype == "tool_result":
                    has_tool_result = True
                elif itype == "text" and isinstance(item.get("text"), str):
                    txt = item["text"].strip()
                    if txt:
                        parts.append(txt)
        if parts and not has_tool_result:
            return " ".join(parts)
    return ""


def parse_transcripts(
    projects_dir: Path,
    today_str: str = "",
    recent_dates: list[str] | None = None,
    default_model: str = "Claude (Default)",
    base_dir: Path | None = None
) -> tuple[Counter, dict[str, dict[str, Any]], list[dict[str, Any]], str, dict[str, int], dict[str, float], dict[str, Any]]:
    """Parse ~/.claude/projects/*/*.jsonl session transcripts with date-keyed incremental caching."""
    default_model = default_model or "Claude (Default)"
    tool_counter: Counter = Counter()
    models_stats: dict[str, dict[str, Any]] = {}
    latest_model = default_model
    session_step_counts: dict[str, int] = {}
    session_cwds: dict[str, str] = {}
    session_prompts: dict[str, dict[str, Any]] = {}
    daily_steps_total: Counter = Counter()
    today_tokens_by_model: dict[str, float] = {}
    today_cache_read_tokens: int = 0
    today_cache_creation_tokens: int = 0
    today_input_tokens: int = 0
    today_output_tokens: int = 0
    today_token_cost: float = 0.0
    session_subagents: dict[str, dict[str, Any]] = {}

    if not projects_dir.exists():
        extra_empty = {
            "todayCacheReadTokens": 0,
            "todayCacheCreationTokens": 0,
            "todayInputTokens": 0,
            "todayOutputTokens": 0,
            "todayCacheHitRate": 0.0,
            "todayTokenCost": 0.0,
            "sessionSubagents": {},
            "sessionCwds": {},
            "sessionPrompts": {},
            "dailySteps": {},
        }
        return tool_counter, models_stats, [], latest_model, session_step_counts, today_tokens_by_model, extra_empty

    recent_dates_set = set(recent_dates) if recent_dates else set()

    # Load date-keyed incremental transcript stats cache
    cache_file = (base_dir / "cache" / "claude_usage_transcript_cache.json") if base_dir else None
    prices_ver = pricing.version()
    cache: dict[str, Any] = {}
    if cache_file and cache_file.exists():
        try:
            with open(cache_file, "r", encoding="utf-8") as f:
                loaded = json.load(f)
            if (
                isinstance(loaded, dict)
                and loaded.get("_version") == TRANSCRIPT_CACHE_VERSION
                and loaded.get("_pricesVersion") == prices_ver
                and isinstance(loaded.get("files"), dict)
            ):
                cache = loaded["files"]
        except Exception:
            cache = {}

    cache_dirty = False
    seen_file_keys: set[str] = set()

    try:
        file_entries: list[tuple[float, int, Path, bool]] = []
        for p in projects_dir.glob("*/*.jsonl"):
            try:
                st = p.stat()
                file_entries.append((st.st_mtime, st.st_size, p, False))
            except OSError:
                continue
        for p in projects_dir.glob("*/*/subagents/*.jsonl"):
            try:
                st = p.stat()
                file_entries.append((st.st_mtime, st.st_size, p, True))
            except OSError:
                continue
        file_entries.sort(key=lambda item: item[0], reverse=True)

        found_latest_model = False

        for mtime, size, p, is_subagent_file in file_entries:
            conv_id = sanitize_plain_text(p.stem, 100)
            file_key = str(p)
            seen_file_keys.add(file_key)

            cached_entry = cache.get(file_key)
            if (
                isinstance(cached_entry, dict)
                and cached_entry.get("mtime") == mtime
                and cached_entry.get("size") == size
                and "tokens_by_date" in cached_entry
            ):
                entry_tools = cached_entry.get("tools", {})
                entry_model = cached_entry.get("model") or default_model
                steps_by_date = cached_entry.get("steps_by_date", {})
                prompts_by_date = cached_entry.get("prompts_by_date", {})
                total_steps = int(cached_entry.get("total_steps", 0))
                total_prompts = int(cached_entry.get("total_prompts", 0))
                tokens_by_date = cached_entry.get("tokens_by_date", {})
                input_by_date = cached_entry.get("input_by_date", {})
                output_by_date = cached_entry.get("output_by_date", {})
                cache_read_by_date = cached_entry.get("cache_read_by_date", {})
                cache_create_by_date = cached_entry.get("cache_create_by_date", {})
                cost_by_date = cached_entry.get("cost_by_date", {})
                model_tokens_by_date = cached_entry.get("model_tokens_by_date", {})
                file_cwd = cached_entry.get("cwd", "")
                file_first_prompt = cached_entry.get("first_prompt", "")
                file_last_prompt = cached_entry.get("last_prompt", "")
                file_is_subagent = bool(cached_entry.get("is_subagent", False))
                file_subagent_name = cached_entry.get("subagent_name", "")
                file_parent_conv_id = cached_entry.get("parent_conv_id", "")
            else:
                entry_tools = Counter()
                entry_model = default_model
                steps_by_date = Counter()
                prompts_by_date = Counter()
                total_steps = 0
                total_prompts = 0
                tokens_by_date = Counter()
                input_by_date = Counter()
                output_by_date = Counter()
                cache_read_by_date = Counter()
                cache_create_by_date = Counter()
                cost_by_date: dict[str, float] = {}
                model_tokens_by_date: dict[str, dict[str, int]] = {}
                file_cwd = ""
                file_first_prompt = ""
                file_last_prompt = ""
                file_is_subagent = False
                file_subagent_name = ""
                file_parent_conv_id = ""

                # Deduplicate streaming assistant chunks sharing the same message.id
                msg_chunks: dict[str, tuple[str, str, int, int, int, int]] = {}
                unkeyed_turns: list[tuple[str, str, int, int, int, int]] = []
                seen_tool_use_ids: set[str] = set()

                try:
                    with open(p, "r", encoding="utf-8", errors="replace") as f:
                        for line in f:
                            line = line.strip()
                            if not line:
                                continue
                            try:
                                entry = json.loads(line)
                            except Exception:
                                continue

                            if not file_cwd and isinstance(entry.get("cwd"), str) and entry["cwd"].strip():
                                file_cwd = sanitize_plain_text(entry["cwd"], 300)

                            entry_type = entry.get("type")
                            message = entry.get("message") or {}
                            created_at = entry.get("timestamp") or ""
                            entry_day = local_date_from_timestamp(created_at)

                            if entry.get("isSidechain") or entry.get("agentName") or entry.get("sourceToolAssistantUUID"):
                                file_is_subagent = True
                                if entry.get("agentName"):
                                    file_subagent_name = sanitize_plain_text(entry.get("agentName"), 80)
                                if entry.get("parentSessionId"):
                                    file_parent_conv_id = sanitize_plain_text(entry.get("parentSessionId"), 100)

                            if entry_type == "assistant" and isinstance(message, dict):
                                m = message.get("model")
                                if m and isinstance(m, str):
                                    clean_m = sanitize_plain_text(m, 80)
                                    if clean_m and clean_m != "<synthetic>":
                                        entry_model = clean_m
                                    turn_model = clean_m or entry_model
                                else:
                                    turn_model = entry_model

                                content = message.get("content") or []
                                if isinstance(content, list):
                                    for item in content:
                                        if isinstance(item, dict) and item.get("type") == "tool_use":
                                            tu_id = item.get("id")
                                            if isinstance(tu_id, str) and tu_id:
                                                if tu_id in seen_tool_use_ids:
                                                    continue
                                                seen_tool_use_ids.add(tu_id)
                                            fn_name = sanitize_plain_text(item.get("name") or "", 80)
                                            if fn_name:
                                                entry_tools[fn_name] += 1

                                usage = message.get("usage")
                                u_in = scanner_common.safe_int(usage.get("input_tokens"), 0) if isinstance(usage, dict) else 0
                                u_out = scanner_common.safe_int(usage.get("output_tokens"), 0) if isinstance(usage, dict) else 0
                                u_create = scanner_common.safe_int(usage.get("cache_creation_input_tokens"), 0) if isinstance(usage, dict) else 0
                                u_read = scanner_common.safe_int(usage.get("cache_read_input_tokens"), 0) if isinstance(usage, dict) else 0

                                msg_id = message.get("id")
                                if isinstance(msg_id, str) and msg_id:
                                    msg_chunks[msg_id] = (entry_day, turn_model, u_in, u_out, u_create, u_read)
                                else:
                                    unkeyed_turns.append((entry_day, turn_model, u_in, u_out, u_create, u_read))

                            elif entry_type == "user" and isinstance(message, dict):
                                if not entry.get("isMeta") and not entry.get("isSidechain"):
                                    p_txt = _extract_claude_user_prompt_text(message.get("content"))
                                    if p_txt:
                                        total_prompts += 1
                                        if entry_day:
                                            prompts_by_date[entry_day] += 1
                                        clean_p = sanitize_plain_text(p_txt, 250)
                                        if clean_p:
                                            if not file_first_prompt:
                                                file_first_prompt = clean_p[:150]
                                            file_last_prompt = clean_p
                except Exception:
                    continue

                for entry_day, turn_model, u_in, u_out, u_create, u_read in list(msg_chunks.values()) + unkeyed_turns:
                    total_steps += 1
                    tot = u_in + u_out + u_create + u_read
                    if entry_day:
                        steps_by_date[entry_day] += 1
                        if tot > 0:
                            input_by_date[entry_day] += u_in
                            output_by_date[entry_day] += u_out
                            cache_create_by_date[entry_day] += u_create
                            cache_read_by_date[entry_day] += u_read
                            tokens_by_date[entry_day] += tot
                            day_models = model_tokens_by_date.setdefault(entry_day, {})
                            day_models[turn_model] = day_models.get(turn_model, 0) + tot
                            cost_by_date[entry_day] = cost_by_date.get(entry_day, 0.0) + estimate_claude_token_cost(
                                turn_model, u_in, u_out, u_read, u_create
                            )

                cache[file_key] = {
                    "mtime": mtime,
                    "size": size,
                    "model": entry_model,
                    "cwd": file_cwd,
                    "first_prompt": file_first_prompt,
                    "last_prompt": file_last_prompt,
                    "tools": dict(entry_tools),
                    "steps_by_date": dict(steps_by_date),
                    "prompts_by_date": dict(prompts_by_date),
                    "total_steps": total_steps,
                    "total_prompts": total_prompts,
                    "tokens_by_date": dict(tokens_by_date),
                    "input_by_date": dict(input_by_date),
                    "output_by_date": dict(output_by_date),
                    "cache_read_by_date": dict(cache_read_by_date),
                    "cache_create_by_date": dict(cache_create_by_date),
                    "cost_by_date": cost_by_date,
                    "model_tokens_by_date": model_tokens_by_date,
                    "is_subagent": file_is_subagent,
                    "subagent_name": file_subagent_name,
                    "parent_conv_id": file_parent_conv_id,
                }
                cache_dirty = True

            session_step_counts[conv_id] = total_steps
            if file_cwd:
                session_cwds[conv_id] = file_cwd
            if not is_subagent_file and (prompts_by_date or file_first_prompt or file_last_prompt):
                session_prompts[conv_id] = {
                    "first": file_first_prompt,
                    "last": file_last_prompt,
                    "byDate": {str(k): int(v) for k, v in prompts_by_date.items() if k and int(v) > 0},
                    "total": int(total_prompts),
                }
            for d_k, s_cnt in steps_by_date.items():
                daily_steps_total[d_k] += int(s_cnt)

            if today_str:
                today_cache_read_tokens += int(cache_read_by_date.get(today_str, 0))
                today_cache_creation_tokens += int(cache_create_by_date.get(today_str, 0))
                today_input_tokens += int(input_by_date.get(today_str, 0))
                today_output_tokens += int(output_by_date.get(today_str, 0))
                today_token_cost += float(cost_by_date.get(today_str, 0.0))
                for m_k, m_tok in (model_tokens_by_date.get(today_str) or {}).items():
                    today_tokens_by_model[m_k] = today_tokens_by_model.get(m_k, 0) + int(m_tok)

            if file_is_subagent:
                session_subagents[conv_id] = {
                    "isSubagent": True,
                    "agentName": file_subagent_name,
                    "parentConversationId": file_parent_conv_id,
                }

            if not found_latest_model and entry_model:
                latest_model = entry_model
                found_latest_model = True

            for fn_name, cnt in entry_tools.items():
                tool_counter[fn_name] += cnt

            if entry_model not in models_stats:
                models_stats[entry_model] = {
                    "name": entry_model,
                    "prompts": 0,
                    "steps": 0,
                    "todayPrompts": 0,
                    "todaySteps": 0,
                    "weekPrompts": 0,
                    "weekSteps": 0,
                    "sessions": set(),
                    "todaySessions": set(),
                    "weekSessions": set(),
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

            models_stats[entry_model]["sessions"].add(conv_id)
            if today_s > 0 or today_p > 0:
                models_stats[entry_model]["todaySessions"].add(conv_id)
            if week_s > 0 or week_p > 0:
                models_stats[entry_model]["weekSessions"].add(conv_id)

    except Exception:
        pass

    # Evict deleted files and save cache atomically
    stale_keys = [k for k in cache if k not in seen_file_keys]
    if stale_keys:
        for k in stale_keys:
            cache.pop(k, None)
        cache_dirty = True

    if cache_dirty and cache_file:
        try:
            scanner_common.ensure_private_dir(cache_file.parent)
            scanner_common.atomic_write_json(
                cache_file,
                {"_version": TRANSCRIPT_CACHE_VERSION, "_pricesVersion": prices_ver, "files": cache},
                mode=0o600,
                allow_nan=False,
            )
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
        if "opus" in m_lower:
            m_color = "#A855F7"
        elif "haiku" in m_lower:
            m_color = "#38BDF8"
        else:
            m_color = "#D97757"

        entry = {
            "name": clean_model_name,
            "prompts": p_count,
            "steps": s_count,
            "todayPrompts": data.get("todayPrompts", 0),
            "todaySteps": data.get("todaySteps", 0),
            "todayTokens": int(today_tokens_by_model.get(clean_model_name, today_tokens_by_model.get(m, 0))),
            "todaySessions": len(data.get("todaySessions", set())),
            "weekPrompts": data.get("weekPrompts", 0),
            "weekSteps": data.get("weekSteps", 0),
            "weekSessions": len(data.get("weekSessions", set())),
            "sessions": len(data["sessions"]),
            "shareFraction": share_frac,
            "sharePercent": share_pct,
            "color": m_color,
            "inputTokens": 0,
            "outputTokens": 0
        }
        formatted_models[clean_model_name] = entry
        model_list.append(entry)

    cache_denom = today_cache_read_tokens + today_cache_creation_tokens + today_input_tokens
    today_cache_hit_rate = round((today_cache_read_tokens / cache_denom) * 100.0, 1) if cache_denom > 0 else 0.0
    extra_stats = {
        "todayCacheReadTokens": today_cache_read_tokens,
        "todayCacheCreationTokens": today_cache_creation_tokens,
        "todayInputTokens": today_input_tokens,
        "todayOutputTokens": today_output_tokens,
        "todayCacheHitRate": today_cache_hit_rate,
        "todayTokenCost": round(today_token_cost, 4),
        "sessionSubagents": session_subagents,
        "sessionCwds": session_cwds,
        "sessionPrompts": session_prompts,
        "dailySteps": dict(daily_steps_total),
    }

    return tool_counter, formatted_models, model_list, latest_model, session_step_counts, today_tokens_by_model, extra_stats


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
    snapshots_path = base_dir / "cache" / "claude_usage_quota_snapshots.json"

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

    # Compute burn rate per bucket (% used per hour)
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
    backoff_file = base_dir / "cache" / "claude_usage_quota_backoff.json"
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
    backoff_file = base_dir / "cache" / "claude_usage_quota_backoff.json"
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
    backoff_file = base_dir / "cache" / "claude_usage_quota_backoff.json"
    try:
        backoff_file.unlink(missing_ok=True)
    except Exception:
        pass


def resolve_agent_collector_bin() -> str:
    """Resolve Omarchy's own first-party Claude usage collector.

    `omarchy-agent-usage-claude` ships with Omarchy (it backs the built-in Agents panel) and
    hits Anthropic's authoritative OAuth usage endpoint directly using the access token from
    `~/.claude/.credentials.json` — real per-window percentages and reset times, including any
    model-scoped limits (e.g. an Opus-only weekly cap), with no text-scraping involved.
    """
    return os.environ.get("CLAUDE_USAGE_AGENT_COLLECTOR") or shutil.which("omarchy-agent-usage-claude") or "omarchy-agent-usage-claude"


def _slugify(label: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", label.strip().lower()).strip("-")
    return slug or "limit"


def query_agent_collector_record(collector_bin: str, timeout: float = 15.0) -> tuple[dict[str, Any] | None, str]:
    """Run `omarchy-agent-usage-claude --limits-only` and return (parsed_record, error_detail)."""
    try:
        res = subprocess.run(
            [collector_bin, "--limits-only"],
            capture_output=True, text=True, timeout=timeout,
        )
        if res.returncode != 0:
            detail = sanitize_plain_text(res.stderr or res.stdout or f"exit code {res.returncode}", 120)
            return None, detail
        record = json.loads(res.stdout)
        if isinstance(record, dict):
            return record, ""
        return None, "collector returned non-object JSON"
    except subprocess.TimeoutExpired:
        return None, "omarchy-agent-usage-claude timed out"
    except FileNotFoundError:
        return None, "omarchy-agent-usage-claude not found"
    except Exception as e:
        return None, sanitize_plain_text(str(e), 120)


def parse_agent_collector_limits(record: dict[str, Any]) -> dict[str, Any]:
    """Turn the collector's `limits` array (`[{"label","percent","resetsAt"}, ...]`) into the
    same {"groups": [...]} shape the rest of the quota pipeline (burn rate, forecast, caching)
    already expects. `percent` is the fraction of the window already used (0..1).
    """
    entries = record.get("limits") if isinstance(record, dict) else None
    if not isinstance(entries, list) or not entries:
        return {"groups": []}

    buckets: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        label = sanitize_plain_text(entry.get("label") or entry.get("title") or "", 100)
        if not label:
            continue
        try:
            percent_used = float(entry.get("percent"))
        except (TypeError, ValueError):
            continue
        remaining_fraction = max(0.0, min(1.0, 1.0 - percent_used))

        # Only the plain "Session (5-hour)" / "Weekly (7-day)" / "Monthly (...)" labels the
        # collector always reports get the generic id — matched by their fixed leading word, not
        # by substring, so a model-scoped label like "Opus Weekly" (model name first) gets its
        # own slug instead of colliding with the generic weekly bucket.
        label_lower = label.lower()
        if label_lower.startswith("session"):
            bucket_id, window = "session", "session"
        elif label_lower.startswith("week"):
            bucket_id, window = "weekly", "weekly"
        elif label_lower.startswith("month"):
            bucket_id, window = "monthly", "monthly"
        else:
            bucket_id = _slugify(label)
            if "week" in label_lower:
                window = "weekly"
            elif "month" in label_lower:
                window = "monthly"
            elif "session" in label_lower or "hour" in label_lower:
                window = "session"
            else:
                window = ""

        # Two distinct scoped limits can still collide on their slug (rare) — disambiguate
        # instead of silently dropping one.
        base_id, n = bucket_id, 2
        while bucket_id in seen_ids:
            bucket_id = f"{base_id}-{n}"
            n += 1
        seen_ids.add(bucket_id)

        buckets.append({
            "id": bucket_id,
            "name": label,
            "window": window,
            "remaining_fraction": remaining_fraction,
            "reset_time": sanitize_plain_text(entry.get("resetsAt") or "", 60),
            "description": label
        })

    if not buckets:
        return {"groups": []}

    return {
        "groups": [{
            "name": "Claude Usage",
            "description": "From Omarchy's omarchy-agent-usage-claude collector",
            "buckets": buckets
        }],
        "tierLabel": sanitize_plain_text(record.get("tierLabel") or "", 40)
    }


def bg_refresh_quota(base_dir: Path) -> None:
    """Worker function executed in background to fetch quota without blocking a scan."""
    cache_path = base_dir / "cache" / "claude_usage_quota_cache.json"
    flag_file = base_dir / "cache" / "claude_usage_quota_refresh.flag"
    try:
        record, err_detail = query_agent_collector_record(resolve_agent_collector_bin())
        if record is not None:
            parsed = parse_agent_collector_limits(record)
            if parsed.get("groups"):
                scanner_common.ensure_private_dir(cache_path.parent)
                scanner_common.atomic_write_json(cache_path, parsed, mode=0o600, allow_nan=False)
                update_quota_snapshots(base_dir, parsed["groups"], record_new=True)
                record_quota_success(base_dir)
                return
            record_quota_failure(base_dir, record.get("authHelpText") or "omarchy-agent-usage-claude returned no limits")
            return
        record_quota_failure(base_dir, err_detail or "omarchy-agent-usage-claude failed")
    except Exception as e:
        record_quota_failure(base_dir, str(e))
    finally:
        try:
            flag_file.unlink(missing_ok=True)
        except Exception:
            pass


def trigger_bg_quota_refresh(base_dir: Path) -> None:
    """Launch detached background process to refresh quota cache without stalling scans."""
    in_backoff, _ = get_quota_backoff(base_dir)
    if in_backoff:
        return

    flag_file = base_dir / "cache" / "claude_usage_quota_refresh.flag"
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


def fetch_claude_usage_quota(base_dir: Path, force: bool = False) -> dict[str, Any]:
    """Fetch session/weekly (and any model-scoped) quota via Omarchy's own
    `omarchy-agent-usage-claude --limits-only` collector, with caching and failure backoff.

    Serves a short-lived cache instantly, kicks off a detached background refresh once it goes
    stale (>180s), and only blocks the caller on a synchronous query when there is no cache yet
    or a refresh was forced.
    """
    cache_path = base_dir / "cache" / "claude_usage_quota_cache.json"
    cache_path.parent.mkdir(parents=True, exist_ok=True)

    # 1. Read from cache if not forcing refresh
    if not force and cache_path.exists():
        try:
            age = time.time() - cache_path.stat().st_mtime
            with open(cache_path, "r", encoding="utf-8") as f:
                data = json.load(f)
                if isinstance(data, dict) and data.get("groups"):
                    if age > 180:
                        trigger_bg_quota_refresh(base_dir)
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

    # 3. Synchronous query (first run, forced refresh, or cache missing and not in backoff)
    record, err_detail = query_agent_collector_record(resolve_agent_collector_bin())
    if record is not None:
        parsed = parse_agent_collector_limits(record)
        if parsed.get("groups"):
            try:
                scanner_common.ensure_private_dir(cache_path.parent)
                scanner_common.atomic_write_json(cache_path, parsed, mode=0o600, allow_nan=False)
                update_quota_snapshots(base_dir, parsed["groups"], record_new=True)
                record_quota_success(base_dir)
            except Exception:
                pass
            return parsed
        record_quota_failure(base_dir, record.get("authHelpText") or "omarchy-agent-usage-claude returned no limits")
    else:
        record_quota_failure(base_dir, err_detail or "omarchy-agent-usage-claude failed")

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


_BUCKET_LABELS = {"weekly": "Weekly Limit", "session": "Session Limit", "monthly": "Monthly Limit"}
_BUCKET_ORDER = {"weekly": 0, "session": 1}


def format_quota_groups(raw_data: dict[str, Any], base_dir: Path | None = None) -> list[dict[str, Any]]:
    """Format quota group and bucket metrics for QML consumption with burn rate and forecast.

    `raw_data` normally comes from `fetch_claude_usage_quota`, which reads the real limits
    (session, weekly, and any model-scoped windows) straight from Omarchy's own
    `omarchy-agent-usage-claude` collector. This placeholder is only used before the first
    successful query completes, or if it keeps failing (e.g. `claude auth login` is needed).
    """
    groups = raw_data.get("groups", [])
    burn_rates = {}
    if base_dir and groups:
        burn_rates = update_quota_snapshots(base_dir, groups)

    if not groups:
        return [
            {
                "name": "Claude Usage",
                "description": "From Omarchy's omarchy-agent-usage-claude collector",
                "color": "#D97757",
                "placeholder": True,
                "buckets": [
                    {
                        "id": "weekly",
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
                        "id": "session",
                        "name": "Session Limit Remaining",
                        "label": "Session Limit",
                        "window": "session",
                        "placeholder": True,
                        "remainingFraction": 1.0,
                        "remainingPercent": 100,
                        "usedPercent": 0,
                        "resetTime": "",
                        "description": "Current session window",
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
        g_color = "#D97757"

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

            # The generic Session/Weekly/Monthly buckets get a fixed display label; anything
            # else (a model-scoped limit like "Opus Weekly") keeps its own descriptive name so
            # it doesn't collide visually with the generic bucket for the same window.
            label = _BUCKET_LABELS.get(b_id, b_name)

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

        # Weekly, then Session, then any model-scoped limits in the order the collector gave them
        buckets.sort(key=lambda b: _BUCKET_ORDER.get(b["id"], 2))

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
    import fcntl

    if not quota_groups:
        return

    cache_dir = base_dir / "cache"
    cache_dir.mkdir(parents=True, exist_ok=True)
    lock_path = cache_dir / "claude_usage_quota_notification.lock"
    state_path = cache_dir / "claude_usage_quota_notification_state.json"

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
                    headline = f"Claude Quota Replenished ({g_name})"
                    details = f"{g_name} limits have reset and are ready to use."
                    cmd = [
                        "omarchy-notification-send",
                        "--app-name", "claude-usage",
                        "-u", "normal",
                        "-g", "󰚩",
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
                headline = f"Claude Quota Low ({min_pct}% remaining)"
                details = f"{g_name}: {', '.join(low_buckets)} remaining."
                urgency = "critical" if min_pct <= 5 else "normal"

                cmd = [
                    "omarchy-notification-send",
                    "--app-name", "claude-usage",
                    "-u", urgency,
                    "-g", "󰚩",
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


def scan(base_dir: Path, force: bool = False, alert_threshold: int | None = None) -> dict[str, Any]:
    if not base_dir.exists():
        return empty_result(base_dir)

    # Deduplicate concurrent scans across multi-monitor setups (TTL: 1.5s)
    scan_cache_path = base_dir / "cache" / "claude_usage_scanner_cache.json"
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
    sessions_dir = base_dir / "sessions"
    projects_dir = base_dir / "projects"

    today_date = dt.datetime.now().date()
    today_str = date_string(today_date)
    recent_dates = recent_date_strings()

    # 0. Read user configured default model from settings.json
    configured_model = read_configured_model(base_dir)

    # 1. Active sessions (also prunes stale session files whose pid has exited)
    # 1. Read active sessions from ~/.claude/sessions/*.json (+ live headless/SDK Claude procs e.g. T3 Code)
    active_sessions_map = read_active_sessions(sessions_dir)
    is_default_base = False
    try:
        is_default_base = base_dir.resolve() == default_base_dir().resolve()
    except OSError:
        is_default_base = False
    if is_default_base:
        sdk_active = detect_running_claude_sdk_sessions(projects_dir, active_sessions_map)
        for sid_k, info in sdk_active.items():
            active_sessions_map.setdefault(sid_k, info)

    # 2. Parse History JSONL
    daily_prompts, total_prompts_hist, recent_prompts, ws_counter = parse_history_file(history_path, recent_dates)
    history_conv_ids = {p.get("conversationId", "") for p in recent_prompts if p.get("conversationId")}

    # 3. Parse Transcripts for Tool Calls, Models & Model List (cached & incremental)
    tool_counter, model_usage_dict, model_list, latest_model, session_step_counts, today_tokens_by_model, extra_stats = parse_transcripts(
        projects_dir, today_str, recent_dates, default_model=configured_model, base_dir=base_dir
    )

    # Merge prompt counts from transcripts that were not recorded in history.jsonl (e.g., T3 Code / SDK)
    session_prompts_map = extra_stats.get("sessionPrompts") or {}
    for cid_p, pinfo in session_prompts_map.items():
        if cid_p in history_conv_ids:
            continue
        total_prompts_hist += int(pinfo.get("total", 0))
        for day_k, cnt in (pinfo.get("byDate") or {}).items():
            if day_k in daily_prompts:
                daily_prompts[day_k] += int(cnt)

    # 4. Fetch real quota data via omarchy-agent-usage-claude (cached, with background refresh)
    raw_quota = fetch_claude_usage_quota(base_dir, force=force)
    quota_groups = format_quota_groups(raw_quota, base_dir=base_dir)
    tier_label = sanitize_plain_text(raw_quota.get("tierLabel") or "", 40) or "Anthropic"

    if alert_threshold is not None:
        check_and_send_quota_notifications(base_dir, quota_groups, threshold_pct=alert_threshold)

    # 5. Build Unified Session Registry
    conv_map: dict[str, dict[str, Any]] = {}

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
                "agentName": "Claude Code"
            }
        else:
            if display:
                conv_map[cid]["lastPrompt"] = display
                if not conv_map[cid].get("firstPrompt"):
                    conv_map[cid]["firstPrompt"] = display
            conv_map[cid]["timestamp"] = max(conv_map[cid]["timestamp"], ts_sec)
            if ws:
                conv_map[cid]["workspace"] = ws

    # (b) Merge in step counts, real cwd, and file modification time from parsed transcripts
    session_cwds = extra_stats.get("sessionCwds") or {}
    if projects_dir.exists():
        try:
            for tfile in projects_dir.glob("*/*.jsonl"):
                cid = sanitize_plain_text(tfile.stem, 100)
                if not cid:
                    continue
                try:
                    mtime = tfile.stat().st_mtime
                except OSError:
                    continue
                step_count = session_step_counts.get(cid, 0)
                real_cwd = session_cwds.get(cid) or sanitize_plain_text(str(tfile.parent.name).lstrip("-").replace("-", "/"), 300)

                if cid not in conv_map:
                    sp = session_prompts_map.get(cid) or {}
                    conv_map[cid] = {
                        "conversationId": cid,
                        "firstPrompt": sp.get("first") or f"Session {cid[:8]}",
                        "lastPrompt": sp.get("last") or sp.get("first") or "Session",
                        "workspace": real_cwd,
                        "timestamp": mtime,
                        "stepCount": step_count,
                        "agentName": "Claude Code"
                    }
                else:
                    conv_map[cid]["stepCount"] = max(conv_map[cid].get("stepCount", 0), step_count)
                    if session_cwds.get(cid) and not conv_map[cid].get("workspace"):
                        conv_map[cid]["workspace"] = session_cwds[cid]
                conv_map[cid]["mtime"] = max(conv_map[cid].get("timestamp", 0), mtime)
        except Exception:
            pass

    # (c) Ensure actively-running sessions are represented even without prompt/transcript history yet
    for cid, sess in active_sessions_map.items():
        cwd = sanitize_plain_text(sess.get("cwd", ""), 300)
        if cid not in conv_map:
            now_sec = dt.datetime.now().timestamp()
            conv_map[cid] = {
                "conversationId": cid,
                "firstPrompt": f"Session {cid[:8]}",
                "lastPrompt": "Active Session",
                "workspace": cwd,
                "timestamp": now_sec,
                "mtime": now_sec,
                "stepCount": 0,
                "agentName": "Claude Code"
            }
        elif cwd and not conv_map[cid].get("workspace"):
            conv_map[cid]["workspace"] = cwd

    active_lock_ids = set(active_sessions_map.keys())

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
            is_working = active_sessions_map.get(cid, {}).get("status") == "busy"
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

        is_sub = False
        s_agent_name = item.get("agentName", "Claude Code")
        sub_info = extra_stats.get("sessionSubagents", {}).get(cid)
        parent_cid = ""
        if sub_info:
            is_sub = True
            if sub_info.get("agentName"):
                s_agent_name = sub_info["agentName"]
            if sub_info.get("parentConversationId"):
                parent_cid = sub_info["parentConversationId"]

        active_info = active_sessions_map.get(cid, {}) if is_active else {}
        sess_pid = active_info.get("pid")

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
            "agentName": s_agent_name,
            "notFullyIdle": is_working,
            "killed": False,
            "isActive": is_active,
            "pid": int(sess_pid) if sess_pid and str(sess_pid).isdigit() else None,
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

    # 6. Build recent days breakdown using real per-day transcript step counts
    recent_days_data = []
    weekly_prompts = 0
    daily_steps = extra_stats.get("dailySteps") or {}
    for day in recent_dates:
        p_count = daily_prompts.get(day, 0)
        weekly_prompts += p_count
        recent_days_data.append({
            "date": day,
            "messageCount": p_count,
            "prompts": p_count,
            "steps": int(daily_steps.get(day, 0))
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
                "color": b.get("color", "#D97757"),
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

    quota_cache_path = base_dir / "cache" / "claude_usage_quota_cache.json"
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
        "id": "claude",
        "name": "Claude Code",
        "ready": True,
        "active": has_active_session,
        "activeStatus": active_status,
        "hasActiveSession": has_active_session,
        "hasLocalStats": True,
        "tierLabel": tier_label,
        "currentModel": clean_latest_model,
        "todayPrompts": daily_prompts.get(today_str, 0),
        "todaySessions": today_db_sessions or (1 if has_active_session else 0),
        "todaySteps": today_db_steps,
        "todayTotalTokens": today_total_tokens,
        "todayTokenCost": round(float(extra_stats.get("todayTokenCost", 0.0)), 2),
        "todayTokensByModel": today_tokens_by_model_clean,
        "todayCacheReadTokens": extra_stats.get("todayCacheReadTokens", 0),
        "todayCacheCreationTokens": extra_stats.get("todayCacheCreationTokens", 0),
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


scan_claude = scan


def main() -> None:
    parser = argparse.ArgumentParser(description="Claude Code Usage Scanner")
    parser.add_argument("path", nargs="?", default=None, help="Path to ~/.claude")
    parser.add_argument("--json", action="store_true", help="Emit JSON output")
    parser.add_argument("--force", action="store_true", help="Bypass cache and force refresh")
    parser.add_argument("--kill", type=str, default=None, help="Kill the running session by session ID")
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
