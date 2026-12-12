"""Actor entrypoint.

Runs inside the Apify Actor runtime when ``apify`` is importable and ``Actor`` is in a run
context; otherwise it is a plain CLI that writes the same artifacts to disk:

    python -m steam_review_pulse.actor_main --app-id 730 --max-reviews 20 --out out/

MCP mode (for agents): ``MCP_MODE=1 python -m steam_review_pulse.actor_main`` starts the
stdio MCP server instead.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import pathlib
import sys
from typing import Optional

from . import __version__
from .analyzer import analyze, detect_spikes
from . import history as hist
from .client import ReviewsClient, SteamError, validate_appid
from .ppe import Meter

DEFAULT_INPUT = {
    "appId": "730",
    "maxReviews": 500,
    "days": 90,
    "language": "all",
    "source": "auto",
    "includeReviewText": True,
    "minSpikeVolume": 20,
    "zThreshold": 2.5,
}


def build_result(
    app_id: str,
    *,
    max_reviews: int,
    days: int,
    language: str,
    source: str,
    include_review_text: bool,
    min_spike_volume: int,
    z_threshold: float,
    client: Optional[ReviewsClient] = None,
    proxy_url: Optional[str] = None,
) -> dict:
    """Fetch + analyse synchronously. Returns {"reviews": [...], "snapshot": {...}, "fetch": {...}}."""
    app_id = validate_appid(app_id)
    client = client or ReviewsClient(app_id, language=language, source=source,
                                     proxy_url=proxy_url)
    fetched = client.fetch(limit=max_reviews)
    reviews = fetched.reviews
    for r in reviews:
        r["app_id"] = app_id
        if not include_review_text:
            r.pop("review", None)
    snapshot = analyze(
        reviews,
        app_id=app_id,
        days=days,
        min_volume=min_spike_volume,
        z_threshold=z_threshold,
    )
    snapshot["source"] = fetched.source
    snapshot["pages_fetched"] = fetched.pages
    snapshot["fetch_notes"] = fetched.notes
    snapshot["data_limitations"] = (
        ["JSON endpoint blocked from this network; newest reviews only via HTML fallback"]
        if fetched.blocked_json else []
    )
    return {"reviews": reviews, "snapshot": snapshot, "fetch": fetched.to_dict()}


async def amain(inputs: dict, emit=None, charge=None, client=None,
                proxy_url: Optional[str] = None, snapshot_hook=None) -> dict:
    """Run one analysis. ``emit(item)`` and ``charge(event, n)`` are injected by the caller."""
    meter = Meter()
    cap_usd = float(inputs.get("maxTotalChargeUsd") or 0.0)
    emit = emit or (lambda item: None)

    async def _emit(item):
        out = emit(item)
        if asyncio.iscoroutine(out) or hasattr(out, "__await__"):
            await out

    async def _charge(event: str, count: int = 1):
        # hard cap: never bill past the owner's ceiling, even if the run is large
        if cap_usd > 0 and meter.spent_usd() + meter.price(event, count) > cap_usd:
            meter.capped += 1
            return False
        if charge is not None:
            try:
                await charge(event, count)
                meter.charged[event] = meter.charged.get(event, 0) + count
                return True
            except Exception:
                pass
        return await meter.charge(event, count)

    result = await asyncio.to_thread(
        build_result,
        str(inputs["appId"]),
        max_reviews=int(inputs.get("maxReviews", 500)),
        days=int(inputs.get("days", 90)),
        language=str(inputs.get("language", "all")),
        source=str(inputs.get("source", "auto")),
        include_review_text=bool(inputs.get("includeReviewText", True)),
        min_spike_volume=int(inputs.get("minSpikeVolume", 20)),
        z_threshold=float(inputs.get("zThreshold", 2.5)),
        client=client,
        proxy_url=proxy_url,
    )

    for review in result["reviews"]:
        await _emit(review)
    await _charge("review-fetched", len(result["reviews"]))

    # A degraded HTML run sees only the newest page, so a "score snapshot" claim about
    # bombs or a time-series would be misleading: emit it, but do not bill for it.
    if snapshot_hook is not None:
        result["snapshot"] = await snapshot_hook(result["snapshot"])
    degraded = bool(result["snapshot"].get("data_limitations"))
    await _emit(result["snapshot"])
    if not degraded:
        await _charge("score-snapshot", 1)

    result["ppe"] = meter.summary()
    return result


# --------------------------------------------------------------------- Apify
async def actor_main() -> None:  # pragma: no cover - Apify runtime only
    from apify import Actor  # type: ignore

    async with Actor:
        inputs = await Actor.get_input() or {}
        cfg = {**DEFAULT_INPUT, **inputs}
        proxy_url = None
        proxy_input = cfg.get("proxyConfiguration") or {}
        if proxy_input.get("useApifyProxy"):
            proxy_cfg = await Actor.create_proxy_configuration(actor_proxy_input=proxy_input)
            if proxy_cfg is not None:
                proxy_url = await proxy_cfg.new_url()

        async def emit(item: dict):
            await Actor.push_data(item)

        async def charge(event_name: str, count: int = 1):
            await Actor.charge(event_name=event_name, count=count)

        Actor.log.info("fetch start: app=%s max_reviews=%s proxy=%s",
                       cfg.get("appId"), cfg.get("maxReviews"),
                       "on" if proxy_url else "off")
        app_id = str(cfg.get("appId"))
        store_name = str(cfg.get("historyStoreName") or "steam-review-pulse-history")
        key = "state_%s" % app_id
        store = await Actor.open_key_value_store(name=store_name)

        async def merge_history(snapshot: dict) -> dict:
            state = hist.load_state(await store.get_value(key), str(snapshot.get("app_id")))
            for row in snapshot.get("daily", []):
                hist.merge_day(state, row)
            state = hist.finish(state)
            merged = hist.state_to_daily(state, int(cfg.get("days", 90)))
            if merged:
                snapshot["daily"] = merged
                if len(merged) >= 3:
                    snapshot["review_bomb_flags"] = detect_spikes(
                        merged, window=7,
                        min_volume=int(cfg.get("minSpikeVolume", 20)),
                        z_threshold=float(cfg.get("zThreshold", 2.5)),
                    )
                    snapshot["volume_spike_flags"] = detect_spikes(
                        merged, window=7,
                        min_volume=int(cfg.get("minSpikeVolume", 20)),
                        z_threshold=float(cfg.get("zThreshold", 2.5)),
                        series_key="total", direction="both",
                    )
            snapshot["history"] = {"days": len(merged), "runs": state["runs"],
                                   "store": store_name, "key": key}
            await store.set_value(key, state)
            return snapshot

        result = await amain(cfg, emit=emit, charge=charge, proxy_url=proxy_url,
                             snapshot_hook=merge_history)
        snap = result["snapshot"]
        Actor.log.info("fetch done: source=%s pages=%s reviews=%s notes=%s",
                       snap.get("source"), snap.get("pages_fetched"),
                       snap.get("reviews_analyzed"), snap.get("fetch_notes"))
        await Actor.set_value("OUTPUT", {
            "status": "ok",
            "version": __version__,
            "snapshot": result["snapshot"],
            "ppe": result["ppe"],
        })


# ----------------------------------------------------------------------- CLI
def cli(argv: Optional[list] = None) -> int:
    parser = argparse.ArgumentParser(prog="steam-review-pulse")
    parser.add_argument("--app-id", default=None)
    parser.add_argument("--max-reviews", type=int, default=DEFAULT_INPUT["maxReviews"])
    parser.add_argument("--days", type=int, default=DEFAULT_INPUT["days"])
    parser.add_argument("--language", default="all")
    parser.add_argument("--source", default="auto", choices=["auto", "json", "html"])
    parser.add_argument("--z-threshold", type=float, default=DEFAULT_INPUT["zThreshold"])
    parser.add_argument("--min-spike-volume", type=int,
                        default=DEFAULT_INPUT["minSpikeVolume"])
    parser.add_argument("--out", default=None, help="directory for dataset.jsonl/snapshot.json")
    parser.add_argument("--no-text", action="store_true", help="omit review text from records")
    parser.add_argument("--json", action="store_true", help="print the result as JSON")
    args = parser.parse_args(argv)

    if os.environ.get("MCP_MODE") == "1":
        from .mcp_server import serve_stdio

        return serve_stdio()

    # On the Apify platform the Actor starts with no CLI arguments: read the run input
    # instead. Missing this branch means the container dies in argparse before doing work.
    apify_runtime = bool(os.environ.get("APIFY_IS_AT_HOME") or os.environ.get("ACTOR_RUN_ID"))
    given_args = sys.argv[1:] if argv is None else list(argv)
    if apify_runtime and not given_args:
        asyncio.run(actor_main())
        return 0

    if not args.app_id:
        parser.error("--app-id is required (or set MCP_MODE=1)")

    try:
        result = asyncio.run(
            amain(
                {
                    "appId": args.app_id,
                    "maxReviews": args.max_reviews,
                    "days": args.days,
                    "language": args.language,
                    "source": args.source,
                    "includeReviewText": not args.no_text,
                    "minSpikeVolume": args.min_spike_volume,
                    "zThreshold": args.z_threshold,
                }
            )
        )
    except SteamError as exc:
        print("steam-review-pulse: %s" % exc, file=sys.stderr)
        return 2

    if args.out:
        out = pathlib.Path(args.out)
        out.mkdir(parents=True, exist_ok=True)
        with (out / "dataset.jsonl").open("w", encoding="utf-8") as fh:
            for review in result["reviews"]:
                fh.write(json.dumps(review, ensure_ascii=False) + "\n")
            fh.write(json.dumps(result["snapshot"], ensure_ascii=False) + "\n")
        (out / "snapshot.json").write_text(
            json.dumps(result["snapshot"], indent=2, ensure_ascii=False), encoding="utf-8"
        )
        (out / "run.json").write_text(json.dumps(result["ppe"], indent=2), encoding="utf-8")

    if args.json:
        print(json.dumps(result["snapshot"], indent=2, ensure_ascii=False))
    else:
        snap = result["snapshot"]
        print(
            "app %s: %d reviews (%s source, %d pages) | overall %.3f weighted %.3f "
            "| bomb_flags=%d volume_flags=%d | ppe=%s"
            % (
                snap["app_id"], snap["reviews_analyzed"], snap["source"],
                snap["pages_fetched"], snap["overall_pos_ratio"],
                snap["playtime_weighted_pos_ratio"], len(snap["review_bomb_flags"]),
                len(snap["volume_spike_flags"]), result["ppe"]["local_only"],
            )
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(cli())
