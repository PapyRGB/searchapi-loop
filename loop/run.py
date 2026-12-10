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
        print("Kill switch: LOOP_ENABLED != true -> rien n'est exécuté.")
        _gh_output(anomaly="false")
        return 0
    from .check import run_check
    report = run_check(Path(a.out), fixtures=Path(a.fixtures) if a.fixtures else None,
                       state_dir=Path(a.state))
    print(json.dumps({"anomaly": report["anomaly"], "alerting": report["alerting_findings"],
                      "billable_requests": report["accounting"]["billable_requests"]}, indent=1))
    _gh_output(anomaly=str(report["anomaly"]).lower())
    return 0


def cmd_diagnose(a) -> int:
    from .check import alerting_queries, focus
    from .diagnose import run_diagnosis, unavailable
    report = json.loads(Path(a.report).read_text())
    out: dict[str, dict] = {}
    spent = 0.0
    for qid in alerting_queries(report):
        if _kill_switch("DIAGNOSIS_ENABLED"):
            diag = unavailable("DIAGNOSIS_ENABLED != true (kill switch LLM)")
        elif spent >= a.run_budget:
            diag = unavailable(f"budget du run atteint (${spent:.2f} >= ${a.run_budget:.2f})")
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
    from .publish import (append_cost, cost_row, open_or_update_issue, persist_state,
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
            print(f"[dry-run] issue écrite dans {work / f'issue-{qid}.md'}")
            continue
        has_error = any(f["severity"] == "error" for q in sub["queries"] for f in q["findings"])
        res = open_or_update_issue(os.environ["GITHUB_REPOSITORY"], os.environ["GITHUB_TOKEN"],
                                   title, body, sub["dedupe_key"], has_error=has_error)
        print(f"{qid}: issue #{res['number']} {res['action']}")
    return 0


def main(argv=None) -> int:
    p = argparse.ArgumentParser(prog="loop")
    sub = p.add_subparsers(dest="cmd", required=True)

    c = sub.add_parser("check")
    c.add_argument("--out", default="work")
    c.add_argument("--fixtures", help="dossier de réponses JSON (mode hors-ligne)")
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
                   help="plafond Claude cumulé pour tout le run")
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
                   help="tests : laisser un run sur fixtures mettre à jour la baseline")
    u.set_defaults(fn=cmd_publish)

    a = p.parse_args(argv)
    return a.fn(a)


if __name__ == "__main__":
    sys.exit(main())
