"""End-to-end, offline: fixtures instead of SearchApi, a fake `claude` binary instead of the model."""
import json
import shutil
from pathlib import Path

import pytest

from evals.capture_case import capture
from loop.run import main

HERE = Path(__file__).parent
FX = HERE / "fixtures"
FAKE = str(HERE / "fake_claude.py")


@pytest.fixture
def env(tmp_path, monkeypatch):
    for k in ("LOOP_ENABLED", "DIAGNOSIS_ENABLED", "GITHUB_OUTPUT", "GITHUB_STEP_SUMMARY", "GITHUB_TOKEN",
              "CLAUDE_CODE_OAUTH_TOKEN"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-api-key")
    state = tmp_path / "state"
    state.mkdir()
    return tmp_path, state


def day(tmp, state, fixtures, name, *, diagnose=True, extra=()):
    work = tmp / name
    main(["check", "--fixtures", str(FX / fixtures), "--out", str(work), "--state", str(state)])
    diag = work / "diagnosis.json"
    if diagnose:
        main(["diagnose", "--report", str(work / "report.json"), "--out", str(diag),
              "--workspace", str(tmp / f"ws-{name}"), "--state", str(state), "--claude-bin", FAKE, *extra])
    main(["publish", "--work", str(work), "--diagnosis", str(diag), "--state", str(state), "--dry-run",
          "--fixture-baseline"])
    return work, json.loads((work / "report.json").read_text())


def costs(state):
    return [json.loads(line) for line in (state / "costs.jsonl").read_text().splitlines()]


def test_healthy_then_broken_day(env, monkeypatch):
    tmp, state = env
    _, r1 = day(tmp, state, "baseline", "d1", diagnose=False)
    assert not r1["anomaly"] and len(list((state / "snapshots").glob("*.json"))) == 4

    monkeypatch.setenv("GITHUB_TOKEN", "must-not-reach-the-model")  # fake_claude asserts it is absent
    monkeypatch.setenv("SEARCHAPI_API_KEY", "must-not-reach-the-model")
    before = {p.name: p.read_text() for p in (state / "snapshots").glob("*.json")}
    work, r2 = day(tmp, state, "broken", "d2")
    assert r2["anomaly"]
    issues = sorted(p.name for p in work.glob("issue-*.md"))
    assert issues == ["issue-amazon-usb-c-cable.md", "issue-bing-weather.md",
                      "issue-google-coffee.md", "issue-youtube-python-tutorial.md"]
    # errors keep yesterday's baseline so the alert persists until fixed
    after = {p.name: p.read_text() for p in (state / "snapshots").glob("*.json")}
    assert after == before
    diag = json.loads((work / "diagnosis.json").read_text())
    assert diag["google-coffee"]["category"] == "parsing_regression"
    assert diag["amazon-usb-c-cable"]["category"] == "api_contract_change"
    body = (work / "issue-google-coffee.md").read_text()
    assert "@octocat" not in body and "sk-ant" not in body and "![" not in body
    assert "<!-- loop-query: google-coffee -->" in body
    row = costs(state)[-1]
    assert row["searchapi_billable_requests"] == 3 and row["claude_calls"] == 4
    assert row["mode"] == "fixtures" and row["searchapi_usd"] == 0  # fixtures cost no SearchApi credit
    assert row["total_usd"] == pytest.approx(4 * 0.0421, abs=1e-4)


def test_demo_run_never_touches_live_baseline(env):
    tmp, state = env
    work = tmp / "demo"
    main(["check", "--fixtures", str(FX / "baseline"), "--out", str(work), "--state", str(state)])
    main(["publish", "--work", str(work), "--diagnosis", str(work / "none.json"), "--state", str(state), "--dry-run"])
    assert list((state / "snapshots").glob("*.json")) == []


def test_drift_alerts_once_then_rolls_baseline(env):
    tmp, state = env
    day(tmp, state, "baseline", "d1", diagnose=False)
    _, r2 = day(tmp, state, "drift", "d2", diagnose=False)
    assert r2["alerting_findings"] == ["google-coffee:FIELD_COVERAGE_DROP"]
    _, r3 = day(tmp, state, "drift", "d3", diagnose=False)
    assert not r3["anomaly"]  # warn-level drift became the new normal


def test_run_budget_cap(env):
    tmp, state = env
    day(tmp, state, "baseline", "d1", diagnose=False)
    work, _ = day(tmp, state, "broken", "d2", extra=("--run-budget", "0.05"))
    diag = json.loads((work / "diagnosis.json").read_text())
    statuses = [d["status"] for d in diag.values()]
    assert statuses.count("ok") == 2 and statuses.count("unavailable") == 2


@pytest.mark.parametrize("mode", ["error", "offschema"])
def test_llm_failure_never_hides_alert(env, mode):
    tmp, state = env
    day(tmp, state, "baseline", "d1", diagnose=False)
    # diagnose.py strips the env (by design), so the mode is baked into a wrapper script
    wrapper = tmp / "claude-wrapper"
    wrapper.write_text(f"#!/bin/sh\nFAKE_CLAUDE_MODE={mode} exec {FAKE} \"$@\"\n")
    wrapper.chmod(0o755)
    work, r = day(tmp, state, "broken", "d2", extra=("--claude-bin", str(wrapper)))
    assert r["anomaly"]
    assert all(d["status"] == "unavailable" for d in json.loads((work / "diagnosis.json").read_text()).values())
    assert "Unavailable" in (work / "issue-bing-weather.md").read_text()


def test_kill_switches(env, monkeypatch):
    tmp, state = env
    monkeypatch.setenv("LOOP_ENABLED", "false")
    assert main(["check", "--fixtures", str(FX / "broken"), "--out", str(tmp / "k"), "--state", str(state)]) == 0
    assert not (tmp / "k" / "report.json").exists()
    monkeypatch.setenv("LOOP_ENABLED", "true")
    monkeypatch.setenv("DIAGNOSIS_ENABLED", "false")
    day(tmp, state, "baseline", "d1", diagnose=False)
    work, _ = day(tmp, state, "broken", "d2")
    assert all("kill switch" in d["reason"] for d in json.loads((work / "diagnosis.json").read_text()).values())


def _event(body, label="verdict:parsing_regression", login="github-actions[bot]"):
    return {"label": {"name": label}, "sender": {"login": "maintainer"},
            "issue": {"number": 7, "html_url": "https://github.com/o/r/issues/7", "user": {"login": login},
                      "created_at": "2026-12-09T06:20:00Z", "updated_at": "2026-12-09T08:50:00Z", "body": body}}


def test_capture_case(env):
    tmp, state = env
    day(tmp, state, "baseline", "d1", diagnose=False)
    work, _ = day(tmp, state, "broken", "d2")
    root = tmp / "repo"
    shutil.copytree(state, root / "state")
    body = (work / "issue-google-coffee.md").read_text()
    out = capture(_event(body), root=root)
    case = json.loads(out.read_text())
    assert case["expected_category"] == "parsing_regression"
    assert case["predicted_category_at_runtime"] == "parsing_regression"
    assert case["report"]["focus_query"] == "google-coffee"
    assert case["hours_to_verdict"] == 2.5

    with pytest.raises(SystemExit):
        capture(_event(body, login="random-user"), root=root)          # not opened by the loop
    with pytest.raises(SystemExit):
        capture(_event(body, label="verdict:whatever"), root=root)      # unknown category
    evil = body.replace("state/anomalies/", "state/anomalies/../../")
    with pytest.raises(SystemExit):
        capture(_event(evil), root=root)                                 # path escape


def test_subscription_token_mode(env, monkeypatch):
    tmp, state = env
    monkeypatch.delenv("ANTHROPIC_API_KEY")
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "test-oauth-token")
    day(tmp, state, "baseline", "d1", diagnose=False)
    work, _ = day(tmp, state, "broken", "d2")
    diag = json.loads((work / "diagnosis.json").read_text())
    assert all(d["status"] == "ok" and d["billing"] == "subscription" for d in diag.values())
    row = costs(state)[-1]
    assert row["claude_usd"] == 0 and row["claude_subscription_equiv_usd"] == pytest.approx(4 * 0.0421, abs=1e-4)
    assert "API-equivalent (subscription)" in (work / "issue-google-coffee.md").read_text()


def test_no_anthropic_credential_degrades_gracefully(env, monkeypatch):
    tmp, state = env
    monkeypatch.delenv("ANTHROPIC_API_KEY")
    day(tmp, state, "baseline", "d1", diagnose=False)
    work, r = day(tmp, state, "broken", "d2")
    assert r["anomaly"]
    assert all("no Anthropic credential" in d["reason"]
               for d in json.loads((work / "diagnosis.json").read_text()).values())


def _bot_issue(number, dedupe_key, state, labels=()):
    return {"number": number, "state": state, "user": {"login": "github-actions[bot]"},
            "body": f"x\n<!-- loop-dedupe: {dedupe_key} -->", "labels": [{"name": n} for n in labels]}


def test_acknowledged_and_known_warn_skip_the_llm(env, monkeypatch):
    """Publish would post nothing for these, so the check job tells diagnose to skip them."""
    import loop.publish as pub
    from loop.check import focus
    tmp, state = env
    day(tmp, state, "baseline", "d1", diagnose=False)
    probe = tmp / "probe"  # first pass only to learn today's per-query signatures
    main(["check", "--fixtures", str(FX / "broken"), "--out", str(probe), "--state", str(state)])
    report = json.loads((probe / "report.json").read_text())
    key = {q: focus(report, q)["dedupe_key"] for q in ("amazon-usb-c-cable", "bing-weather")}
    issues = [_bot_issue(3, key["amazon-usb-c-cable"], "closed", ["verdict:parsing_regression"]),
              _bot_issue(5, key["bing-weather"], "open")]
    monkeypatch.setattr(pub, "list_loop_issues", lambda repo, token: issues)
    monkeypatch.setenv("GITHUB_REPOSITORY", "o/r")
    monkeypatch.setenv("GITHUB_TOKEN", "read-only")
    out = tmp / "gh_output"
    monkeypatch.setenv("GITHUB_OUTPUT", str(out))
    work = tmp / "d2"
    main(["check", "--fixtures", str(FX / "broken"), "--out", str(work), "--state", str(state)])
    r = json.loads((work / "report.json").read_text())
    assert r["anomaly"]  # the deterministic truth is unchanged
    assert r["quiet_queries"]["amazon-usb-c-cable"] == {
        "action": "skip_acknowledged", "issue": 3, "dedupe_key": key["amazon-usb-c-cable"]}
    assert set(r["quiet_queries"]) == {"amazon-usb-c-cable"}  # bing: open issue but FETCH_FAILED is an error
    assert "needs_diagnosis=true" in out.read_text()
    monkeypatch.delenv("GITHUB_TOKEN")  # fake_claude refuses to run with a GitHub token around
    main(["diagnose", "--report", str(work / "report.json"), "--out", str(work / "diagnosis.json"),
          "--workspace", str(tmp / "ws"), "--state", str(state), "--claude-bin", FAKE])
    diag = json.loads((work / "diagnosis.json").read_text())
    assert set(diag) == {"bing-weather", "google-coffee", "youtube-python-tutorial"}  # amazon skipped


def test_everything_quiet_means_no_diagnosis_job(env, monkeypatch):
    import loop.publish as pub
    tmp, state = env
    day(tmp, state, "baseline", "d1", diagnose=False)
    monkeypatch.setattr(pub, "quiet_queries",
                        lambda report, issues: {q: {"action": "skip_acknowledged", "issue": 1, "dedupe_key": "k"}
                                                for q in {f.split(":")[0] for f in report["alerting_findings"]}})
    monkeypatch.setattr(pub, "list_loop_issues", lambda repo, token: [])
    monkeypatch.setenv("GITHUB_REPOSITORY", "o/r")
    monkeypatch.setenv("GITHUB_TOKEN", "read-only")
    out = tmp / "gh_output"
    monkeypatch.setenv("GITHUB_OUTPUT", str(out))
    main(["check", "--fixtures", str(FX / "broken"), "--out", str(tmp / "d2"), "--state", str(state)])
    assert "anomaly=true" in out.read_text() and "needs_diagnosis=false" in out.read_text()


def test_issue_lookup_failure_fails_open(env, monkeypatch):
    import loop.publish as pub
    tmp, state = env
    day(tmp, state, "baseline", "d1", diagnose=False)

    def boom(repo, token):
        raise RuntimeError("GitHub down")
    monkeypatch.setattr(pub, "list_loop_issues", boom)
    monkeypatch.setenv("GITHUB_REPOSITORY", "o/r")
    monkeypatch.setenv("GITHUB_TOKEN", "read-only")
    out = tmp / "gh_output"
    monkeypatch.setenv("GITHUB_OUTPUT", str(out))
    main(["check", "--fixtures", str(FX / "broken"), "--out", str(tmp / "d2"), "--state", str(state)])
    assert json.loads((tmp / "d2" / "report.json").read_text())["quiet_queries"] == {}
    assert "needs_diagnosis=true" in out.read_text()
