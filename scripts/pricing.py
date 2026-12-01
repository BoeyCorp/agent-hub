#!/usr/bin/env python3
"""Shared per-token model prices for every agent's cost estimates.

Price lookup order for a model:

1. OpenRouter ``/api/v1/models`` (fetched at most once a day, cached)
2. LiteLLM ``model_prices_and_context_window.json`` (same refresh, cached)
3. ``pricing.json`` next to this script (bundled fallback, works offline)

Costs are API-equivalent estimates: what the same tokens would cost on the
pay-per-token API. Subscription plans do not bill this way.

A model that matches no price list costs 0.0 and is reported in
``info()["unknownModels"]`` instead of being priced at a guessed rate.
"""

from __future__ import annotations

import argparse
import datetime as dt
import fcntl
import hashlib
import json
import math
import os
import re
import ssl
import subprocess
import sys
import threading
import time
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

try:
    from scripts.scanner_common import atomic_write_json, ensure_private_dir
except ImportError:
    from scanner_common import atomic_write_json, ensure_private_dir

OPENROUTER_URL = "https://openrouter.ai/api/v1/models"
LITELLM_URL = "https://raw.githubusercontent.com/BerriAI/litellm/main/model_prices_and_context_window.json"
LITELLM_PROVIDERS = {"anthropic", "openai", "gemini", "vertex_ai-language-models"}
BUNDLED_FILE = Path(__file__).resolve().with_name("pricing.json")
CACHE_FILE = "model_prices.json"
REFRESH_FLAG = "model_prices.refresh"
MAX_AGE_S = 24 * 3600
RETRY_AFTER_S = 30 * 60
FETCH_TIMEOUT_S = 20
MAX_RESPONSE_BYTES = 16 * 1024 * 1024  # 16 MiB hard cap

# Known non-pricing suffix tokens safe to strip during fallback prefix matching
_SAFE_SUFFIX_TOKENS = {
    "high", "medium", "med", "low", "minimal", "default", "thinking",
    "reasoning", "preview", "latest", "beta", "alpha", "exp", "experimental",
    "extended", "1m", "200k", "128k",
}

# Rates are USD per token: (input, output, cache read, cache write)
Rates = tuple[float, float, float, float]
FREE: Rates = (0.0, 0.0, 0.0, 0.0)
FREE_MODELS = {"synthetic"}

_lock = threading.Lock()
_tables: dict[str, Any] | None = None
_tables_mtime: float = -1.0
_unknown: set[str] = set()


class _HttpsOnlyRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Reject redirects to non-HTTPS URLs."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        resolved = urllib.parse.urljoin(req.full_url, newurl)
        parsed = urllib.parse.urlparse(resolved)
        if parsed.scheme != "https":
            raise ValueError(f"Refusing non-HTTPS redirect to {parsed.scheme!r}")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def default_cache_dir() -> Path:
    base = os.environ.get("XDG_CACHE_HOME") or os.path.expanduser("~/.cache")
    return Path(base) / "agent-hub"


def is_offline_mode() -> bool:
    val = str(os.environ.get("AGENT_HUB_OFFLINE", "")).strip().lower()
    return val in ("1", "true", "yes", "on")


def normalize(name: str) -> str:
    """Reduce a model name or price-list id to one comparable key.

    ``Claude Opus 5.5 (Medium)``, ``claude-opus-5-5``, ``anthropic/claude-opus-5.5``
    and ``claude-opus-5-5-20261001[1m]`` all become ``claude-opus-5-5``.
    """
    n = (name or "").strip().lower()
    n = n.rsplit("/", 1)[-1]
    n = n.split(":", 1)[0]
    n = re.sub(r"\[[^\]]*\]|\([^)]*\)|<|>", " ", n)
    n = re.sub(r"[\s._]+", "-", n)
    n = re.sub(r"-(\d{4}-\d{2}-\d{2}|\d{8}|latest)$", "", n.strip("-"))
    return re.sub(r"-+", "-", n).strip("-")


def _rate(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    try:
        f = float(value)
    except (TypeError, ValueError):
        return None
    return f if math.isfinite(f) and f >= 0.0 else None


def _complete(inp: float, out: float, cread: float | None, cwrite: float | None) -> Rates:
    # When a list omits cache prices, use the usual ratios: read 10%, write 125% of input.
    return (inp, out, inp * 0.1 if cread is None else cread, inp * 1.25 if cwrite is None else cwrite)


def _is_dated_id(mid: str) -> bool:
    return bool(re.search(r"-(\d{8}|\d{4}-\d{2}-\d{2})$", mid.strip().lower()))


def parse_openrouter(payload: dict[str, Any]) -> dict[str, Rates]:
    out: dict[str, Rates] = {}
    canonical: set[str] = set()
    for m in payload.get("data") or []:
        if not isinstance(m, dict):
            continue
        mid = str(m.get("id") or "")
        if not mid or ":" in mid:
            continue
        p = m.get("pricing") or {}
        if not isinstance(p, dict):
            continue
        inp, outp = _rate(p.get("prompt")), _rate(p.get("completion"))
        if inp is None or outp is None or (inp == 0 and outp == 0):
            continue
        key = normalize(mid)
        if not key:
            continue
        first_party = mid.split("/")[0] in ("anthropic", "openai", "google")
        dated = _is_dated_id(mid)
        # Keep the canonical first-party listing over vendor mirrors or dated snapshots
        if key in out:
            if not first_party:
                continue
            if key in canonical and dated:
                continue
        out[key] = _complete(inp, outp, _rate(p.get("input_cache_read")), _rate(p.get("input_cache_write")))
        if first_party and not dated:
            canonical.add(key)
    return out


def parse_litellm(payload: dict[str, Any]) -> dict[str, Rates]:
    out: dict[str, Rates] = {}
    canonical: set[str] = set()
    for k, v in payload.items():
        if not isinstance(v, dict) or v.get("litellm_provider") not in LITELLM_PROVIDERS:
            continue
        if "/" in k:
            prefix = k.split("/", 1)[0]
            if prefix not in ("gemini", "vertex_ai"):
                continue
        inp, outp = _rate(v.get("input_cost_per_token")), _rate(v.get("output_cost_per_token"))
        if inp is None or outp is None or (inp == 0 and outp == 0):
            continue
        key = normalize(k)
        if not key:
            continue
        dated = _is_dated_id(k)
        if key in out and (key in canonical or dated):
            continue
        out[key] = _complete(
            inp, outp,
            _rate(v.get("cache_read_input_token_cost")),
            _rate(v.get("cache_creation_input_token_cost")),
        )
        if not dated and "/" not in k:
            canonical.add(key)
    return out


def load_bundled(path: Path = BUNDLED_FILE) -> dict[str, Any]:
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except Exception:
        return {"updated": "", "aliases": {}, "models": {}}
    if not isinstance(data, dict):
        return {"updated": "", "aliases": {}, "models": {}}
    models: dict[str, Rates] = {}
    for k, v in (data.get("models") or {}).items():
        if not isinstance(v, dict):
            continue
        per_m = 1e-6
        inp = _rate(v.get("input"))
        outp = _rate(v.get("output"))
        if inp is None or outp is None:
            continue
        cread_raw = v.get("cacheRead")
        cwrite_raw = v.get("cacheWrite")
        cread = None if cread_raw is None else _rate(cread_raw)
        cwrite = None if cwrite_raw is None else _rate(cwrite_raw)
        models[normalize(k)] = _complete(
            inp * per_m,
            outp * per_m,
            None if cread is None else cread * per_m,
            None if cwrite is None else cwrite * per_m,
        )
    aliases = {normalize(k): normalize(v) for k, v in (data.get("aliases") or {}).items() if normalize(k) and normalize(v)}
    return {"updated": str(data.get("updated") or ""), "aliases": aliases, "models": models}


def load_cached(cache_dir: Path) -> dict[str, Any]:
    path = Path(cache_dir) / CACHE_FILE
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict):
            return data
    except Exception:
        pass
    return {}


def _validate_rates_list(v: Any) -> Rates | None:
    if not isinstance(v, (list, tuple)) or len(v) != 4:
        return None
    parsed = [_rate(x) for x in v]
    if any(x is None for x in parsed):
        return None
    return (parsed[0], parsed[1], parsed[2], parsed[3])  # type: ignore[return-value]


def _tables_for(cache_dir: Path | None = None) -> dict[str, Any]:
    global _tables, _tables_mtime
    c_dir = Path(cache_dir) if cache_dir is not None else default_cache_dir()
    cache_file = c_dir / CACHE_FILE
    try:
        disk_mtime = cache_file.stat().st_mtime
    except OSError:
        disk_mtime = -1.0

    with _lock:
        if cache_dir is None and _tables is not None and (_tables_mtime == disk_mtime or _tables_mtime == -2.0):
            return _tables

    cached = load_cached(c_dir)
    bundled = load_bundled()
    sources = []
    source_dates: dict[str, str] = {}
    fetched_by_source = cached.get("fetchedAtBySource") if isinstance(cached.get("fetchedAtBySource"), dict) else {}
    for name, label in (("openrouter", "OpenRouter"), ("litellm", "LiteLLM")):
        raw_table = cached.get(name) or {}
        if not isinstance(raw_table, dict):
            continue
        table: dict[str, Rates] = {}
        for k, v in raw_table.items():
            rates = _validate_rates_list(v)
            if rates is not None:
                table[str(k)] = rates
        if table:
            sources.append((label, table))
            source_dates[label] = str(fetched_by_source.get(name) or cached.get("fetchedAt") or "")
    sources.append(("Bundled", bundled["models"]))
    source_dates["Bundled"] = bundled["updated"]
    tables = {
        "sources": sources,
        "sourceDates": source_dates,
        "aliases": bundled["aliases"],
        "fetchedAt": str(cached.get("fetchedAt") or ""),
        "bundledUpdated": bundled["updated"],
    }
    if cache_dir is None:
        with _lock:
            if _tables is None or _tables_mtime != -2.0:
                _tables = tables
                _tables_mtime = disk_mtime
    return tables


def reset() -> None:
    """Forget loaded tables and unknown models (tests, long-running callers)."""
    global _tables, _tables_mtime
    with _lock:
        _tables = None
        _tables_mtime = -1.0
        _unknown.clear()


def _match_prefix(key: str, table: dict[str, Rates]) -> Rates | None:
    """Match a longer local name to a base price id only when trailing tokens are known effort/variant suffixes."""
    best = ""
    for k in table:
        if len(k) > len(best) and key.startswith(k + "-"):
            remainder = key[len(k) + 1:]
            tokens = [tok for tok in remainder.split("-") if tok]
            if tokens and all(tok in _SAFE_SUFFIX_TOKENS or re.fullmatch(r"\d{8}", tok) for tok in tokens):
                best = k
    return table[best] if best else None


def lookup(model: str, tables: dict[str, Any] | None = None) -> tuple[Rates, str] | None:
    """Rates and source label for ``model``, or None when no list knows it."""
    key = normalize(model)
    if not key:
        return None
    if key in FREE_MODELS:
        return FREE, "Free"
    t = tables or _tables_for()
    key = t["aliases"].get(key, key)
    # Pass 1: exact match across all sources before any prefix fallback
    for label, table in t["sources"]:
        if key in table:
            return table[key], label
    # Pass 2: safe effort/variant suffix stripping
    for label, table in t["sources"]:
        r = _match_prefix(key, table)
        if r is not None:
            return r, label
    return None


def cost(model: str, input_tokens: int, output_tokens: int, cache_read: int = 0, cache_write: int = 0) -> float:
    inp = max(0, int(input_tokens or 0))
    outp = max(0, int(output_tokens or 0))
    cread = max(0, int(cache_read or 0))
    cwrite = max(0, int(cache_write or 0))
    found = lookup(model)
    if found is None:
        if model and (inp or outp or cread or cwrite):
            with _lock:
                _unknown.add(str(model))
        return 0.0
    r_in, r_out, r_read, r_write = found[0]
    total = inp * r_in + outp * r_out + cread * r_read + cwrite * r_write
    return total if math.isfinite(total) and total >= 0.0 else 0.0


def version(cache_dir: Path | None = None) -> str:
    """Short hash of the active price tables; changes when any price changes."""
    t = _tables_for(cache_dir)
    h = hashlib.sha1()
    for label, table in t["sources"]:
        h.update(label.encode())
        h.update(json.dumps(sorted(table.items())).encode())
    h.update(json.dumps(sorted(t["aliases"].items())).encode())
    return h.hexdigest()[:12]


def info() -> dict[str, Any]:
    """What the UI shows next to costs: price source, date, unknown models."""
    t = _tables_for()
    primary = t["sources"][0][0]
    source_dates = t.get("sourceDates") or {}
    date = source_dates.get(primary) or (t["fetchedAt"] if primary != "Bundled" else t["bundledUpdated"])
    with _lock:
        unk = sorted(_unknown)
    return {
        "basis": "API-equivalent",
        "source": primary,
        "sources": [label for label, _ in t["sources"]],
        "updatedAt": date,
        "version": version(),
        "unknownModels": unk,
    }


def _fetch_json(url: str) -> Any:
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme != "https":
        raise ValueError(f"Only HTTPS URLs are permitted, got {parsed.scheme!r}")
    ctx = ssl.create_default_context()
    opener = urllib.request.build_opener(
        _HttpsOnlyRedirectHandler(),
        urllib.request.HTTPSHandler(context=ctx),
    )
    req = urllib.request.Request(url, headers={"User-Agent": "agent-hub-omarchy/1.1"})
    deadline = time.monotonic() + FETCH_TIMEOUT_S
    with opener.open(req, timeout=FETCH_TIMEOUT_S) as resp:
        status = getattr(resp, "status", 200)
        if status != 200:
            raise ValueError(f"HTTP {status}")
        chunks: list[bytes] = []
        total = 0
        while True:
            if time.monotonic() > deadline:
                raise TimeoutError("Timed out reading price list response")
            chunk = resp.read(65536)
            if not chunk:
                break
            total += len(chunk)
            if total > MAX_RESPONSE_BYTES:
                raise ValueError(f"Price list exceeds {MAX_RESPONSE_BYTES} byte limit")
            chunks.append(chunk)
        return json.loads(b"".join(chunks).decode("utf-8"))


def refresh(cache_dir: Path) -> dict[str, Any]:
    """Fetch both price lists and store them. Keeps the previous list if a fetch fails."""
    cache_dir = Path(cache_dir)
    previous = load_cached(cache_dir)
    now_iso = dt.datetime.now(dt.timezone.utc).isoformat()
    prev_dates = previous.get("fetchedAtBySource") if isinstance(previous.get("fetchedAtBySource"), dict) else {}
    fetched_by_source: dict[str, str] = {}
    result: dict[str, Any] = {"fetchedAt": now_iso, "fetchedAtBySource": fetched_by_source, "errors": {}}
    for name, url, parse in (("openrouter", OPENROUTER_URL, parse_openrouter), ("litellm", LITELLM_URL, parse_litellm)):
        try:
            table = parse(_fetch_json(url))
            if not table:
                raise ValueError("empty price list")
            result[name] = {k: list(v) for k, v in table.items()}
            fetched_by_source[name] = now_iso
        except Exception as e:
            result["errors"][name] = str(e)[:200]
            if previous.get(name):
                result[name] = previous[name]
                fetched_by_source[name] = str(prev_dates.get(name) or previous.get("fetchedAt") or "")
    if len(result["errors"]) == 2:
        # Nothing new: keep the old file (and its age) so the next scan retries after RETRY_AFTER_S
        result["fetchedAt"] = previous.get("fetchedAt", "")
        return result
    ensure_private_dir(cache_dir)
    atomic_write_json(cache_dir / CACHE_FILE, result, mode=0o600, allow_nan=False)
    return result


def needs_refresh(cache_dir: Path, now: float | None = None) -> bool:
    now = time.time() if now is None else now
    cache_dir = Path(cache_dir)
    try:
        flag_age = now - (cache_dir / REFRESH_FLAG).stat().st_mtime
        if 0 <= flag_age < RETRY_AFTER_S:
            return False
    except OSError:
        pass
    cache_path = cache_dir / CACHE_FILE
    try:
        age = now - cache_path.stat().st_mtime
    except OSError:
        return True
    if age < -60 or age > MAX_AGE_S:
        return True
    # Auto-recover if the cached file is syntactically corrupt
    try:
        with open(cache_path, "r", encoding="utf-8") as f:
            parsed = json.load(f)
        if not isinstance(parsed, dict):
            return True
    except Exception:
        return True
    return False


def ensure_fresh(cache_dir: Path | None = None, enabled: bool = True) -> None:
    """Start a detached daily refresh when the cached prices are old. Never blocks."""
    if not enabled or is_offline_mode():
        return
    cache_dir = Path(cache_dir or default_cache_dir())
    if not needs_refresh(cache_dir):
        return
    lock_fd = None
    try:
        ensure_private_dir(cache_dir)
        flag_path = cache_dir / REFRESH_FLAG
        lock_fd = open(flag_path, "a+", encoding="utf-8")
        try:
            fcntl.flock(lock_fd.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except (BlockingIOError, OSError):
            return
        # Re-check after acquiring lock
        if not needs_refresh(cache_dir):
            return
        os.utime(flag_path, None)
        # Double-fork / detached helper invocation without leaving an unawaited Popen handle
        subprocess.Popen(
            [sys.executable, str(Path(__file__).resolve()), "--refresh", str(cache_dir)],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            close_fds=True,
            start_new_session=True,
        )
    except Exception:
        pass
    finally:
        if lock_fd is not None:
            try:
                fcntl.flock(lock_fd.fileno(), fcntl.LOCK_UN)
                lock_fd.close()
            except Exception:
                pass


def main() -> None:
    parser = argparse.ArgumentParser(description="Agent Hub model prices")
    parser.add_argument("--refresh", nargs="?", const="", metavar="CACHE_DIR", help="Fetch current prices now")
    parser.add_argument("--model", action="append", default=[], help="Show the rates used for a model")
    args = parser.parse_args()

    if args.refresh is not None:
        res = refresh(Path(args.refresh) if args.refresh else default_cache_dir())
        print(json.dumps({
            "fetchedAt": res.get("fetchedAt"),
            "openrouter": len(res.get("openrouter") or {}),
            "litellm": len(res.get("litellm") or {}),
            "errors": res.get("errors"),
        }, indent=2))
    for m in args.model:
        found = lookup(m)
        if found is None:
            print(f"{m}: unknown")
        else:
            r, src = found
            print(f"{m}: {src} in ${r[0] * 1e6:g} out ${r[1] * 1e6:g} cache-read ${r[2] * 1e6:g} cache-write ${r[3] * 1e6:g} per 1M")
    if args.refresh is None and not args.model:
        print(json.dumps(info(), indent=2))


if __name__ == "__main__":
    main()
