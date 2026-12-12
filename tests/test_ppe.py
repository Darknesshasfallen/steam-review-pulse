"""PPE hook tests: local no-op, real charge path, failure containment."""

import asyncio
import json
import pathlib

import pytest

from steam_review_pulse.ppe import EVENT_PRICES_USD, Meter


def run(coro):
    return asyncio.run(coro)


def test_local_mode_records_instead_of_charging():
    m = Meter()
    assert run(m.charge("review-fetched", 3)) is False
    assert run(m.charge("score-snapshot", 1)) is False
    s = m.summary()
    assert s["local_only"] == {"review-fetched": 3, "score-snapshot": 1}
    assert s["charged"] == {}
    assert s["local_only_usd"] == pytest.approx(3 * 0.0008 + 0.02, abs=1e-9)
    assert s["billable_usd"] == 0.0
    assert s["estimated_cost_usd"] == pytest.approx(3 * 0.0008 + 0.02, abs=1e-9)


def test_prices_are_the_documented_ones():
    assert EVENT_PRICES_USD["review-fetched"] == 0.0008
    assert EVENT_PRICES_USD["score-snapshot"] == 0.02


class FakeActor:
    def __init__(self, fail=False):
        self.calls = []
        self.fail = fail
        self.log = self

    async def charge(self, event_name=None, count=1):
        if self.fail:
            raise RuntimeError("apify says no")
        self.calls.append((event_name, count))

    def warning(self, *a, **k):
        pass


def make_meter(actor):
    m = Meter()
    m._actor = actor
    m._resolved = True
    return m


def test_charge_path_uses_apify_actor():
    actor = FakeActor()
    m = make_meter(actor)
    assert run(m.charge("review-fetched", 5)) is True
    assert actor.calls == [("review-fetched", 5)]
    assert m.summary()["charged"] == {"review-fetched": 5}
    assert m.local == {}


def test_charge_failure_is_contained():
    m = make_meter(FakeActor(fail=True))
    assert run(m.charge("score-snapshot", 1)) is False
    s = m.summary()
    assert s["failures"] == 1
    assert s["local_only"] == {"score-snapshot": 1}


def test_unknown_event_rejected():
    with pytest.raises(ValueError):
        run(Meter().charge("not-an-event", 1))


def test_zero_count_is_a_noop():
    m = make_meter(FakeActor())
    assert run(m.charge("review-fetched", 0)) is False
    assert m.summary()["charged"] == {}
