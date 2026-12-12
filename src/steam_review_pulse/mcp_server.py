"""Minimal Model Context Protocol server (stdio, JSON-RPC 2.0, newline delimited).

Deliberately dependency-free: no ``mcp`` package, so the same code runs inside the Actor
image, on a laptop, and in CI. Start it with::

    MCP_MODE=1 python -m steam_review_pulse.actor_main
    # or
    python -m steam_review_pulse.mcp_server

Tools exposed
    get_steam_review_pulse(app_id, max_reviews=200, days=90)
    detect_review_bombs(app_id, days=90, max_reviews=500)
    get_playtime_sentiment(app_id, max_reviews=300)

Every response is a single ``content[{type:"text", text:"<json>"}]`` block.
"""

from __future__ import annotations

import json
import sys
from typing import Any, Callable, Dict, Optional

from . import __version__
from .actor_main import build_result
from .client import InvalidAppId, SteamError

PROTOCOL_VERSION = "2025-06-18"
SERVER_INFO = {"name": "steam-review-pulse", "version": __version__}

TOOLS = [
    {
        "name": "get_steam_review_pulse",
        "description": (
            "Full Steam review intelligence for an app: overall vs playtime-weighted "
            "sentiment, daily/weekly score time-series and review-bomb anomalies."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "app_id": {"type": "string", "description": "Steam app id, e.g. '730'"},
                "max_reviews": {"type": "integer", "default": 200, "minimum": 1, "maximum": 5000},
                "days": {"type": "integer", "default": 90, "minimum": 1, "maximum": 3650},
            },
            "required": ["app_id"],
        },
    },
    {
        "name": "detect_review_bombs",
        "description": (
            "Review-bomb check only: robust z-scores of the daily positive ratio against a "
            "trailing baseline, with spike dates and volume anomalies."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "app_id": {"type": "string"},
                "days": {"type": "integer", "default": 90},
                "max_reviews": {"type": "integer", "default": 500},
                "z_threshold": {"type": "number", "default": 2.5},
            },
            "required": ["app_id"],
        },
    },
    {
        "name": "get_playtime_sentiment",
        "description": (
            "Sentiment split by reviewer playtime buckets (<2h, 2-20h, 20-100h, 100h+) plus "
            "the playtime-weighted positive ratio."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "app_id": {"type": "string"},
                "max_reviews": {"type": "integer", "default": 300},
                "days": {"type": "integer", "default": 365},
            },
            "required": ["app_id"],
        },
    },
]


def _run(app_id: str, max_reviews: int, days: int, z_threshold: float = 2.5) -> dict:
    return build_result(
        str(app_id),
        max_reviews=max(1, int(max_reviews)),
        days=int(days),
        language="all",
        source="auto",
        include_review_text=False,
        min_spike_volume=20,
        z_threshold=float(z_threshold),
    )


def _tool_get_pulse(args: Dict[str, Any]) -> dict:
    snap = _run(args["app_id"], args.get("max_reviews", 200), args.get("days", 90))["snapshot"]
    return {
        "app_id": snap["app_id"],
        "reviews_analyzed": snap["reviews_analyzed"],
        "window_days": snap["window_days"],
        "date_range": snap["date_range"],
        "overall_pos_ratio": snap["overall_pos_ratio"],
        "playtime_weighted_pos_ratio": snap["playtime_weighted_pos_ratio"],
        "playtime_bias": snap["playtime_bias"],
        "review_bomb_suspected": snap["review_bomb_suspected"],
        "review_bomb_flags": snap["review_bomb_flags"],
        "daily": snap["daily"],
        "weekly": snap["weekly"],
        "source": snap["source"],
    }


def _tool_bombs(args: Dict[str, Any]) -> dict:
    snap = _run(
        args["app_id"],
        args.get("max_reviews", 500),
        args.get("days", 90),
        args.get("z_threshold", 2.5),
    )["snapshot"]
    return {
        "app_id": snap["app_id"],
        "reviews_analyzed": snap["reviews_analyzed"],
        "review_bomb_suspected": snap["review_bomb_suspected"],
        "review_bomb_flags": snap["review_bomb_flags"],
        "volume_spike_flags": snap["volume_spike_flags"],
        "thresholds": snap["thresholds"],
    }


def _tool_playtime(args: Dict[str, Any]) -> dict:
    snap = _run(args["app_id"], args.get("max_reviews", 300), args.get("days", 365))["snapshot"]
    return {
        "app_id": snap["app_id"],
        "reviews_analyzed": snap["reviews_analyzed"],
        "overall_pos_ratio": snap["overall_pos_ratio"],
        "playtime_weighted_pos_ratio": snap["playtime_weighted_pos_ratio"],
        "playtime_buckets": snap["playtime_buckets"],
    }


HANDLERS: Dict[str, Callable[[Dict[str, Any]], dict]] = {
    "get_steam_review_pulse": _tool_get_pulse,
    "detect_review_bombs": _tool_bombs,
    "get_playtime_sentiment": _tool_playtime,
}


def handle(request: dict) -> Optional[dict]:
    """Handle one JSON-RPC request. Returns None for notifications."""
    method = request.get("method")
    req_id = request.get("id")
    if method in ("notifications/initialized", "notifications/cancelled"):
        return None
    if method == "initialize":
        return _ok(req_id, {
            "protocolVersion": PROTOCOL_VERSION,
            "capabilities": {"tools": {"listChanged": False}},
            "serverInfo": SERVER_INFO,
        })
    if method == "ping":
        return _ok(req_id, {})
    if method == "tools/list":
        return _ok(req_id, {"tools": TOOLS})
    if method == "tools/call":
        params = request.get("params") or {}
        name = params.get("name")
        args = params.get("arguments") or {}
        handler = HANDLERS.get(name)
        if handler is None:
            return _err(req_id, -32602, "unknown tool %r" % (name,))
        try:
            payload = handler(args)
        except (InvalidAppId, SteamError) as exc:
            return _err(req_id, -32000, str(exc))
        except KeyError as exc:
            return _err(req_id, -32602, "missing argument %s" % exc)
        except Exception as exc:  # never kill the agent's session
            return _err(req_id, -32603, "%s: %s" % (type(exc).__name__, exc))
        return _ok(req_id, {
            "content": [{"type": "text", "text": json.dumps(payload, ensure_ascii=False)}],
            "isError": False,
        })
    return _err(req_id, -32601, "method not found: %r" % (method,))


def _ok(req_id: Any, result: dict) -> dict:
    return {"jsonrpc": "2.0", "id": req_id, "result": result}


def _err(req_id: Any, code: int, message: str) -> dict:
    return {"jsonrpc": "2.0", "id": req_id, "error": {"code": code, "message": message}}


def serve_stdio(stdin=None, stdout=None) -> int:
    stdin = stdin or sys.stdin
    stdout = stdout or sys.stdout
    for line in stdin:
        line = line.strip()
        if not line:
            continue
        try:
            request = json.loads(line)
        except json.JSONDecodeError:
            stdout.write(json.dumps(_err(None, -32700, "parse error")) + "\n")
            stdout.flush()
            continue
        response = handle(request)
        if response is not None:
            stdout.write(json.dumps(response, ensure_ascii=False) + "\n")
            stdout.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(serve_stdio())
