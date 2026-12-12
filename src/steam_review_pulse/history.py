"""Rolling history across runs.

Steam serves an anonymous client only the newest page of reviews, so a single run cannot
see a review bomb that started yesterday. The Actor therefore keeps a small per-app ledger
of daily up/down counts in a named key-value store and re-derives the series from it, so the
bomb detection and the time-series improve every time the Actor runs on a schedule.

The ledger is deliberately tiny (date -> counts) so a year of daily runs stays far below the
key-value record limit, and merging is idempotent: re-running on the same day overwrites that
day's counts with the larger total seen, never double-counting.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Dict, Optional

MAX_DAYS = 400
SCHEMA = 1


def _today(now: Optional[datetime] = None) -> str:
    return (now or datetime.now(timezone.utc)).astimezone(timezone.utc).strftime("%Y-%m-%d")


def _as_int(value) -> int:
    """Stored counts are untrusted JSON: a bad field becomes 0, not a lost day."""
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


def load_state(raw: Optional[dict], app_id: str) -> dict:
    """Normalise stored state (or start a fresh one) without trusting its shape."""
    if not isinstance(raw, dict) or raw.get("schema") != SCHEMA or raw.get("app_id") != app_id:
        return {"schema": SCHEMA, "app_id": app_id, "days": {}, "runs": 0}
    days = raw.get("days") if isinstance(raw.get("days"), dict) else {}
    clean: Dict[str, dict] = {}
    for key, val in days.items():
        if not isinstance(val, dict):
            continue
        clean[str(key)] = {
            "up": max(0, _as_int(val.get("up"))),
            "down": max(0, _as_int(val.get("down"))),
        }
    return {
        "schema": SCHEMA,
        "app_id": app_id,
        "days": clean,
        "runs": int(raw.get("runs", 0) or 0),
        "first_seen": raw.get("first_seen") or _today(),
        "updated_at": raw.get("updated_at"),
    }


def merge_day(state: dict, daily_row: dict) -> dict:
    """Fold one analysis day into the ledger, keeping the larger count for that day.

    The newest page overlaps between runs, so summing would double-count; taking the max
    keeps the best estimate available while staying idempotent.
    """
    period = daily_row.get("period")
    if not period:
        return state
    up = int(daily_row.get("up", 0) or 0)
    down = int(daily_row.get("down", 0) or 0)
    prev = state["days"].get(period, {"up": 0, "down": 0})
    state["days"][period] = {"up": max(prev["up"], up), "down": max(prev["down"], down)}
    return state


def state_to_daily(state: dict, days: int, now: Optional[datetime] = None) -> list:
    """Turn the ledger into ascending daily rows, trimmed to the analysis window."""
    today = _today(now)
    rows = []
    for period in sorted(state.get("days", {})):
        if period > today:
            continue
        counts = state["days"][period]
        total = counts["up"] + counts["down"]
        rows.append({
            "period": period,
            "total": total,
            "up": counts["up"],
            "down": counts["down"],
            "pos_ratio": round(counts["up"] / total, 4) if total else 0.0,
        })
    if days and len(rows) > days:
        rows = rows[-days:]
    return rows


def finish(state: dict, now: Optional[datetime] = None) -> dict:
    state["runs"] = int(state.get("runs", 0)) + 1
    state["updated_at"] = (now or datetime.now(timezone.utc)).astimezone(timezone.utc).isoformat()
    days = state.get("days", {})
    if len(days) > MAX_DAYS:
        keep = sorted(days)[-MAX_DAYS:]
        state["days"] = {k: days[k] for k in keep}
    return state
