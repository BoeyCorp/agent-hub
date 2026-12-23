#!/usr/bin/env python3
"""Monthly Usage & Analytics Engine for Agent Hub.

Aggregates 30-day and calendar-month telemetry across Claude Code,
Google Antigravity, and OpenAI Codex with an incremental file-level caching layer.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import sys
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any

# Import cost estimation helpers from existing scanners
try:
    from scripts import claude_scanner, antigravity_scanner, codex_scanner, pricing, scanner_common
except ImportError:
    import claude_scanner, antigravity_scanner, codex_scanner, pricing, scanner_common  # type: ignore[no-redef]


# Increase when a scan change makes cached per-file results wrong
SCAN_VERSION = 6
MAX_RANGE_DAYS = 365


def default_cache_dir() -> Path:
    base = os.environ.get("XDG_CACHE_HOME") or os.path.expanduser("~/.cache")
    p = Path(base) / "agent-hub"
    scanner_common.ensure_private_dir(p)
    return p


def default_cache_file() -> Path:
    return default_cache_dir() / "monthly_analytics_cache.json"


def sanitize_str(val: Any, max_len: int = 120) -> str:
    return scanner_common.sanitize_plain_text(val, max_len=max_len)


def get_rolling_date_list(num_days: int = 30, end_date: dt.date | None = None) -> list[str]:
    """Return sorted list of ISO date strings for the rolling window ending at end_date."""
    clamped = max(1, min(MAX_RANGE_DAYS, int(num_days or 30)))
    end = end_date or dt.datetime.now().date()
    return [(end - dt.timedelta(days=i)).strftime("%Y-%m-%d") for i in range(clamped - 1, -1, -1)]


def get_calendar_month_date_list(year: int | None = None, month: int | None = None) -> list[str]:
    """Return sorted list of ISO date strings for a specific calendar month."""
    today = dt.datetime.now().date()
    y = year or today.year
    m = month or today.month

    start = dt.date(y, m, 1)
    next_month = dt.date(y + 1, 1, 1) if m == 12 else dt.date(y, m + 1, 1)
    days_in_month = (next_month - start).days
    return [(start + dt.timedelta(days=i)).strftime("%Y-%m-%d") for i in range(days_in_month)]


def _empty_day_bucket() -> dict[str, Any]:
    return {
        "prompts": 0,
        "steps": 0,
        "tokens": 0,
        "cost": 0.0,
        "inputTokens": 0,
        "outputTokens": 0,
        "cacheReadTokens": 0,
        "cacheCreationTokens": 0,
        "models": Counter(),
        "modelCosts": Counter(),
    }


def _scan_history_prompts(
    history_file: Path,
    date_set: set[str],
    file_cache: dict[str, Any],
    dirty_ref: list[bool],
) -> tuple[dict[str, int], set[str]]:
    """Read daily prompt counts and covered session IDs from history.jsonl with (mtime, size) caching."""
    if not history_file.exists():
        return {}, set()
    try:
        st = history_file.stat()
        mtime, size = st.st_mtime, st.st_size
    except OSError:
        return {}, set()

    key = f"history::{history_file}"
    cached = file_cache.get(key)
    if (
        cached
        and cached.get("mtime") == mtime
        and cached.get("size") == size
        and isinstance(cached.get("byDate"), dict)
        and isinstance(cached.get("sessionIds"), list)
    ):
        return (
            {d: int(c) for d, c in cached["byDate"].items() if d in date_set},
            {str(s) for s in cached["sessionIds"] if s},
        )

    counts: Counter[str] = Counter()
    session_ids: set[str] = set()
    try:
        with open(history_file, "r", encoding="utf-8", errors="replace") as f:
            for line in f:
                if not line.strip():
                    continue
                try:
                    entry = json.loads(line)
                except Exception:
                    continue
                raw_ts = entry.get("timestamp")
                if raw_ts is None:
                    raw_ts = entry.get("ts")
                d = scanner_common.local_date_from_timestamp(raw_ts)
                if d:
                    counts[d] += 1
                sid = entry.get("sessionId") or entry.get("session_id") or entry.get("conversationId")
                if isinstance(sid, str) and sid.strip():
                    session_ids.add(sid.strip())
    except Exception:
        return {}, set()

    file_cache[key] = {
        "mtime": mtime,
        "size": size,
        "byDate": dict(counts),
        "sessionIds": sorted(session_ids),
    }
    dirty_ref[0] = True
    return {d: c for d, c in counts.items() if d in date_set}, session_ids


def _merge_daily_data(results: dict[str, dict[str, Any]], daily_data: dict[str, Any], date_set: set[str], include_prompts: bool = False) -> None:
    for day, data in daily_data.items():
        if day not in date_set:
            continue
        r = results[day]
        if include_prompts:
            r["prompts"] += int(data.get("prompts", 0))
        r["steps"] += int(data.get("steps", 0))
        r["tokens"] += int(data.get("tokens", 0))
        r["cost"] += float(data.get("cost", 0.0))
        r["inputTokens"] += int(data.get("inputTokens", 0))
        r["outputTokens"] += int(data.get("outputTokens", 0))
        r["cacheReadTokens"] += int(data.get("cacheReadTokens", 0))
        r["cacheCreationTokens"] += int(data.get("cacheCreationTokens", 0))
        for m_name, m_tok in (data.get("models") or {}).items():
            r["models"][m_name] += int(m_tok)
        for m_name, m_cost in (data.get("modelCosts") or {}).items():
            r["modelCosts"][m_name] += float(m_cost)


def _serialize_daily(file_daily: dict[str, dict[str, Any]]) -> dict[str, dict[str, Any]]:
    cached_daily: dict[str, dict[str, Any]] = {}
    for day, d_stat in file_daily.items():
        cached_daily[day] = {
            "prompts": int(d_stat.get("prompts", 0)),
            "steps": int(d_stat["steps"]),
            "tokens": int(d_stat["tokens"]),
            "cost": float(d_stat["cost"]),
            "inputTokens": int(d_stat["inputTokens"]),
            "outputTokens": int(d_stat["outputTokens"]),
            "cacheReadTokens": int(d_stat["cacheReadTokens"]),
            "cacheCreationTokens": int(d_stat["cacheCreationTokens"]),
            "models": dict(d_stat["models"]),
            "modelCosts": {k: float(v) for k, v in d_stat["modelCosts"].items()},
        }
    return cached_daily


def scan_claude_monthly(
    date_set: set[str],
    base_dir: Path | None = None,
    file_cache: dict[str, Any] | None = None,
    seen_keys: set[str] | None = None,
    dirty_ref: list[bool] | None = None,
) -> dict[str, dict[str, Any]]:
    """Scan ~/.claude for monthly activity with incremental transcript caching."""
    base = base_dir or (Path.home() / ".claude")
    history_file = base / "history.jsonl"
    projects_dir = base / "projects"
    f_cache = file_cache if file_cache is not None else {}
    dirty = dirty_ref if dirty_ref is not None else [False]

    results: dict[str, dict[str, Any]] = defaultdict(_empty_day_bucket)

    # 1. Parse history.jsonl (cached by mtime/size)
    if seen_keys is not None and history_file.exists():
        seen_keys.add(f"history::{history_file}")
    hist_counts, hist_sids = _scan_history_prompts(history_file, date_set, f_cache, dirty)
    has_history = history_file.exists()
    for d, cnt in hist_counts.items():
        results[d]["prompts"] += cnt

    # 2. Parse projects transcripts (including subagent transcripts)
    if projects_dir.exists():
        default_model = claude_scanner.read_configured_model(base) or "Claude (Default)"
        main_candidates = [(p, False) for p in projects_dir.glob("*/*.jsonl")]
        sub_candidates = [(p, True) for p in projects_dir.glob("*/*/subagents/*.jsonl")]
        for p, is_sub_file in main_candidates + sub_candidates:
            try:
                st = p.stat()
                mtime, size = st.st_mtime, st.st_size
            except OSError:
                continue

            file_key = str(p)
            if seen_keys is not None:
                seen_keys.add(file_key)
            cached = f_cache.get(file_key)
            # Count transcript prompts only for non-subagent sessions absent from history.jsonl (e.g. T3 Code / SDK)
            include_file_prompts = (not is_sub_file) and (p.stem not in hist_sids) and (not (has_history and not hist_sids))

            if cached and cached.get("mtime") == mtime and cached.get("size") == size and "daily" in cached:
                _merge_daily_data(results, cached["daily"], date_set, include_prompts=include_file_prompts)
                continue

            file_daily: dict[str, dict[str, Any]] = defaultdict(_empty_day_bucket)
            file_model = default_model
            msg_usage: dict[str, tuple[str, str, int, int, int, int]] = {}
            unkeyed_steps: list[tuple[str, str, int, int, int, int]] = []

            try:
                with open(p, "r", encoding="utf-8", errors="replace") as f:
                    for line in f:
                        if not line.strip():
                            continue
                        try:
                            entry = json.loads(line)
                        except Exception:
                            continue

                        etype = entry.get("type")
                        msg = entry.get("message")
                        if not isinstance(msg, dict):
                            continue

                        day = scanner_common.local_date_from_timestamp(entry.get("timestamp"))
                        if not day:
                            continue

                        if etype == "user":
                            if not is_sub_file and not entry.get("isMeta") and not entry.get("isSidechain"):
                                if claude_scanner._extract_claude_user_prompt_text(msg.get("content")):
                                    file_daily[day]["prompts"] += 1
                            continue

                        if etype != "assistant":
                            continue

                        m = msg.get("model")
                        if m and isinstance(m, str):
                            clean_m = sanitize_str(m, 80)
                            if clean_m and clean_m != "<synthetic>":
                                file_model = clean_m
                            turn_model = clean_m or file_model
                        else:
                            turn_model = file_model

                        usage = msg.get("usage")
                        u_in = scanner_common.safe_int(usage.get("input_tokens"), 0) if isinstance(usage, dict) else 0
                        u_out = scanner_common.safe_int(usage.get("output_tokens"), 0) if isinstance(usage, dict) else 0
                        u_create = scanner_common.safe_int(usage.get("cache_creation_input_tokens"), 0) if isinstance(usage, dict) else 0
                        u_read = scanner_common.safe_int(usage.get("cache_read_input_tokens"), 0) if isinstance(usage, dict) else 0

                        msg_id = msg.get("id")
                        if isinstance(msg_id, str) and msg_id:
                            # Keep final chunk per streaming assistant message ID
                            msg_usage[msg_id] = (day, turn_model, u_in, u_out, u_create, u_read)
                        else:
                            unkeyed_steps.append((day, turn_model, u_in, u_out, u_create, u_read))
            except OSError:
                continue

            for day, turn_model, u_in, u_out, u_create, u_read in list(msg_usage.values()) + unkeyed_steps:
                tot = u_in + u_out + u_create + u_read
                d_stat = file_daily[day]
                d_stat["steps"] += 1
                d_stat["inputTokens"] += u_in
                d_stat["outputTokens"] += u_out
                d_stat["cacheCreationTokens"] += u_create
                d_stat["cacheReadTokens"] += u_read
                d_stat["tokens"] += tot
                if tot > 0:
                    d_stat["models"][turn_model] += tot
                    c = claude_scanner.estimate_claude_token_cost(turn_model, u_in, u_out, u_read, u_create)
                    d_stat["cost"] += c
                    d_stat["modelCosts"][turn_model] += c

            cached_daily = _serialize_daily(file_daily)
            _merge_daily_data(results, cached_daily, date_set, include_prompts=include_file_prompts)
            f_cache[file_key] = {"mtime": mtime, "size": size, "daily": cached_daily}
            dirty[0] = True

    return results


def first_antigravity_model(path: Path) -> str:
    """Model of a transcript's first `Model Selection` step; it also applies to the steps before it."""
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            for line in f:
                if "Model Selection" not in line:
                    continue
                try:
                    m = antigravity_scanner.model_from_step_content(json.loads(line).get("content"))
                except Exception:
                    continue
                if m:
                    return m
    except Exception:
        pass
    return ""


def scan_antigravity_monthly(
    date_set: set[str],
    base_dir: Path | None = None,
    file_cache: dict[str, Any] | None = None,
    seen_keys: set[str] | None = None,
    dirty_ref: list[bool] | None = None,
) -> dict[str, dict[str, Any]]:
    """Scan ~/.gemini/antigravity-cli (+ T3 Code ACP dirs when default) for monthly activity."""
    base = base_dir or (Path.home() / ".gemini" / "antigravity-cli")
    data_dirs: list[Path] = [base]
    if base_dir is None:
        extra_acp_dirs, _ = antigravity_scanner.discover_acp_data_dirs()
        seen_d = {str(base.resolve())} if base.exists() else set()
        for ed in extra_acp_dirs:
            if str(ed) not in seen_d:
                seen_d.add(str(ed))
                data_dirs.append(ed)

    f_cache = file_cache if file_cache is not None else {}
    dirty = dirty_ref if dirty_ref is not None else [False]

    results: dict[str, dict[str, Any]] = defaultdict(_empty_day_bucket)
    hist_sids: set[str] = set()

    for d_root in data_dirs:
        history_file = d_root / "history.jsonl"
        if history_file.exists():
            if seen_keys is not None:
                seen_keys.add(f"history::{history_file}")
            h_counts, h_ids = _scan_history_prompts(history_file, date_set, f_cache, dirty)
            for d, cnt in h_counts.items():
                results[d]["prompts"] += cnt
            hist_sids.update(h_ids)

    configured_model = antigravity_scanner.read_configured_model(base)
    seen_conv_ids: set[str] = set()

    for d_root in data_dirs:
        brain_dir = d_root / "brain"
        if not brain_dir.exists():
            continue
        has_dir_history = (d_root / "history.jsonl").exists()
        # transcript_full.jsonl repeats every step of transcript.jsonl; read only one of them
        for p in brain_dir.glob("*/.system_generated/logs/transcript.jsonl"):
            conv_id = sanitize_str(p.parent.parent.parent.name, 100)
            if conv_id in seen_conv_ids:
                continue
            seen_conv_ids.add(conv_id)
            try:
                st = p.stat()
                mtime, size = st.st_mtime, st.st_size
            except OSError:
                continue

            file_key = str(p)
            if seen_keys is not None:
                seen_keys.add(file_key)
            cached = f_cache.get(file_key)
            include_file_prompts = (conv_id not in hist_sids) and (not (has_dir_history and not hist_sids))

            if cached and cached.get("mtime") == mtime and cached.get("size") == size and "daily" in cached:
                _merge_daily_data(results, cached["daily"], date_set, include_prompts=include_file_prompts)
                continue

            file_daily: dict[str, dict[str, Any]] = defaultdict(_empty_day_bucket)
            # Single-pass parse: buffer steps before the first Model Selection so they adopt it
            current_model: str | None = None
            pre_selection_steps: list[tuple[str, int, int, int]] = []

            try:
                with open(p, "r", encoding="utf-8", errors="replace") as f:
                    for line in f:
                        if not line.strip():
                            continue
                        try:
                            entry = json.loads(line)
                        except Exception:
                            continue

                        day = scanner_common.local_date_from_timestamp(entry.get("created_at"))
                        if not day:
                            continue

                        etype = entry.get("type")
                        if etype == "PLANNER_RESPONSE":
                            file_daily[day]["steps"] += 1
                        elif etype == "USER_INPUT":
                            file_daily[day]["prompts"] += 1

                        m = (
                            antigravity_scanner.model_from_step_content(entry.get("content"))
                            if etype in ("USER_INPUT", "SYSTEM_MESSAGE")
                            else ""
                        )
                        if m:
                            if current_model is None and pre_selection_steps:
                                for p_day, p_in, p_out, p_read in pre_selection_steps:
                                    p_tot = p_in + p_out + p_read
                                    d_stat = file_daily[p_day]
                                    d_stat["inputTokens"] += p_in
                                    d_stat["outputTokens"] += p_out
                                    d_stat["cacheReadTokens"] += p_read
                                    d_stat["tokens"] += p_tot
                                    d_stat["models"][m] += p_tot
                                    c = antigravity_scanner.estimate_antigravity_token_cost(m, p_in, p_out, p_read)
                                    d_stat["cost"] += c
                                    d_stat["modelCosts"][m] += c
                                pre_selection_steps.clear()
                            current_model = m

                        u_in = scanner_common.safe_int(entry.get("input_tokens"), 0)
                        u_out = scanner_common.safe_int(entry.get("output_tokens"), 0)
                        u_read = scanner_common.safe_int(entry.get("cache_read_tokens"), 0)
                        tot = u_in + u_out + u_read
                        if tot > 0:
                            if current_model is None:
                                pre_selection_steps.append((day, u_in, u_out, u_read))
                            else:
                                d_stat = file_daily[day]
                                d_stat["inputTokens"] += u_in
                                d_stat["outputTokens"] += u_out
                                d_stat["cacheReadTokens"] += u_read
                                d_stat["tokens"] += tot
                                d_stat["models"][current_model] += tot
                                c = antigravity_scanner.estimate_antigravity_token_cost(current_model, u_in, u_out, u_read)
                                d_stat["cost"] += c
                                d_stat["modelCosts"][current_model] += c
            except OSError:
                continue

            if pre_selection_steps:
                fallback_model = current_model or configured_model
                for p_day, p_in, p_out, p_read in pre_selection_steps:
                    p_tot = p_in + p_out + p_read
                    d_stat = file_daily[p_day]
                    d_stat["inputTokens"] += p_in
                    d_stat["outputTokens"] += p_out
                    d_stat["cacheReadTokens"] += p_read
                    d_stat["tokens"] += p_tot
                    d_stat["models"][fallback_model] += p_tot
                    c = antigravity_scanner.estimate_antigravity_token_cost(fallback_model, p_in, p_out, p_read)
                    d_stat["cost"] += c
                    d_stat["modelCosts"][fallback_model] += c

            cached_daily = _serialize_daily(file_daily)
            _merge_daily_data(results, cached_daily, date_set, include_prompts=include_file_prompts)
            f_cache[file_key] = {"mtime": mtime, "size": size, "daily": cached_daily}
            dirty[0] = True

    return results


def scan_codex_monthly(
    date_set: set[str],
    base_dir: Path | None = None,
    file_cache: dict[str, Any] | None = None,
    seen_keys: set[str] | None = None,
    dirty_ref: list[bool] | None = None,
    hermes_dir: Path | None = None,
) -> dict[str, dict[str, Any]]:
    """Scan ~/.codex (and Hermes Agent openai-codex state.db) for monthly activity."""
    base = base_dir or (Path.home() / ".codex")
    is_default_base = base_dir is None
    effective_hermes_dir = hermes_dir if hermes_dir is not None else (codex_scanner.default_hermes_dir() if is_default_base else None)
    sessions_root = base / "sessions"
    history_file = base / "history.jsonl"
    f_cache = file_cache if file_cache is not None else {}
    dirty = dirty_ref if dirty_ref is not None else [False]

    results: dict[str, dict[str, Any]] = defaultdict(_empty_day_bucket)

    # 1. Authoritative prompt counts from history.jsonl per session_id (avoids 2x double-counting
    #    while still counting rollout prompts for sessions not in history.jsonl, e.g. T3 Code app-server)
    has_history = history_file.exists()
    hist_sids: set[str] = set()
    if has_history:
        if seen_keys is not None:
            seen_keys.add(f"history::{history_file}")
        h_counts, hist_sids = _scan_history_prompts(history_file, date_set, f_cache, dirty)
        for d, cnt in h_counts.items():
            results[d]["prompts"] += cnt

    # 2. Parse sessions (deduplicating by session ID)
    if sessions_root.exists():
        seen_session_ids: set[str] = set()
        for p in sorted(sessions_root.rglob("*.jsonl")):
            try:
                st = p.stat()
                mtime, size = st.st_mtime, st.st_size
            except OSError:
                continue

            file_key = str(p)
            if seen_keys is not None:
                seen_keys.add(file_key)
            cached = f_cache.get(file_key)

            if cached and cached.get("mtime") == mtime and cached.get("size") == size and "daily" in cached:
                cached_sid = cached.get("sessionId")
                if cached_sid:
                    if cached_sid in seen_session_ids:
                        continue
                    seen_session_ids.add(cached_sid)
                include_p = (bool(cached_sid) and cached_sid not in hist_sids) or (not cached_sid and not has_history)
                _merge_daily_data(results, cached["daily"], date_set, include_prompts=include_p)
                continue

            file_daily: dict[str, dict[str, Any]] = defaultdict(_empty_day_bucket)
            fallback_date = scanner_common.local_date_from_timestamp(mtime)
            file_model = "GPT-6 Luna"
            file_sid = ""
            prev_total_tuple: tuple[int, int, int, int] | None = None

            def _record_usage(day_key: str, info_obj: dict[str, Any]) -> None:
                nonlocal prev_total_tuple
                total_u = info_obj.get("total_token_usage")
                last_u = info_obj.get("last_token_usage")
                if isinstance(total_u, dict) and total_u:
                    t_cread = scanner_common.safe_int(total_u.get("cached_input_tokens"), 0)
                    t_cwrite = scanner_common.safe_int(total_u.get("cache_write_input_tokens"), 0)
                    t_in_raw = scanner_common.safe_int(total_u.get("input_tokens"), 0)
                    t_out = scanner_common.safe_int(total_u.get("output_tokens"), 0)
                    cur_tuple = (t_in_raw, t_out, t_cread, t_cwrite)
                    if prev_total_tuple is not None:
                        if cur_tuple == prev_total_tuple:
                            return
                        d_in_raw = max(0, cur_tuple[0] - prev_total_tuple[0])
                        d_out = max(0, cur_tuple[1] - prev_total_tuple[1])
                        d_cread = max(0, cur_tuple[2] - prev_total_tuple[2])
                        d_cwrite = max(0, cur_tuple[3] - prev_total_tuple[3])
                    else:
                        d_in_raw, d_out, d_cread, d_cwrite = cur_tuple
                    prev_total_tuple = cur_tuple
                    inp = max(0, d_in_raw - d_cread - d_cwrite)
                    cread, cwrite, out = d_cread, d_cwrite, d_out
                elif isinstance(last_u, dict) and last_u:
                    cread = scanner_common.safe_int(last_u.get("cached_input_tokens"), 0)
                    cwrite = scanner_common.safe_int(last_u.get("cache_write_input_tokens"), 0)
                    inp = max(0, scanner_common.safe_int(last_u.get("input_tokens"), 0) - cread - cwrite)
                    out = scanner_common.safe_int(last_u.get("output_tokens"), 0)
                else:
                    return

                tot = cread + cwrite + inp + out
                if tot <= 0:
                    return
                d_stat = file_daily[day_key]
                d_stat["inputTokens"] += inp
                d_stat["outputTokens"] += out
                d_stat["cacheReadTokens"] += cread
                d_stat["cacheCreationTokens"] += cwrite
                d_stat["tokens"] += tot
                d_stat["models"][file_model] += tot
                c = codex_scanner.estimate_codex_token_cost(file_model, inp, out, cread, cwrite)
                d_stat["cost"] += c
                d_stat["modelCosts"][file_model] += c

            try:
                has_task_started = False
                with open(p, "r", encoding="utf-8", errors="replace") as f:
                    for line in f:
                        if not line.strip():
                            continue
                        try:
                            entry = json.loads(line)
                        except Exception:
                            continue

                        etype = entry.get("type")
                        payload = entry.get("payload")
                        if not isinstance(payload, dict):
                            payload = {}
                        ev_date = (
                            scanner_common.local_date_from_timestamp(entry.get("timestamp"))
                            or scanner_common.local_date_from_timestamp(payload.get("timestamp"))
                            or fallback_date
                        )
                        if not ev_date:
                            continue

                        if etype == "session_meta":
                            sid = payload.get("id")
                            if isinstance(sid, str) and sid:
                                file_sid = sid
                            bi = payload.get("base_instructions")
                            if isinstance(bi, dict):
                                prov = bi.get("provenance")
                                if isinstance(prov, dict) and prov.get("model"):
                                    file_model = codex_scanner.clean_model_display_name(prov["model"])
                        elif etype == "turn_context":
                            m = payload.get("model") or payload.get("model_slug")
                            if m:
                                file_model = codex_scanner.clean_model_display_name(m)
                        elif etype == "event_msg":
                            mtype = payload.get("type")
                            if mtype == "task_started":
                                if not has_task_started and any(v["prompts"] > 0 for v in file_daily.values()):
                                    has_task_started = True
                                else:
                                    has_task_started = True
                                    file_daily[ev_date]["prompts"] += 1
                            elif mtype in ("user_message", "user_input"):
                                if not has_task_started:
                                    file_daily[ev_date]["prompts"] += 1
                            elif mtype in ("assistant_message", "agent_message", "turn_completed"):
                                file_daily[ev_date]["steps"] += 1
                            elif mtype == "item_completed":
                                item_obj = payload.get("item")
                                if isinstance(item_obj, dict) and item_obj.get("type") == "AgentMessage":
                                    file_daily[ev_date]["steps"] += 1
                            elif mtype == "token_count":
                                info_obj = payload.get("info")
                                if isinstance(info_obj, dict):
                                    _record_usage(ev_date, info_obj)
                        elif etype == "response_item":
                            if payload.get("type") == "token_count":
                                info_obj = payload.get("info")
                                if isinstance(info_obj, dict):
                                    _record_usage(ev_date, info_obj)
            except OSError:
                continue

            if file_sid:
                if file_sid in seen_session_ids:
                    continue
                seen_session_ids.add(file_sid)

            cached_daily = _serialize_daily(file_daily)
            include_p = (bool(file_sid) and file_sid not in hist_sids) or (not file_sid and not has_history)
            _merge_daily_data(results, cached_daily, date_set, include_prompts=include_p)
            f_cache[file_key] = {
                "mtime": mtime,
                "size": size,
                "sessionId": file_sid,
                "daily": cached_daily,
            }
            dirty[0] = True

    # 3. Include Hermes Agent OpenAI Codex / ChatGPT subscription usage from state.db files
    if effective_hermes_dir is not None and effective_hermes_dir.exists():
        _merge_hermes_codex_monthly(results, date_set, effective_hermes_dir)

    return results


def _merge_hermes_codex_monthly(
    results: dict[str, dict[str, Any]],
    date_set: set[str],
    hermes_dir: Path,
) -> None:
    """Merge Hermes Agent openai-codex SQLite usage into monthly Codex daily buckets."""
    import sqlite3
    from collections import Counter

    for _profile, db_path in codex_scanner.iter_hermes_state_dbs(hermes_dir):
        con = codex_scanner._open_sqlite_ro(db_path)
        if con is None:
            continue
        try:
            tables = codex_scanner._table_set(con)
            if "sessions" not in tables:
                continue

            usage_by_session: dict[str, list[dict[str, Any]]] = {}
            if "session_model_usage" in tables:
                try:
                    for row in con.execute(
                        "SELECT session_id, model, billing_provider, billing_base_url, "
                        "input_tokens, output_tokens, cache_read_tokens, cache_write_tokens, "
                        "first_seen, last_seen FROM session_model_usage"
                    ):
                        if not codex_scanner._is_hermes_codex_billing(row["billing_provider"], row["billing_base_url"]):
                            continue
                        sid = str(row["session_id"] or "").strip()
                        if sid:
                            usage_by_session.setdefault(sid, []).append(dict(row))
                except sqlite3.Error:
                    pass

            try:
                sess_rows = list(con.execute(
                    "SELECT id, model, billing_provider, billing_base_url, started_at, last_activity_at, "
                    "api_call_count, input_tokens, output_tokens, cache_read_tokens, cache_write_tokens "
                    "FROM sessions"
                ))
            except sqlite3.Error:
                continue

            for srow in sess_rows:
                sid = str(srow["id"] or "").strip()
                if not sid:
                    continue
                is_codex_sess = codex_scanner._is_hermes_codex_billing(srow["billing_provider"], srow["billing_base_url"])
                u_rows = usage_by_session.get(sid) or []
                if not is_codex_sess and not u_rows:
                    continue

                last_ts = max(
                    [
                        codex_scanner.normalize_timestamp_seconds(srow["started_at"]),
                        codex_scanner.normalize_timestamp_seconds(srow["last_activity_at"]),
                    ]
                    + [codex_scanner.normalize_timestamp_seconds(u.get("last_seen")) for u in u_rows]
                )
                fallback_date = scanner_common.local_date_from_timestamp(last_ts)

                prompts_by_day: Counter[str] = Counter()
                steps_by_day: Counter[str] = Counter()
                if "messages" in tables:
                    try:
                        for mrow in con.execute(
                            "SELECT role, timestamp FROM messages WHERE session_id = ?",
                            (sid,),
                        ):
                            role = str(mrow["role"] or "").strip().lower()
                            ev_date = scanner_common.local_date_from_timestamp(mrow["timestamp"]) or fallback_date
                            if not ev_date:
                                continue
                            if role == "user":
                                prompts_by_day[ev_date] += 1
                            elif role == "assistant":
                                steps_by_day[ev_date] += 1
                    except sqlite3.Error:
                        pass

                if not steps_by_day:
                    api_calls = scanner_common.safe_int(srow["api_call_count"], 0)
                    if api_calls > 0 and fallback_date:
                        steps_by_day[fallback_date] += api_calls

                for d, cnt in prompts_by_day.items():
                    if d in date_set:
                        results[d]["prompts"] += cnt
                for d, cnt in steps_by_day.items():
                    if d in date_set:
                        results[d]["steps"] += cnt

                day_weights = dict(steps_by_day) if steps_by_day else dict(prompts_by_day)
                usage_entries: list[tuple[str, int, int, int, int, str]] = []
                if u_rows:
                    for u in u_rows:
                        m_name = codex_scanner.clean_model_display_name(str(u.get("model") or srow["model"] or "GPT-6 Luna"))
                        inp = max(0, scanner_common.safe_int(u.get("input_tokens"), 0))
                        out = max(0, scanner_common.safe_int(u.get("output_tokens"), 0))
                        cread = max(0, scanner_common.safe_int(u.get("cache_read_tokens"), 0))
                        cwrite = max(0, scanner_common.safe_int(u.get("cache_write_tokens"), 0))
                        u_date = scanner_common.local_date_from_timestamp(u.get("last_seen") or u.get("first_seen") or last_ts) or fallback_date
                        usage_entries.append((m_name, inp, out, cread, cwrite, u_date))
                else:
                    m_name = codex_scanner.clean_model_display_name(str(srow["model"] or "GPT-6 Luna"))
                    inp = max(0, scanner_common.safe_int(srow["input_tokens"], 0))
                    out = max(0, scanner_common.safe_int(srow["output_tokens"], 0))
                    cread = max(0, scanner_common.safe_int(srow["cache_read_tokens"], 0))
                    cwrite = max(0, scanner_common.safe_int(srow["cache_write_tokens"], 0))
                    usage_entries.append((m_name, inp, out, cread, cwrite, fallback_date))

                for m_name, inp, out, cread, cwrite, u_date in usage_entries:
                    if inp + out + cread + cwrite <= 0:
                        continue
                    inp_d = codex_scanner._distribute_by_day_weights(inp, day_weights, u_date)
                    out_d = codex_scanner._distribute_by_day_weights(out, day_weights, u_date)
                    cr_d = codex_scanner._distribute_by_day_weights(cread, day_weights, u_date)
                    cw_d = codex_scanner._distribute_by_day_weights(cwrite, day_weights, u_date)
                    for day in (set(inp_d) | set(out_d) | set(cr_d) | set(cw_d)):
                        if day not in date_set:
                            continue
                        di, do, dcr, dcw = inp_d.get(day, 0), out_d.get(day, 0), cr_d.get(day, 0), cw_d.get(day, 0)
                        tot = di + do + dcr + dcw
                        if tot <= 0:
                            continue
                        d_stat = results[day]
                        d_stat["inputTokens"] += di
                        d_stat["outputTokens"] += do
                        d_stat["cacheReadTokens"] += dcr
                        d_stat["cacheCreationTokens"] += dcw
                        d_stat["tokens"] += tot
                        d_stat["models"][m_name] += tot
                        c = codex_scanner.estimate_codex_token_cost(m_name, di, do, dcr, dcw)
                        d_stat["cost"] += c
                        d_stat["modelCosts"][m_name] += c
        finally:
            con.close()


def aggregate_monthly(
    num_days: int = 30,
    end_date: dt.date | None = None,
    start_date: dt.date | None = None,
    mode: str = "rolling",  # "rolling" or "calendar"
    claude_base_dir: Path | None = None,
    antigravity_base_dir: Path | None = None,
    codex_base_dir: Path | None = None,
    cache_path: Path | None = None,
    force: bool = False,
) -> dict[str, Any]:
    """Execute complete cross-agent monthly telemetry aggregation."""
    c_path = cache_path or default_cache_file()
    file_cache: dict[str, Any] = {}
    price_info = pricing.info()
    prices_version = f"{SCAN_VERSION}:{price_info['version']}"

    if not force and c_path.exists():
        try:
            with open(c_path, "r", encoding="utf-8") as f:
                loaded = json.load(f)
            if isinstance(loaded, dict) and isinstance(loaded.get("files"), dict) and loaded.get("pricesVersion") == prices_version:
                file_cache = loaded["files"]
        except Exception:
            file_cache = {}

    now_local = dt.datetime.now()
    today_local = now_local.date()

    # Determine date list
    if start_date is not None:
        end = end_date or today_local
        start = start_date
        if start > end:
            start, end = end, start
        if (end - start).days >= MAX_RANGE_DAYS:
            start = end - dt.timedelta(days=MAX_RANGE_DAYS - 1)
        days_span = (end - start).days + 1
        date_list = [(start + dt.timedelta(days=i)).strftime("%Y-%m-%d") for i in range(days_span)]
        period_label = f"{start.strftime('%b %d')} – {end.strftime('%b %d, %Y')}"
    elif mode == "calendar":
        date_list = get_calendar_month_date_list(year=today_local.year, month=today_local.month)
        period_label = now_local.strftime("%B %Y")
    else:
        date_list = get_rolling_date_list(num_days=num_days, end_date=end_date)
        period_label = f"Last {len(date_list)} Days"

    date_set = set(date_list)
    seen_keys: set[str] = set()
    dirty = [False]

    # Scan agents
    claude_data = scan_claude_monthly(date_set, claude_base_dir, file_cache, seen_keys=seen_keys, dirty_ref=dirty)
    antigravity_data = scan_antigravity_monthly(date_set, antigravity_base_dir, file_cache, seen_keys=seen_keys, dirty_ref=dirty)
    codex_data = scan_codex_monthly(date_set, codex_base_dir, file_cache, seen_keys=seen_keys, dirty_ref=dirty)

    # Evict deleted files from cache so it doesn't grow unboundedly
    stale_keys = [k for k in file_cache if k not in seen_keys]
    if stale_keys:
        for k in stale_keys:
            file_cache.pop(k, None)
        dirty[0] = True

    # Save updated file cache atomically only when modified
    if dirty[0] or force or not c_path.exists():
        try:
            c_path.parent.mkdir(parents=True, exist_ok=True)
            scanner_common.atomic_write_json(
                c_path,
                {
                    "schemaVersion": 1,
                    "updatedAt": dt.datetime.now(dt.timezone.utc).isoformat(),
                    "pricesVersion": prices_version,
                    "files": file_cache,
                },
                mode=0o600,
                allow_nan=False,
            )
        except Exception:
            pass

    # Merge daily rows
    daily_rows: list[dict[str, Any]] = []
    tot_tokens = 0
    tot_cost = 0.0
    tot_prompts = 0
    tot_steps = 0
    tot_inp = 0
    tot_out = 0
    tot_cache_read = 0
    tot_cache_create = 0

    agent_totals = {
        "claude": {"tokens": 0, "cost": 0.0, "prompts": 0, "steps": 0},
        "antigravity": {"tokens": 0, "cost": 0.0, "prompts": 0, "steps": 0},
        "codex": {"tokens": 0, "cost": 0.0, "prompts": 0, "steps": 0},
    }

    all_models: Counter[str] = Counter()
    model_costs: defaultdict[str, float] = defaultdict(float)

    day_names = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]
    max_day_prompts = 0

    for d_str in date_list:
        parsed_dt = dt.datetime.strptime(d_str, "%Y-%m-%d").date()
        dow = day_names[parsed_dt.weekday()]

        c_stat = claude_data.get(d_str, {})
        a_stat = antigravity_data.get(d_str, {})
        x_stat = codex_data.get(d_str, {})

        c_tok = int(c_stat.get("tokens", 0))
        a_tok = int(a_stat.get("tokens", 0))
        x_tok = int(x_stat.get("tokens", 0))
        day_tok = c_tok + a_tok + x_tok

        c_cost = float(c_stat.get("cost", 0.0))
        a_cost = float(a_stat.get("cost", 0.0))
        x_cost = float(x_stat.get("cost", 0.0))
        day_cost = c_cost + a_cost + x_cost

        c_p = int(c_stat.get("prompts", 0))
        a_p = int(a_stat.get("prompts", 0))
        x_p = int(x_stat.get("prompts", 0))
        day_p = c_p + a_p + x_p
        if day_p > max_day_prompts:
            max_day_prompts = day_p

        c_s = int(c_stat.get("steps", 0))
        a_s = int(a_stat.get("steps", 0))
        x_s = int(x_stat.get("steps", 0))
        day_s = c_s + a_s + x_s

        c_inp = int(c_stat.get("inputTokens", 0))
        a_inp = int(a_stat.get("inputTokens", 0))
        x_inp = int(x_stat.get("inputTokens", 0))
        day_inp = c_inp + a_inp + x_inp

        c_out = int(c_stat.get("outputTokens", 0))
        a_out = int(a_stat.get("outputTokens", 0))
        x_out = int(x_stat.get("outputTokens", 0))
        day_out = c_out + a_out + x_out

        c_cread = int(c_stat.get("cacheReadTokens", 0))
        a_cread = int(a_stat.get("cacheReadTokens", 0))
        x_cread = int(x_stat.get("cacheReadTokens", 0))
        day_cread = c_cread + a_cread + x_cread

        c_ccreate = int(c_stat.get("cacheCreationTokens", 0))
        a_ccreate = int(a_stat.get("cacheCreationTokens", 0))
        x_ccreate = int(x_stat.get("cacheCreationTokens", 0))
        day_ccreate = c_ccreate + a_ccreate + x_ccreate

        # Include cache creation tokens in input denominator (matches hub_scanner/claude_scanner)
        denom = day_inp + day_cread + day_ccreate
        day_hit_rate = round((day_cread / denom) * 100.0, 1) if denom > 0 else 0.0

        day_models: Counter[str] = Counter()
        for stat_obj in (c_stat, a_stat, x_stat):
            for m_name, m_cnt in (stat_obj.get("models") or {}).items():
                day_models[m_name] += m_cnt
                all_models[m_name] += m_cnt
                model_costs[m_name] += float((stat_obj.get("modelCosts") or {}).get(m_name, 0.0))

        top_m = day_models.most_common(1)[0][0] if day_models else ""

        tot_tokens += day_tok
        tot_cost += day_cost
        tot_prompts += day_p
        tot_steps += day_s
        tot_inp += day_inp
        tot_out += day_out
        tot_cache_read += day_cread
        tot_cache_create += day_ccreate

        agent_totals["claude"]["tokens"] += c_tok
        agent_totals["claude"]["cost"] += c_cost
        agent_totals["claude"]["prompts"] += c_p
        agent_totals["claude"]["steps"] += c_s

        agent_totals["antigravity"]["tokens"] += a_tok
        agent_totals["antigravity"]["cost"] += a_cost
        agent_totals["antigravity"]["prompts"] += a_p
        agent_totals["antigravity"]["steps"] += a_s

        agent_totals["codex"]["tokens"] += x_tok
        agent_totals["codex"]["cost"] += x_cost
        agent_totals["codex"]["prompts"] += x_p
        agent_totals["codex"]["steps"] += x_s

        daily_rows.append({
            "date": d_str,
            "dayOfWeek": dow,
            "dayOfMonth": parsed_dt.day,
            "prompts": day_p,
            "steps": day_s,
            "tokens": day_tok,
            "cost": round(day_cost, 2),
            "inputTokens": day_inp,
            "outputTokens": day_out,
            "cacheReadTokens": day_cread,
            "cacheCreationTokens": day_ccreate,
            "cacheHitRate": day_hit_rate,
            "topModel": top_m,
            "agents": {
                "claude": {
                    "prompts": c_p,
                    "steps": c_s,
                    "tokens": c_tok,
                    "cost": round(c_cost, 2),
                    "inputTokens": c_inp,
                    "outputTokens": c_out,
                    "cacheReadTokens": c_cread,
                    "cacheCreationTokens": c_ccreate,
                },
                "antigravity": {
                    "prompts": a_p,
                    "steps": a_s,
                    "tokens": a_tok,
                    "cost": round(a_cost, 2),
                    "inputTokens": a_inp,
                    "outputTokens": a_out,
                    "cacheReadTokens": a_cread,
                    "cacheCreationTokens": a_ccreate,
                },
                "codex": {
                    "prompts": x_p,
                    "steps": x_s,
                    "tokens": x_tok,
                    "cost": round(x_cost, 2),
                    "inputTokens": x_inp,
                    "outputTokens": x_out,
                    "cacheReadTokens": x_cread,
                    "cacheCreationTokens": x_ccreate,
                },
            },
        })

    # Summary calculations
    denom_all = tot_inp + tot_cache_read + tot_cache_create
    overall_hit_rate = round((tot_cache_read / denom_all) * 100.0, 1) if denom_all > 0 else 0.0
    days_cnt = len(date_list)
    elapsed_days = len([d for d in date_list if d <= today_local.strftime("%Y-%m-%d")]) or days_cnt
    active_days = len([d for d in daily_rows if d["prompts"] > 0 or d["tokens"] > 0])

    busiest = max(daily_rows, key=lambda x: (x["prompts"], x["tokens"])) if daily_rows else {
        "date": "", "prompts": 0, "tokens": 0, "cost": 0.0
    }

    by_agent: dict[str, dict[str, Any]] = {}
    for a_id, a_stats in agent_totals.items():
        by_agent[a_id] = {
            "tokens": a_stats["tokens"],
            "cost": round(a_stats["cost"], 2),
            "prompts": a_stats["prompts"],
            "steps": a_stats["steps"],
            "sharePercent": round((a_stats["tokens"] / tot_tokens) * 100.0, 1) if tot_tokens > 0 else 0.0,
            "costPercent": round((a_stats["cost"] / tot_cost) * 100.0, 1) if tot_cost > 0 else 0.0,
        }

    # Rank models by cost descending, then tokens descending
    ranked_models = sorted(
        all_models.items(),
        key=lambda kv: (model_costs[kv[0]], kv[1]),
        reverse=True,
    )
    model_list: list[dict[str, Any]] = []
    for m_name, m_tok in ranked_models[:8]:
        model_list.append({
            "name": m_name,
            "tokens": m_tok,
            "cost": round(model_costs[m_name], 2),
            "sharePercent": round((m_tok / tot_tokens) * 100.0, 1) if tot_tokens > 0 else 0.0,
        })

    # Calendar Heatmap cells with 0..4 intensity levels (also lights up token-only active days)
    heatmap: list[dict[str, Any]] = []
    for d in daily_rows:
        p_cnt = d["prompts"]
        if p_cnt == 0:
            level = 1 if d["tokens"] > 0 else 0
        elif max_day_prompts <= 1:
            level = 4
        else:
            ratio = p_cnt / max_day_prompts
            if ratio <= 0.25:
                level = 1
            elif ratio <= 0.50:
                level = 2
            elif ratio <= 0.75:
                level = 3
            else:
                level = 4

        heatmap.append({
            "date": d["date"],
            "dayOfWeek": d["dayOfWeek"],
            "dayOfMonth": d["dayOfMonth"],
            "prompts": p_cnt,
            "tokens": d["tokens"],
            "cost": d["cost"],
            "intensity": level,
        })

    price_info["unknownModels"] = sorted(m for m, n in all_models.items() if n > 0 and pricing.lookup(m) is None)

    avg_denom = max(1, elapsed_days if mode == "calendar" else days_cnt)
    return {
        "schemaVersion": 1,
        "pricing": price_info,
        "period": {
            "start": date_list[0] if date_list else "",
            "end": date_list[-1] if date_list else "",
            "daysCount": days_cnt,
            "label": period_label,
        },
        "summary": {
            "totalTokens": tot_tokens,
            "totalInputTokens": tot_inp,
            "totalOutputTokens": tot_out,
            "totalCacheReadTokens": tot_cache_read,
            "totalCacheCreationTokens": tot_cache_create,
            "overallCacheHitRate": overall_hit_rate,
            "totalCost": round(tot_cost, 2),
            "totalPrompts": tot_prompts,
            "totalSteps": tot_steps,
            "activeDaysCount": active_days,
            "avgDailyTokens": round(tot_tokens / avg_denom),
            "avgDailyPrompts": round(tot_prompts / avg_denom, 1),
            "avgDailyCost": round(tot_cost / avg_denom, 2),
            "busiestDay": {
                "date": busiest.get("date", ""),
                "prompts": busiest.get("prompts", 0),
                "tokens": busiest.get("tokens", 0),
                "cost": busiest.get("cost", 0.0),
            },
        },
        "byAgent": by_agent,
        "byModel": model_list,
        "daily": daily_rows,
        "heatmap": heatmap,
        "updatedAt": dt.datetime.now(dt.timezone.utc).isoformat(),
    }


def main():
    parser = argparse.ArgumentParser(description="Agent Hub Monthly Analytics Engine")
    parser.add_argument("--days", type=int, default=30, help="Number of rolling days to analyze (1..365, default: 30)")
    parser.add_argument("--start", type=str, default=None, help="Start date (YYYY-MM-DD) for custom range")
    parser.add_argument("--end", type=str, default=None, help="End date (YYYY-MM-DD) for custom range")
    parser.add_argument("--mode", choices=["rolling", "calendar"], default="rolling", help="Analysis mode")
    parser.add_argument("--force", action="store_true", help="Force re-scan without using cache")
    parser.add_argument("--summary", action="store_true", help="Print human-readable summary instead of JSON")

    args = parser.parse_args()

    start_dt = None
    end_dt = None
    if args.start:
        try:
            start_dt = dt.datetime.strptime(args.start, "%Y-%m-%d").date()
        except ValueError:
            sys.stderr.write(f"Invalid start date: {args.start}\n")
            sys.exit(1)
    if args.end:
        try:
            end_dt = dt.datetime.strptime(args.end, "%Y-%m-%d").date()
        except ValueError:
            sys.stderr.write(f"Invalid end date: {args.end}\n")
            sys.exit(1)

    data = aggregate_monthly(
        num_days=max(1, min(MAX_RANGE_DAYS, args.days)),
        start_date=start_dt,
        end_date=end_dt,
        mode=args.mode,
        force=args.force,
    )

    if args.summary:
        s = data["summary"]
        p = data["period"]
        print(f"=== Agent Hub Monthly Analytics ({p['label']}: {p['start']} to {p['end']}) ===")
        print(f"Total Tokens:      {s['totalTokens']:,} (Cache: {s['totalCacheReadTokens']:,}, Hit Rate: {s['overallCacheHitRate']}%)")
        print(f"Estimated Cost:    ${s['totalCost']:.2f} (Avg: ${s['avgDailyCost']:.2f}/day)")
        print(f"Prompts & Turns:   {s['totalPrompts']:,} prompts, {s['totalSteps']:,} steps across {s['activeDaysCount']}/{p['daysCount']} active days")
        print(f"Busiest Day:       {s['busiestDay']['date']} ({s['busiestDay']['prompts']} prompts, {s['busiestDay']['tokens']:,} tokens)")
        print("\nAgent Distribution:")
        for ag, st in data["byAgent"].items():
            print(f"  • {ag.capitalize():12} {st['sharePercent']:5.1f}% tokens ({st['tokens']:,}) | ${st['cost']:.2f} ({st['costPercent']:4.1f}% spend) | {st['prompts']} prompts")
    else:
        print(json.dumps(data, indent=2))


if __name__ == "__main__":
    main()
