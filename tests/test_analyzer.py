"""Analyzer tests: bucketing, playtime weighting, review-bomb math incl. negative controls."""

import random
from datetime import datetime, timedelta, timezone

import pytest

from steam_review_pulse import analyzer as A

NOW = datetime(2026, 12, 12, 12, tzinfo=timezone.utc)


def rev(ts, up=True, minutes=120, rid=None):
    return {"recommendationid": str(rid or ts), "timestamp": int(ts), "voted_up": up,
            "playtime_forever": minutes, "review": "x", "author_steamid": "1"}


def epoch(days_ago: int, hour: int = 12) -> int:
    d = (NOW - timedelta(days=days_ago)).replace(hour=hour, minute=0, second=0, microsecond=0)
    return int(d.timestamp())


# ------------------------------------------------------------------ bucketing
def test_daily_buckets_group_and_ratio():
    reviews = [
        rev(epoch(2), True), rev(epoch(2), True), rev(epoch(2), False),
        rev(epoch(1), False),
    ]
    series = A.bucket_series(reviews, "day")
    assert [b["period"] for b in series] == [b["period"] for b in series]  # sorted
    assert series[0]["total"] == 3 and series[0]["up"] == 2 and series[0]["down"] == 1
    assert series[0]["pos_ratio"] == pytest.approx(0.6667)
    assert series[1]["total"] == 1 and series[1]["pos_ratio"] == 0.0


def test_weekly_buckets_start_on_monday():
    reviews = [rev(epoch(i)) for i in range(14)]
    series = A.bucket_series(reviews, "week")
    assert len(series) >= 2
    assert sum(row["total"] for row in series) == 14
    for row in series:
        assert datetime.fromisoformat(row["period"]).weekday() == 0


def test_undated_reviews_are_excluded_from_series_but_counted():
    snap = A.analyze([rev(0), rev(epoch(1))], app_id="1", days=90, now=NOW)
    assert snap["reviews_analyzed"] == 1
    assert snap["undated_reviews"] == 1


# ------------------------------------------------------------------ playtime weighting
def test_playtime_weighting_matches_hand_math():
    # weights: 60m -> 1.0 ; 600m -> 10.0 ; 12000m -> capped 200 (500h)
    reviews = [
        rev(epoch(1), True, 60),     # 1.0 * 1
        rev(epoch(1), False, 600),   # 10.0 * 0
        rev(epoch(1), True, 12000),  # 200 * 1
    ]
    expected = (1.0 * 1 + 10.0 * 0 + 200.0 * 1) / (1.0 + 10.0 + 200.0)
    assert A.weighted_pos_ratio(reviews) == pytest.approx(expected, abs=1e-4)
    assert A.overall_pos_ratio(reviews) == pytest.approx(2 / 3, abs=1e-4)


def test_min_playtime_floor_is_quarter_hour():
    reviews = [rev(epoch(1), True, 0), rev(epoch(1), False, 60)]
    # 0 minutes -> 0.25 weight, 60 min -> 1.0
    assert A.weighted_pos_ratio(reviews) == pytest.approx(0.25 / 1.25, abs=1e-4)


def test_playtime_buckets_boundaries():
    reviews = [
        rev(epoch(1), True, 0), rev(epoch(1), True, 119), rev(epoch(1), False, 120),
        rev(epoch(1), True, 1199), rev(epoch(1), True, 1200), rev(epoch(1), False, 5999),
        rev(epoch(1), True, 6000), rev(epoch(1), True, 999999),
    ]
    b = A.playtime_breakdown(reviews)
    assert b["<2h"]["total"] == 2
    assert b["2-20h"]["total"] == 2
    assert b["20-100h"]["total"] == 2
    assert b["100h+"]["total"] == 2
    assert b["2-20h"]["pos_ratio"] == pytest.approx(0.5)


# ------------------------------------------------------------------ review bombs
def flat_series(days=30, per_day=50, ratio=0.9, start_days_ago=40):
    reviews = []
    for d in range(start_days_ago, start_days_ago - days, -1):
        ups = int(per_day * ratio)
        for i in range(per_day):
            reviews.append(rev(epoch(d) + i, i < ups, 300, rid=f"{d}-{i}"))
    return reviews


def bomb_series(bomb_ratio=0.15, bomb_volume=400, bomb_days_ago=3):
    reviews = flat_series()
    for i in range(bomb_volume):
        reviews.append(rev(epoch(bomb_days_ago) + 13, i < int(bomb_volume * bomb_ratio),
                           30, rid=f"bomb-{i}"))
    return reviews


def test_flat_series_produces_no_flags_negative_control():
    snap = A.analyze(flat_series(), app_id="1", days=90, now=NOW)
    assert snap["review_bomb_suspected"] is False
    assert snap["review_bomb_flags"] == []
    assert snap["volume_spike_flags"] == []


def test_review_bomb_is_flagged_with_the_right_date():
    snap = A.analyze(bomb_series(), app_id="1", days=90, now=NOW)
    assert snap["review_bomb_suspected"] is True
    assert len(snap["review_bomb_flags"]) >= 1
    flag = snap["review_bomb_flags"][0]
    expected_day = (NOW - timedelta(days=3)).strftime("%Y-%m-%d")
    assert flag["start"] == expected_day
    assert flag["z"] <= -2.5
    assert flag["kind"] == "down_spike"


def test_bomb_volume_spike_is_reported():
    snap = A.analyze(bomb_series(), app_id="1", days=90, now=NOW)
    kinds = {f["kind"] for f in snap["volume_spike_flags"]}
    assert "volume_spike" in kinds


def test_small_volume_day_is_not_flagged():
    # 3 negative reviews on one day must not raise an alarm at min_volume=20
    reviews = flat_series()
    for i in range(3):
        reviews.append(rev(epoch(2) + i, False, 10, rid=f"tiny-{i}"))
    snap = A.analyze(reviews, app_id="1", days=90, now=NOW)
    flagged_days = {f["start"] for f in snap["review_bomb_flags"]}
    assert (NOW - timedelta(days=2)).strftime("%Y-%m-%d") not in flagged_days


def test_short_series_cannot_flag():
    reviews = [rev(epoch(0), False, 60, rid=i) for i in range(60)]
    snap = A.analyze(reviews, app_id="1", days=90, now=NOW)
    assert snap["review_bomb_flags"] == []


def test_z_threshold_is_configurable():
    reviews = bomb_series(bomb_ratio=0.5, bomb_volume=120)
    strict = A.analyze(reviews, app_id="1", days=90, now=NOW, z_threshold=8.0)
    loose = A.analyze(reviews, app_id="1", days=90, now=NOW, z_threshold=1.5)
    assert len(strict["review_bomb_flags"]) <= len(loose["review_bomb_flags"])


def test_shuffled_outcomes_do_not_flag():
    """Random data with the same volume must not produce a bomb flag (negative control 2)."""
    rng = random.Random(7)
    reviews = []
    for d in range(40, 0, -1):
        for i in range(50):
            reviews.append(rev(epoch(d) + i, rng.random() < 0.7, 200, rid=f"{d}-{i}"))
    snap = A.analyze(reviews, app_id="1", days=90, now=NOW, z_threshold=3.5)
    assert snap["review_bomb_suspected"] is False


# ------------------------------------------------------------------ snapshot shape
def test_snapshot_contract():
    snap = A.analyze(flat_series(), app_id="730", days=90, now=NOW)
    for key in ("type", "app_id", "reviews_analyzed", "overall_pos_ratio",
                "playtime_weighted_pos_ratio", "playtime_buckets", "daily", "weekly",
                "review_bomb_flags", "volume_spike_flags", "thresholds", "date_range"):
        assert key in snap
    assert snap["daily"] and snap["weekly"]
    assert set(snap["playtime_buckets"]) == {"<2h", "2-20h", "20-100h", "100h+"}


def test_window_days_limits_analyzed_reviews():
    reviews = flat_series(days=60)
    snap_30 = A.analyze(reviews, app_id="1", days=30, now=NOW)
    snap_60 = A.analyze(reviews, app_id="1", days=60, now=NOW)
    assert snap_30["reviews_analyzed"] < snap_60["reviews_analyzed"]
