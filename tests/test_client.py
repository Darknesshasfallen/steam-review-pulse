"""Transport tests: pagination against IUserReviewsService, retry/backoff, HTML fallback."""

import gzip
import json
import urllib.error

import pytest

from conftest import FIXTURES
from steam_review_pulse import client as C


def make_review(rid: int, voted_up: bool = True, ts: int = 1_700_000_000, minutes: int = 120,
                wvs: float = 0.55, refunded: bool = False):
    """A review in the shape IUserReviewsService/GetAppReviews/v1 actually returns."""
    return {
        "recommendationid": str(rid),
        "author": {"steamid": "7656119%010d" % rid, "playtime_forever": minutes,
                   "playtime_at_review": minutes, "playtime_last_two_weeks": 0,
                   "num_reviews": 4, "last_played": ts},
        "timestamp_created": ts,
        "timestamp_updated": ts,
        "voted_up": voted_up,
        "votes_up": 3,
        "votes_funny": 1,
        "weighted_vote_score": wvs,          # a number, not a "0.55" string
        "comment_count": 0,
        "language": "english",
        "review": "good game %d" % rid,
        "refunded": refunded,
        "steam_purchase": True,
        "received_for_free": False,
        "written_during_early_access": False,
        "primarily_steam_deck": False,
    }


def page(reviews, cursor="", summary=None):
    body = {"reviews": reviews, "cursor": cursor}
    if summary is not None:
        body["query_summary"] = summary
    return (200, json.dumps({"response": body}))


# ------------------------------------------------------------------ validation
@pytest.mark.parametrize("raw,expected", [
    (730, "730"),
    ("730", "730"),
    ("  1245620 ", "1245620"),
    ("https://store.steampowered.com/app/730/CounterStrike_2/", "730"),
])
def test_validate_appid_accepts(raw, expected):
    assert C.validate_appid(raw) == expected


@pytest.mark.parametrize("raw", ["", "abc", "0", "-5", "73a", "1e5", None, "app/730x"])
def test_validate_appid_rejects(raw):
    with pytest.raises(C.InvalidAppId):
        C.validate_appid(raw)


# ------------------------------------------------------------------ pagination
class FakeHttp:
    def __init__(self, pages):
        self.pages = pages
        self.calls = []
        self.retries_used = 0

    def get(self, url, params=None):
        self.calls.append((url, list(params or [])))
        return self.pages.pop(0)


def _pairs(call_params):
    return dict(call_params)


def test_endpoint_is_the_web_api_service():
    assert C.API_ENDPOINT == "https://api.steampowered.com/IUserReviewsService/GetAppReviews/v1/"


def test_query_params_use_the_service_schema():
    """language=all is silently ignored by the service; languages[0]=all is required."""
    cli = C.ReviewsClient("730", min_interval=0.0, sleep=lambda _s: None)
    params = _pairs(cli._query_params(100, "*"))
    assert params["appid"] == "730"
    assert params["num_per_page"] == "100"
    assert params["filter"] == "1"
    assert params["purchase_type"] == "1"
    assert params["cursor"] == "*"
    assert params["languages[0]"] == "all"
    assert "language" not in params          # the deprecated string param must be gone
    # brackets survive URL-encoding so the service parses the array form
    import urllib.parse
    encoded = urllib.parse.urlencode(cli._query_params(100, "*"), safe="[]")
    assert "languages[0]=all" in encoded


def test_query_params_accept_explicit_language_list():
    cli = C.ReviewsClient("730", language="english,german", min_interval=0.0, sleep=lambda _s: None)
    params = _pairs(cli._query_params(10, "*"))
    assert params["languages[0]"] == "english"
    assert params["languages[1]"] == "german"


def test_cursor_pagination_walks_pages_and_stops_on_empty():
    fake = FakeHttp([
        page([make_review(1), make_review(2, voted_up=False)], "AoIIP0IxNT2=",
             summary={"num_reviews": 4, "review_score_desc": "Very Positive"}),
        page([make_review(3), make_review(4)], "AoIIP0IxNT3="),
        page([], "AoIIP0IxNT4="),
    ])
    cli = C.ReviewsClient("730", source="json", min_interval=0.0, sleep=lambda _s: None)
    cli.http = fake
    res = cli.fetch(limit=10)

    assert res.source == "json"
    assert res.pages == 3
    assert [r["recommendationid"] for r in res.reviews] == ["1", "2", "3", "4"]
    assert res.reviews[1]["voted_up"] is False
    assert res.summary["review_score_desc"] == "Very Positive"
    first = _pairs(fake.calls[0][1])
    second = _pairs(fake.calls[1][1])
    third = _pairs(fake.calls[2][1])
    assert first["cursor"] == "*"
    assert second["cursor"] == "AoIIP0IxNT2="
    assert third["cursor"] == "AoIIP0IxNT3="
    assert [p["num_per_page"] for p in (first, second, third)] == ["10", "8", "6"]


def test_pagination_honours_limit_without_extra_page():
    p = page([make_review(i) for i in range(1, 6)], "x")
    fake = FakeHttp([p, p, p])
    cli = C.ReviewsClient("730", source="json", min_interval=0.0, sleep=lambda _s: None)
    cli.http = fake
    res = cli.fetch(limit=3)
    assert len(res.reviews) == 3
    assert res.pages == 1


def test_empty_response_on_first_page_is_an_error():
    fake = FakeHttp([(200, json.dumps({"response": {}}))])
    cli = C.ReviewsClient("999999999", source="json", min_interval=0.0, sleep=lambda _s: None)
    cli.http = fake
    with pytest.raises(C.SteamError, match="empty response"):
        cli.fetch(limit=10)


def test_duplicate_reviews_across_pages_are_dropped():
    dup = make_review(1)
    fake = FakeHttp([page([dup, make_review(2)], "c1"), page([dup], ""), ])
    cli = C.ReviewsClient("730", source="json", min_interval=0.0, sleep=lambda _s: None)
    cli.http = fake
    res = cli.fetch(limit=10)
    assert [r["recommendationid"] for r in res.reviews] == ["1", "2"]


def test_new_schema_fields_are_normalised():
    raw = dict(make_review(1, wvs=0.8125, refunded=True), )
    raw.pop("timestamp") if "timestamp" in raw else None
    normalised = C._normalise_json_review(raw)
    assert normalised["timestamp"] == 1_700_000_000      # from timestamp_created
    assert normalised["weighted_vote_score"] == 0.8125   # float, not string
    assert normalised["refunded"] is True
    assert normalised["playtime_forever"] == 120
    assert "num_games_owned" not in normalised           # field no longer returned


# ------------------------------------------------------------------ retry/backoff
class FakeResponse:
    def __init__(self, body: bytes, status=200, encoding=None):
        self._body = body
        self.status = status
        self.headers = {"Content-Encoding": encoding} if encoding else {}

    def read(self):
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def test_retries_on_429_then_succeeds(monkeypatch):
    calls = {"n": 0}
    payload = json.dumps({"response": {"reviews": [make_review(1)], "cursor": ""}}).encode()

    def fake_urlopen(req, timeout=None):
        calls["n"] += 1
        if calls["n"] <= 2:
            raise urllib.error.HTTPError(req.full_url, 429, "Too Many Requests",
                                         {"Retry-After": "0"}, None)
        return FakeResponse(payload)

    monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)
    slept = []
    cli = C.ReviewsClient("730", source="json", retries=3, min_interval=0.0,
                          sleep=slept.append)
    res = cli.fetch(limit=1)
    assert calls["n"] == 3
    assert len(res.reviews) == 1
    assert cli.http.retries_used == 2
    assert slept  # backoff sleeps happened


def test_retry_budget_exhausted_raises_steam_error(monkeypatch):
    def always_500(req, timeout=None):
        raise urllib.error.HTTPError(req.full_url, 500, "Server Error", {}, None)

    monkeypatch.setattr("urllib.request.urlopen", always_500)
    cli = C.ReviewsClient("730", source="json", retries=1, min_interval=0.0,
                          sleep=lambda _s: None)
    with pytest.raises(C.SteamError, match="HTTP 500"):
        cli.fetch(limit=1)


def test_gzip_body_is_decoded(monkeypatch):
    payload = json.dumps({"response": {"reviews": [make_review(7)], "cursor": ""}}).encode()

    def fake_urlopen(req, timeout=None):
        return FakeResponse(gzip.compress(payload), encoding="gzip")

    monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)
    cli = C.ReviewsClient("730", source="json", min_interval=0.0, sleep=lambda _s: None)
    assert cli.fetch(limit=1).reviews[0]["recommendationid"] == "7"


# ------------------------------------------------------------------ html fallback
def test_html_fallback_parses_real_steam_fragment(monkeypatch):
    fragment = (FIXTURES / "steamcommunity_fragment_413150.html").read_text(encoding="utf-8")

    def fake_get(self, url, params=None):
        self.retries_used = 0
        if "IUserReviewsService" in url:
            # simulate a service that answers HTML instead of JSON
            return 200, "<!DOCTYPE html><html><title>Welcome to Steam</title></html>"
        return 200, fragment

    monkeypatch.setattr(C._Http, "get", fake_get)
    res = C.ReviewsClient("413150", source="auto", min_interval=0.0,
                          sleep=lambda _s: None).fetch(limit=20)

    assert res.source == "html"
    assert res.blocked_json is True
    assert 0 < len(res.reviews) <= 20
    first = res.reviews[0]
    assert first["via"] == "html"
    assert first["timestamp"] > 0
    assert isinstance(first["voted_up"], bool)
    assert first["playtime_forever"] >= 0
    assert first["review"]
    ups = sum(1 for r in res.reviews if r["voted_up"])
    assert 0 < ups < len(res.reviews) + 1


def test_html_only_mode_does_not_touch_the_api(monkeypatch):
    hit = []

    def fake_get(self, url, params=None):
        hit.append(url)
        return 200, "<html><body>no cards</body></html>"

    monkeypatch.setattr(C._Http, "get", fake_get)
    with pytest.raises(C.SteamError):
        C.ReviewsClient("413150", source="html", sleep=lambda _s: None).fetch(limit=1)
    assert all("IUserReviewsService" not in u for u in hit)


# ------------------------------------------------------------------ date parsing
@pytest.mark.parametrize("text,hint_month,hint_day", [
    ("Posted: 12 December", 12, 12),
    ("12 December", 12, 12),
    ("Posted: 3 Jan, 2024", 1, 3),
])
def test_parse_posted(text, hint_month, hint_day):
    from datetime import datetime, timezone

    ts = C._parse_posted(text, datetime(2026, 12, 12, tzinfo=timezone.utc))
    got = datetime.fromtimestamp(ts, tz=timezone.utc)
    assert (got.month, got.day) == (hint_month, hint_day)


def test_parse_posted_rejects_garbage():
    from datetime import datetime, timezone

    assert C._parse_posted("yesterday", datetime(2026, 12, 12, tzinfo=timezone.utc)) == 0


def test_html_review_text_has_no_markup_leak(monkeypatch):
    fragment = (FIXTURES / "steamcommunity_fragment_413150.html").read_text(encoding="utf-8")
    monkeypatch.setattr(C._Http, "get", lambda self, url, params=None: (200, fragment))
    res = C.ReviewsClient("413150", source="html", sleep=lambda _s: None).fetch(limit=5)
    for r in res.reviews:
        assert 'class="' not in r["review"]
        assert "<" not in r["review"]
