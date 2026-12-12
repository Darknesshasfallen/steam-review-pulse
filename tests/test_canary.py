"""Canary verdict-mapping tests (offline: checks are stubbed)."""

import json

import canary


def test_ok_json_is_exit_0(monkeypatch, tmp_path):
    monkeypatch.setattr(canary, "check_json", lambda app: {"source": "json", "ok": True})
    monkeypatch.setattr(canary, "check_html", lambda app: {"source": "html", "ok": True})
    hist = tmp_path / "h.jsonl"
    assert canary.main(["--app-id", "730", "--history", str(hist)]) == 0
    rec = json.loads(hist.read_text().strip())
    assert rec["verdict"] == "ok_json"


def test_json_blocked_html_ok_is_degraded_exit_3(monkeypatch, tmp_path):
    monkeypatch.setattr(canary, "check_json",
                        lambda app: {"source": "json", "ok": False, "blocked": True})
    monkeypatch.setattr(canary, "check_html", lambda app: {"source": "html", "ok": True})
    assert canary.main(["--history", str(tmp_path / "h.jsonl")]) == 3


def test_schema_drift_is_exit_1(monkeypatch, tmp_path):
    monkeypatch.setattr(canary, "check_json",
                        lambda app: {"source": "json", "ok": False, "blocked": False,
                                     "missing": ["timestamp"]})
    monkeypatch.setattr(canary, "check_html", lambda app: {"source": "html", "ok": True})
    assert canary.main(["--history", str(tmp_path / "h.jsonl")]) == 1


def test_both_dead_is_exit_2(monkeypatch, tmp_path):
    monkeypatch.setattr(canary, "check_json",
                        lambda app: {"source": "json", "ok": False, "blocked": True})
    monkeypatch.setattr(canary, "check_html", lambda app: {"source": "html", "ok": False})
    assert canary.main(["--history", str(tmp_path / "h.jsonl")]) == 2
