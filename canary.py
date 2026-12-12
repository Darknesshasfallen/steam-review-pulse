#!/usr/bin/env python3
"""Daily canary: verify the live Steam review sources still match the expected schema.

Run it from cron/systemd-timer (or Apify's scheduler) once a day:

    python canary.py --app-id 730 --history canary_history.jsonl

Exit codes
    0  JSON review API healthy and schema-complete
    3  JSON API blocked from this network, but the HTML fallback still parses (degraded)
    1  schema drift: a field the analysis needs is missing or of the wrong type
    2  both sources unusable (network failure / page structure change)

The JSON line appended to ``--history`` carries the verdict, source, latency and the exact
missing fields, so a drift can be diagnosed without re-running the probe.
"""

from __future__ import annotations

import argparse
import json
import os
import pathlib
import sys
import time

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent / "src"))

from steam_review_pulse.client import (  # noqa: E402
    EndpointBlocked,
    ReviewsClient,
    SteamError,
    _parse_html_cards,
    _Http,
    COMMUNITY_ENDPOINT,
    JSON_ENDPOINT,
)

REQUIRED_JSON_FIELDS = {
    "recommendationid": str,
    "timestamp": int,
    "voted_up": bool,
    "language": str,
    "review": str,
}
REQUIRED_AUTHOR_FIELDS = {"playtime_forever": int}


def check_json(app_id: str) -> dict:
    started = time.time()
    client = ReviewsClient(app_id, source="json", min_interval=0.0)
    try:
        res = client.fetch(limit=5)
    except EndpointBlocked as exc:
        return {"source": "json", "ok": False, "blocked": True, "error": str(exc),
                "latency_ms": int((time.time() - started) * 1000)}
    except SteamError as exc:
        return {"source": "json", "ok": False, "blocked": False, "error": str(exc),
                "latency_ms": int((time.time() - started) * 1000)}
    missing = []
    if not res.summary:
        missing.append("query_summary")
    for key, kind in REQUIRED_JSON_FIELDS.items():
        if not res.reviews:
            missing.append("reviews[]")
            break
        if key not in res.reviews[0] or not isinstance(res.reviews[0][key], kind):
            missing.append(key)
    raw_ok = [r for r in res.reviews if r.get("playtime_forever")]
    if not raw_ok:
        missing.append("author.playtime_forever")
    return {
        "source": "json",
        "ok": not missing,
        "blocked": False,
        "missing": missing,
        "summary": res.summary,
        "reviews": len(res.reviews),
        "latency_ms": int((time.time() - started) * 1000),
    }


def check_html(app_id: str) -> dict:
    started = time.time()
    http = _Http(min_interval=0.0)
    params = {
        "userreviewsoffset": 0, "p": 1, "workshopitemspage": 1, "readytouseitemspage": 1,
        "mtxitemspage": 1, "itemspage": 1, "screenshotspage": 1, "videospage": 1,
        "artpage": 1, "allguidepage": 1, "webguidepage": 1, "integratedguidepage": 1,
        "discussionspage": 1, "numperpage": 10, "browsefilter": "mostrecent",
        "browsesort": "mostrecent", "appHubSubSection": 10, "filterLanguage": "all",
        "searchText": "", "l": "english",
    }
    try:
        status, body = http.get(COMMUNITY_ENDPOINT.format(appid=app_id), params)
    except SteamError as exc:
        return {"source": "html", "ok": False, "error": str(exc),
                "latency_ms": int((time.time() - started) * 1000)}
    cards = _parse_html_cards(body) if status == 200 else []
    dated = [c for c in cards if c["timestamp"] > 0]
    with_hours = [c for c in cards if c["playtime_forever"] > 0]
    missing = []
    if status != 200:
        missing.append("http_%s" % status)
    if not cards:
        missing.append("review_cards")
    if cards and not dated:
        missing.append("date_posted")
    if cards and not with_hours:
        missing.append("hours_on_record")
    return {
        "source": "html",
        "ok": not missing,
        "missing": missing,
        "cards": len(cards),
        "dated": len(dated),
        "with_playtime": len(with_hours),
        "latency_ms": int((time.time() - started) * 1000),
    }


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Steam review source canary")
    parser.add_argument("--app-id", default=os.environ.get("CANARY_APP_ID", "730"))
    parser.add_argument("--history", default=os.environ.get(
        "CANARY_HISTORY", "canary_history.jsonl"))
    args = parser.parse_args(argv)

    started = time.time()
    j = check_json(args.app_id)
    h = check_html(args.app_id)

    if j["ok"]:
        verdict, code = "ok_json", 0
    elif j.get("blocked") and h["ok"]:
        verdict, code = "degraded_html", 3
    elif j.get("blocked"):
        verdict, code = "dead", 2
    else:
        verdict, code = "drift", 1

    record = {
        "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(started)),
        "app_id": args.app_id,
        "verdict": verdict,
        "json": j,
        "html": h,
        "duration_ms": int((time.time() - started) * 1000),
    }
    try:
        path = pathlib.Path(args.history)
        with path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(record) + "\n")
    except OSError as exc:  # history is best-effort; the exit code is the signal
        print("canary: cannot write history (%s)" % exc, file=sys.stderr)

    print("canary %s app=%s json=%s(%s) html=%s(%s)" % (
        verdict, args.app_id,
        "ok" if j["ok"] else "fail", ",".join(j.get("missing") or []) or j.get("error", "")[:40],
        "ok" if h["ok"] else "fail", ",".join(h.get("missing") or []) or h.get("error", "")[:40],
    ))
    return code


if __name__ == "__main__":
    raise SystemExit(main())
