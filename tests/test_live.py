"""Live smoke tests against real Steam data (network required, capped at 20 reviews).

Kept in their own module and marked ``live`` so CI can select ``-m live`` or deselect them.
The JSON contract test skips (with a printed reason) when Valve's edge answers the JSON
endpoint with a redirect from this network — the HTML fallback remains the proof path there.
"""

import json

import pytest

from steam_review_pulse import actor_main as AM
from steam_review_pulse.client import ReviewsClient, SteamError

pytestmark = pytest.mark.live

APPID = "413150"  # Stardew Valley — long-lived, high review volume, non-mature


def test_live_smoke_full_pipeline_capped_at_20():
    out = AM.build_result(
        APPID,
        max_reviews=20,
        days=90,
        language="all",
        source="auto",
        include_review_text=True,
        min_spike_volume=20,
        z_threshold=2.5,
    )
    reviews, snap = out["reviews"], out["snapshot"]

    assert 1 <= len(reviews) <= 20, "expected a capped, non-empty review sample"
    assert snap["source"] in ("json", "html")
    assert snap["reviews_analyzed"] == len(reviews)

    r = reviews[0]
    assert isinstance(r["timestamp"], int) and r["timestamp"] > 1_400_000_000
    assert isinstance(r["voted_up"], bool)
    assert isinstance(r["playtime_forever"], int) and r["playtime_forever"] >= 0
    assert r["review"]

    # derived analytics must be usable, not placeholder zeros
    assert 0.0 <= snap["overall_pos_ratio"] <= 1.0
    assert 0.0 <= snap["playtime_weighted_pos_ratio"] <= 1.0
    assert sum(b["total"] for b in snap["playtime_buckets"].values()) == len(reviews)
    assert snap["daily"], "daily series must not be empty for real data"

    print("\nLIVE SMOKE (%s via %s, %d pages)" % (APPID, snap["source"], snap["pages_fetched"]))
    print(json.dumps({
        "app_id": snap["app_id"],
        "source": snap["source"],
        "reviews_analyzed": snap["reviews_analyzed"],
        "overall_pos_ratio": snap["overall_pos_ratio"],
        "playtime_weighted_pos_ratio": snap["playtime_weighted_pos_ratio"],
        "playtime_buckets": snap["playtime_buckets"],
        "bomb_flags": snap["review_bomb_flags"],
        "date_range": snap["date_range"],
        "sample_review": {k: r[k] for k in ("recommendationid", "voted_up",
                                           "playtime_forever", "timestamp")},
    }, indent=2))


def test_live_service_pagination_beyond_one_page():
    """The migration's core claim: >100 real reviews from >1 cursor page, no proxy."""
    client = ReviewsClient("1245620", source="json", min_interval=0.5)  # Elden Ring
    res = client.fetch(limit=150)
    ids = {r["recommendationid"] for r in res.reviews}
    print("\nPAGINATION OK: %d reviews over %d pages, %d unique, langs=%d"
          % (len(res.reviews), res.pages, len(ids), len({r["language"] for r in res.reviews})))
    assert res.source == "json"
    assert res.pages >= 2, "expected at least two cursor pages"
    assert len(res.reviews) > 100, "expected more than 100 reviews"
    assert len(ids) == len(res.reviews), "duplicate recommendation ids across pages"
    assert res.retries == 0, "pagination should not need retries"
    assert all(r["timestamp"] > 1_600_000_000 for r in res.reviews), "timestamps must parse"


def test_live_json_endpoint_contract():
    """Validates the documented JSON schema — skips when Valve blocks this IP."""
    client = ReviewsClient("730", source="json", min_interval=1.0)
    try:
        res = client.fetch(limit=5)
    except SteamError as exc:
        pytest.skip("JSON endpoint unavailable from this network: %s" % exc)

    assert res.summary, "query_summary must be present"
    assert "num_reviews" in res.summary
    r = res.reviews[0]
    for key in ("recommendationid", "timestamp", "voted_up", "author_steamid",
                "playtime_forever"):
        assert key in r
    print("\nJSON CONTRACT OK: %s | summary=%s" % (res.source, res.summary))
