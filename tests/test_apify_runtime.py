"""Apify runtime wiring: the container starts with no CLI args, so cli() must enter
actor_main() and read run input instead of dying in argparse."""

import asyncio
import sys
import types

import pytest

import steam_review_pulse.actor_main as AM


class FakeActor:
    """Apify exposes `Actor` as an object usable in `async with`; mirror that shape."""

    pushed = []
    charged = []
    values = {}
    input = {"appId": "413150", "maxReviews": 3, "days": 90,
             "proxyConfiguration": {"useApifyProxy": True}}

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def get_input(self):
        return dict(self.input)

    async def push_data(self, item):
        FakeActor.pushed.append(item)

    async def charge(self, event_name=None, count=1):
        FakeActor.charged.append((event_name, count))

    async def set_value(self, key, value):
        FakeActor.values[key] = value

    class Log:
        lines = []

        @staticmethod
        def info(msg, *args):
            FakeActor.Log.lines.append(msg % args if args else msg)

    log = Log

    async def open_key_value_store(self, name=None):
        class Store:
            data = {}

            async def get_value(self, key):
                return Store.data.get(key)

            async def set_value(self, key, value):
                Store.data[key] = value
        return Store()

    async def create_proxy_configuration(self, actor_proxy_input=None):
        class Cfg:
            async def new_url(self):
                return "http://proxy.invalid:8000"
        return Cfg()


@pytest.fixture()
def apify_stub(monkeypatch):
    FakeActor.pushed, FakeActor.charged, FakeActor.values = [], [], {}
    mod = types.ModuleType("apify")
    mod.Actor = FakeActor()
    monkeypatch.setitem(sys.modules, "apify", mod)
    monkeypatch.setenv("APIFY_IS_AT_HOME", "1")
    monkeypatch.delenv("MCP_MODE", raising=False)

    async def fake_amain(inputs, emit=None, charge=None, client=None, proxy_url=None,
                         snapshot_hook=None):
        await emit({"type": "review", "recommendationid": "r1"})
        await charge("review-fetched", 1)
        snapshot = {"app_id": "413150", "reviews_analyzed": 1,
                    "daily": [{"period": "2026-12-12", "total": 1, "up": 1, "down": 0,
                               "pos_ratio": 1.0}]}
        if snapshot_hook is not None:
            snapshot = await snapshot_hook(snapshot)
        return {"reviews": [{"type": "review"}], "snapshot": snapshot,
                "ppe": {"charged": {"review-fetched": 1}}}

    monkeypatch.setattr(AM, "amain", fake_amain)
    return FakeActor


def test_no_arg_start_in_apify_reads_run_input(apify_stub):
    assert AM.cli([]) == 0
    assert len(apify_stub.pushed) == 1
    assert apify_stub.charged == [("review-fetched", 1)]
    assert apify_stub.values["OUTPUT"]["status"] == "ok"
    hist = apify_stub.values["OUTPUT"]["snapshot"]["history"]
    assert hist["runs"] == 1 and hist["days"] == 1


def test_no_arg_start_outside_apify_still_errors(monkeypatch):
    monkeypatch.delenv("APIFY_IS_AT_HOME", raising=False)
    monkeypatch.delenv("ACTOR_RUN_ID", raising=False)
    monkeypatch.delenv("MCP_MODE", raising=False)
    with pytest.raises(SystemExit) as exc:
        AM.cli([])
    assert exc.value.code == 2
