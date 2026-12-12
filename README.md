# steam-review-pulse

Steam review intelligence as an **Apify Actor** with a first-class **MCP** interface.

Most Steam review scrapers give you a list of reviews. This one gives you the analysis a
publisher, marketer or analyst actually needs:

1. **Review-bomb detection** — a robust (median/MAD) z-score of each day's positive ratio
   against its trailing 7-day baseline, with the spike dates, the observed value and the
   baseline median. When the baseline is perfectly flat (MAD 0) the sigma floor is the
   binomial standard error of the day's volume, not an arbitrary sentinel. A separate volume test catches sudden floods even when the ratio moves
   less. Low-volume days are never flagged.
2. **Playtime-weighted sentiment** — overall positive ratio vs. a ratio weighted by the
   reviewer's total playtime, plus buckets `<2h`, `2-20h`, `20-100h`, `100h+`, so a wall of
   0.2-hour reviews cannot be mistaken for player consensus.
3. **Score time-series** — daily and weekly up/down counts and rolling positive ratio.
4. **Pay-per-event pricing** — `$0.0008` per review fetched, `$0.02` per analysis snapshot.
   Charging no-ops cleanly outside Apify, so local runs and tests cost nothing.
5. **MCP server** — `get_steam_review_pulse(app_id, max_reviews, days)`,
   `detect_review_bombs(app_id, days)` and `get_playtime_sentiment(app_id)` for AI agents.

## Quick start (local, no Apify account)

```bash
uv venv .venv && uv pip install pytest
source .venv/bin/activate          # python3 now resolves to the venv
PYTHONPATH=src python3 -B -m steam_review_pulse.actor_main \
  --app-id 413150 --max-reviews 200 --out out/ --json
```

`out/` receives `dataset.jsonl` (one record per review, then the snapshot), `snapshot.json`
and `run.json` (PPE accounting for the run).

## How it reads Steam

Primary transport is Steam's **keyless Web API service**:

```
https://api.steampowered.com/IUserReviewsService/GetAppReviews/v1/
```

It replaced `store.steampowered.com/appreviews/<appid>?json=1`, which Valve switched off on
2026-10-22 (it now answers `HTTP 302 -> store.steampowered.com/` with an empty body from a
datacenter IP *and* from an Apify residential proxy, so no proxy helps).

| source | endpoint | notes |
| --- | --- | --- |
| `json` | `api.steampowered.com/IUserReviewsService/GetAppReviews/v1/` | No API key, no proxy. 100 reviews per page, cursor pagination, full review records. Preferred. |
| `html` | `steamcommunity.com/app/<appid>/homecontent/` | Fallback only, newest ~10 reviews, no pagination. |

**Parameter mapping for the service (old strings fail silently):**

| purpose | use | never use |
| --- | --- | --- |
| app | `appid=730` | `appids[0]=` / `appids=` |
| ordering | `filter=1` (newest first) | `filter=recent` |
| languages | `languages[0]=all` (or `languages[0]=english`) | `language=all` — accepted but **ignored**, returns English-only from the last 30 days |
| purchases | `purchase_type=1` (all) | `purchase_type=all` |
| page size | `num_per_page=100` (hard cap 100) | — |
| paging | `cursor=<value from previous response>`, first call `cursor=*` | — |

`filter=1` is newest-first; `filter=2` is Valve's helpful/relevance ordering; `filter=0/3/4`
return older slices. Field changes vs the old feed: `weighted_vote_score` is a **number**,
`timestamp_created` replaces `timestamp`, `refunded` is included and `num_games_owned` is no
longer returned.

Verified live 2026-12-12 from a datacenter IP with no proxy: 3 pages of `appid=730` returned
300 unique reviews in 18 languages; `appid=1245620` at `maxReviews=150` returned 150 unique
reviews over 2 pages with zero retries.

## Scheduled canary (cheap self-check)

Apify Task `srp-daily-task` (schedule `steam-review-pulse-weekly`, Monday 06:00 UTC) runs the
Actor on `appid 413150` with `maxReviews: 20`, `maxTotalChargeUsd: 0.05`, proxy off. Measured
cost per weekly run: **$0.036 of PPE + $0.0012 compute**, i.e. about **$0.16/month** — small
enough to keep the free $5 monthly credit for other Actors. The 20-review cap still exercises
pagination-free fetch, parsing, analysis, history merge and charging end to end.

## Rolling history (why repeated runs get better)

Each run merges its day's up/down counts into a named key-value store
(`historyStoreName`, default `steam-review-pulse-history`), then re-derives the daily series
and the bomb/volume flags from the whole ledger:

```json
"history": { "days": 1, "runs": 2, "store": "steam-review-pulse-history", "key": "state_413150" }
```

- Merging takes the **larger** count per day, so overlapping "newest page" runs never
  double-count and a re-run is idempotent.
- The ledger is trimmed to 400 days and is a few KB even for a daily schedule.
- Run it on a schedule (Apify scheduler, hourly or daily) and the analysis becomes real
  within days instead of staying a 10-row snapshot.

The proxy setting exists only as a break-glass switch (`useApifyProxy: true`) and defaults to
off, so runs cost no proxy units. Every run reports which source it used and,
when degraded, says so in `data_limitations`.

## Input

```json
{
  "appId": "413150",
  "maxReviews": 500,
  "days": 90,
  "language": "all",
  "source": "auto",
  "includeReviewText": true,
  "minSpikeVolume": 20,
  "zThreshold": 2.5,
  "proxyConfiguration": { "useApifyProxy": false },
  "maxTotalChargeUsd": 1.0
}
```

Only `appId` is required. Full schema: `.actor/input_schema.json`.

## Output

Real run (2026-12-12, app `413150`, HTML fallback, 10 reviews):

```json
{
  "type": "score_snapshot",
  "app_id": "413150",
  "generated_at": "2026-12-12T21:22:05.412331+00:00",
  "window_days": 90,
  "reviews_analyzed": 10,
  "date_range": { "from": "2026-12-12T12:00:00+00:00", "to": "2026-12-12T12:00:00+00:00" },
  "overall_pos_ratio": 1.0,
  "playtime_weighted_pos_ratio": 1.0,
  "playtime_bias": 0.0,
  "review_bomb_suspected": false,
  "review_bomb_flags": [],
  "volume_spike_flags": [],
  "playtime_buckets": {
    "<2h":    { "total": 0, "up": 0, "down": 0, "pos_ratio": 0.0 },
    "2-20h":  { "total": 2, "up": 2, "down": 0, "pos_ratio": 1.0 },
    "20-100h":{ "total": 4, "up": 4, "down": 0, "pos_ratio": 1.0 },
    "100h+":  { "total": 4, "up": 4, "down": 0, "pos_ratio": 1.0 }
  },
  "daily": [ { "period": "2026-12-12", "total": 10, "up": 10, "down": 0, "pos_ratio": 1.0 } ],
  "source": "html",
  "data_limitations": []
}
```

A review record looks like:

```json
{
  "recommendationid": "h-76561199552130465-1797076800-39988142",
  "app_id": "413150",
  "timestamp": 1797076800,
  "voted_up": true,
  "votes_up": 0,
  "language": null,
  "review": "игра очень муторная ...",
  "author_steamid": "76561199552130465",
  "playtime_forever": 3810,
  "via": "html"
}
```

`language`, `votes_funny` and `weighted_vote_score` are only populated on the JSON source;
the HTML fallback reports `null`/`0` for them rather than guessing.

A flagged day (from the test suite's synthetic bomb) looks like:

```json
{ "start": "2026-12-09", "z": -50.0, "observed": 0.15, "baseline_median": 0.9,
  "volume": 400, "kind": "down_spike", "worst_period": "2026-12-09" }
```

## MCP

The same code is an MCP server. stdio, JSON-RPC 2.0, no extra dependencies:

```bash
MCP_MODE=1 PYTHONPATH=src python3 -m steam_review_pulse.actor_main
# or
MCP_MODE=1 python -m steam_review_pulse.actor_main      # inside the Actor image
```

Client config (Claude Desktop / any MCP client):

```json
{
  "mcpServers": {
    "steam-review-pulse": {
      "command": "python3",
      "args": ["-m", "steam_review_pulse.actor_main"],
      "env": { "MCP_MODE": "1", "PYTHONPATH": "/path/to/steam-review-pulse/src" }
    }
  }
}
```

Tools:

- `get_steam_review_pulse(app_id, max_reviews=200, days=90)` — full snapshot
- `detect_review_bombs(app_id, days=90, max_reviews=500, z_threshold=2.5)` — flags only
- `get_playtime_sentiment(app_id, max_reviews=300, days=365)` — buckets + weighted score

On Apify, the Actor's MCP server is exposed through Apify's MCP endpoint once the Actor is
published (`MCP_MODE=1` is how the container starts in server mode).

## Pricing (Pay-Per-Event)

| event | price | when |
| --- | --- | --- |
| `review-fetched` | $0.0008 / review | one charge per review pushed to the dataset |
| `score-snapshot` | $0.02 / run | one charge per analysis snapshot, **only when the run is not degraded** |

A 500-review run costs `500 × $0.0008 + $0.02 = $0.42`. Two guards keep a bad run cheap:

- `maxTotalChargeUsd` (default `1.00`) is a hard ceiling. Once the next charge would cross it,
  the charge is skipped and the run summary counts it in `capped_charges`.
- A degraded run (HTML fallback, newest page only) still bills per review but **not** the
  snapshot fee, because a "score snapshot" from 10 rows would misrepresent the app.

Outside Apify every charge is a local ledger entry reported in `run.json` / the run summary.

## Tests

```bash
source .venv/bin/activate
PYTHONPATH=src python3 -B -m pytest            # 83 passed, 1 skipped (live network tests run with -m live)
PYTHONPATH=src python3 -B -m pytest -m live    # live smoke against appid 413150, capped at 20
```

Coverage: cursor pagination (multi-page, dedupe, limit), empty/invalid app ids, retry/backoff
on 429/5xx (with a retry budget), gzip decoding, HTML fallback against a captured real Steam
fragment, review-bomb math (positive case, flat-series negative control, shuffled-outcome
negative control, min-volume guard, short-series guard), playtime weighting (hand-computed
expectation, 15-minute floor, bucket boundaries), PPE (local no-op, charge path, contained
failure, hard charge cap), MCP handshake/list/call/error paths, Actor output contract,
Apify runtime start (no-arg container start reads run input; outside Apify it still errors),
history ledger (idempotent merge, window trimming, untrusted-JSON sanitising), canary verdict
mapping.

## Canary

```bash
python3 canary.py --app-id 730 --history canary_history.jsonl
```

Exit codes: `0` JSON healthy · `3` JSON blocked but HTML parses (degraded) · `1` schema drift ·
`2` both sources dead. Each run appends a JSON line with the verdict, missing fields, counts
and latency, so drift is diagnosable without re-running the probe.

## Layout

```
.actor/actor.json          Actor metadata + dataset view
.actor/input_schema.json   Input schema (proxy-aware)
src/steam_review_pulse/
  client.py                JSON + HTML transports, pagination, retry/backoff, proxy
  analyzer.py              series, playtime weighting, review-bomb z-scores
  history.py               rolling daily ledger (merge, trim, series rebuild)
  ppe.py                   pay-per-event hooks (no-op off Apify)
  actor_main.py            Actor entrypoint + CLI
  mcp_server.py            stdio MCP server
tests/                     pytest suite + captured real Steam fixture
canary.py                  daily schema canary
Dockerfile                 apify/actor-python:3.12
```

## Licence

MIT.

## Deployment notes

- `apify push` validates the `.actor/actor.json` **title** as if it were the Actor name: keep
  `title` at 63 characters or fewer or the push fails with "Actor name must be at most 63
  characters long" before anything uploads.
- Publish requires a **public Apify profile**: `PUT /v2/acts/<id>` with `isPublic: true`
  answers `username-required` ("Actor owner needs to have a public profile") until the
  account profile is made public in the console.
- Schedules: creating a `RUN_ACTOR` schedule action validates `runInput` against a narrower
  schema and rejects the Actor's own fields (`runInput.appId is not allowed by the schema`).
  Create an **Actor Task** with the input instead (`POST /v2/actor-tasks`), then schedule
  `{"type": "RUN_ACTOR_TASK", "actorTaskId": "..."}` — that path validates normally.
- The Actor runtime starts the container with **no CLI arguments**: `actor_main` detects
  `APIFY_IS_AT_HOME`/`ACTOR_RUN_ID`, reads run input, pushes to the dataset and charges PPE.
- Pin `apify~=4.3` in `requirements.txt`: `apify~=2.5` resolves to a crawlee/pydantic pair
  that crashes on import inside the `apify/actor-python:3.12` image
  (`TypeError: cannot specify both default and default_factory`).
