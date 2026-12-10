"""Credit gate before a live run: never turn an empty balance into daily FETCH_FAILED alerts."""
import json

import pytest
import requests

from loop.check import credit_check, run_check
from loop.client import ME_ENDPOINT
from loop.publish import cost_row, step_summary

KEY = "test-key-not-a-secret"


class Resp:
    def __init__(self, status, body):
        self.status_code, self._body, self.text = status, body, str(body)

    def json(self):
        if isinstance(self._body, Exception):
            raise self._body
        return self._body


class FakeSession:
    """`/me` answers with `me`; every search answers an empty-but-valid body and is counted."""
    def __init__(self, me):
        self.me, self.searches, self.calls = me, 0, []

    def get(self, url, params=None, headers=None, **kw):
        self.calls.append(url)
        assert headers == {"Authorization": f"Bearer {KEY}"} and KEY not in url
        if url == ME_ENDPOINT:
            if isinstance(self.me, Exception):
                raise self.me
            return self.me
        self.searches += 1
        return Resp(200, {"search_metadata": {"status": "Success"}})


def me(left):
    return Resp(200, {"account": {"remaining_searches": left, "remaining_credits": left},
                      "api_usage": {"searches_this_hour": 0, "hourly_rate_limit": 1000}})


@pytest.fixture(autouse=True)
def clean_env(monkeypatch):
    monkeypatch.setenv("SEARCHAPI_API_KEY", KEY)
    monkeypatch.setenv("PROVENANCE_ENABLED", "false")
    monkeypatch.delenv("SEARCHAPI_RESERVE_SEARCHES", raising=False)


@pytest.mark.parametrize("left,ok", [(11, False), (12, True), (91, True), (0, False)])
def test_floor_is_queries_plus_default_reserve(left, ok):
    c = credit_check(KEY, 4, FakeSession(me(left)))
    assert (c["ok"], c["floor"], c["remaining_searches"]) == (ok, 12, left)


def test_reserve_is_configurable_and_never_negative(monkeypatch):
    monkeypatch.setenv("SEARCHAPI_RESERVE_SEARCHES", "0")
    assert credit_check(KEY, 4, FakeSession(me(4)))["ok"]
    monkeypatch.setenv("SEARCHAPI_RESERVE_SEARCHES", "-5")
    assert credit_check(KEY, 4, FakeSession(me(4)))["floor"] == 4
    monkeypatch.setenv("SEARCHAPI_RESERVE_SEARCHES", "lots")
    assert credit_check(KEY, 4, FakeSession(me(4)))["floor"] == 12


@pytest.mark.parametrize("answer", [
    requests.ConnectionError("down"),
    Resp(500, {}),
    Resp(200, ValueError("not json")),
    Resp(200, {"account": {}}),
    Resp(200, {"account": {"remaining_searches": True}}),
])
def test_unreadable_balance_fails_open(answer):
    c = credit_check(KEY, 4, FakeSession(answer))
    assert c["ok"] and c["remaining_searches"] is None and c["error"]


def test_low_balance_spends_nothing_and_raises_nothing(tmp_path):
    sess = FakeSession(me(5))
    state = tmp_path / "state"
    snap = state / "snapshots"
    snap.mkdir(parents=True)
    (snap / "google-coffee.json").write_text("{}")
    report = run_check(tmp_path / "work", state_dir=state, session=sess)
    assert sess.searches == 0 and sess.calls == [ME_ENDPOINT]
    assert report["skipped"] == "credits_low" and not report["anomaly"] and report["queries"] == []
    assert report["accounting"]["billable_requests"] == 0
    assert not (tmp_path / "work" / "snapshots").exists() or not any((tmp_path / "work" / "snapshots").iterdir())
    row = cost_row(report, None, 0.004)
    assert row["skipped"] == "credits_low" and row["searchapi_remaining_searches"] == 5 and row["total_usd"] == 0
    assert "No search was made" in step_summary(report, None, row)


def test_enough_balance_runs_every_query(tmp_path):
    sess = FakeSession(me(91))
    report = run_check(tmp_path / "work", state_dir=tmp_path / "state", session=sess)
    assert sess.searches == 4 and report["skipped"] is None
    assert report["credits"]["remaining_searches"] == 91
    assert "balance before the run: 91" in step_summary(report, None, cost_row(report, None, 0.004))


def test_fixture_mode_never_reads_the_balance(tmp_path):
    from pathlib import Path
    fx = Path(__file__).parent / "fixtures" / "baseline"
    report = run_check(tmp_path / "work", fixtures=fx, state_dir=tmp_path / "state")
    assert report["credits"] is None and report["skipped"] is None
