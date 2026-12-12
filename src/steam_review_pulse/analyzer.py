"""Analysis: score time-series, playtime-weighted sentiment, review-bomb detection.

All functions are pure (no I/O), so they are cheap to test and safe to call from both the
Actor and the MCP server.

Time bucketing is by UTC day of ``timestamp`` (review creation time). Reviews with a missing
or zero timestamp are counted in ``undated`` rather than silently dropped.

Playtime weighting
    ``w_i = clamp(playtime_forever_minutes / 60, 0.25, 500)`` hours — a reviewer who played
    15 minutes still counts a little (0.25), a 500h+ reviewer does not dominate the average.
    ``weighted_pos_ratio = sum(w_i * up_i) / sum(w_i)``.

Review-bomb detection
    For every day with at least ``min_volume`` reviews, compare its positive ratio against a
    robust baseline of the previous ``window`` days (median + MAD, sigma = 1.4826 * MAD).
    A day is flagged when the robust z-score is <= ``-z_threshold`` (negative spike) or
    >= ``+z_threshold`` (positive spike). Days with fewer than 3 baseline days are not judged.
    The same test runs on daily review *volume* so a sudden flood is visible even when the
    ratio swings less.
"""

from __future__ import annotations

import math
import statistics
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from typing import Dict, Iterable, List, Optional

PLAYTIME_BUCKETS = [
    ("<2h", 0, 120),
    ("2-20h", 120, 1200),
    ("20-100h", 1200, 6000),
    ("100h+", 6000, None),
]
WEIGHT_MIN_HOURS = 0.25
WEIGHT_MAX_HOURS = 500.0


def _ts(review: dict) -> int:
    try:
        return int(review.get("timestamp") or 0)
    except (TypeError, ValueError):
        return 0


def _day(ts: int) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%d")


def bucket_series(reviews: Iterable[dict], granularity: str = "day") -> List[dict]:
    """Return chronological buckets of {period, total, up, down, pos_ratio}."""
    buckets: Dict[str, Dict[str, int]] = defaultdict(lambda: {"total": 0, "up": 0, "down": 0})
    for r in reviews:
        ts = _ts(r)
        if ts <= 0:
            continue
        if granularity == "day":
            key = _day(ts)
        elif granularity == "week":
            d = datetime.fromtimestamp(ts, tz=timezone.utc).date()
            monday = d - timedelta(days=d.weekday())
            key = monday.isoformat()
        else:
            raise ValueError("granularity must be 'day' or 'week'")
        b = buckets[key]
        b["total"] += 1
        if r.get("voted_up"):
            b["up"] += 1
        else:
            b["down"] += 1
    out = []
    for key in sorted(buckets):
        b = buckets[key]
        out.append({
            "period": key,
            "total": b["total"],
            "up": b["up"],
            "down": b["down"],
            "pos_ratio": round(b["up"] / b["total"], 4) if b["total"] else 0.0,
        })
    return out


def overall_pos_ratio(reviews: Iterable[dict]) -> float:
    up = down = 0
    for r in reviews:
        if r.get("voted_up"):
            up += 1
        else:
            down += 1
    total = up + down
    return round(up / total, 4) if total else 0.0


def _weight(review: dict) -> float:
    minutes = review.get("playtime_forever") or 0
    try:
        hours = float(minutes) / 60.0
    except (TypeError, ValueError):
        hours = 0.0
    return max(WEIGHT_MIN_HOURS, min(WEIGHT_MAX_HOURS, hours))


def weighted_pos_ratio(reviews: Iterable[dict]) -> float:
    num = den = 0.0
    for r in reviews:
        w = _weight(r)
        num += w * (1.0 if r.get("voted_up") else 0.0)
        den += w
    return round(num / den, 4) if den else 0.0


def playtime_breakdown(reviews: Iterable[dict]) -> dict:
    buckets = {name: {"total": 0, "up": 0, "down": 0, "pos_ratio": 0.0}
               for name, _lo, _hi in PLAYTIME_BUCKETS}
    for r in reviews:
        minutes = r.get("playtime_forever") or 0
        try:
            minutes = float(minutes)
        except (TypeError, ValueError):
            minutes = 0.0
        for name, lo, hi in PLAYTIME_BUCKETS:
            if minutes >= lo and (hi is None or minutes < hi):
                b = buckets[name]
                b["total"] += 1
                if r.get("voted_up"):
                    b["up"] += 1
                else:
                    b["down"] += 1
                break
    for b in buckets.values():
        b["pos_ratio"] = round(b["up"] / b["total"], 4) if b["total"] else 0.0
    return buckets


def _robust_z(
    value: float,
    baseline: List[float],
    *,
    volume: Optional[int] = None,
    kind: str = "ratio",
) -> Optional[float]:
    """Robust z-score with a sampling-error floor.

    A flat baseline gives MAD 0, which would divide by zero. Rather than emit an arbitrary
    sentinel or a spurious infinity, the floor is the statistical noise of the measure:
    the binomial standard error for a ratio, sqrt(median) for a count. That keeps a real
    move detectable while a one-review wobble on a quiet app cannot look like a bomb.
    """
    if len(baseline) < 3:
        return None
    med = statistics.median(baseline)
    mad = statistics.median([abs(x - med) for x in baseline])
    sigma = 1.4826 * mad
    if sigma <= 1e-9:
        sigma = statistics.pstdev(baseline) if len(baseline) > 1 else 0.0
    if sigma <= 1e-9:
        if kind == "ratio":
            p = min(max(med, 0.0), 1.0)
            sigma = (max(p * (1.0 - p), 1e-6) / max(volume or 1, 1)) ** 0.5
        else:
            sigma = max(med, 1.0) ** 0.5
    if sigma <= 1e-12:
        return None
    return round((value - med) / sigma, 3)


def detect_spikes(
    series: List[dict],
    *,
    window: int = 7,
    min_volume: int = 20,
    z_threshold: float = 2.5,
    series_key: str = "pos_ratio",
    direction: str = "negative",
) -> List[dict]:
    """Flag anomalous periods in a bucketed series.

    ``direction="negative"`` flags drops (ratio) or falls; ``"both"`` flags either sign.
    Periods with volume below ``min_volume`` are skipped, and a period is not judged when
    fewer than 3 preceding periods exist — a short series therefore yields no flags.
    """
    flags: List[dict] = []
    for i, row in enumerate(series):
        if row.get("total", 0) < min_volume:
            continue
        baseline_rows = series[max(0, i - window):i]
        baseline = [float(b[series_key]) for b in baseline_rows if b.get("total", 0) > 0]
        z = _robust_z(float(row[series_key]), baseline,
                      volume=int(row.get("total", 0)), kind="ratio" if series_key == "pos_ratio" else "count")
        if z is None:
            continue
        hit = z <= -z_threshold if direction == "negative" else abs(z) >= z_threshold
        if not hit:
            continue
        peak_day = (series[i:min(len(series), i + window)] or [row])[0]
        flags.append({
            "start": row["period"],
            "z": z,
            "observed": row[series_key],
            "baseline_median": round(statistics.median(baseline), 4),
            "volume": row["total"],
            "kind": "down_spike" if z < 0 else "up_spike",
            "worst_period": peak_day["period"] if direction == "negative" else row["period"],
        })
    return flags


def analyze(
    reviews: List[dict],
    *,
    app_id: str,
    days: int = 90,
    now: Optional[datetime] = None,
    window: int = 7,
    min_volume: int = 20,
    z_threshold: float = 2.5,
) -> dict:
    """Full score snapshot for one app."""
    now = now or datetime.now(timezone.utc)
    cutoff = int((now - timedelta(days=days)).timestamp()) if days and days > 0 else 0
    considered = [r for r in reviews if _ts(r) >= cutoff] if cutoff else list(reviews)

    daily = bucket_series(considered, "day")
    weekly = bucket_series(considered, "week")
    ratio_flags = detect_spikes(daily, window=window, min_volume=min_volume,
                               z_threshold=z_threshold, series_key="pos_ratio")
    volume_flags = detect_spikes(daily, window=window, min_volume=1,
                                 z_threshold=z_threshold + 1.0, series_key="total",
                                 direction="both")
    for f in volume_flags:
        f["kind"] = "volume_spike"
        f["observed"] = int(f["observed"])

    stamps = [t for t in (_ts(r) for r in considered) if t > 0]
    ts_from = datetime.fromtimestamp(min(stamps), tz=timezone.utc).isoformat() if stamps else None
    ts_to = datetime.fromtimestamp(max(stamps), tz=timezone.utc).isoformat() if stamps else None

    overall = overall_pos_ratio(considered)
    weighted = weighted_pos_ratio(considered)

    return {
        "type": "score_snapshot",
        "app_id": app_id,
        "generated_at": now.isoformat(),
        "window_days": days,
        "reviews_analyzed": len(considered),
        "undated_reviews": len([r for r in reviews if _ts(r) <= 0]),
        "date_range": {"from": ts_from, "to": ts_to},
        "overall_pos_ratio": overall,
        "playtime_weighted_pos_ratio": weighted,
        "playtime_bias": round(weighted - overall, 4),
        "review_bomb_suspected": bool(ratio_flags),
        "review_bomb_flags": ratio_flags,
        "volume_spike_flags": volume_flags,
        "playtime_buckets": playtime_breakdown(considered),
        "daily": daily,
        "weekly": weekly,
        "thresholds": {"window": window, "min_volume": min_volume, "z": z_threshold},
    }
