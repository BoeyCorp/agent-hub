#!/usr/bin/env python3
"""Shared primitives for Agent Hub scanners, telemetry, and state files."""

from __future__ import annotations

import datetime as dt
import json
import math
import os
import re
import stat
import tempfile
from pathlib import Path
from typing import Any

SESSION_ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,128}$")
_CTRL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f]")
_WS_RE = re.compile(r"\s+")
_FRAC_TZ_RE = re.compile(r"^(\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2})\.(\d+)([Zz]|[+-]\d{2}:?\d{2})?$")


def validate_session_id(sid: Any) -> str | None:
    """Return a validated session/conversation ID or None if unsafe."""
    if not isinstance(sid, str):
        return None
    s = sid.strip()
    if not s or s in (".", "..") or not SESSION_ID_RE.fullmatch(s):
        return None
    return s


def sanitize_plain_text(val: Any, max_len: int = 250) -> str:
    if val is None:
        return ""
    text = _CTRL_RE.sub("", str(val))
    text = _WS_RE.sub(" ", text).strip()
    return text[:max_len]


def safe_int(val: Any, default: int = 0) -> int:
    if val is None or isinstance(val, bool):
        return default
    try:
        return int(val)
    except (TypeError, ValueError):
        try:
            f = float(val)
            return int(f) if math.isfinite(f) else default
        except (TypeError, ValueError):
            return default


def safe_float(val: Any, default: float | None = None) -> float | None:
    if val is None or isinstance(val, bool):
        return default
    try:
        f = float(val)
        return f if math.isfinite(f) else default
    except (TypeError, ValueError):
        return default


def date_string(d: dt.date) -> str:
    return d.strftime("%Y-%m-%d")


def recent_date_strings(days: int = 7) -> list[str]:
    today = dt.datetime.now().date()
    return [date_string(today - dt.timedelta(days=i)) for i in range(days - 1, -1, -1)]


def normalize_timestamp_seconds(val: Any) -> float | None:
    """Normalize a numeric epoch (seconds or milliseconds) or ISO string to epoch seconds."""
    if val is None or isinstance(val, bool):
        return None
    if isinstance(val, (int, float)):
        f = float(val)
        if not math.isfinite(f) or f <= 0:
            return None
        return f / 1000.0 if f > 10_000_000_000 else f
    raw = str(val).strip()
    if not raw:
        return None
    try:
        f = float(raw)
        if math.isfinite(f) and f > 0:
            return f / 1000.0 if f > 10_000_000_000 else f
    except ValueError:
        pass
    parsed = parse_iso_datetime(raw)
    if parsed is not None:
        return parsed.timestamp()
    return None


def parse_iso_datetime(raw: str) -> dt.datetime | None:
    """Parse ISO-8601 datetime strings including nanosecond precision, preserving timezone."""
    s = (raw or "").strip()
    if not s:
        return None
    m = _FRAC_TZ_RE.match(s)
    if m:
        base, frac, tz = m.groups()
        s = f"{base}.{frac[:6]}{tz or ''}"
    if s.endswith(("Z", "z")):
        s = s[:-1] + "+00:00"
    try:
        parsed = dt.datetime.fromisoformat(s)
    except ValueError:
        return None
    return parsed


def local_date_from_timestamp(val: Any) -> str:
    """Return local YYYY-MM-DD for epoch or ISO-8601 input, or '' if missing/invalid."""
    if val is None or isinstance(val, bool):
        return ""
    if isinstance(val, (int, float)):
        sec = normalize_timestamp_seconds(val)
        if sec is None:
            return ""
        try:
            return date_string(dt.datetime.fromtimestamp(sec).date())
        except (OSError, OverflowError, ValueError):
            return ""

    raw = str(val).strip()
    if not raw:
        return ""
    # Pure numeric string
    try:
        f = float(raw)
        sec = normalize_timestamp_seconds(f)
        if sec is not None:
            return date_string(dt.datetime.fromtimestamp(sec).date())
    except (ValueError, OSError, OverflowError):
        pass

    # Date-only string YYYY-MM-DD
    if len(raw) == 10 and raw[4] == "-" and raw[7] == "-":
        try:
            return date_string(dt.date.fromisoformat(raw))
        except ValueError:
            return ""

    parsed = parse_iso_datetime(raw)
    if parsed is None:
        return ""
    if parsed.tzinfo is not None:
        parsed = parsed.astimezone()
    return date_string(parsed.date())


def ensure_private_dir(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(path, 0o700)
    except OSError:
        pass
    return path


def atomic_write_json(
    path: Path,
    data: Any,
    *,
    mode: int | None = 0o600,
    allow_nan: bool = False,
    indent: int | None = None,
    trailing_newline: bool = False,
    preserve_symlink: bool = False,
    backup_suffix: str | None = None,
) -> None:
    """Atomically write JSON using a unique temp file in the target directory."""
    target = Path(path)
    if preserve_symlink and target.is_symlink():
        target = target.resolve()
    target.parent.mkdir(parents=True, exist_ok=True)

    existing_mode: int | None = None
    if target.exists():
        try:
            existing_mode = stat.S_IMODE(target.stat().st_mode)
        except OSError:
            existing_mode = None

    effective_mode = existing_mode if (preserve_symlink and existing_mode is not None) else (
        existing_mode if mode is None else mode
    )

    if backup_suffix and target.exists():
        backup = target.with_suffix(target.suffix + backup_suffix)
        try:
            raw_old = target.read_bytes()
            b_fd, b_tmp = tempfile.mkstemp(dir=target.parent, prefix=f".{backup.name}.", suffix=".tmp")
            try:
                if effective_mode is not None:
                    os.fchmod(b_fd, effective_mode)
                with os.fdopen(b_fd, "wb") as bf:
                    bf.write(raw_old)
                    bf.flush()
                    os.fsync(bf.fileno())
                os.replace(b_tmp, backup)
            except Exception:
                try:
                    os.unlink(b_tmp)
                except OSError:
                    pass
        except OSError:
            pass

    fd, tmp_name = tempfile.mkstemp(dir=target.parent, prefix=f".{target.name}.", suffix=".tmp")
    try:
        if effective_mode is not None:
            try:
                os.fchmod(fd, effective_mode)
            except OSError:
                pass
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=indent, allow_nan=allow_nan)
            if trailing_newline:
                f.write("\n")
            f.flush()
            try:
                os.fsync(f.fileno())
            except OSError:
                pass
        os.replace(tmp_name, target)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def read_flock_pids_by_dev_ino() -> dict[tuple[int, int, int], set[int]]:
    """Parse /proc/locks into {(dev_major, dev_minor, inode): {pid, ...}} for FLOCK locks."""
    result: dict[tuple[int, int, int], set[int]] = {}
    try:
        with open("/proc/locks", "r", encoding="utf-8", errors="replace") as f:
            for line in f:
                parts = line.split()
                if len(parts) < 6 or parts[1] != "FLOCK":
                    continue
                try:
                    pid = int(parts[4])
                    dev_ino = parts[5].split(":")
                    if len(dev_ino) != 3:
                        continue
                    key = (int(dev_ino[0], 16), int(dev_ino[1], 16), int(dev_ino[2]))
                    result.setdefault(key, set()).add(pid)
                except ValueError:
                    continue
    except OSError:
        pass
    return result


def stat_dev_ino(path: Path) -> tuple[int, int, int] | None:
    try:
        st = path.stat()
        return (os.major(st.st_dev), os.minor(st.st_dev), st.st_ino)
    except OSError:
        return None


def group_session_hierarchy(sessions: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Group subagent sessions recursively under their parent sessions with cycle protection."""
    if not sessions:
        return []

    def _key(s: dict[str, Any], cid: str) -> tuple[str, str]:
        return (str(s.get("agentId") or ""), cid)

    by_key: dict[tuple[str, str], dict[str, Any]] = {}
    for s in sessions:
        cid = s.get("conversationId")
        if cid:
            by_key[_key(s, str(cid))] = s

    parent_to_children: dict[tuple[str, str], list[dict[str, Any]]] = {}
    standalone: list[dict[str, Any]] = []

    for s in sessions:
        cid = str(s.get("conversationId") or "")
        parent_id = str(s.get("parentConversationId") or "")
        p_key = _key(s, parent_id) if parent_id else None
        if s.get("isSubagent") and p_key and parent_id != cid and p_key in by_key:
            parent_to_children.setdefault(p_key, []).append(s)
        else:
            standalone.append(s)

    result: list[dict[str, Any]] = []
    visited: set[tuple[str, str]] = set()

    def _emit(item: dict[str, Any], depth: int) -> None:
        cid = str(item.get("conversationId") or "")
        k = _key(item, cid) if cid else None
        if k is not None:
            if k in visited:
                return
            visited.add(k)
        if depth > 0:
            copy = dict(item)
            copy["indent"] = depth
            copy["isSubagent"] = True
            result.append(copy)
        else:
            result.append(item)
        if k is not None and k in parent_to_children:
            for child in parent_to_children[k]:
                _emit(child, depth + 1)

    for s in standalone:
        _emit(s, 0)

    # Emit any cycle members that were never reachable from standalone roots
    for s in sessions:
        cid = str(s.get("conversationId") or "")
        k = _key(s, cid) if cid else None
        if k is not None and k not in visited:
            _emit(s, 0)

    return result


def is_placeholder_group(group: dict[str, Any]) -> bool:
    if not isinstance(group, dict):
        return True
    if group.get("placeholder") is True:
        return True
    buckets = group.get("buckets") or []
    if not buckets:
        return True
    return all(isinstance(b, dict) and b.get("placeholder") is True for b in buckets)


def real_quota_groups(groups: list[dict[str, Any]] | None) -> list[dict[str, Any]]:
    """Filter out placeholder groups/buckets used before the first real quota fetch."""
    out: list[dict[str, Any]] = []
    for g in groups or []:
        if not isinstance(g, dict) or g.get("placeholder") is True:
            continue
        real_buckets = [b for b in (g.get("buckets") or []) if isinstance(b, dict) and b.get("placeholder") is not True]
        if real_buckets:
            if len(real_buckets) == len(g.get("buckets") or []):
                out.append(g)
            else:
                g_copy = dict(g)
                g_copy["buckets"] = real_buckets
                out.append(g_copy)
    return out
