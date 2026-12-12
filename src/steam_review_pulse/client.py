"""Steam reviews transport layer.

Two transports, chosen automatically (``source="auto"``):

``json``
    Steam's Web API service
    ``https://api.steampowered.com/IUserReviewsService/GetAppReviews/v1/`` — keyless,
    cursor paginated, 100 reviews per page. It replaced the deprecated
    ``store.steampowered.com/appreviews/<appid>?json=1`` endpoint (switched off
    2026-10-22), which now redirects to the store home page.

    Parameter names changed with the service: ``appid`` (singular), ``filter=1``,
    ``purchase_type=1``, and languages as ``languages[0]=all``. The old
    ``language=all`` string is accepted but **silently ignored** (English-only,
    last 30 days), so it must never be used.

``html``
    Fallback against the app-hub fragment endpoint
    ``https://steamcommunity.com/app/<appid>/homecontent/?...appHubSubSection=10``.
    Needed because Valve answers HTTP 302 -> store home for the JSON endpoint from
    datacenter IP ranges (observed continuously from a Hostinger VPS on 2026-12-12,
    all app ids, with and without browser headers and cookies, while the store pages
    themselves returned 200). The fallback yields fewer fields (hours on record,
    thumbs up/down, posted date, helpful votes) which is enough for the analytics.

Politeness: one request per ``min_interval`` seconds (default 1.0), exponential
backoff with jitter on 429/5xx/network errors, and a cap on total pages.
"""

from __future__ import annotations

import gzip
import html as html_mod
import json
import random
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from typing import Callable, Dict, List, Optional

API_ENDPOINT = "https://api.steampowered.com/IUserReviewsService/GetAppReviews/v1/"
COMMUNITY_ENDPOINT = "https://steamcommunity.com/app/{appid}/homecontent/"
USER_AGENT = (
    "steam-review-pulse/1.0 (+https://github.com/Darknesshasfallen/steam-review-pulse)"
)

_APPID_RE = re.compile(r"^\d{1,10}$")


class SteamError(RuntimeError):
    """Any non-retryable failure talking to Steam."""


class InvalidAppId(SteamError):
    """The app id is not a positive integer id."""


class EndpointBlocked(SteamError):
    """Steam refused the request (redirect to the store home page / 403)."""


def validate_appid(appid) -> str:
    """Return a normalised app id or raise :class:`InvalidAppId`.

    Accepts ints, digits-only strings, and store URLs of the form
    ``https://store.steampowered.com/app/730/...``.
    """
    raw = str(appid).strip()
    m = re.search(r"/app/(\d{1,10})", raw)
    if m:
        raw = m.group(1)
    if not _APPID_RE.match(raw or ""):
        raise InvalidAppId(
            "app_id must be a numeric Steam app id (e.g. 730 or "
            "https://store.steampowered.com/app/730/), got %r" % (appid,)
        )
    if int(raw) <= 0:
        raise InvalidAppId("app_id must be a positive integer, got %r" % (appid,))
    return raw


@dataclass
class FetchResult:
    app_id: str
    source: str
    reviews: List[dict] = field(default_factory=list)
    summary: dict = field(default_factory=dict)
    pages: int = 0
    retries: int = 0
    blocked_json: bool = False
    notes: List[str] = field(default_factory=list)

    def to_dict(self) -> dict:
        return {
            "app_id": self.app_id,
            "source": self.source,
            "pages": self.pages,
            "retries": self.retries,
            "blocked_json": self.blocked_json,
            "review_count": len(self.reviews),
            "summary": self.summary,
            "notes": self.notes,
        }


class _Http:
    """Minimal GET helper with retry/backoff and polite spacing."""

    def __init__(
        self,
        timeout: float = 20.0,
        retries: int = 3,
        min_interval: float = 1.0,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.time,
        proxy_url: Optional[str] = None,
    ) -> None:
        self.timeout = timeout
        self.proxy_url = proxy_url
        self.retries = retries
        self.min_interval = min_interval
        self.sleep = sleep
        self.clock = clock
        self._last = 0.0
        self.retries_used = 0

    def get(self, url: str, params=None) -> tuple[int, str]:
        # ``params`` is a list of pairs for the reviews service: it preserves the
        # ``languages[0]`` brackets and encodes the cursor's +/= characters.
        if params:
            url = url + ("&" if "?" in url else "?") + urllib.parse.urlencode(params, safe='[]')
        attempt = 0
        while True:
            wait = self.min_interval - (self.clock() - self._last)
            if wait > 0:
                self.sleep(wait)
            req = urllib.request.Request(
                url,
                headers={
                    "User-Agent": USER_AGENT,
                    "Accept": "application/json, text/html;q=0.9, */*;q=0.8",
                    "Accept-Encoding": "gzip",
                    "Accept-Language": "en-US,en;q=0.9",
                },
            )
            try:
                if self.proxy_url:
                    opener = urllib.request.build_opener(
                        urllib.request.ProxyHandler(
                            {"http": self.proxy_url, "https": self.proxy_url}
                        )
                    )
                    resp_ctx = opener.open(req, timeout=self.timeout)
                else:
                    resp_ctx = urllib.request.urlopen(req, timeout=self.timeout)
                with resp_ctx as resp:
                    self._last = self.clock()
                    body = resp.read()
                    if resp.headers.get("Content-Encoding") == "gzip":
                        body = gzip.decompress(body)
                    return resp.status, body.decode("utf-8", "replace")
            except urllib.error.HTTPError as exc:
                self._last = self.clock()
                if exc.code not in (429, 500, 502, 503, 504) or attempt >= self.retries:
                    raise SteamError("HTTP %s for %s" % (exc.code, url)) from exc
                delay = self._backoff(attempt, exc.headers.get("Retry-After"))
            except (urllib.error.URLError, TimeoutError, OSError) as exc:
                self._last = self.clock()
                if attempt >= self.retries:
                    raise SteamError("network error for %s: %s" % (url, exc)) from exc
                delay = self._backoff(attempt, None)
            attempt += 1
            self.retries_used += 1
            self.sleep(delay)

    def _backoff(self, attempt: int, retry_after: Optional[str]) -> float:
        if retry_after:
            try:
                return max(1.0, float(retry_after))
            except ValueError:
                try:
                    when = parsedate_to_datetime(retry_after)
                    return max(1.0, (when - datetime.now(timezone.utc)).total_seconds())
                except Exception:
                    pass
        return min(30.0, (2 ** attempt) + random.uniform(0, 0.75))


class ReviewsClient:
    """Fetch Steam reviews with cursor pagination.

    >>> client = ReviewsClient("730", min_interval=1.0)
    >>> res = client.fetch(limit=20)
    >>> res.source in ("json", "html")
    True
    """

    def __init__(
        self,
        appid,
        *,
        language: str = "all",
        filter_: int = 1,
        purchase_type: int = 1,
        source: str = "auto",
        timeout: float = 20.0,
        retries: int = 3,
        min_interval: float = 1.0,
        per_page: int = 100,
        sleep: Callable[[float], None] = time.sleep,
        proxy_url: Optional[str] = None,
    ) -> None:
        self.app_id = validate_appid(appid)
        self.language = language
        self.filter = filter_
        self.filter_code = int(filter_) if str(filter_).isdigit() else 1
        self.purchase_type = int(purchase_type)
        if source not in ("auto", "json", "html"):
            raise ValueError("source must be one of auto/json/html")
        self.source = source
        self.per_page = max(1, min(100, int(per_page)))
        self.http = _Http(timeout=timeout, retries=retries, min_interval=min_interval,
                          sleep=sleep, proxy_url=proxy_url)

    # ---------------------------------------------------------------- public
    def fetch(self, limit: int = 100, since_days: Optional[int] = None) -> FetchResult:
        limit = max(1, int(limit))
        if self.source in ("auto", "json"):
            try:
                res = self._fetch_json(limit)
                res.retries = self.http.retries_used
                return res
            except EndpointBlocked as exc:
                if self.source == "json":
                    raise
                blocked = True
                reason = str(exc)
        else:
            blocked, reason = False, ""

        res = self._fetch_html(limit)
        res.blocked_json = blocked
        res.retries = self.http.retries_used
        if blocked:
            res.notes.append("json endpoint blocked (%s); used html fallback" % reason)
        return res

    # ------------------------------------------------------------------ json
    def _query_params(self, want: int, cursor: str) -> list:
        """Parameters for IUserReviewsService/GetAppReviews/v1.

        Returned as a list of pairs so ``languages[0]`` keeps its brackets and the
        cursor keeps its ``+``/``/``/``=`` characters (plain urlencode would turn ``+``
        into a space and shift every page).
        """
        params = [
            ("appid", self.app_id),
            ("num_per_page", str(want)),
            ("filter", str(self.filter_code)),
            ("purchase_type", str(self.purchase_type)),
            ("cursor", cursor),
        ]
        if self.language == "all":
            params.append(("languages[0]", "all"))
        else:
            for i, lang in enumerate([x.strip() for x in self.language.split(",") if x.strip()]):
                params.append(("languages[%d]" % i, lang))
        return params

    def _fetch_json(self, limit: int) -> FetchResult:
        cursor = "*"
        out = FetchResult(app_id=self.app_id, source="json")
        seen = set()
        while len(out.reviews) < limit and out.pages < 500:
            want = min(100, limit - len(out.reviews))
            params = self._query_params(want, cursor)
            status, text = self.http.get(API_ENDPOINT, params)
            if status in (401, 403):
                raise SteamError("IUserReviewsService answered HTTP %s" % status)
            if status != 200:
                raise SteamError("IUserReviewsService answered HTTP %s" % status)
            if not text.lstrip().startswith("{"):
                raise EndpointBlocked("non-JSON body from IUserReviewsService")
            try:
                payload = json.loads(text)
            except json.JSONDecodeError as exc:
                raise EndpointBlocked("unparsable JSON body: %s" % exc) from exc
            body = payload.get("response")
            if not isinstance(body, dict):
                raise SteamError("unexpected payload shape for app %s" % self.app_id)
            if not body:
                # an empty response means the appid/params produced no cursor at all
                if out.pages == 0:
                    raise SteamError("empty response for app %s (check the app id)" % self.app_id)
                break
            out.pages += 1
            out.summary = body.get("query_summary") or out.summary
            reviews = body.get("reviews") or []
            new = [r for r in reviews if str(r.get("recommendationid")) not in seen]
            for r in new:
                seen.add(str(r.get("recommendationid")))
                out.reviews.append(_normalise_json_review(r))
            next_cursor = body.get("cursor")
            if not reviews or not next_cursor or next_cursor == cursor:
                break
            cursor = next_cursor
        out.reviews = out.reviews[:limit]
        return out

    # ------------------------------------------------------------------ html
    def _fetch_html(self, limit: int) -> FetchResult:
        out = FetchResult(app_id=self.app_id, source="html")
        page_size = min(self.per_page, 100)
        offset = 0
        seen = set()
        while len(out.reviews) < limit and out.pages < 500:
            params = {
                "userreviewsoffset": offset,
                "p": offset // page_size + 1,
                "workshopitemspage": 1,
                "readytouseitemspage": 1,
                "mtxitemspage": 1,
                "itemspage": 1,
                "screenshotspage": 1,
                "videospage": 1,
                "artpage": 1,
                "allguidepage": 1,
                "webguidepage": 1,
                "integratedguidepage": 1,
                "discussionspage": 1,
                "numperpage": page_size,
                "browsefilter": "mostrecent",
                "browsesort": "mostrecent",
                "appHubSubSection": 10,
                "filterLanguage": "all" if self.language == "all" else self.language,
                "searchText": "",
                "l": "english",
            }
            status, body = self.http.get(COMMUNITY_ENDPOINT.format(appid=self.app_id), params)
            if status != 200 or "apphub_Card" not in body:
                if out.pages == 0:
                    raise EndpointBlocked(
                        "html fallback unusable (HTTP %s, %s bytes, no review cards)"
                        % (status, len(body))
                    )
                break
            out.pages += 1
            cards = _parse_html_cards(body)
            fresh = 0
            for card in cards:
                key = (card.get("author_steamid"), card.get("timestamp"),
                       (card.get("review") or "")[:80])
                if key in seen:
                    continue
                seen.add(key)
                out.reviews.append(card)
                fresh += 1
            if fresh == 0:
                break
            offset += max(1, len(cards))
            if not cards:
                break
        out.reviews = out.reviews[:limit]
        if not out.reviews:
            raise SteamError("no reviews parsed for app %s" % self.app_id)
        out.notes.append(
            "html fallback: Steam serves anonymous visitors only the newest page of "
            "reviews (offset parameters are ignored as of 2026-12); %d review(s) parsed. "
            "Use an Apify residential proxy or a non-datacenter network for the full "
            "cursor-paginated JSON feed." % len(out.reviews)
        )
        return out


# ------------------------------------------------------------------ normalise
def _normalise_json_review(raw: dict) -> dict:
    author = raw.get("author") or {}
    return {
        "recommendationid": str(raw.get("recommendationid")),
        "app_id": None,  # filled by the caller
        # the service field is ``timestamp_created``; the deprecated endpoint used ``timestamp``
        "timestamp": int(raw.get("timestamp_created") or raw.get("timestamp") or 0),
        "timestamp_updated": int(raw.get("timestamp_updated") or 0),
        "voted_up": bool(raw.get("voted_up")),
        "votes_up": int(raw.get("votes_up") or 0),
        "votes_funny": int(raw.get("votes_funny") or 0),
        "weighted_vote_score": _f(raw.get("weighted_vote_score")),
        "comment_count": int(raw.get("comment_count") or 0),
        "language": raw.get("language"),
        "review": raw.get("review") or "",
        "author_steamid": str(author.get("steamid") or ""),
        "playtime_forever": int(author.get("playtime_forever") or 0),  # minutes
        "playtime_at_review": int(author.get("playtime_at_review") or 0),
        "num_reviews": int(author.get("num_reviews") or 0),
        "playtime_last_two_weeks": int(author.get("playtime_last_two_weeks") or 0),
        "steam_purchase": bool(raw.get("steam_purchase")),
        "received_for_free": bool(raw.get("received_for_free")),
        "refunded": bool(raw.get("refunded")),
        "written_during_early_access": bool(raw.get("written_during_early_access")),
        "primarily_steam_deck": bool(raw.get("primarily_steam_deck")),
        "via": "json",
    }


def _f(value) -> float:
    try:
        return round(float(value), 4)
    except (TypeError, ValueError):
        return 0.0


_MONTHS = {
    m: i for i, m in enumerate(
        ["january", "february", "march", "april", "may", "june", "july",
         "august", "september", "october", "november", "december"], start=1)
}
_MONTH_ABBR = {name[:3]: num for name, num in _MONTHS.items()}
_RE_HOURS = re.compile(r"([\d.,]+)\s*hrs?\s+on record")
_RE_POSTED = re.compile(r'class="date_posted">\s*(?:Posted:\s*)?([^<]+)<')
_RE_PROFILE = re.compile(r"/profiles/(\d{17})/recommended/")
_RE_HELPFUL = re.compile(r"([\d,]+)\s+(?:people|person)\s+found this review helpful")


def _parse_html_cards(body: str) -> List[dict]:
    parts = re.split(r'(?=<div[^>]*class="apphub_Card[ "])', body)
    cards: List[dict] = []
    now = datetime.now(timezone.utc)
    for part in parts:
        if "apphub_Card" not in part or "apphub_CardTextContent" not in part:
            continue
        profile = _RE_PROFILE.search(part)
        steamid = profile.group(1) if profile else ""
        hours = _RE_HOURS.search(part)
        playtime_min = _hours_to_minutes(hours.group(1)) if hours else 0
        posted = _RE_POSTED.search(part)
        ts = _parse_posted(posted.group(1), now) if posted else 0
        voted_up = "icon_thumbsUp" in part
        helpful = _RE_HELPFUL.search(part)
        votes = int(helpful.group(1).replace(",", "")) if helpful else 0
        body_start = part.find('class="apphub_CardTextContent"')
        if body_start >= 0:
            tag_end = part.find(">", body_start)
            text_html = part[tag_end + 1:] if tag_end >= 0 else ""
        else:
            text_html = ""
        text_html = _RE_POSTED.sub("", text_html, count=1)
        text = html_mod.unescape(re.sub(r"<[^>]+>", " ", text_html))
        text = re.sub(r"\s+", " ", text).strip()[:4000]
        text_tag = abs(hash(text)) % 10 ** 8
        cards.append({
            "recommendationid": "h-%s-%s-%d" % (steamid, ts, text_tag),
            "app_id": None,
            "timestamp": ts,
            "timestamp_updated": ts,
            "voted_up": voted_up,
            "votes_up": votes,
            "votes_funny": 0,
            "weighted_vote_score": 0.0,
            "comment_count": 0,
            "language": None,
            "review": text,
            "author_steamid": steamid,
            "playtime_forever": playtime_min,
            "playtime_at_review": playtime_min,
            "num_reviews": 0,
            "steam_purchase": None,
            "received_for_free": None,
            "written_during_early_access": None,
            "via": "html",
        })
    return cards


def _hours_to_minutes(raw: str) -> int:
    """'1,050.6' -> 63036 ; '60,3' -> 3618 ; '12' -> 720 (thousands separators and EU decimal comma)."""
    s = raw.strip()
    if "." in s and "," in s:
        s = s.replace(",", "")
    elif "," in s:
        head, _, tail = s.partition(",")
        s = s.replace(",", "") if len(tail) == 3 and head.isdigit() and len(head) <= 3 else s.replace(",", ".")
    try:
        return int(round(float(s) * 60))
    except ValueError:
        return 0


def _parse_posted(text: str, now: datetime) -> int:
    """Parse Steam's 'Posted: 12 December' / '12 Dec, 2023' into epoch seconds."""
    raw = text.strip().replace(",", " ")
    tokens = [t for t in raw.split() if t]
    if not tokens:
        return 0
    day = month = year = None
    for tok in tokens:
        t = tok.lower()
        if t.isdigit() and int(t) <= 31 and day is None:
            day = int(t)
        elif t in _MONTHS:
            month = _MONTHS[t]
        elif len(t) >= 3 and t[:3] in _MONTH_ABBR:
            month = _MONTH_ABBR[t[:3]]
        elif t.isdigit() and len(t) == 4:
            year = int(t)
    if day is None or month is None:
        return 0
    if year is None:
        year = now.year
        candidate = datetime(year, month, day, 12, tzinfo=timezone.utc)
        if candidate - now > timedelta(days=1):  # e.g. "31 December" seen on 2 January
            year -= 1
    try:
        return int(datetime(year, month, day, 12, tzinfo=timezone.utc).timestamp())
    except ValueError:
        return 0
