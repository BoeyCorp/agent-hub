#!/usr/bin/env python3
"""Rolling spend summary (estimated API cost) for the Overview tab, Spend tab, and bar badge.

Built from ``monthly_analytics.aggregate_monthly`` and cached for a few minutes
so the 10-60 s widget refresh never rescans transcripts.
"""

from __future__ import annotations

import datetime as dt
import json
import time
from pathlib import Path
from typing import Any, Callable

try:
    from scripts import pricing
    from scripts.scanner_common import atomic_write_json, ensure_private_dir
except ImportError:
    import pricing  # type: ignore[no-redef]
    from scanner_common import atomic_write_json, ensure_private_dir

CACHE_FILE = "spend_summary.json"
TTL_S = 300
AGENTS = ("claude", "antigravity", "codex")


def summarize(analytics: dict[str, Any]) -> dict[str, Any]:
    """Reduce an analytics payload to today / 7-day / 30-day spend figures and graphical charts."""
    daily = analytics.get("daily") or []
    last7 = daily[-7:]
    last14 = daily[-14:]

    def agent_cost(rows: list[dict[str, Any]], agent: str) -> float:
        return round(sum(float(((r.get("agents") or {}).get(agent) or {}).get("cost", 0.0)) for r in rows), 2)

    def agent_tokens(rows: list[dict[str, Any]], agent: str) -> int:
        return sum(int(((r.get("agents") or {}).get(agent) or {}).get("tokens", 0)) for r in rows)

    summary_data = analytics.get("summary") or {}
    by_agent_analytics = analytics.get("byAgent") or {}

    today = daily[-1] if daily else {}
    raw_week_cost = sum(float(r.get("cost", 0.0)) for r in last7)
    week_cost = round(raw_week_cost, 2)
    raw_month_cost = float(summary_data["totalCost"]) if "totalCost" in summary_data else sum(float(r.get("cost", 0.0)) for r in daily)
    month_cost = round(raw_month_cost, 2)
    days_week = max(1, len(last7))
    avg_daily_week_exact = raw_week_cost / days_week
    avg_daily_week = round(avg_daily_week_exact, 2)

    # Graphical 14-day history for timeline/histogram charts
    daily_history: list[dict[str, Any]] = []
    peak_daily_cost = 0.0
    for r in last14:
        c = round(float(r.get("cost", 0.0)), 2)
        if c > peak_daily_cost:
            peak_daily_cost = c
        daily_history.append({
            "date": r.get("date", ""),
            "dayOfWeek": r.get("dayOfWeek", ""),
            "dayOfMonth": int(r.get("dayOfMonth", 0)),
            "cost": c,
            "tokens": int(r.get("tokens", 0)),
            "prompts": int(r.get("prompts", 0)),
            "claudeCost": round(float(((r.get("agents") or {}).get("claude") or {}).get("cost", 0.0)), 2),
            "antigravityCost": round(float(((r.get("agents") or {}).get("antigravity") or {}).get("cost", 0.0)), 2),
            "codexCost": round(float(((r.get("agents") or {}).get("codex") or {}).get("cost", 0.0)), 2),
        })

    # Agent breakdown with 7d and 30d spend & token metrics (consistent between monthByAgent and byAgentDetail)
    by_agent_detail: dict[str, dict[str, Any]] = {}
    month_by_agent: dict[str, float] = {}
    week_by_agent: dict[str, float] = {}
    for a in AGENTS:
        a_stat = by_agent_analytics.get(a) or {}
        m_cost = round(float(a_stat["cost"]), 2) if "cost" in a_stat else agent_cost(daily, a)
        w_cost = agent_cost(last7, a)
        w_tokens = agent_tokens(last7, a)
        m_tokens = int(a_stat["tokens"]) if "tokens" in a_stat else agent_tokens(daily, a)
        month_by_agent[a] = m_cost
        week_by_agent[a] = w_cost
        by_agent_detail[a] = {
            "weekCost": w_cost,
            "monthCost": m_cost,
            "weekTokens": w_tokens,
            "monthTokens": m_tokens,
            "costPercent": min(100.0, round((m_cost / max(0.01, month_cost)) * 100.0, 1)) if month_cost > 0 else 0.0,
        }

    # Top models ranked by spend (with tokens as tiebreaker)
    raw_models = list(analytics.get("byModel") or [])
    raw_models.sort(key=lambda m: (float(m.get("cost", 0.0)), int(m.get("tokens", 0))), reverse=True)
    top_models: list[dict[str, Any]] = []
    for m in raw_models[:6]:
        top_models.append({
            "name": m.get("name", "Unknown"),
            "tokens": int(m.get("tokens", 0)),
            "cost": round(float(m.get("cost", 0.0)), 2),
            "sharePercent": float(m.get("sharePercent", 0.0)),
        })

    # Cache savings & summary metrics
    cache_savings = {
        "cacheReadTokens": int(summary_data.get("totalCacheReadTokens", 0)),
        "overallCacheHitRate": float(summary_data.get("overallCacheHitRate", 0.0)),
        "activeDays": int(summary_data.get("activeDaysCount", 0)),
        "busiestDay": summary_data.get("busiestDay") or {},
    }

    return {
        "todayCost": round(float(today.get("cost", 0.0)), 2),
        "weekCost": week_cost,
        "monthCost": month_cost,
        "avgDailyCost": avg_daily_week,
        "projectedMonthCost": round(avg_daily_week_exact * 30.0, 2),
        "days": len(daily),
        "weekByAgent": week_by_agent,
        "monthByAgent": month_by_agent,
        # Graphical & extended spend data
        "dailyHistory": daily_history,
        "peakDailyCost": peak_daily_cost,
        "byAgentDetail": by_agent_detail,
        "topModels": top_models,
        "cacheSavings": cache_savings,
        "pricing": analytics.get("pricing") or {},
    }


def get_spend(
    cache_dir: Path,
    now: float | None = None,
    ttl: float = TTL_S,
    aggregate: Callable[[], dict[str, Any]] | None = None,
    force: bool = False,
) -> dict[str, Any]:
    """Return the spend summary, recomputing at most once per ``ttl`` seconds (or on date/price change)."""
    now = time.time() if now is None else now
    today_local = dt.datetime.now().strftime("%Y-%m-%d")
    prices_ver = ""
    if aggregate is None:
        try:
            import monthly_analytics as _ma
        except ImportError:
            from scripts import monthly_analytics as _ma
        prices_ver = f"{_ma.SCAN_VERSION}:{pricing.version(cache_dir)}"
    path = Path(cache_dir) / CACHE_FILE

    stale_cached: dict[str, Any] | None = None
    try:
        with open(path, "r", encoding="utf-8") as f:
            cached = json.load(f)
        if isinstance(cached, dict) and "monthCost" in cached:
            stale_cached = cached
            age = now - float(cached.get("computedAt", 0))
            same_day = cached.get("localDate") in (None, today_local)
            same_prices = (not prices_ver) or cached.get("pricesVersion") == prices_ver
            if not force and 0 <= age < ttl and same_day and same_prices:
                return cached
    except Exception:
        pass

    try:
        if aggregate is None:
            try:
                import monthly_analytics
            except ImportError:
                from scripts import monthly_analytics
            aggregate = lambda: monthly_analytics.aggregate_monthly(num_days=30)  # noqa: E731
        result = summarize(aggregate())
    except Exception:
        return stale_cached if stale_cached is not None else {}

    result["computedAt"] = now
    result["localDate"] = today_local
    if prices_ver:
        result["pricesVersion"] = prices_ver
    try:
        ensure_private_dir(Path(cache_dir))
        atomic_write_json(path, result, mode=0o600, allow_nan=False)
    except Exception:
        pass
    return result
