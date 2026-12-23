#!/usr/bin/env python3
"""Unified Agent Hub Scanner.

Runs Claude Code, Antigravity, and Codex scanners concurrently, aggregating session,
prompt, token, tool, and quota telemetry into a unified contract for the
Omarchy Agent Hub bar widget.
"""

from __future__ import annotations

import argparse
import concurrent.futures
import datetime as dt
import json
import os
import sys
import time
from pathlib import Path
from typing import Any

# Ensure script directory is on path for provider scanner imports
SCRIPTS_DIR = Path(__file__).resolve().parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

try:
    import claude_scanner
    import antigravity_scanner
    import codex_scanner
    import quota_pace
    import quota_alerts
    import quota_status
    import spend_summary
    import pricing
    import scanner_common
except ImportError:
    from scripts import claude_scanner, antigravity_scanner, codex_scanner
    from scripts import quota_pace, quota_alerts, quota_status, spend_summary, pricing
    from scripts import scanner_common

SCAN_TIMEOUT_S = 25.0


def default_cache_dir() -> Path:
    base = os.environ.get("XDG_CACHE_HOME") or os.path.expanduser("~/.cache")
    return Path(base) / "agent-hub"


def sanitize_plain_text(val: Any, max_len: int = 250) -> str:
    return scanner_common.sanitize_plain_text(val, max_len=max_len)


def annotate_sessions(
    sessions: list[dict[str, Any]],
    agent_id: str,
    agent_name: str,
    agent_color: str,
    agent_icon: str,
) -> list[dict[str, Any]]:
    annotated = []
    for s in sessions:
        item = dict(s)
        item["agentId"] = agent_id
        item["agentName"] = agent_name
        item["agentColor"] = agent_color
        item["agentIcon"] = agent_icon
        annotated.append(item)
    return annotated


def group_session_hierarchy(sessions: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Group subagent sessions hierarchically directly under their parent sessions."""
    return scanner_common.group_session_hierarchy(sessions)


def normalize_combined_tools(
    claude_tools: dict[str, int],
    antigravity_tools: dict[str, int],
    codex_tools: dict[str, int] | None = None,
) -> dict[str, int]:
    """Combine and normalize tool executions across Claude Code, Antigravity, and Codex."""
    cx = codex_tools or {}
    norm = {
        "Terminal / Commands": claude_tools.get("Bash", 0) + antigravity_tools.get("run_command", 0) + cx.get("bash", 0) + cx.get("exec_command", 0) + cx.get("terminal", 0) + cx.get("execute_code", 0),
        "File Viewing / Reading": claude_tools.get("Read", 0) + antigravity_tools.get("view_file", 0) + cx.get("read_file", 0) + cx.get("view_file", 0),
        "File Editing": claude_tools.get("Edit", 0) + antigravity_tools.get("replace_file_content", 0) + cx.get("edit_file", 0) + cx.get("patch_file", 0) + cx.get("patch", 0),
        "File Writing": claude_tools.get("Write", 0) + antigravity_tools.get("write_to_file", 0) + cx.get("write_file", 0),
        "Code & File Search": claude_tools.get("Grep", 0) + claude_tools.get("Glob", 0) + antigravity_tools.get("grep_search", 0) + antigravity_tools.get("find_by_name", 0) + cx.get("file_search", 0) + cx.get("grep", 0) + cx.get("search_files", 0),
        "Subagents & Tasks": claude_tools.get("Agent", 0) + claude_tools.get("Task", 0) + antigravity_tools.get("invoke_subagent", 0) + antigravity_tools.get("manage_task", 0),
        "Web & Online Search": claude_tools.get("WebFetch", 0) + claude_tools.get("WebSearch", 0) + antigravity_tools.get("search_web", 0) + antigravity_tools.get("read_url_content", 0) + cx.get("web_search", 0) + cx.get("web_extract", 0),
    }
    for k, v in claude_tools.items():
        if k not in ("Bash", "Read", "Edit", "Write", "Grep", "Glob", "Agent", "Task", "WebFetch", "WebSearch"):
            norm[f"Claude: {k}"] = v
    for k, v in antigravity_tools.items():
        if k not in ("run_command", "view_file", "replace_file_content", "write_to_file", "grep_search", "find_by_name", "invoke_subagent", "manage_task", "search_web", "read_url_content"):
            norm[f"Antigravity: {k}"] = v
    for k, v in cx.items():
        if k not in ("bash", "exec_command", "terminal", "execute_code", "read_file", "view_file", "edit_file", "patch_file", "patch", "write_file", "file_search", "grep", "search_files", "web_search", "web_extract"):
            norm[f"Codex: {k}"] = v

    return {k: v for k, v in sorted(norm.items(), key=lambda x: x[1], reverse=True) if v > 0}


def merge_recent_days(*day_lists: list[dict[str, Any]]) -> list[dict[str, Any]]:
    merged: dict[str, dict[str, Any]] = {}
    for d_list in day_lists:
        for d in (d_list or []):
            date = d.get("date", "")
            if not date:
                continue
            p = int(d.get("messageCount") or d.get("prompts") or 0)
            s = int(d.get("steps", 0))
            if date in merged:
                merged[date]["messageCount"] += p
                merged[date]["prompts"] += p
                merged[date]["steps"] += s
            else:
                merged[date] = {
                    "date": date,
                    "messageCount": p,
                    "prompts": p,
                    "steps": s,
                }
    return [merged[k] for k in sorted(merged.keys())]


def _cache_key(enable_claude: bool, enable_antigravity: bool, enable_codex: bool) -> str:
    return f"c{int(enable_claude)}a{int(enable_antigravity)}x{int(enable_codex)}"


def _safe_sample_age(payload: dict[str, Any], now: float) -> float | None:
    ms = payload.get("quotaUpdatedMs")
    try:
        if ms and float(ms) > 0:
            age = now - (float(ms) / 1000.0)
            return max(0.0, age)
    except (TypeError, ValueError):
        pass
    return None


def scan_hub(
    enable_claude: bool = True,
    enable_antigravity: bool = True,
    enable_codex: bool = True,
    force: bool = False,
    alert_threshold: int | None = None,
    crit_threshold: int | None = None,
    notify_replenish: bool = True,
    enable_live_pricing: bool = True,
) -> dict[str, Any]:
    """Scan every enabled agent and consolidate telemetry.

    ``alert_threshold`` is the warning level (percent left); passing it enables
    desktop quota alerts. ``crit_threshold`` is the critical level.
    """
    cache_dir = default_cache_dir()
    mask = _cache_key(enable_claude, enable_antigravity, enable_codex)
    cache_file = cache_dir / f"hub_scanner_cache_{mask}.json"
    now = time.time()

    # Multi-monitor scan deduplication (TTL: 1.5s), scoped to the same agent mask
    if not force and cache_file.exists():
        try:
            mtime = cache_file.stat().st_mtime
            if 0 <= now - mtime < 1.5:
                with open(cache_file, "r", encoding="utf-8") as f:
                    cached = json.load(f)
                if isinstance(cached, dict) and cached.get("ready"):
                    return cached
        except Exception:
            pass

    # Pre-warm pricing tables on the main thread before spawning worker threads
    pricing.ensure_fresh(cache_dir, enabled=enable_live_pricing)
    pricing._tables_for()

    claude_data: dict[str, Any] = {}
    antigravity_data: dict[str, Any] = {}
    codex_data: dict[str, Any] = {}
    scanner_errors: dict[str, str] = {}

    def fetch_claude() -> dict[str, Any]:
        return claude_scanner.scan(claude_scanner.default_base_dir(), force=force)

    def fetch_antigravity() -> dict[str, Any]:
        return antigravity_scanner.scan(antigravity_scanner.default_base_dir(), force=force)

    def fetch_codex() -> dict[str, Any]:
        return codex_scanner.scan(codex_scanner.default_base_dir(), force=force)

    executor = concurrent.futures.ThreadPoolExecutor(max_workers=3)
    futures: dict[str, concurrent.futures.Future[dict[str, Any]]] = {}
    try:
        if enable_claude:
            futures["claude"] = executor.submit(fetch_claude)
        if enable_antigravity:
            futures["antigravity"] = executor.submit(fetch_antigravity)
        if enable_codex:
            futures["codex"] = executor.submit(fetch_codex)

        done, not_done = concurrent.futures.wait(futures.values(), timeout=SCAN_TIMEOUT_S)

        empty_factories = {
            "claude": claude_scanner.empty_result,
            "antigravity": antigravity_scanner.empty_result,
            "codex": codex_scanner.empty_result,
        }
        results_by_agent: dict[str, dict[str, Any]] = {}
        for agent_id, factory in empty_factories.items():
            fut = futures.get(agent_id)
            if fut is None:
                results_by_agent[agent_id] = factory()
            elif fut in not_done:
                fut.cancel()
                err_msg = f"Timed out after {int(SCAN_TIMEOUT_S)}s"
                scanner_errors[agent_id] = err_msg
                empty = factory()
                empty["usageStatusText"] = f"Error: {err_msg}"
                results_by_agent[agent_id] = empty
            else:
                try:
                    results_by_agent[agent_id] = fut.result()
                except Exception as e:
                    scanner_errors[agent_id] = str(e)
                    empty = factory()
                    empty["usageStatusText"] = f"Error: {e}"
                    results_by_agent[agent_id] = empty

        claude_data = results_by_agent["claude"]
        antigravity_data = results_by_agent["antigravity"]
        codex_data = results_by_agent["codex"]
    finally:
        # Never block process exit waiting on a hung scanner thread
        executor.shutdown(wait=False, cancel_futures=True)

    # Only synthesize todayTokenCost when the key is literally missing/None
    # (never override intentional $0.0 from unknown/synthetic models or sub-cent rounds)
    for a_data, cost_func, def_model in [
        (claude_data, claude_scanner.estimate_claude_token_cost, "Claude (Default)"),
        (antigravity_data, antigravity_scanner.estimate_antigravity_token_cost, "Gemini 3.8 Flash (High)"),
        (codex_data, codex_scanner.estimate_codex_token_cost, "GPT-6 Luna"),
    ]:
        if a_data.get("todayTokenCost") is None:
            tok = int(a_data.get("todayTotalTokens", 0) or 0)
            if tok > 0:
                inp = int(a_data.get("todayInputTokens", 0) or 0)
                out = int(a_data.get("todayOutputTokens", 0) or 0)
                cread = int(a_data.get("todayCacheReadTokens", 0) or 0)
                cwrite = int(a_data.get("todayCacheCreationTokens", 0) or 0)
                if inp == 0 and out == 0 and cread == 0 and cwrite == 0:
                    inp, out = int(tok * 0.8), int(tok * 0.2)
                model_name = a_data.get("currentModel") or def_model
                a_data["todayTokenCost"] = round(cost_func(model_name, inp, out, cread, cwrite), 2)
            else:
                a_data["todayTokenCost"] = 0.0

    # Determine overall activity state (working requires active)
    claude_active = bool(claude_data.get("hasActiveSession", False))
    claude_working = claude_active and (claude_data.get("activeStatus") == "Working")
    agy_active = bool(antigravity_data.get("hasActiveSession", False))
    agy_working = agy_active and (antigravity_data.get("activeStatus") == "Working")
    codex_active = bool(codex_data.get("hasActiveSession", False))
    codex_working = codex_active and (codex_data.get("activeStatus") == "Working")

    has_active = claude_active or agy_active or codex_active
    if claude_working or agy_working or codex_working:
        overall_status = "Working"
    elif has_active:
        overall_status = "Waiting"
    else:
        overall_status = "Idle"

    # Annotate active sessions with agent branding
    c_active_sessions = annotate_sessions(
        claude_data.get("activeSessions", []),
        agent_id="claude",
        agent_name="Claude Code",
        agent_color="#D97757",
        agent_icon="assets/claude.svg",
    )
    a_active_sessions = annotate_sessions(
        antigravity_data.get("activeSessions", []),
        agent_id="antigravity",
        agent_name="Antigravity",
        agent_color="#38BDF8",
        agent_icon="assets/antigravity.svg",
    )
    x_active_sessions = annotate_sessions(
        codex_data.get("activeSessions", []),
        agent_id="codex",
        agent_name="Codex",
        agent_color="#10A37F",
        agent_icon="assets/codex.svg",
    )
    active_sessions = c_active_sessions + a_active_sessions + x_active_sessions

    agent_states = {
        "claude": {
            "active": claude_active,
            "working": claude_working,
            "waiting": claude_active and not claude_working,
            "status": "Working" if claude_working else ("Waiting" if claude_active else "Idle"),
            "count": len(c_active_sessions),
            "color": "#D97757",
            "name": "Claude Code",
        },
        "antigravity": {
            "active": agy_active,
            "working": agy_working,
            "waiting": agy_active and not agy_working,
            "status": "Working" if agy_working else ("Waiting" if agy_active else "Idle"),
            "count": len(a_active_sessions),
            "color": "#38BDF8",
            "name": "Google Antigravity",
        },
        "codex": {
            "active": codex_active,
            "working": codex_working,
            "waiting": codex_active and not codex_working,
            "status": "Working" if codex_working else ("Waiting" if codex_active else "Idle"),
            "count": len(x_active_sessions),
            "color": "#10A37F",
            "name": "OpenAI Codex",
        },
    }

    c_recent_sessions = annotate_sessions(
        claude_data.get("recentSessions", []),
        agent_id="claude",
        agent_name="Claude Code",
        agent_color="#D97757",
        agent_icon="assets/claude.svg",
    )
    a_recent_sessions = annotate_sessions(
        antigravity_data.get("recentSessions", []),
        agent_id="antigravity",
        agent_name="Antigravity",
        agent_color="#38BDF8",
        agent_icon="assets/antigravity.svg",
    )
    x_recent_sessions = annotate_sessions(
        codex_data.get("recentSessions", []),
        agent_id="codex",
        agent_name="Codex",
        agent_color="#10A37F",
        agent_icon="assets/codex.svg",
    )

    def session_sort_key(s: dict[str, Any]) -> tuple[int, float]:
        is_act = 1 if s.get("isActive") else 0
        ts = scanner_common.safe_float(s.get("timestamp"), 0.0) or 0.0
        lm = s.get("lastModified") or ""
        if lm:
            lm_sec = scanner_common.normalize_timestamp_seconds(lm)
            if lm_sec is not None:
                ts = max(ts, lm_sec)
        return (is_act, ts)

    c_recent_sessions.sort(key=session_sort_key, reverse=True)
    a_recent_sessions.sort(key=session_sort_key, reverse=True)
    x_recent_sessions.sort(key=session_sort_key, reverse=True)

    c_recent_sessions = group_session_hierarchy(c_recent_sessions)
    a_recent_sessions = group_session_hierarchy(a_recent_sessions)
    x_recent_sessions = group_session_hierarchy(x_recent_sessions)

    claude_data["activeSessions"] = c_active_sessions
    claude_data["recentSessions"] = c_recent_sessions
    antigravity_data["activeSessions"] = a_active_sessions
    antigravity_data["recentSessions"] = a_recent_sessions
    codex_data["activeSessions"] = x_active_sessions
    codex_data["recentSessions"] = x_recent_sessions

    all_recent = c_recent_sessions + a_recent_sessions + x_recent_sessions
    all_recent.sort(key=session_sort_key, reverse=True)
    all_recent = group_session_hierarchy(all_recent)

    # Combined totals
    today_prompts = int(claude_data.get("todayPrompts", 0)) + int(antigravity_data.get("todayPrompts", 0)) + int(codex_data.get("todayPrompts", 0))
    today_steps = int(claude_data.get("todaySteps", 0)) + int(antigravity_data.get("todaySteps", 0)) + int(codex_data.get("todaySteps", 0))
    today_tokens = int(claude_data.get("todayTotalTokens", 0)) + int(antigravity_data.get("todayTotalTokens", 0)) + int(codex_data.get("todayTotalTokens", 0))
    today_sessions = int(claude_data.get("todaySessions", 0)) + int(antigravity_data.get("todaySessions", 0)) + int(codex_data.get("todaySessions", 0))
    today_token_cost = round(
        float(claude_data.get("todayTokenCost", 0.0))
        + float(antigravity_data.get("todayTokenCost", 0.0))
        + float(codex_data.get("todayTokenCost", 0.0)),
        2,
    )

    # Combined prompt cache metrics across all 3 agents
    c_cache_read = int(claude_data.get("todayCacheReadTokens", 0))
    c_cache_create = int(claude_data.get("todayCacheCreationTokens", 0))
    c_input = int(claude_data.get("todayInputTokens", 0))
    c_output = int(claude_data.get("todayOutputTokens", 0))

    a_cache_read = int(antigravity_data.get("todayCacheReadTokens", 0))
    a_cache_create = int(antigravity_data.get("todayCacheCreationTokens", 0))
    a_input = int(antigravity_data.get("todayInputTokens", 0))
    a_output = int(antigravity_data.get("todayOutputTokens", 0))

    x_cache_read = int(codex_data.get("todayCacheReadTokens", 0))
    x_cache_create = int(codex_data.get("todayCacheCreationTokens", 0))
    x_input = int(codex_data.get("todayInputTokens", 0))
    x_output = int(codex_data.get("todayOutputTokens", 0))

    today_cache_read = c_cache_read + a_cache_read + x_cache_read
    today_cache_create = c_cache_create + a_cache_create + x_cache_create
    today_input = c_input + a_input + x_input
    today_output = c_output + a_output + x_output

    cache_denom = today_cache_read + today_cache_create + today_input
    today_cache_hit_rate = round((today_cache_read / cache_denom) * 100.0, 1) if cache_denom > 0 else 0.0

    total_prompts = int(claude_data.get("totalPrompts", 0)) + int(antigravity_data.get("totalPrompts", 0)) + int(codex_data.get("totalPrompts", 0))
    total_steps = int(claude_data.get("totalSteps", 0)) + int(antigravity_data.get("totalSteps", 0)) + int(codex_data.get("totalSteps", 0))
    total_sessions = int(claude_data.get("totalSessions", 0)) + int(antigravity_data.get("totalSessions", 0)) + int(codex_data.get("totalSessions", 0))

    # Pace forecasting, actionable quota status, and alerts (shared across agents)
    agent_payloads = {"claude": claude_data, "antigravity": antigravity_data, "codex": codex_data}
    agent_enabled = {"claude": enable_claude, "antigravity": enable_antigravity, "codex": enable_codex}
    agent_base_dirs = {
        "claude": claude_scanner.default_base_dir(),
        "antigravity": antigravity_scanner.default_base_dir(),
        "codex": codex_scanner.default_base_dir(),
    }

    now_pace = time.time()
    try:
        quota_pace.apply_pace_all(
            cache_dir,
            {a: (p.get("quotaGroups") or []) for a, p in agent_payloads.items() if agent_enabled[a]},
            now=now_pace,
            sample_age_by_agent={a: _safe_sample_age(p, now_pace) for a, p in agent_payloads.items()},
        )
    except Exception:
        pass

    quota_status_by_agent: dict[str, Any] = {}
    for agent_id, payload in agent_payloads.items():
        if not agent_enabled[agent_id]:
            quota_status_by_agent[agent_id] = {"state": "ok", "reason": "", "message": "", "command": [], "commandText": "", "stale": False}
            continue
        real_groups = scanner_common.real_quota_groups(payload.get("quotaGroups") or [])
        failure_override = {"last_error": scanner_errors[agent_id], "next_allowed": 0} if agent_id in scanner_errors else None
        try:
            quota_status_by_agent[agent_id] = quota_status.derive_status(
                agent_id,
                bool(real_groups),
                agent_base_dirs[agent_id],
                failure=failure_override,
            )
        except Exception:
            quota_status_by_agent[agent_id] = {"state": "ok", "reason": "", "message": "", "command": [], "commandText": "", "stale": False}

    if alert_threshold is not None:
        try:
            quota_alerts.check_alerts(
                cache_dir,
                {a: scanner_common.real_quota_groups(p.get("quotaGroups") or []) for a, p in agent_payloads.items() if agent_enabled[a]},
                warn_pct=alert_threshold,
                crit_pct=crit_threshold if crit_threshold is not None else min(alert_threshold, 10),
                notify_replenish=notify_replenish,
            )
        except Exception:
            pass

    quota_groups = (
        list(claude_data.get("quotaGroups", []))
        + list(antigravity_data.get("quotaGroups", []))
        + list(codex_data.get("quotaGroups", []))
    )

    tool_usage = normalize_combined_tools(
        claude_data.get("toolUsage", {}),
        antigravity_data.get("toolUsage", {}),
        codex_data.get("toolUsage", {}),
    )

    recent_days = merge_recent_days(
        claude_data.get("recentDays", []),
        antigravity_data.get("recentDays", []),
        codex_data.get("recentDays", []),
    )

    now_iso = dt.datetime.now(dt.timezone.utc).isoformat()
    now_ms = int(time.time() * 1000)
    status_text = overall_status if has_active else "Idle"

    result = {
        "schemaVersion": 1,
        "id": "agent-hub",
        "name": "Agent Hub",
        "ready": bool(claude_data.get("ready") or antigravity_data.get("ready") or codex_data.get("ready")),
        "active": has_active,
        "activeStatus": overall_status,
        "hasActiveSession": has_active,
        "todayPrompts": today_prompts,
        "todaySteps": today_steps,
        "todaySessions": today_sessions,
        "todayTotalTokens": today_tokens,
        "todayTokenCost": today_token_cost,
        "todayTokenCostByAgent": {
            "claude": float(claude_data.get("todayTokenCost", 0.0)),
            "antigravity": float(antigravity_data.get("todayTokenCost", 0.0)),
            "codex": float(codex_data.get("todayTokenCost", 0.0)),
        },
        "todayCacheReadTokens": today_cache_read,
        "todayCacheCreationTokens": today_cache_create,
        "todayInputTokens": today_input,
        "todayOutputTokens": today_output,
        "todayCacheHitRate": today_cache_hit_rate,
        "todayTokensByAgent": {
            "claude": int(claude_data.get("todayTotalTokens", 0)),
            "antigravity": int(antigravity_data.get("todayTotalTokens", 0)),
            "codex": int(codex_data.get("todayTotalTokens", 0)),
        },
        "activeAgentCounts": {
            "claude": len(c_active_sessions),
            "antigravity": len(a_active_sessions),
            "codex": len(x_active_sessions),
        },
        "agentStates": agent_states,
        "totalPrompts": total_prompts,
        "totalSteps": total_steps,
        "totalSessions": total_sessions,
        "activeSessions": active_sessions,
        "recentSessions": all_recent[:15],
        "quotaGroups": quota_groups,
        "quotaStatus": quota_status_by_agent,
        "spend": spend_summary.get_spend(cache_dir),
        "toolUsage": tool_usage,
        "recentDays": recent_days,
        "providers": {
            "claude": claude_data,
            "antigravity": antigravity_data,
            "codex": codex_data,
        },
        "codexData": codex_data,
        "updatedAt": now_iso,
        "lastFullRefreshMs": max(
            int(claude_data.get("lastFullRefreshMs") or 0),
            int(antigravity_data.get("lastFullRefreshMs") or 0),
            int(codex_data.get("lastFullRefreshMs") or 0),
            now_ms,
        ),
        "usageStatusText": status_text,
        "authHelpText": "",
    }

    try:
        scanner_common.ensure_private_dir(cache_dir)
        scanner_common.atomic_write_json(cache_file, result, mode=0o600, allow_nan=False)
    except Exception:
        pass

    return result


def kill_session_by_agent(agent_target: str, session_id: str) -> bool:
    """Kill session on specified agent ('claude', 'antigravity', or 'codex')."""
    safe_sid = scanner_common.validate_session_id(session_id)
    if not safe_sid:
        return False
    if agent_target == "claude":
        return claude_scanner.kill_session(safe_sid, claude_scanner.default_base_dir())
    if agent_target == "antigravity":
        return antigravity_scanner.kill_session(safe_sid, antigravity_scanner.default_base_dir())
    if agent_target == "codex":
        return codex_scanner.kill_session(safe_sid, codex_scanner.default_base_dir())
    return False


def main() -> int:
    parser = argparse.ArgumentParser(description="Unified Agent Hub Scanner")
    parser.add_argument("--json", action="store_true", help="Emit JSON output")
    parser.add_argument("--force", action="store_true", help="Bypass cache and force refresh")
    parser.add_argument("--kill", type=str, default=None, help="Kill session format: '<agent>:<session_id>'")
    parser.add_argument("--claude-only", action="store_true", help="Only scan Claude Code")
    parser.add_argument("--antigravity-only", action="store_true", help="Only scan Antigravity")
    parser.add_argument("--codex-only", action="store_true", help="Only scan Codex")
    parser.add_argument("--no-claude", action="store_true", help="Disable Claude Code scan")
    parser.add_argument("--no-antigravity", action="store_true", help="Disable Antigravity scan")
    parser.add_argument("--no-codex", action="store_true", help="Disable Codex scan")
    parser.add_argument("--offline-pricing", action="store_true", help="Disable background live price fetches")
    parser.add_argument("--notify-low-quota", type=int, nargs="?", const=25, default=None, help="Run quota alert check; value is the warning level (percent left)")
    parser.add_argument("--crit-threshold", type=int, default=None, help="Critical alert level (percent left)")
    parser.add_argument("--no-notify-replenish", action="store_true", help="Do not announce when a limit resets")
    args = parser.parse_args()

    if args.kill:
        parts = args.kill.split(":", 1)
        if len(parts) == 2:
            agent_id, sid = parts[0].strip().lower(), parts[1].strip()
            safe_sid = scanner_common.validate_session_id(sid)
            if not safe_sid:
                print(json.dumps({"success": False, "error": "Invalid session_id"}))
                return 1
            success = kill_session_by_agent(agent_id, safe_sid)
            print(json.dumps({"success": success, "agent": agent_id, "conversationId": safe_sid}))
            return 0 if success else 1
        print(json.dumps({"success": False, "error": "Invalid kill format. Expected '<agent>:<session_id>'"}))
        return 1

    if args.claude_only:
        enable_claude = True
        enable_antigravity = False
        enable_codex = False
    elif args.antigravity_only:
        enable_claude = False
        enable_antigravity = True
        enable_codex = False
    elif args.codex_only:
        enable_claude = False
        enable_antigravity = False
        enable_codex = True
    else:
        enable_claude = not args.no_claude
        enable_antigravity = not args.no_antigravity
        enable_codex = not args.no_codex

    result = scan_hub(
        enable_claude=enable_claude,
        enable_antigravity=enable_antigravity,
        enable_codex=enable_codex,
        force=args.force,
        alert_threshold=args.notify_low_quota,
        crit_threshold=args.crit_threshold,
        notify_replenish=not args.no_notify_replenish,
        enable_live_pricing=not args.offline_pricing,
    )
    print(json.dumps(result, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
