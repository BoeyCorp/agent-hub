#!/usr/bin/env python3
"""Query Codex local state, history, session transcripts, and app-server rate limits."""

from __future__ import annotations

import argparse
import base64
import datetime as dt
import fcntl
import glob
import json
import os
import re
import select
import shutil
import signal
import sqlite3
import subprocess
import time
import urllib.error
import urllib.request
from collections import Counter
from pathlib import Path
from typing import Any

try:
    import pricing
    import scanner_common
except ImportError:
    from scripts import pricing, scanner_common  # type: ignore[no-redef]

SESSION_CACHE_VERSION = 2
RPC_CACHE_TTL_S = 90
RPC_MAX_LINE_BYTES = 2 * 1024 * 1024


def default_base_dir() -> Path:
    return Path(os.environ.get("CODEX_HOME") or os.path.expanduser("~/.codex"))


def default_hermes_dir() -> Path:
    return Path(os.environ.get("HERMES_HOME") or os.path.expanduser("~/.hermes"))


def _cache_dir_for(base_dir: Path) -> Path:
    if base_dir.exists():
        return scanner_common.ensure_private_dir(base_dir / "cache")
    xdg = os.environ.get("XDG_CACHE_HOME") or os.path.expanduser("~/.cache")
    return scanner_common.ensure_private_dir(Path(xdg) / "agent-hub")


def expand_path(value: str) -> Path:
    return Path(os.path.expandvars(os.path.expanduser(value))).resolve()


def date_string(value: dt.date) -> str:
    return scanner_common.date_string(value)


def sanitize_plain_text(val: Any, max_len: int = 250) -> str:
    return scanner_common.sanitize_plain_text(val, max_len=max_len)


def recent_date_strings() -> list[str]:
    return scanner_common.recent_date_strings(7)


def normalize_timestamp_seconds(value: Any) -> float:
    sec = scanner_common.normalize_timestamp_seconds(value)
    return sec if sec is not None else 0.0


def local_date_from_timestamp(value: Any) -> str:
    return scanner_common.local_date_from_timestamp(value)


def estimate_codex_token_cost(
    model: str,
    input_tokens: int,
    output_tokens: int,
    cache_read: int = 0,
    cache_create: int = 0,
) -> float:
    """API-equivalent cost in USD. Prices come from the shared pricing module."""
    return pricing.cost(model, input_tokens, output_tokens, cache_read, cache_create)


def empty_result() -> dict[str, Any]:
    return {
        "schemaVersion": 1,
        "id": "codex",
        "name": "Codex",
        "ready": False,
        "active": False,
        "activeStatus": "Idle",
        "hasActiveSession": False,
        "hasLocalStats": False,
        "tierLabel": "OpenAI Codex",
        "currentModel": "GPT-6 Luna",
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
        "recentDays": [],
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
        "usageStatusText": "No Codex data found",
        "authHelpText": "Run `codex login` to authenticate.",
    }


def clean_model_display_name(model_id: str) -> str:
    if not model_id or not isinstance(model_id, str):
        return "GPT-6 Luna"
    m = model_id.strip()
    name_map = {
        "gpt-6-luna": "GPT-6 Luna",
        "gpt-6": "GPT-6",
        "gpt-5.6-terra": "GPT-5.6 Terra",
        "gpt-5.6-luna": "GPT-5.6 Luna",
        "gpt-5.5": "GPT-5.5",
        "gpt-5": "GPT-5",
        "o3": "OpenAI o3",
        "o3-mini": "OpenAI o3-mini",
        "o1": "OpenAI o1",
        "o1-mini": "OpenAI o1-mini",
        "gpt-4o": "GPT-4o",
        "gpt-4o-mini": "GPT-4o Mini",
        "codex": "Codex",
    }
    low = m.lower()
    if low in name_map:
        return name_map[low]
    # Preserve GPT-X.Y formatting (e.g. gpt-6.2-sol -> GPT-6.2 Sol)
    gpt_match = re.match(r"^gpt[-_ ]?(\d+(?:\.\d+)?)(?:[-_ ](.+))?$", low)
    if gpt_match:
        ver = gpt_match.group(1)
        rest = gpt_match.group(2)
        if rest:
            tail = " ".join(p.capitalize() for p in rest.replace("-", " ").replace("_", " ").split())
            return f"GPT-{ver} {tail}"
        return f"GPT-{ver}"
    parts = m.replace("-", " ").replace("_", " ").split()
    return " ".join(p.capitalize() for p in parts)


def get_model_color(model_name: str) -> str:
    low = model_name.lower()
    if "gpt-6" in low or "luna" in low or "sol" in low or "astra" in low:
        return "#10A37F"
    if "terra" in low or "5.6" in low:
        return "#0EA5E9"
    if "5.5" in low or "gpt-5" in low:
        return "#8B5CF6"
    if "o3" in low or "o1" in low:
        return "#F59E0B"
    return "#10A37F"


def check_active_lock_threads(base_dir: Path) -> dict[str, int]:
    """Inspect thread-writer-locks for held file locks, returning {thread_id: pid}."""
    locks_dir = base_dir / "thread-writer-locks"
    active_map: dict[str, int] = {}
    if not locks_dir.exists():
        return active_map

    flock_map: dict[tuple[int, int, int], set[int]] | None = None

    for p in locks_dir.glob("*.lock"):
        if p.name.startswith("."):
            continue
        tid = p.stem
        try:
            f = open(p, "rb")
        except OSError:
            continue
        try:
            # Shared non-blocking probe avoids contending with other scanners or blocking writers
            fcntl.flock(f.fileno(), fcntl.LOCK_SH | fcntl.LOCK_NB)
            fcntl.flock(f.fileno(), fcntl.LOCK_UN)
        except (BlockingIOError, OSError):
            pid = 0
            if flock_map is None:
                flock_map = scanner_common.read_flock_pids_by_dev_ino()
            key = scanner_common.stat_dev_ino(p)
            if key and key in flock_map:
                pids = sorted(pid_cand for pid_cand in flock_map[key] if pid_cand != os.getpid())
                if pids:
                    pid = pids[0]
            if not pid and shutil.which("fuser"):
                try:
                    out = subprocess.check_output(
                        ["fuser", str(p)], stderr=subprocess.DEVNULL, text=True, timeout=2.0
                    ).strip()
                    pids = [int(x) for x in out.split() if x.isdigit()]
                    if pids:
                        pid = pids[0]
                except Exception:
                    pass
            active_map[tid] = pid
        finally:
            try:
                f.close()
            except Exception:
                pass
    return active_map


def _extract_codex_cid_from_rollout_name(filename: str) -> str:
    """Extract UUID/session ID from rollout-YYYY-MM-DDTHH-MM-SS-<cid>.jsonl."""
    stem = filename[:-6] if filename.endswith(".jsonl") else filename
    if stem.startswith("rollout-"):
        body = stem[len("rollout-"):]
        # Format: YYYY-MM-DDTHH-MM-SS-<uuid> (19 chars + '-' = 20 chars)
        if len(body) > 20 and body[4] == "-" and body[10] == "T" and body[19] == "-":
            return sanitize_plain_text(body[20:], 100)
        return sanitize_plain_text(body, 100)
    return ""


def detect_open_codex_rollout_threads(base_dir: Path) -> dict[str, int]:
    """Detect active Codex sessions (e.g., T3 Code app-server) holding open rollout-*.jsonl files."""
    active_map: dict[str, int] = {}
    if not Path("/proc").exists():
        return active_map
    sessions_root = base_dir / "sessions"
    if not sessions_root.exists():
        return active_map
    try:
        sessions_prefix = str(sessions_root.resolve()) + os.sep
    except OSError:
        return active_map

    self_pid = os.getpid()
    try:
        with os.scandir("/proc") as entries:
            for entry in entries:
                if not entry.name.isdigit():
                    continue
                pid = int(entry.name)
                if pid == self_pid:
                    continue
                if not is_codex_process(pid):
                    continue
                fd_dir = Path(f"/proc/{entry.name}/fd")
                if not fd_dir.exists():
                    continue
                try:
                    with os.scandir(fd_dir) as fds:
                        for fd_entry in fds:
                            try:
                                target = os.readlink(fd_entry.path)
                            except OSError:
                                continue
                            if not target.startswith(sessions_prefix) or not target.endswith(".jsonl"):
                                continue
                            cid = _extract_codex_cid_from_rollout_name(os.path.basename(target))
                            if cid:
                                active_map.setdefault(cid, pid)
                except OSError:
                    continue
    except OSError:
        pass
    return active_map


def _record_codex_quota_failure(base_dir: Path, error: str) -> None:
    try:
        cache_dir = _cache_dir_for(base_dir)
        now = time.time()
        scanner_common.atomic_write_json(
            cache_dir / "codex_quota_backoff.json",
            {"last_failure": now, "next_allowed": now + 60, "last_error": sanitize_plain_text(error, 200)},
            mode=0o600,
            allow_nan=False,
        )
    except Exception:
        pass


def _clear_codex_quota_failure(base_dir: Path) -> None:
    try:
        (_cache_dir_for(base_dir) / "codex_quota_backoff.json").unlink(missing_ok=True)
    except Exception:
        pass


def _window_meta(window_mins: int, default_label: str) -> tuple[str, str]:
    if window_mins == 300:
        return "5-Hour Limit", "5h"
    if window_mins == 10080:
        return "Weekly Limit", "weekly"
    if window_mins >= 40000:
        return "Monthly Limit", "monthly"
    if window_mins >= 60:
        return f"{window_mins // 60}h Limit", "custom"
    return default_label, "custom"


def _format_reset_iso(raw_val: Any) -> str:
    sec = scanner_common.normalize_timestamp_seconds(raw_val)
    if sec is None:
        return ""
    try:
        return dt.datetime.fromtimestamp(sec, tz=dt.timezone.utc).isoformat()
    except (OSError, OverflowError, ValueError):
        return ""


def _build_quota_buckets(
    tier_label: str,
    slots: list[tuple[str, str, int, int, Any]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Build unified quotaGroups and legacy limits from (bucket_id, default_lbl, used_pct, window_mins, resets_at)."""
    buckets: list[dict[str, Any]] = []
    legacy_limits: list[dict[str, Any]] = []
    for bucket_id, default_lbl, raw_used, raw_window_mins, raw_reset in slots:
        used_pct = max(0, min(100, scanner_common.safe_int(raw_used, 0)))
        rem_pct = max(0, min(100, 100 - used_pct))
        window_mins = max(0, scanner_common.safe_int(raw_window_mins, 0))
        lbl, win = _window_meta(window_mins, default_lbl)
        resets_at_iso = _format_reset_iso(raw_reset)
        status_tag = "stable" if rem_pct > 20 else ("warning" if rem_pct > 10 else "critical")

        buckets.append({
            "id": bucket_id,
            "name": f"{lbl} Remaining",
            "label": lbl,
            "window": win,
            "windowSeconds": window_mins * 60 if window_mins else 0,
            "remainingFraction": round(rem_pct / 100.0, 4),
            "remainingPercent": rem_pct,
            "usedPercent": used_pct,
            "resetTime": resets_at_iso,
            "color": "#10A37F",
            "burnRatePerHour": 0.0,
            "burnRateText": "",
            "forecastText": "Paced to reset",
            "forecastStatus": status_tag,
        })
        legacy_limits.append({
            "group": bucket_id,
            "groupName": "OpenAI Codex",
            "title": f"OpenAI Codex {lbl}",
            "icon": "",
            "color": "#10A37F",
            "used": used_pct,
            "allowance": 100,
            "percent": round(used_pct / 100.0, 3),
            "resetsAt": resets_at_iso,
            "burnRatePerHour": 0.0,
            "burnRateText": "",
            "forecastText": "Paced to reset",
            "forecastStatus": status_tag,
        })

    if not buckets:
        return [], []
    groups = [{
        "name": "OpenAI Codex",
        "description": f"{tier_label} Usage Limits & Reset Forecasting",
        "color": "#10A37F",
        "buckets": buckets,
    }]
    return groups, legacy_limits


def _decode_jwt_payload(token: str) -> dict[str, Any]:
    try:
        parts = token.split(".")
        if len(parts) < 2:
            return {}
        b64 = parts[1] + ("=" * (-len(parts[1]) % 4))
        raw = base64.urlsafe_b64decode(b64.encode("ascii"))
        data = json.loads(raw.decode("utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _load_hermes_codex_auth(hermes_dir: Path | None) -> dict[str, str]:
    """Read ChatGPT/Codex OAuth token and account claims from ~/.hermes/auth.json."""
    if not hermes_dir or not hermes_dir.exists():
        return {}
    auth_file = hermes_dir / "auth.json"
    if not auth_file.is_file():
        return {}
    try:
        with open(auth_file, "r", encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, dict):
            return {}
    except Exception:
        return {}

    token = ""
    base_url = "https://chatgpt.com/backend-api/codex"
    providers = data.get("providers")
    if isinstance(providers, dict):
        oc = providers.get("openai-codex")
        if isinstance(oc, dict):
            toks = oc.get("tokens")
            if isinstance(toks, dict) and isinstance(toks.get("access_token"), str):
                token = toks["access_token"].strip()
            elif isinstance(oc.get("access_token"), str):
                token = oc["access_token"].strip()
            if isinstance(oc.get("base_url"), str) and oc["base_url"].strip():
                base_url = oc["base_url"].strip()

    if not token:
        pool = data.get("credential_pool")
        if isinstance(pool, dict):
            entries = pool.get("openai-codex")
            if isinstance(entries, list):
                for entry in entries:
                    if isinstance(entry, dict) and isinstance(entry.get("access_token"), str) and entry["access_token"].strip():
                        token = entry["access_token"].strip()
                        if isinstance(entry.get("base_url"), str) and entry["base_url"].strip():
                            base_url = entry["base_url"].strip()
                        break

    if not token:
        return {}

    claims = _decode_jwt_payload(token)
    auth_claims = claims.get("https://api.openai.com/auth")
    if not isinstance(auth_claims, dict):
        auth_claims = {}
    return {
        "access_token": token,
        "base_url": base_url,
        "account_id": str(auth_claims.get("chatgpt_account_id") or "").strip(),
        "plan_type": str(auth_claims.get("chatgpt_plan_type") or "").strip(),
    }


def _fetch_hermes_chatgpt_quota(hermes_dir: Path | None) -> tuple[dict[str, Any] | None, str]:
    """Query ChatGPT's /backend-api/wham/usage endpoint using Hermes OAuth credentials."""
    if pricing.is_offline_mode():
        return None, ""
    auth = _load_hermes_codex_auth(hermes_dir)
    token = auth.get("access_token") or ""
    if not token:
        return None, ""

    base = (auth.get("base_url") or "https://chatgpt.com/backend-api/codex").rstrip("/")
    if base.endswith("/codex"):
        base = base[: -len("/codex")]
    usage_url = base + ("/wham/usage" if "/backend-api" in base else "/api/codex/usage")

    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/json",
        "User-Agent": "codex-cli",
    }
    if auth.get("account_id"):
        headers["ChatGPT-Account-Id"] = auth["account_id"]

    req = urllib.request.Request(usage_url, headers=headers, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=4.0) as resp:
            raw = resp.read(256 * 1024)
            payload = json.loads(raw.decode("utf-8", errors="replace"))
    except urllib.error.HTTPError as e:
        return None, f"ChatGPT usage HTTP {e.code}"
    except Exception as e:
        return None, str(e)

    if not isinstance(payload, dict):
        return None, "Invalid ChatGPT usage response"

    plan_type = str(payload.get("plan_type") or auth.get("plan_type") or "").strip()
    tier_label = f"ChatGPT {plan_type.capitalize()}" if plan_type else "OpenAI Codex"

    rl = payload.get("rate_limit")
    if not isinstance(rl, dict):
        rl = {}

    slots: list[tuple[str, str, int, int, Any]] = []
    for slot_key, bucket_id, default_lbl in (
        ("primary_window", "codex-primary", "Rate Limit"),
        ("secondary_window", "codex-secondary", "Secondary Limit"),
    ):
        slot = rl.get(slot_key)
        if not isinstance(slot, dict):
            continue
        win_sec = scanner_common.safe_int(slot.get("limit_window_seconds"), 0)
        win_mins = (win_sec // 60) if win_sec > 0 else scanner_common.safe_int(slot.get("window_duration_mins"), 0)
        used = slot.get("used_percent")
        if used is None:
            continue
        slots.append((bucket_id, default_lbl, scanner_common.safe_int(used, 0), win_mins, slot.get("reset_at")))

    groups, limits = _build_quota_buckets(tier_label, slots)
    if not groups:
        return None, "ChatGPT usage response had no rate limit windows"

    return {
        "tierLabel": tier_label,
        "authMode": "chatgpt",
        "quotaGroups": groups,
        "limits": limits,
        "currentModel": "GPT-6 Luna",
        "_cachedAt": time.time(),
    }, ""


def fetch_codex_rpc_cached(
    base_dir: Path,
    force: bool = False,
    hermes_dir: Path | None = None,
) -> dict[str, Any]:
    """Query codex app-server RPC (with Hermes ChatGPT OAuth fallback) for account, tier, and rateLimits."""
    cache_dir = _cache_dir_for(base_dir)
    cache_file = cache_dir / "codex_rpc_cache.json"

    now = time.time()
    cached_data: dict[str, Any] | None = None
    if cache_file.exists():
        try:
            with open(cache_file, "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict):
                cached_data = data
                cached_at = float(data.get("_cachedAt") or 0)
                if not force and 0 <= now - cached_at < RPC_CACHE_TTL_S and data.get("quotaGroups"):
                    return data
        except Exception:
            pass

    codex_bin = shutil.which(
        "codex",
        path=f"{Path.home()}/.local/share/mise/shims:{Path.home()}/.local/bin:{os.environ.get('PATH', '')}",
    )

    rpc_result: dict[str, Any] = {
        "tierLabel": "OpenAI Codex",
        "authMode": "",
        "quotaGroups": [],
        "limits": [],
        "currentModel": "GPT-6 Luna",
        "_cachedAt": 0,
    }

    proc: subprocess.Popen[bytes] | None = None
    rpc_error = ""
    got_limits = False
    if codex_bin and (base_dir / "auth.json").exists():
        try:
            # Unbuffered binary pipes prevent select()/TextIOWrapper buffer starvation
            proc = subprocess.Popen(
                [codex_bin, "-s", "read-only", "-a", "on-request", "app-server"],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                bufsize=0,
            )
            stdout_fd = proc.stdout.fileno() if proc.stdout else -1
            read_buf = bytearray()

            def rpc_call(req_id: int, method: str, params: dict[str, Any] | None = None, timeout: float = 3.5) -> dict[str, Any] | None:
                if not proc or not proc.stdin or stdout_fd < 0:
                    return None
                payload = (json.dumps({"id": req_id, "method": method, "params": params or {}}) + "\n").encode("utf-8")
                try:
                    proc.stdin.write(payload)
                    proc.stdin.flush()
                except Exception:
                    return None

                deadline = time.monotonic() + timeout
                while True:
                    # Drain any already-buffered complete lines BEFORE calling select()
                    while b"\n" in read_buf:
                        nl_idx = read_buf.index(b"\n")
                        raw_line = bytes(read_buf[:nl_idx])
                        del read_buf[: nl_idx + 1]
                        if not raw_line or len(raw_line) > RPC_MAX_LINE_BYTES:
                            continue
                        try:
                            m = json.loads(raw_line.decode("utf-8", errors="replace"))
                            if isinstance(m, dict) and m.get("id") == req_id:
                                return m
                        except Exception:
                            continue

                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        return None
                    r, _, _ = select.select([stdout_fd], [], [], min(0.15, remaining))
                    if not r:
                        continue
                    chunk = os.read(stdout_fd, 65536)
                    if not chunk:
                        return None
                    read_buf.extend(chunk)
                    if len(read_buf) > RPC_MAX_LINE_BYTES * 2:
                        read_buf.clear()
                        return None

            # 1. Initialize
            init_resp = rpc_call(1, "initialize", {"clientInfo": {"name": "agent-hub", "version": "1.1"}}, timeout=4.0)
            if not init_resp:
                rpc_error = "codex app-server initialize timed out"
            else:
                if proc.stdin:
                    proc.stdin.write((json.dumps({"method": "initialized", "params": {}}) + "\n").encode("utf-8"))
                    proc.stdin.flush()

                # 2. Account
                acc_resp = rpc_call(2, "account/read", timeout=3.0)
                if acc_resp and "result" in acc_resp:
                    acc_data = acc_resp["result"].get("account") or {}
                    plan_type = acc_data.get("planType") or acc_data.get("type") or "free"
                    rpc_result["authMode"] = str(acc_data.get("type") or "chatgpt")
                    rpc_result["tierLabel"] = f"ChatGPT {str(plan_type).capitalize()}" if plan_type else "OpenAI Codex"
                elif acc_resp and "error" in acc_resp:
                    err_obj = acc_resp.get("error")
                    rpc_error = str(err_obj.get("message") if isinstance(err_obj, dict) else err_obj)

                # 3. Rate Limits
                lim_resp = rpc_call(3, "account/rateLimits/read", timeout=3.0)
                if lim_resp and "result" in lim_resp:
                    rl = lim_resp["result"].get("rateLimits") or {}
                    slots: list[tuple[str, str, int, int, Any]] = []
                    for slot_key, bucket_id, default_lbl in (
                        ("primary", "codex-primary", "Rate Limit"),
                        ("secondary", "codex-secondary", "Secondary Limit"),
                    ):
                        slot = rl.get(slot_key)
                        if not isinstance(slot, dict):
                            continue
                        slots.append((
                            bucket_id,
                            default_lbl,
                            scanner_common.safe_int(slot.get("usedPercent"), 0),
                            scanner_common.safe_int(slot.get("windowDurationMins"), 0),
                            slot.get("resetsAt"),
                        ))

                    groups, legacy_limits = _build_quota_buckets(rpc_result["tierLabel"], slots)
                    if groups:
                        got_limits = True
                        rpc_result["quotaGroups"] = groups
                        rpc_result["limits"] = legacy_limits
                        rpc_result["_cachedAt"] = time.time()
                elif lim_resp and "error" in lim_resp:
                    err_obj = lim_resp.get("error")
                    rpc_error = str(err_obj.get("message") if isinstance(err_obj, dict) else err_obj)
        except Exception as e:
            rpc_error = str(e)
        finally:
            if proc is not None:
                for stream in (proc.stdin, proc.stdout):
                    try:
                        if stream and not stream.closed:
                            stream.close()
                    except Exception:
                        pass
                try:
                    proc.terminate()
                    proc.wait(timeout=1.0)
                except Exception:
                    try:
                        proc.kill()
                        proc.wait(timeout=1.0)
                    except Exception:
                        pass

    if not got_limits and hermes_dir is not None:
        hermes_quota, hermes_err = _fetch_hermes_chatgpt_quota(hermes_dir)
        if hermes_quota:
            rpc_result = hermes_quota
            got_limits = True
            rpc_error = ""
        elif hermes_err and not rpc_error:
            rpc_error = hermes_err

    if got_limits:
        _clear_codex_quota_failure(base_dir)
        try:
            scanner_common.atomic_write_json(cache_file, rpc_result, mode=0o600, allow_nan=False)
        except Exception:
            pass
        return rpc_result

    if rpc_error:
        _record_codex_quota_failure(base_dir, rpc_error)
    if cached_data:
        return cached_data
    return rpc_result


def _load_session_cache(cache_file: Path, prices_ver: str) -> dict[str, Any]:
    try:
        with open(cache_file, "r", encoding="utf-8") as f:
            loaded = json.load(f)
        if (
            isinstance(loaded, dict)
            and loaded.get("version") == SESSION_CACHE_VERSION
            and loaded.get("pricesVersion") == prices_ver
            and isinstance(loaded.get("files"), dict)
        ):
            return loaded["files"]
    except Exception:
        pass
    return {}


def _parse_single_codex_rollout(path: Path, mtime_sec: float, default_home: str) -> dict[str, Any]:
    cid = ""
    cwd = default_home
    model = "GPT-6 Luna"
    first_prompt = ""
    last_prompt = ""
    step_count = 0
    last_task_event = ""
    has_task_started = False
    fallback_date = local_date_from_timestamp(mtime_sec)

    prompts_by_date: Counter[str] = Counter()
    steps_by_date: Counter[str] = Counter()
    tokens_by_date: Counter[str] = Counter()
    input_by_date: Counter[str] = Counter()
    output_by_date: Counter[str] = Counter()
    cache_read_by_date: Counter[str] = Counter()
    cache_write_by_date: Counter[str] = Counter()
    cost_by_date: dict[str, float] = {}
    model_tokens: Counter[str] = Counter()
    model_today_tokens_by_date: dict[str, dict[str, int]] = {}
    model_prompts: Counter[str] = Counter()
    model_prompts_by_date: dict[str, dict[str, int]] = {}
    model_steps: Counter[str] = Counter()
    model_steps_by_date: dict[str, dict[str, int]] = {}
    tools: Counter[str] = Counter()
    prev_total_tuple: tuple[int, int, int, int] | None = None

    def _record_prompt(raw_text: Any) -> None:
        nonlocal first_prompt, last_prompt
        if not raw_text:
            return
        t = str(raw_text).strip()
        if t and not t.startswith("<"):
            if not first_prompt:
                first_prompt = t
            last_prompt = t

    def _add_nested(mapping: dict[str, dict[str, int]], day_k: str, m_k: str, delta: int) -> None:
        if not day_k or delta <= 0:
            return
        d_map = mapping.setdefault(day_k, {})
        d_map[m_k] = d_map.get(m_k, 0) + delta

    def _record_usage(ev_date: str, info_obj: dict[str, Any]) -> None:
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
        model_tokens[model] += tot
        if ev_date:
            tokens_by_date[ev_date] += tot
            input_by_date[ev_date] += inp
            output_by_date[ev_date] += out
            cache_read_by_date[ev_date] += cread
            cache_write_by_date[ev_date] += cwrite
            cost_by_date[ev_date] = cost_by_date.get(ev_date, 0.0) + estimate_codex_token_cost(model, inp, out, cread, cwrite)
            _add_nested(model_today_tokens_by_date, ev_date, model, tot)

    with open(path, "r", encoding="utf-8", errors="replace") as f:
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
                local_date_from_timestamp(entry.get("timestamp"))
                or local_date_from_timestamp(payload.get("timestamp"))
                or fallback_date
            )

            if etype == "session_meta":
                cid = str(payload.get("id") or payload.get("session_id") or cid)
                cwd = str(payload.get("cwd") or cwd)
                bi = payload.get("base_instructions")
                if isinstance(bi, dict):
                    prov = bi.get("provenance")
                    if isinstance(prov, dict) and prov.get("model"):
                        model = clean_model_display_name(prov["model"])
            elif etype == "turn_context":
                m = payload.get("model") or payload.get("model_slug")
                if m:
                    model = clean_model_display_name(m)
            elif etype == "event_msg":
                msg_type = payload.get("type")
                if msg_type == "task_started":
                    last_task_event = "task_started"
                    if not has_task_started and prompts_by_date:
                        # Turn 1 prompt was already counted on user_message; don't double-count
                        has_task_started = True
                    else:
                        has_task_started = True
                        if ev_date:
                            prompts_by_date[ev_date] += 1
                            _add_nested(model_prompts_by_date, ev_date, model, 1)
                        model_prompts[model] += 1
                elif msg_type == "task_complete":
                    last_task_event = "task_complete"
                elif msg_type in ("user_message", "user_input"):
                    text = payload.get("message") or payload.get("text") or ""
                    _record_prompt(text)
                    if not has_task_started:
                        if ev_date:
                            prompts_by_date[ev_date] += 1
                            _add_nested(model_prompts_by_date, ev_date, model, 1)
                        model_prompts[model] += 1
                elif msg_type == "item_completed":
                    item_obj = payload.get("item")
                    if isinstance(item_obj, dict):
                        itype = item_obj.get("type")
                        if itype == "UserMessage":
                            for c in (item_obj.get("content") or []):
                                if isinstance(c, dict) and c.get("text"):
                                    _record_prompt(c.get("text"))
                        elif itype in ("AgentMessage", "AssistantMessage"):
                            step_count += 1
                            model_steps[model] += 1
                            if ev_date:
                                steps_by_date[ev_date] += 1
                                _add_nested(model_steps_by_date, ev_date, model, 1)
                elif msg_type == "token_count":
                    info_obj = payload.get("info")
                    if isinstance(info_obj, dict):
                        _record_usage(ev_date, info_obj)
                elif msg_type in ("assistant_message", "agent_message", "turn_completed"):
                    step_count += 1
                    model_steps[model] += 1
                    if ev_date:
                        steps_by_date[ev_date] += 1
                        _add_nested(model_steps_by_date, ev_date, model, 1)
                elif msg_type in ("tool_call", "function_call"):
                    tname = payload.get("name") or payload.get("tool") or "tool"
                    tools[str(tname)] += 1
            elif etype == "response_item":
                p = payload.get("payload") if isinstance(payload.get("payload"), dict) else payload
                role = payload.get("role") or p.get("role")
                if role == "user":
                    for c in (payload.get("content") or p.get("content") or []):
                        if isinstance(c, dict) and c.get("text"):
                            _record_prompt(c.get("text"))
                elif p.get("type") == "token_count":
                    info_obj = p.get("info")
                    if isinstance(info_obj, dict):
                        _record_usage(ev_date, info_obj)
                elif p.get("type") in ("custom_tool_call", "function_call") or payload.get("type") in ("custom_tool_call", "function_call"):
                    tname = payload.get("name") or p.get("name") or "tool"
                    tools[str(tname)] += 1

    if not cid:
        cid = path.stem.replace("rollout-", "")

    return {
        "cid": cid,
        "cwd": cwd,
        "model": model,
        "firstPrompt": first_prompt,
        "lastPrompt": last_prompt,
        "stepCount": step_count,
        "lastTaskEvent": last_task_event,
        "dateStr": fallback_date,
        "promptsByDate": dict(prompts_by_date),
        "stepsByDate": dict(steps_by_date),
        "tokensByDate": dict(tokens_by_date),
        "inputByDate": dict(input_by_date),
        "outputByDate": dict(output_by_date),
        "cacheReadByDate": dict(cache_read_by_date),
        "cacheWriteByDate": dict(cache_write_by_date),
        "costByDate": cost_by_date,
        "modelTokens": dict(model_tokens),
        "modelTokensByDate": model_today_tokens_by_date,
        "modelPrompts": dict(model_prompts),
        "modelPromptsByDate": model_prompts_by_date,
        "modelSteps": dict(model_steps),
        "modelStepsByDate": model_steps_by_date,
        "tools": dict(tools),
    }


def scan_codex_sessions(base_dir: Path) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Scan native rollout files in ~/.codex/sessions/**/*.jsonl with incremental caching."""
    sessions: list[dict[str, Any]] = []
    daily_stats: Counter[str] = Counter()
    daily_steps: Counter[str] = Counter()
    model_stats: dict[str, dict[str, int]] = {}
    today_model_tokens: Counter[str] = Counter()
    tool_counter: Counter[str] = Counter()
    ws_counter: Counter[str] = Counter()

    today_str = date_string(dt.datetime.now().date())
    sessions_root = base_dir / "sessions"
    default_home = str(Path.home())

    # Preload thread names from session_index.jsonl if available
    session_index_file = base_dir / "session_index.jsonl"
    session_names: dict[str, str] = {}
    if session_index_file.exists():
        try:
            with open(session_index_file, "r", encoding="utf-8", errors="replace") as f:
                for line in f:
                    if not line.strip():
                        continue
                    try:
                        obj = json.loads(line)
                        sid = obj.get("id") or obj.get("session_id")
                        tname = obj.get("thread_name") or obj.get("title")
                        if sid and tname:
                            session_names[str(sid)] = str(tname)
                    except Exception:
                        continue
        except Exception:
            pass

    # Preload prompts from history.jsonl if available
    history_file = base_dir / "history.jsonl"
    history_prompts: dict[str, list[str]] = {}
    if history_file.exists():
        try:
            with open(history_file, "r", encoding="utf-8", errors="replace") as f:
                for line in f:
                    if not line.strip():
                        continue
                    try:
                        obj = json.loads(line)
                        sid = obj.get("session_id")
                        txt = obj.get("text")
                        if sid and txt:
                            history_prompts.setdefault(str(sid), []).append(str(txt).strip())
                    except Exception:
                        continue
        except Exception:
            pass

    # Stat defensively before sorting so disappearing files never abort the scan
    file_entries: list[tuple[float, int, Path]] = []
    if sessions_root.exists():
        for p in sessions_root.rglob("*.jsonl"):
            try:
                st = p.stat()
                file_entries.append((st.st_mtime, st.st_size, p))
            except OSError:
                continue
    file_entries.sort(key=lambda item: item[0], reverse=True)

    cache_file = base_dir / "cache" / "codex_sessions_cache.json"
    prices_ver = pricing.version()
    file_cache = _load_session_cache(cache_file, prices_ver)
    cache_dirty = False
    seen_file_keys: set[str] = set()

    total_tokens_all = 0
    today_cache_read = 0
    today_cache_write = 0
    today_input = 0
    today_output = 0
    today_token_cost = 0.0
    seen_ids: set[str] = set()
    now_ts = time.time()

    for mtime_sec, size, path in file_entries:
        fkey = str(path)
        seen_file_keys.add(fkey)
        cached = file_cache.get(fkey)
        if cached and cached.get("mtime") == mtime_sec and cached.get("size") == size and isinstance(cached.get("data"), dict):
            parsed = cached["data"]
        else:
            try:
                parsed = _parse_single_codex_rollout(path, mtime_sec, default_home)
            except OSError:
                continue
            file_cache[fkey] = {"mtime": mtime_sec, "size": size, "data": parsed}
            cache_dirty = True

        cid = str(parsed.get("cid") or path.stem.replace("rollout-", ""))
        if cid in seen_ids:
            continue
        seen_ids.add(cid)

        # Merge per-file stats ONLY after deduplication
        for d, cnt in (parsed.get("promptsByDate") or {}).items():
            daily_stats[d] += int(cnt)
        for d, cnt in (parsed.get("stepsByDate") or {}).items():
            daily_steps[d] += int(cnt)
        for tname, cnt in (parsed.get("tools") or {}).items():
            tool_counter[tname] += int(cnt)

        today_cache_read += int((parsed.get("cacheReadByDate") or {}).get(today_str, 0))
        today_cache_write += int((parsed.get("cacheWriteByDate") or {}).get(today_str, 0))
        today_input += int((parsed.get("inputByDate") or {}).get(today_str, 0))
        today_output += int((parsed.get("outputByDate") or {}).get(today_str, 0))
        today_token_cost += float((parsed.get("costByDate") or {}).get(today_str, 0.0))

        for mname, tok in (parsed.get("modelTokens") or {}).items():
            total_tokens_all += int(tok)
            mb = model_stats.setdefault(mname, {
                "prompts": 0, "steps": 0, "tokens": 0,
                "todayPrompts": 0, "todaySteps": 0, "todayTokens": 0,
            })
            mb["tokens"] += int(tok)
        for mname, tok in ((parsed.get("modelTokensByDate") or {}).get(today_str) or {}).items():
            today_model_tokens[mname] += int(tok)
            mb = model_stats.setdefault(mname, {
                "prompts": 0, "steps": 0, "tokens": 0,
                "todayPrompts": 0, "todaySteps": 0, "todayTokens": 0,
            })
            mb["todayTokens"] += int(tok)
        for mname, cnt in (parsed.get("modelPrompts") or {}).items():
            mb = model_stats.setdefault(mname, {
                "prompts": 0, "steps": 0, "tokens": 0,
                "todayPrompts": 0, "todaySteps": 0, "todayTokens": 0,
            })
            mb["prompts"] += int(cnt)
        for mname, cnt in ((parsed.get("modelPromptsByDate") or {}).get(today_str) or {}).items():
            mb = model_stats.setdefault(mname, {
                "prompts": 0, "steps": 0, "tokens": 0,
                "todayPrompts": 0, "todaySteps": 0, "todayTokens": 0,
            })
            mb["todayPrompts"] += int(cnt)
        for mname, cnt in (parsed.get("modelSteps") or {}).items():
            mb = model_stats.setdefault(mname, {
                "prompts": 0, "steps": 0, "tokens": 0,
                "todayPrompts": 0, "todaySteps": 0, "todayTokens": 0,
            })
            mb["steps"] += int(cnt)
        for mname, cnt in ((parsed.get("modelStepsByDate") or {}).get(today_str) or {}).items():
            mb = model_stats.setdefault(mname, {
                "prompts": 0, "steps": 0, "tokens": 0,
                "todayPrompts": 0, "todaySteps": 0, "todayTokens": 0,
            })
            mb["todaySteps"] += int(cnt)

        first_prompt = str(parsed.get("firstPrompt") or "")
        last_prompt = str(parsed.get("lastPrompt") or "")
        if not first_prompt and cid in history_prompts:
            first_prompt = history_prompts[cid][0]
            last_prompt = history_prompts[cid][-1]

        last_task_event = str(parsed.get("lastTaskEvent") or "")
        if last_task_event == "task_started":
            turn_active = True
        elif last_task_event == "task_complete":
            turn_active = False
        else:
            turn_active = bool(now_ts - mtime_sec < 2.0)

        cwd = str(parsed.get("cwd") or default_home)
        ws_clean = sanitize_plain_text(cwd, 300)
        ws_name = Path(ws_clean).name if ws_clean else "Workspace"
        ws_counter[ws_clean] += 1

        title = session_names.get(cid) or first_prompt or last_prompt or f"Session {cid[:8]}"
        preview = last_prompt or first_prompt or title
        iso_mod = dt.datetime.fromtimestamp(mtime_sec, tz=dt.timezone.utc).isoformat() if mtime_sec else ""
        date_str = str(parsed.get("dateStr") or local_date_from_timestamp(mtime_sec))
        model = str(parsed.get("model") or "GPT-6 Luna")
        step_count = int(parsed.get("stepCount") or 0)

        sessions.append({
            "conversationId": cid,
            "title": sanitize_plain_text(title, 150),
            "preview": sanitize_plain_text(preview, 250),
            "stepCount": step_count,
            "lastModified": iso_mod,
            "date": date_str,
            "workspace": ws_clean,
            "workspaceName": ws_name,
            "status": "idle",
            "agentName": "Codex",
            # Only live locked sessions can be working; store turn_active for active check in scan()
            "_turnActive": turn_active,
            "notFullyIdle": False,
            "isWorking": False,
            "killed": False,
            "isActive": False,
            "isSubagent": False,
            "parentConversationId": None,
            "model": model,
            "timestamp": mtime_sec,
        })

    # Evict deleted files and persist cache atomically
    stale_keys = [k for k in file_cache if k not in seen_file_keys]
    if stale_keys:
        for k in stale_keys:
            file_cache.pop(k, None)
        cache_dirty = True
    if cache_dirty and base_dir.exists():
        try:
            scanner_common.ensure_private_dir(cache_file.parent)
            scanner_common.atomic_write_json(
                cache_file,
                {"version": SESSION_CACHE_VERSION, "pricesVersion": prices_ver, "files": file_cache},
                mode=0o600,
                allow_nan=False,
            )
        except Exception:
            pass

    extra_data = {
        "dailyStats": daily_stats,
        "dailySteps": daily_steps,
        "modelStats": model_stats,
        "todayModelTokens": today_model_tokens,
        "todayCacheRead": today_cache_read,
        "todayCacheWrite": today_cache_write,
        "todayInput": today_input,
        "todayOutput": today_output,
        "todayCost": round(today_token_cost, 4),
        "totalTokens": total_tokens_all,
        "toolCounter": tool_counter,
        "wsCounter": ws_counter,
    }
    return sessions, extra_data


def _pid_is_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def _is_hermes_codex_billing(provider: Any, base_url: Any) -> bool:
    """Return True if a Hermes billing route uses the OpenAI Codex / ChatGPT subscription."""
    prov = str(provider or "").strip().lower()
    url = str(base_url or "").strip().lower()
    if prov in ("openai-codex", "codex", "chatgpt"):
        return True
    if "chatgpt.com/backend-api" in url or "/backend-api/codex" in url:
        return True
    return False


def iter_hermes_state_dbs(hermes_dir: Path | None) -> list[tuple[str, Path]]:
    """Return [(profile_name, db_path), ...] for root and profile Hermes state.db files."""
    if not hermes_dir or not hermes_dir.exists():
        return []
    dbs: list[tuple[str, Path]] = []
    root_db = hermes_dir / "state.db"
    if root_db.is_file():
        dbs.append(("default", root_db))
    profiles_dir = hermes_dir / "profiles"
    if profiles_dir.is_dir():
        try:
            for entry in sorted(profiles_dir.iterdir(), key=lambda p: p.name):
                if not entry.is_dir():
                    continue
                prof_db = entry / "state.db"
                if prof_db.is_file():
                    dbs.append((entry.name, prof_db))
        except OSError:
            pass
    return dbs


def _open_sqlite_ro(db_path: Path) -> sqlite3.Connection | None:
    try:
        con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=1.0)
        con.row_factory = sqlite3.Row
        return con
    except sqlite3.Error:
        return None


def _table_set(con: sqlite3.Connection) -> set[str]:
    try:
        return {str(r[0]) for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    except sqlite3.Error:
        return set()


def _parse_lease_pid(holder: Any) -> int:
    m = re.search(r"\bpid=(\d+)\b", str(holder or ""))
    return int(m.group(1)) if m else 0


def _distribute_by_day_weights(total: int, weights: dict[str, int], fallback_day: str) -> dict[str, int]:
    """Distribute an integer total across days proportionally to weights (exact sum preserved)."""
    if total <= 0:
        return {}
    if not weights:
        return {fallback_day: total} if fallback_day else {}
    if len(weights) == 1:
        only_day = next(iter(weights))
        return {only_day: total}
    w_sum = sum(weights.values())
    if w_sum <= 0:
        return {fallback_day: total} if fallback_day else {}
    items = sorted(weights.items())
    out: dict[str, int] = {}
    assigned = 0
    for day, w in items[:-1]:
        share = int(round(total * (w / w_sum)))
        if share > 0:
            out[day] = share
            assigned += share
    rem = max(0, total - assigned)
    if rem > 0:
        out[items[-1][0]] = rem
    return out


def scan_hermes_codex_sessions(
    hermes_dir: Path | None,
    now_ts: float | None = None,
) -> tuple[list[dict[str, Any]], dict[str, Any], dict[str, int]]:
    """Scan Hermes Agent SQLite databases for OpenAI Codex / ChatGPT subscription usage.

    Returns (sessions, extra_data, active_hermes_locks) where active_hermes_locks maps
    conversationId -> pid for live Hermes sessions.
    """
    sessions: list[dict[str, Any]] = []
    daily_stats: Counter[str] = Counter()
    daily_steps: Counter[str] = Counter()
    model_stats: dict[str, dict[str, int]] = {}
    today_model_tokens: Counter[str] = Counter()
    tool_counter: Counter[str] = Counter()
    ws_counter: Counter[str] = Counter()
    active_hermes_locks: dict[str, int] = {}

    total_tokens_all = 0
    today_cache_read = 0
    today_cache_write = 0
    today_input = 0
    today_output = 0
    today_token_cost = 0.0

    dbs = iter_hermes_state_dbs(hermes_dir)
    if not dbs:
        return sessions, {
            "dailyStats": daily_stats,
            "dailySteps": daily_steps,
            "modelStats": model_stats,
            "todayModelTokens": today_model_tokens,
            "todayCacheRead": 0,
            "todayCacheWrite": 0,
            "todayInput": 0,
            "todayOutput": 0,
            "todayCost": 0.0,
            "totalTokens": 0,
            "toolCounter": tool_counter,
            "wsCounter": ws_counter,
        }, active_hermes_locks

    now = time.time() if now_ts is None else now_ts
    today_str = date_string(dt.datetime.fromtimestamp(now).date())
    default_home = str(Path.home())

    # 1. Detect live Hermes gateway PIDs across all DBs (root state.db typically holds gateway_heartbeats)
    live_gateway_pids: list[int] = []
    for _profile, db_path in dbs:
        con = _open_sqlite_ro(db_path)
        if con is None:
            continue
        try:
            tables = _table_set(con)
            if "gateway_heartbeats" in tables:
                for row in con.execute(
                    "SELECT pid, last_heartbeat FROM gateway_heartbeats WHERE last_heartbeat >= ?",
                    (now - 600.0,),
                ):
                    pid = scanner_common.safe_int(row["pid"], 0)
                    if pid > 0 and _pid_is_alive(pid):
                        live_gateway_pids.append(pid)
        except sqlite3.Error:
            pass
        finally:
            con.close()

    default_gateway_pid = live_gateway_pids[0] if live_gateway_pids else 0
    seen_ids: set[str] = set()

    # 2. Scan each Hermes state.db for OpenAI Codex / ChatGPT subscription sessions
    for profile_name, db_path in dbs:
        con = _open_sqlite_ro(db_path)
        if con is None:
            continue
        try:
            tables = _table_set(con)
            if "sessions" not in tables:
                continue

            # Active turn leases (real-time Working signal)
            active_turn_leases: dict[str, int] = {}
            if "session_turn_leases" in tables:
                try:
                    for row in con.execute(
                        "SELECT conversation_id, holder, expires_at FROM session_turn_leases WHERE expires_at > ?",
                        (now,),
                    ):
                        conv_id = str(row["conversation_id"] or "").strip()
                        if not conv_id:
                            continue
                        lease_pid = _parse_lease_pid(row["holder"])
                        if lease_pid > 0 and not _pid_is_alive(lease_pid):
                            continue
                        active_turn_leases[conv_id] = lease_pid or default_gateway_pid
                except sqlite3.Error:
                    pass

            # Collect session_model_usage rows backed by openai-codex / ChatGPT
            usage_by_session: dict[str, list[dict[str, Any]]] = {}
            if "session_model_usage" in tables:
                try:
                    for row in con.execute(
                        "SELECT session_id, model, billing_provider, billing_base_url, "
                        "input_tokens, output_tokens, cache_read_tokens, cache_write_tokens, "
                        "api_call_count, first_seen, last_seen FROM session_model_usage"
                    ):
                        if not _is_hermes_codex_billing(row["billing_provider"], row["billing_base_url"]):
                            continue
                        sid = str(row["session_id"] or "").strip()
                        if sid:
                            usage_by_session.setdefault(sid, []).append(dict(row))
                except sqlite3.Error:
                    pass

            # Read sessions table
            try:
                sess_rows = list(con.execute(
                    "SELECT id, source, model, billing_provider, billing_base_url, billing_mode, "
                    "started_at, ended_at, last_activity_at, message_count, tool_call_count, api_call_count, "
                    "input_tokens, output_tokens, cache_read_tokens, cache_write_tokens, title, cwd "
                    "FROM sessions ORDER BY COALESCE(last_activity_at, started_at, 0) DESC"
                ))
            except sqlite3.Error:
                continue

            for srow in sess_rows:
                sid = str(srow["id"] or "").strip()
                if not sid:
                    continue
                is_codex_sess = _is_hermes_codex_billing(srow["billing_provider"], srow["billing_base_url"])
                u_rows = usage_by_session.get(sid) or []
                if not is_codex_sess and not u_rows:
                    continue

                cid = f"hermes:{profile_name}:{sid}" if profile_name != "default" else f"hermes:{sid}"
                if cid in seen_ids:
                    continue
                seen_ids.add(cid)

                started_at = normalize_timestamp_seconds(srow["started_at"])
                ended_at = normalize_timestamp_seconds(srow["ended_at"])
                last_act = normalize_timestamp_seconds(srow["last_activity_at"])
                last_seen_max = max(
                    [started_at, last_act]
                    + [normalize_timestamp_seconds(u.get("last_seen")) for u in u_rows]
                )
                fallback_date = local_date_from_timestamp(last_seen_max or now)

                # Scan messages for this session (prompts, steps, tools, previews)
                prompts_by_date: Counter[str] = Counter()
                steps_by_date: Counter[str] = Counter()
                first_prompt = ""
                last_prompt = ""
                step_count = 0
                if "messages" in tables:
                    try:
                        for mrow in con.execute(
                            "SELECT role, content, tool_name, timestamp FROM messages "
                            "WHERE session_id = ? ORDER BY id ASC",
                            (sid,),
                        ):
                            role = str(mrow["role"] or "").strip().lower()
                            ev_date = local_date_from_timestamp(mrow["timestamp"]) or fallback_date
                            if role == "user":
                                txt = str(mrow["content"] or "").strip()
                                if txt and not txt.startswith("<"):
                                    if not first_prompt:
                                        first_prompt = txt
                                    last_prompt = txt
                                if ev_date:
                                    prompts_by_date[ev_date] += 1
                            elif role == "assistant":
                                step_count += 1
                                if ev_date:
                                    steps_by_date[ev_date] += 1
                            tname = str(mrow["tool_name"] or "").strip()
                            if tname:
                                tool_counter[tname] += 1
                    except sqlite3.Error:
                        pass

                if step_count == 0:
                    api_calls = scanner_common.safe_int(srow["api_call_count"], 0)
                    if api_calls > 0:
                        step_count = api_calls
                        if fallback_date:
                            steps_by_date[fallback_date] += api_calls

                # Aggregate token usage from session_model_usage (or fall back to sessions columns)
                usage_entries: list[tuple[str, int, int, int, int, str]] = []
                if u_rows:
                    for u in u_rows:
                        m_display = clean_model_display_name(str(u.get("model") or srow["model"] or "GPT-6 Luna"))
                        inp = max(0, scanner_common.safe_int(u.get("input_tokens"), 0))
                        out = max(0, scanner_common.safe_int(u.get("output_tokens"), 0))
                        cread = max(0, scanner_common.safe_int(u.get("cache_read_tokens"), 0))
                        cwrite = max(0, scanner_common.safe_int(u.get("cache_write_tokens"), 0))
                        u_date = local_date_from_timestamp(u.get("last_seen") or u.get("first_seen") or last_seen_max) or fallback_date
                        usage_entries.append((m_display, inp, out, cread, cwrite, u_date))
                else:
                    m_display = clean_model_display_name(str(srow["model"] or "GPT-6 Luna"))
                    inp = max(0, scanner_common.safe_int(srow["input_tokens"], 0))
                    out = max(0, scanner_common.safe_int(srow["output_tokens"], 0))
                    cread = max(0, scanner_common.safe_int(srow["cache_read_tokens"], 0))
                    cwrite = max(0, scanner_common.safe_int(srow["cache_write_tokens"], 0))
                    usage_entries.append((m_display, inp, out, cread, cwrite, fallback_date))

                day_weights = dict(steps_by_date) if steps_by_date else dict(prompts_by_date)
                session_model_tokens: Counter[str] = Counter()

                for m_display, inp, out, cread, cwrite, u_date in usage_entries:
                    tot = inp + out + cread + cwrite
                    if tot <= 0:
                        continue
                    total_tokens_all += tot
                    session_model_tokens[m_display] += tot
                    mb = model_stats.setdefault(m_display, {
                        "prompts": 0, "steps": 0, "tokens": 0,
                        "todayPrompts": 0, "todaySteps": 0, "todayTokens": 0,
                    })
                    mb["tokens"] += tot

                    inp_by_day = _distribute_by_day_weights(inp, day_weights, u_date)
                    out_by_day = _distribute_by_day_weights(out, day_weights, u_date)
                    cr_by_day = _distribute_by_day_weights(cread, day_weights, u_date)
                    cw_by_day = _distribute_by_day_weights(cwrite, day_weights, u_date)

                    t_inp = inp_by_day.get(today_str, 0)
                    t_out = out_by_day.get(today_str, 0)
                    t_cr = cr_by_day.get(today_str, 0)
                    t_cw = cw_by_day.get(today_str, 0)
                    t_tot = t_inp + t_out + t_cr + t_cw
                    if t_tot > 0:
                        today_input += t_inp
                        today_output += t_out
                        today_cache_read += t_cr
                        today_cache_write += t_cw
                        today_token_cost += estimate_codex_token_cost(m_display, t_inp, t_out, t_cr, t_cw)
                        today_model_tokens[m_display] += t_tot
                        mb["todayTokens"] += t_tot

                primary_model = (
                    session_model_tokens.most_common(1)[0][0]
                    if session_model_tokens
                    else clean_model_display_name(str(srow["model"] or "GPT-6 Luna"))
                )
                mb_primary = model_stats.setdefault(primary_model, {
                    "prompts": 0, "steps": 0, "tokens": 0,
                    "todayPrompts": 0, "todaySteps": 0, "todayTokens": 0,
                })
                for d, cnt in prompts_by_date.items():
                    daily_stats[d] += int(cnt)
                    mb_primary["prompts"] += int(cnt)
                    if d == today_str:
                        mb_primary["todayPrompts"] += int(cnt)
                for d, cnt in steps_by_date.items():
                    daily_steps[d] += int(cnt)
                    mb_primary["steps"] += int(cnt)
                    if d == today_str:
                        mb_primary["todaySteps"] += int(cnt)

                # Determine live state: Working (active turn lease) vs Waiting (open + recent/live gateway)
                turn_active = sid in active_turn_leases
                is_open_recent = (
                    ended_at <= 0.0
                    and last_seen_max > 0.0
                    and (
                        (default_gateway_pid > 0 and (now - last_seen_max) <= 1800.0)
                        or (now - last_seen_max) <= 300.0
                    )
                )
                is_live = turn_active or is_open_recent
                if is_live:
                    active_hermes_locks[cid] = active_turn_leases.get(sid, default_gateway_pid)

                cwd = str(srow["cwd"] or default_home)
                ws_clean = sanitize_plain_text(cwd, 300)
                ws_name = Path(ws_clean).name if ws_clean else "Workspace"
                ws_counter[ws_clean] += 1

                raw_title = str(srow["title"] or "").strip()
                base_title = raw_title or first_prompt or last_prompt or f"Hermes {sid[:8]}"
                title = f"Hermes ({profile_name}): {base_title}" if profile_name != "default" else f"Hermes: {base_title}"
                preview = last_prompt or first_prompt or base_title
                iso_mod = dt.datetime.fromtimestamp(last_seen_max, tz=dt.timezone.utc).isoformat() if last_seen_max else ""

                sessions.append({
                    "conversationId": cid,
                    "title": sanitize_plain_text(title, 150),
                    "preview": sanitize_plain_text(preview, 250),
                    "stepCount": step_count,
                    "lastModified": iso_mod,
                    "date": fallback_date,
                    "workspace": ws_clean,
                    "workspaceName": ws_name,
                    "status": "idle",
                    "agentName": "Codex",
                    "_turnActive": turn_active,
                    "notFullyIdle": False,
                    "isWorking": False,
                    "killed": False,
                    "isActive": False,
                    "isSubagent": False,
                    "parentConversationId": None,
                    "model": primary_model,
                    "timestamp": last_seen_max,
                })
        finally:
            con.close()

    extra_data = {
        "dailyStats": daily_stats,
        "dailySteps": daily_steps,
        "modelStats": model_stats,
        "todayModelTokens": today_model_tokens,
        "todayCacheRead": today_cache_read,
        "todayCacheWrite": today_cache_write,
        "todayInput": today_input,
        "todayOutput": today_output,
        "todayCost": round(today_token_cost, 4),
        "totalTokens": total_tokens_all,
        "toolCounter": tool_counter,
        "wsCounter": ws_counter,
    }
    return sessions, extra_data, active_hermes_locks


def _merge_extra_stats(base: dict[str, Any], addition: dict[str, Any]) -> None:
    base["dailyStats"].update(addition["dailyStats"])
    base["dailySteps"].update(addition["dailySteps"])
    base["todayModelTokens"].update(addition["todayModelTokens"])
    base["toolCounter"].update(addition["toolCounter"])
    base["wsCounter"].update(addition["wsCounter"])
    base["todayCacheRead"] += int(addition["todayCacheRead"])
    base["todayCacheWrite"] += int(addition["todayCacheWrite"])
    base["todayInput"] += int(addition["todayInput"])
    base["todayOutput"] += int(addition["todayOutput"])
    base["todayCost"] = round(float(base["todayCost"]) + float(addition["todayCost"]), 4)
    base["totalTokens"] += int(addition["totalTokens"])
    for mname, mdata in addition["modelStats"].items():
        mb = base["modelStats"].setdefault(mname, {
            "prompts": 0, "steps": 0, "tokens": 0,
            "todayPrompts": 0, "todaySteps": 0, "todayTokens": 0,
        })
        for k in ("prompts", "steps", "tokens", "todayPrompts", "todaySteps", "todayTokens"):
            mb[k] += int(mdata.get(k, 0))


def scan(
    base_dir: Path | None = None,
    force: bool = False,
    alert_threshold: int | None = None,
    hermes_dir: Path | None = None,
) -> dict[str, Any]:
    """Execute complete Codex scanner (native ~/.codex + Hermes Agent openai-codex), returning unified JSON."""
    base_dir = base_dir or default_base_dir()
    is_default_base = False
    try:
        is_default_base = base_dir.resolve() == default_base_dir().resolve()
    except OSError:
        is_default_base = False

    effective_hermes_dir = hermes_dir if hermes_dir is not None else (default_hermes_dir() if is_default_base else None)
    has_codex_dir = base_dir.exists()
    has_hermes_dir = bool(effective_hermes_dir and effective_hermes_dir.exists())

    if not has_codex_dir and not has_hermes_dir:
        return empty_result()

    today_str = date_string(dt.datetime.now().date())
    recent_dates = recent_date_strings()

    # 1. Fetch native Codex sessions
    if has_codex_dir:
        sessions, extra = scan_codex_sessions(base_dir)
    else:
        sessions = []
        extra = {
            "dailyStats": Counter(),
            "dailySteps": Counter(),
            "modelStats": {},
            "todayModelTokens": Counter(),
            "todayCacheRead": 0,
            "todayCacheWrite": 0,
            "todayInput": 0,
            "todayOutput": 0,
            "todayCost": 0.0,
            "totalTokens": 0,
            "toolCounter": Counter(),
            "wsCounter": Counter(),
        }

    # 1b. Merge Hermes Agent sessions using OpenAI Codex / ChatGPT subscription
    hermes_active_locks: dict[str, int] = {}
    if has_hermes_dir:
        h_sessions, h_extra, hermes_active_locks = scan_hermes_codex_sessions(effective_hermes_dir)
        sessions.extend(h_sessions)
        _merge_extra_stats(extra, h_extra)

    # 2. Check active lock files + open rollout files + live Hermes sessions
    active_locks = check_active_lock_threads(base_dir) if has_codex_dir else {}
    if is_default_base and has_codex_dir:
        for cid_open, pid_open in detect_open_codex_rollout_threads(base_dir).items():
            active_locks.setdefault(cid_open, pid_open)
    for cid_h, pid_h in hermes_active_locks.items():
        active_locks.setdefault(cid_h, pid_h)
    has_active_session = len(active_locks) > 0

    active_sessions: list[dict[str, Any]] = []
    any_working = False
    existing_ids = {s["conversationId"] for s in sessions}

    for s in sessions:
        cid = s["conversationId"]
        turn_active = bool(s.pop("_turnActive", False))
        if cid in active_locks:
            s["isActive"] = True
            s["status"] = "active"
            s["pid"] = active_locks[cid]
            s["notFullyIdle"] = turn_active
            s["isWorking"] = turn_active
            if turn_active:
                any_working = True
            active_sessions.append(s)

    home_str = str(Path.home())
    home_name = Path.home().name or "Home"
    for tid, pid in active_locks.items():
        if tid not in existing_ids:
            item = {
                "conversationId": tid,
                "title": f"Codex Session {tid[:8]}",
                "preview": "Waiting for user prompt...",
                "stepCount": 0,
                "lastModified": dt.datetime.now(dt.timezone.utc).isoformat(),
                "date": today_str,
                "workspace": home_str,
                "workspaceName": home_name,
                "status": "active",
                "agentName": "Codex",
                "notFullyIdle": False,
                "isWorking": False,
                "killed": False,
                "isActive": True,
                "isSubagent": False,
                "parentConversationId": None,
                "model": "GPT-6 Luna",
                "pid": pid,
                "timestamp": time.time(),
            }
            sessions.insert(0, item)
            active_sessions.insert(0, item)
            existing_ids.add(tid)

    # Sort active sessions first, then by timestamp descending
    sessions.sort(key=lambda s: (1 if s.get("isActive") else 0, float(s.get("timestamp") or 0.0)), reverse=True)
    active_status = "Working" if any_working else ("Waiting" if has_active_session else "Idle")

    # 3. Fetch RPC limits & account info (with Hermes ChatGPT OAuth fallback)
    if effective_hermes_dir is not None:
        rpc_data = fetch_codex_rpc_cached(base_dir, force=force, hermes_dir=effective_hermes_dir)
    else:
        rpc_data = fetch_codex_rpc_cached(base_dir, force=force)

    # 4. Model usage formatting
    model_stats = extra["modelStats"]
    total_tokens_all = extra["totalTokens"]
    model_list = []

    for mname, mdata in model_stats.items():
        sh_frac = (mdata["tokens"] / total_tokens_all) if total_tokens_all > 0 else 0.0
        model_list.append({
            "name": mname,
            "prompts": mdata["prompts"],
            "steps": mdata["steps"],
            "tokens": mdata["tokens"],
            "todayPrompts": mdata["todayPrompts"],
            "todaySteps": mdata["todaySteps"],
            "todayTokens": mdata["todayTokens"],
            "shareFraction": round(sh_frac, 4),
            "sharePercent": round(sh_frac * 100.0, 1),
            "color": get_model_color(mname),
        })

    model_list.sort(key=lambda x: x["tokens"], reverse=True)
    if not model_list:
        model_list.append({
            "name": rpc_data.get("currentModel", "GPT-6 Luna"),
            "prompts": 0, "steps": 0, "tokens": 0,
            "todayPrompts": 0, "todaySteps": 0, "todayTokens": 0,
            "shareFraction": 1.0, "sharePercent": 100.0,
            "color": "#10A37F",
        })

    current_model = (
        str(sessions[0].get("model") or "").strip()
        if sessions and sessions[0].get("model")
        else (model_list[0]["name"] if model_list else "GPT-6 Luna")
    )

    # 5. Daily history (prompts and steps tracked separately)
    daily_stats = extra["dailyStats"]
    daily_steps = extra["dailySteps"]
    recent_days = []
    for d in recent_dates:
        cnt = daily_stats.get(d, 0)
        st_cnt = daily_steps.get(d, 0)
        recent_days.append({
            "date": d,
            "messageCount": cnt,
            "prompts": cnt,
            "steps": st_cnt,
        })

    today_prompts = daily_stats.get(today_str, 0)
    today_steps = daily_steps.get(today_str, 0)
    today_total_tokens = sum(extra["todayModelTokens"].values())

    cache_read = extra["todayCacheRead"]
    cache_write = extra["todayCacheWrite"]
    inp = extra["todayInput"]
    denom = cache_read + cache_write + inp
    cache_hit_rate = round((cache_read / denom) * 100.0, 1) if denom > 0 else 0.0

    recent_workspaces = [
        {"path": ws, "name": Path(ws).name, "count": cnt}
        for ws, cnt in extra["wsCounter"].most_common(5)
    ]
    tools_dict = dict(extra["toolCounter"].most_common(10))

    cached_at = float(rpc_data.get("_cachedAt") or 0)
    quota_updated_at = dt.datetime.fromtimestamp(cached_at, tz=dt.timezone.utc).isoformat() if cached_at > 0 else ""
    quota_updated_ms = int(cached_at * 1000) if cached_at > 0 else 0

    return {
        "schemaVersion": 1,
        "id": "codex",
        "name": "Codex",
        "ready": True,
        "active": has_active_session,
        "activeStatus": active_status,
        "hasActiveSession": has_active_session,
        "hasLocalStats": bool(sessions or extra["totalTokens"] > 0),
        "tierLabel": rpc_data.get("tierLabel", "OpenAI Codex"),
        "currentModel": current_model,
        "todayPrompts": today_prompts,
        "todaySessions": len([s for s in sessions if s.get("date") == today_str]) or (1 if has_active_session else 0),
        "todaySteps": today_steps,
        "todayTotalTokens": today_total_tokens,
        "todayTokenCost": round(float(extra.get("todayCost", 0.0)), 2),
        "todayTokensByModel": dict(extra["todayModelTokens"]),
        "todayCacheReadTokens": cache_read,
        "todayCacheCreationTokens": cache_write,
        "todayInputTokens": inp,
        "todayOutputTokens": extra["todayOutput"],
        "todayCacheHitRate": cache_hit_rate,
        "recentDays": recent_days,
        "totalPrompts": sum(daily_stats.values()),
        "totalSessions": len(sessions),
        "totalSteps": sum(s.get("stepCount", 0) for s in sessions),
        "activeSessions": active_sessions,
        "recentSessions": sessions[:10],
        "toolUsage": tools_dict,
        "modelUsage": extra["modelStats"],
        "modelList": model_list,
        "quotaGroups": rpc_data.get("quotaGroups", []),
        "limits": rpc_data.get("limits", []),
        "recentWorkspaces": recent_workspaces,
        "updatedAt": dt.datetime.now(dt.timezone.utc).isoformat(),
        "quotaUpdatedAt": quota_updated_at,
        "quotaUpdatedMs": quota_updated_ms,
        "lastFullRefreshMs": int(time.time() * 1000),
        "usageStatusText": active_status,
        "authHelpText": "",
    }


scan_codex = scan


def is_codex_process(pid: int) -> bool:
    """Verify that process exists and belongs to Codex (fails closed when /proc unavailable)."""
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
        if exe_name == "codex" or exe_name.startswith("codex-"):
            return True
    except Exception:
        pass

    try:
        raw_args = Path(f"/proc/{pid}/cmdline").read_bytes().split(b"\x00")
        argv = [a.decode("utf-8", "replace") for a in raw_args if a]
        if argv:
            arg0 = os.path.basename(argv[0]).lower()
            if arg0 == "codex" or arg0.startswith("codex-"):
                return True
            # Node/wrapper running codex CLI
            if arg0 in ("node", "bun", "deno") and len(argv) >= 2:
                script = os.path.basename(argv[1]).lower()
                if script == "codex" or script.startswith("codex.") or "/codex/" in argv[1].lower():
                    return True
    except Exception:
        pass

    return False


def kill_session(session_id: str, base_dir: Path | None = None) -> bool:
    """Terminate the process running a given Codex session ID after verifying identity."""
    safe_sid = scanner_common.validate_session_id(session_id)
    if not safe_sid:
        return False
    base_dir = base_dir or default_base_dir()
    locks_dir = (base_dir / "thread-writer-locks").resolve()
    lock_file = (locks_dir / f"{safe_sid}.lock").resolve()
    if lock_file.parent != locks_dir or not lock_file.exists():
        return False

    pids: set[int] = set()
    # 1. Resolve via /proc/locks (dev_major, dev_minor, inode)
    key = scanner_common.stat_dev_ino(lock_file)
    if key:
        flock_map = scanner_common.read_flock_pids_by_dev_ino()
        for p in flock_map.get(key, ()):
            if p != os.getpid():
                pids.add(p)

    # 2. Fallback to fuser with timeout
    if not pids and shutil.which("fuser"):
        try:
            out = subprocess.check_output(
                ["fuser", str(lock_file)], stderr=subprocess.DEVNULL, text=True, timeout=2.0
            )
            for token in out.strip().split():
                clean = "".join(c for c in token if c.isdigit())
                if clean:
                    p = int(clean)
                    if p != os.getpid():
                        pids.add(p)
        except Exception:
            pass

    # 3. Fallback to /proc/*/fd exact resolved path match
    if not pids:
        target_str = str(lock_file)
        for fd_path in glob.glob("/proc/[0-9]*/fd/*"):
            try:
                if os.readlink(fd_path) == target_str:
                    p = int(fd_path.split("/")[2])
                    if p != os.getpid():
                        pids.add(p)
            except Exception:
                pass

    killed_any = False
    for pid in pids:
        if is_codex_process(pid):
            try:
                os.kill(pid, signal.SIGTERM)
                killed_any = True
            except Exception:
                pass

    return killed_any


def main() -> None:
    parser = argparse.ArgumentParser(description="Codex Usage Scanner")
    parser.add_argument("path", nargs="?", default=None, help="Path to ~/.codex")
    parser.add_argument("--json", action="store_true", help="Emit JSON output")
    parser.add_argument("--force", action="store_true", help="Bypass cache and force refresh")
    parser.add_argument("--kill", type=str, default=None, help="Kill the running session by ID")
    args = parser.parse_args()

    base_dir = expand_path(args.path) if args.path else default_base_dir()

    if args.kill:
        ok = kill_session(args.kill, base_dir)
        print(json.dumps({"success": ok, "conversationId": args.kill}))
        return

    res = scan(base_dir, force=args.force)
    print(json.dumps(res, indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()
