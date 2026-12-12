"""Actor entrypoint tests (offline): injected client, PPE accounting, output contract."""

import asyncio
import json
import time

import pytest

from steam_review_pulse import actor_main as AM
from steam_review_pulse.client import FetchResult


def review(i, up=True, ts=None, minutes=300):
    ts = int(time.time()) - 3600 * (i + 1) if ts is None else ts
    return {"recommendationid": str(i), "timestamp": ts, "timestamp_updated": ts,
            "voted_up": up, "votes_up": 1, "votes_funny": 0, "weighted_vote_score": 0.4,
            "comment_count": 0, "language": "english", "review": "text %d" % i,
            "author_steamid": "7656119%010d" % i, "playtime_forever": minutes,
            "playtime_at_review": minutes, "num_reviews": 1, "steam_purchase": True,
            "received_for_free": False, "written_during_early_access": False, "via": "json"}


class StubClient:
    def __init__(self, n=5, source="json"):
        self.n = n
        self.source = source
        self.calls = []

    def fetch(self, limit=100):
        self.calls.append(limit)
        res = FetchResult(app_id="730", source=self.source,
                          summary={"num_reviews": self.n, "review_score_desc": "Positive"})
        res.reviews = [review(i) for i in range(min(self.n, limit))]
        res.pages = 1
        return res


def test_build_result_shapes_snapshot():
    out = AM.build_result("730", max_reviews=5, days=90, language="all", source="auto",
                          include_review_text=True, min_spike_volume=20,
                          z_threshold=2.5, client=StubClient(5))
    assert len(out["reviews"]) == 5
    snap = out["snapshot"]
    assert snap["type"] == "score_snapshot"
    assert snap["app_id"] == "730"
    assert snap["reviews_analyzed"] == 5
    assert snap["source"] == "json"
    assert snap["pages_fetched"] == 1
    assert all(r["app_id"] == "730" for r in out["reviews"])


def test_text_can_be_omitted():
    out = AM.build_result("730", max_reviews=5, days=90, language="all", source="auto",
                          include_review_text=False, min_spike_volume=20,
                          z_threshold=2.5, client=StubClient(5))
    assert all("review" not in r for r in out["reviews"])


def test_amain_emits_reviews_then_snapshot_and_charges():
    emitted = []

    async def emit(item):
        emitted.append(item)

    res = asyncio.run(AM.amain(
        {"appId": "730", "maxReviews": 4, "days": 90}, emit=emit, client=StubClient(4)))

    assert len(emitted) == 5  # 4 reviews + 1 snapshot
    assert emitted[-1]["type"] == "score_snapshot"
    ppe = res["ppe"]["local_only"]
    assert ppe == {"review-fetched": 4, "score-snapshot": 1}


def test_amain_uses_injected_charge_callback():
    calls = []

    async def charge(event, count):
        calls.append((event, count))

    asyncio.run(AM.amain({"appId": "730", "maxReviews": 3, "days": 30},
                         emit=lambda item: None, charge=charge, client=StubClient(3)))
    assert ("review-fetched", 3) in calls
    assert ("score-snapshot", 1) in calls


def test_charge_cap_stops_billing_and_is_counted():
    async def charge(event, count):
        raise AssertionError("must not reach the platform once the cap is hit")

    # 0.0008 * 500 reviews = $0.40 and the snapshot is $0.02: a $0.01 ceiling blocks both
    res = asyncio.run(AM.amain(
        {"appId": "730", "maxReviews": 500, "days": 90, "maxTotalChargeUsd": 0.01},
        emit=lambda item: None, charge=charge, client=StubClient(500)))
    assert res["ppe"]["capped_charges"] == 2
    assert res["ppe"]["local_only"] == {}


def test_degraded_html_run_does_not_bill_the_snapshot():
    emitted = []

    class Degraded(StubClient):
        def fetch(self, limit=100):
            res = super().fetch(limit)
            res.blocked_json = True
            res.notes.append("json blocked")
            return res

    res = asyncio.run(AM.amain({"appId": "730", "maxReviews": 5, "days": 90},
                               emit=emitted.append, client=Degraded(5)))
    assert res["snapshot"]["data_limitations"]
    assert res["ppe"]["local_only"] == {"review-fetched": 5}


def test_build_result_rejects_bad_appid():
    from steam_review_pulse.client import InvalidAppId

    with pytest.raises(InvalidAppId):
        AM.build_result("not-an-id", max_reviews=1, days=1, language="all", source="auto",
                        include_review_text=True, min_spike_volume=20, z_threshold=2.5,
                        client=StubClient(1))


def test_cli_writes_artifacts(tmp_path, monkeypatch):
    monkeypatch.setattr(AM, "build_result", lambda *a, **k: {
        "reviews": [review(1)],
        "snapshot": {"type": "score_snapshot", "app_id": "730", "reviews_analyzed": 1,
                     "source": "json", "pages_fetched": 1, "overall_pos_ratio": 1.0,
                     "playtime_weighted_pos_ratio": 1.0, "review_bomb_flags": [],
                     "volume_spike_flags": []},
        "fetch": {},
    })
    rc = AM.cli(["--app-id", "730", "--max-reviews", "1", "--out", str(tmp_path)])
    assert rc == 0
    assert (tmp_path / "dataset.jsonl").exists()
    assert json.loads((tmp_path / "snapshot.json").read_text())["app_id"] == "730"
    lines = (tmp_path / "dataset.jsonl").read_text().strip().splitlines()
    assert len(lines) == 2
