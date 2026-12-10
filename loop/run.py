"""CLI: python -m loop.run {check|diagnose|publish} ...

Each sub-command maps to one CI job with its own secrets and permissions.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

from . import STATE_DIR


def _gh_output(**kv) -> None:
    path = os.environ.get("GITHUB_OUTPUT")
    if path:
        with open(path, "a") as fh:
            for k, v in kv.items():
                fh.write(f"{k}={v}\n")


def _kill_switch(var: str) -> bool:
    """Returns True if disabled. Unset = enabled locally; CI sets it from a repo variable."""
    val = os.environ.get(var)
    return val is not None and val.strip().lower() != "true"


def cmd_check(a) -> int:
    if _kill_switch("LOOP_ENABLED"):
        print("Kill switch: LOOP_ENABLED is not 'true', nothing runs.")
        _gh_output(anomaly="false", needs_diagnosis="false")
        return 0
    from .check import alerting_queries, run_check
    report = run_check(Path(a.out), fixtures=Path(a.fixtures) if a.fixtures else None,
                       state_dir=Path(a.state))
    if report.get("skipped") == "credits_low":
        c = report["credits"]
        print(f"::warning title=SearchApi credits low::{c['remaining_searches']} searches left, "
              f"below the floor of {c['floor']}: no search this run. Top up, or lower "
              f"SEARCHAPI_RESERVE_SEARCHES.")
    elif report.get("credits") and report["credits"].get("error"):
        print(f"::warning title=SearchApi balance unknown::{report['credits']['error']}: searching anyway.")
    if report["anomaly"]:
        report["quiet_queries"] = _quiet_queries(report)
        (Path(a.out) / "report.json").write_text(json.dumps(report, indent=2, ensure_ascii=False))
    to_diagnose = [q for q in alerting_queries(report) if q not in report.get("quiet_queries", {})]
    print(json.dumps({"anomaly": report["anomaly"], "alerting": report["alerting_findings"],
                      "quiet": report.get("quiet_queries", {}), "to_diagnose": to_diagnose,
                      "billable_requests": report["accounting"]["billable_requests"]}, indent=1))
    _gh_output(anomaly=str(report["anomaly"]).lower(), needs_diagnosis=str(bool(to_diagnose)).lower())
    return 0


def _quiet_queries(report: dict) -> dict:
    """Read-only look at the loop's issues. Any failure falls back to diagnosing everything:
    skipping a diagnosis must never depend on a call that can silently fail."""
    repo, token = os.environ.get("GITHUB_REPOSITORY"), os.environ.get("GITHUB_TOKEN")
    if not repo or not token:
        return {}
    from .publish import list_loop_issues, quiet_queries
    try:
        return quiet_queries(report, list_loop_issues(repo, token))
    except Exception as exc:  # noqa: BLE001 — fail open, the alert path is unaffected
        print(f"Issue lookup failed, diagnosing every alerting query: {type(exc).__name__}")
        return {}


def cmd_diagnose(a) -> int:
    from .check import alerting_queries, focus
    from .diagnose import run_diagnosis, unavailable
    report = json.loads(Path(a.report).read_text())
    out: dict[str, dict] = {}
    spent = 0.0
    quiet = report.get("quiet_queries", {})
    for qid in alerting_queries(report):
        if qid in quiet:
            print(f"{qid}: skipped, issue #{quiet[qid]['issue']} {quiet[qid]['action']}")
            continue
        if _kill_switch("DIAGNOSIS_ENABLED"):
            diag = unavailable("DIAGNOSIS_ENABLED is not 'true' (LLM kill switch)")
        elif spent >= a.run_budget:
            diag = unavailable(f"run budget reached (${spent:.2f} >= ${a.run_budget:.2f})")
        else:
            diag = run_diagnosis(focus(report, qid), Path(a.workspace) / qid, model=a.model,
                                 budget_usd=min(a.budget, a.run_budget - spent), max_turns=a.max_turns,
                                 claude_bin=a.claude_bin, history_dir=Path(a.state) / "anomalies")
        spent += diag.get("cost_usd", 0.0)
        out[qid] = diag
        print(qid, json.dumps({k: diag.get(k) for k in ("status", "category", "confidence", "cost_usd", "reason")}))
    Path(a.out).write_text(json.dumps(out, indent=2, ensure_ascii=False))
    return 0  # a failed diagnosis must never hide the deterministic alert


def cmd_publish(a) -> int:
    from .publish import (append_cost, cost_row, has_error, open_or_update_issue, persist_state,
                          render_issue, run_url, step_summary)
    work = Path(a.work)
    report = json.loads((work / "report.json").read_text())
    diag_path = Path(a.diagnosis) if a.diagnosis else None
    diagnosis = json.loads(diag_path.read_text()) if diag_path and diag_path.exists() else None
    state = Path(a.state)
    update = report.get("mode", "live") == "live" or a.fixture_baseline
    report_path = persist_state(report, work, state, update_baseline=update)
    row = cost_row(report, diagnosis, a.price_per_search)
    append_cost(row, state)
    summary = step_summary(report, diagnosis, row)
    print(summary)
    if os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a") as fh:
            fh.write(summary)
    if not report["anomaly"]:
        return 0
    from .check import alerting_queries, focus
    rel = str(report_path.relative_to(state.parent)) if report_path else "?"
    for qid in alerting_queries(report):
        sub = focus(report, qid)
        title, body = render_issue(sub, (diagnosis or {}).get(qid), rel, run_url())
        if a.dry_run or not os.environ.get("GITHUB_TOKEN"):
            (work / f"issue-{qid}.md").write_text(f"# {title}\n\n{body}")
            print(f"[dry-run] issue written to {work / f'issue-{qid}.md'}")
            continue
        res = open_or_update_issue(os.environ["GITHUB_REPOSITORY"], os.environ["GITHUB_TOKEN"],
                                   title, body, sub["dedupe_key"], has_error=has_error(sub))
        print(f"{qid}: issue #{res['number']} {res['action']}")
    return 0


def main(argv=None) -> int:
    p = argparse.ArgumentParser(prog="loop")
    sub = p.add_subparsers(dest="cmd", required=True)

    c = sub.add_parser("check")
    c.add_argument("--out", default="work")
    c.add_argument("--fixtures", help="folder of JSON responses (offline mode)")
    c.add_argument("--state", default=str(STATE_DIR))
    c.set_defaults(fn=cmd_check)

    d = sub.add_parser("diagnose")
    d.add_argument("--report", default="work/report.json")
    d.add_argument("--out", default="work/diagnosis.json")
    d.add_argument("--workspace", default="diag_ws")
    d.add_argument("--state", default=str(STATE_DIR))
    d.add_argument("--model", default=os.environ.get("DIAGNOSIS_MODEL") or "claude-sonnet-5-5")
    d.add_argument("--budget", type=float, default=float(os.environ.get("DIAGNOSIS_BUDGET_USD") or 0.5))
    d.add_argument("--max-turns", type=int, default=8)
    d.add_argument("--run-budget", type=float, default=float(os.environ.get("RUN_BUDGET_USD") or 1.0),
                   help="total Claude spend cap for the whole run")
    d.add_argument("--claude-bin", default="claude")
    d.set_defaults(fn=cmd_diagnose)

    u = sub.add_parser("publish")
    u.add_argument("--work", default="work")
    u.add_argument("--diagnosis", default="work/diagnosis.json")
    u.add_argument("--state", default=str(STATE_DIR))
    u.add_argument("--price-per-search", type=float,
                   default=float(os.environ.get("SEARCHAPI_PRICE_PER_SEARCH") or 0.004))
    u.add_argument("--dry-run", action="store_true")
    u.add_argument("--fixture-baseline", action="store_true",
                   help="tests only: let a fixtures run update the baseline")
    u.set_defaults(fn=cmd_publish)

    a = p.parse_args(argv)
    return a.fn(a)


if __name__ == "__main__":
    sys.exit(main())
