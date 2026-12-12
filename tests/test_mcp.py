"""MCP server tests: handshake, tool listing, tool calls, error containment."""

import io
import json

import pytest

from steam_review_pulse import mcp_server as M
from steam_review_pulse.client import InvalidAppId


def call(payload: dict) -> dict:
    return M.handle(payload)


def test_initialize_handshake():
    r = call({"jsonrpc": "2.0", "id": 1, "method": "initialize",
              "params": {"protocolVersion": "2025-06-18", "capabilities": {}}})
    assert r["result"]["protocolVersion"] == M.PROTOCOL_VERSION
    assert r["result"]["serverInfo"]["name"] == "steam-review-pulse"
    assert "tools" in r["result"]["capabilities"]


def test_notifications_get_no_response():
    assert call({"jsonrpc": "2.0", "method": "notifications/initialized"}) is None


def test_tools_list_exposes_three_tools():
    r = call({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
    names = [t["name"] for t in r["result"]["tools"]]
    assert names == ["get_steam_review_pulse", "detect_review_bombs",
                     "get_playtime_sentiment"]
    for tool in r["result"]["tools"]:
        assert tool["inputSchema"]["required"] == ["app_id"]


def test_tool_call_returns_json_text(monkeypatch):
    fake = {
        "app_id": "730", "reviews_analyzed": 10, "review_bomb_flags": [],
        "volume_spike_flags": [], "thresholds": {"z": 2.5},
        "overall_pos_ratio": 0.8, "playtime_weighted_pos_ratio": 0.75,
        "playtime_bias": -0.05, "playtime_buckets": {}, "daily": [], "weekly": [],
        "window_days": 90, "date_range": {"from": None, "to": None},
        "review_bomb_suspected": False, "source": "html",
    }
    monkeypatch.setattr(M, "_run", lambda *a, **k: {"snapshot": fake, "reviews": []})
    r = call({"jsonrpc": "2.0", "id": 3, "method": "tools/call",
              "params": {"name": "get_steam_review_pulse", "arguments": {"app_id": "730"}}})
    payload = json.loads(r["result"]["content"][0]["text"])
    assert payload["app_id"] == "730"
    assert payload["playtime_weighted_pos_ratio"] == 0.75
    assert r["result"]["isError"] is False


def test_invalid_app_id_is_an_error_not_a_crash(monkeypatch):
    def boom(*a, **k):
        raise InvalidAppId("app_id must be numeric")

    monkeypatch.setattr(M, "_run", boom)
    r = call({"jsonrpc": "2.0", "id": 4, "method": "tools/call",
              "params": {"name": "detect_review_bombs", "arguments": {"app_id": "abc"}}})
    assert r["error"]["code"] == -32000
    assert "numeric" in r["error"]["message"]


def test_unknown_tool_and_method():
    r = call({"jsonrpc": "2.0", "id": 5, "method": "tools/call",
              "params": {"name": "nope", "arguments": {}}})
    assert r["error"]["code"] == -32602
    r2 = call({"jsonrpc": "2.0", "id": 6, "method": "resources/list"})
    assert r2["error"]["code"] == -32601


def test_stdio_loop_handles_garbage_and_keeps_going():
    stdin = io.StringIO('not json\n{"jsonrpc":"2.0","id":7,"method":"ping"}\n')
    stdout = io.StringIO()
    assert M.serve_stdio(stdin, stdout) == 0
    lines = [json.loads(x) for x in stdout.getvalue().strip().splitlines()]
    assert lines[0]["error"]["code"] == -32700
    assert lines[1]["result"] == {}


def test_missing_argument_is_reported(monkeypatch):
    monkeypatch.setattr(M, "_run", lambda *a, **k: {"snapshot": {}})
    r = call({"jsonrpc": "2.0", "id": 8, "method": "tools/call",
              "params": {"name": "get_playtime_sentiment", "arguments": {}}})
    assert r["error"]["code"] == -32602
