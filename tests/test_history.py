"""Rolling history ledger: merging, trimming, and the idempotency guarantee."""

from steam_review_pulse import history as H


def _state(days=None, runs=0, app="413150"):
    return {"schema": H.SCHEMA, "app_id": app, "days": days or {}, "runs": runs}


def test_fresh_state_has_no_days():
    st = H.load_state(None, "413150")
    assert st["days"] == {} and st["runs"] == 0 and st["app_id"] == "413150"


def test_rejects_state_for_another_app_or_schema():
    st = H.load_state({"schema": 99, "app_id": "730", "days": {"2026-12-01": {"up": 5}}}, "413150")
    assert st["days"] == {}          # a foreign blob is not trusted


def test_merge_is_idempotent_and_keeps_the_larger_count():
    st = _state()
    H.merge_day(st, {"period": "2026-12-10", "up": 3, "down": 1})
    H.merge_day(st, {"period": "2026-12-10", "up": 3, "down": 1})     # re-run, same page
    assert st["days"]["2026-12-10"] == {"up": 3, "down": 1}
    H.merge_day(st, {"period": "2026-12-10", "up": 7, "down": 2})     # later run saw more
    assert st["days"]["2026-12-10"] == {"up": 7, "down": 2}
    H.merge_day(st, {"period": "2026-12-10", "up": 1, "down": 0})     # smaller never wins
    assert st["days"]["2026-12-10"] == {"up": 7, "down": 2}


def test_state_to_daily_is_ascending_with_ratio():
    st = _state({"2026-12-11": {"up": 1, "down": 3}, "2026-12-10": {"up": 4, "down": 0}})
    rows = H.state_to_daily(st, days=30)
    assert [r["period"] for r in rows] == ["2026-12-10", "2026-12-11"]
    assert rows[0]["pos_ratio"] == 1.0 and rows[1]["pos_ratio"] == 0.25
    assert rows[1]["total"] == 4


def test_state_to_daily_honours_the_window():
    days = {"2026-12-0%d" % d: {"up": 1, "down": 0} for d in range(1, 9)}
    rows = H.state_to_daily(_state(days), days=3)
    assert len(rows) == 3
    assert rows[-1]["period"] == "2026-12-08"


def test_finish_counts_runs_and_trims_to_max():
    days = {"2026-%03d-01" % 1: {"up": 1, "down": 0}}
    st = H.finish(_state(days), )
    assert st["runs"] == 1 and st["updated_at"]
    many = {"d%04d" % i: {"up": 1, "down": 0} for i in range(H.MAX_DAYS + 25)}
    st2 = H.finish(_state(many))
    assert len(st2["days"]) == H.MAX_DAYS


def test_load_state_sanitises_bad_values():
    raw = {"schema": H.SCHEMA, "app_id": "413150", "runs": "7",
           "days": {"2026-12-01": {"up": "5", "down": None}, "bad": "nope",
                    "2026-12-02": {"up": -3, "down": 2}}}
    st = H.load_state(raw, "413150")
    assert st["runs"] == 7
    assert st["days"]["2026-12-01"] == {"up": 5, "down": 0}
    assert "bad" not in st["days"]
    assert st["days"]["2026-12-02"] == {"up": 0, "down": 2}   # negatives floored at 0
