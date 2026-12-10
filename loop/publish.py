"""Stage 3 — persist state, log cost, open/update the GitHub issue.

Runs in its own CI job: it holds the GitHub token but never runs the model and
never sees the SearchApi key. Everything rendered into the issue goes through
sanitize.for_markdown, including the model's text.
"""
from __future__ import annotations

import json
import os
import shutil
from datetime import datetime, timezone
from pathlib import Path

import requests

from . import STATE_DIR
from .sanitize import for_markdown

LABEL = "loop-anomaly"
API = "https://api.github.com"


# ---------- costs ----------
def cost_row(report: dict, diagnosis: dict | None, price_per_search: float) -> dict:
    live = report.get("mode", "live") == "live"
    sa = report["accounting"]["billable_requests"] * price_per_search if live else 0.0
    diags = list((diagnosis or {}).values())
    # API key -> real spend. Subscription token -> API-equivalent only (nothing billed per call).
    cl = sum(float(d.get("cost_usd") or 0.0) for d in diags if d.get("billing", "api_key") == "api_key")
    eq = sum(float(d.get("cost_usd") or 0.0) for d in diags if d.get("billing") == "subscription")
    return {
        "date": report["generated_at"][:10],
        "mode": report.get("mode", "live"),
        "run_id": report["run_id"],
        "anomaly": report["anomaly"],
        "searchapi_billable_requests": report["accounting"]["billable_requests"],
        "searchapi_failed_attempts": report["accounting"]["failed_attempts"],
        "searchapi_usd": round(sa, 4),
        "searchapi_html_fetches": report["accounting"].get("html_fetches", 0),
        "searchapi_remaining_searches": (report.get("credits") or {}).get("remaining_searches"),
        "skipped": report.get("skipped"),
        "claude_calls": sum(1 for d in diags if d.get("num_turns")),
        "claude_model": next((d.get("model") for d in diags if d.get("model")), None),
        "claude_usd": round(cl, 4),
        "claude_subscription_equiv_usd": round(eq, 4),
        "claude_billing": next((d.get("billing") for d in diags if d.get("billing")), None),
        "total_usd": round(sa + cl, 4),
    }


def append_cost(row: dict, state_dir: Path = STATE_DIR) -> None:
    with (state_dir / "costs.jsonl").open("a") as fh:
        fh.write(json.dumps(row) + "\n")


def step_summary(report: dict, diagnosis: dict | None, row: dict) -> str:
    lines = [f"## SearchApi loop — run {report['run_id']}",
             f"- Anomaly: **{'yes' if report['anomaly'] else 'no'}**",
             f"- Cost: SearchApi ${row['searchapi_usd']} ({row['searchapi_billable_requests']} req.) "
             f"+ Claude ${row['claude_usd']} = **${row['total_usd']}**"
             + (f" (+ ${row['claude_subscription_equiv_usd']} API-equivalent, drawn from the subscription)"
                if row.get("claude_subscription_equiv_usd") else "")]
    c = report.get("credits") or {}
    if report.get("skipped") == "credits_low":
        lines.append(f"- **Skipped: {c.get('remaining_searches')} SearchApi searches left, below the floor of "
                     f"{c.get('floor')}. No search was made.**")
    elif c.get("remaining_searches") is not None:
        lines.append(f"- SearchApi balance before the run: {c['remaining_searches']} searches")
    for qid, d in (diagnosis or {}).items():
        lines.append(f"- Diagnosis `{qid}`: {d.get('status')} / {d.get('category', '-')}")
    for f in report["alerting_findings"]:
        lines.append(f"  - `{f}`")
    return "\n".join(lines) + "\n"


# ---------- state ----------
def persist_state(report: dict, work: Path, state_dir: Path = STATE_DIR,
                  update_baseline: bool = True) -> Path | None:
    """Fixture (demo) runs must never overwrite the live baseline; they still record the anomaly."""
    snaps = work / "snapshots"
    (state_dir / "snapshots").mkdir(parents=True, exist_ok=True)
    if snaps.exists() and update_baseline:
        for p in snaps.glob("*.json"):
            shutil.copy(p, state_dir / "snapshots" / p.name)
    if not report["anomaly"]:
        return None
    anom_dir = state_dir / "anomalies"
    anom_dir.mkdir(parents=True, exist_ok=True)
    path = anom_dir / f"{report['generated_at'][:10]}-{report['run_id']}.json"
    path.write_text(json.dumps(report, indent=2, ensure_ascii=False))
    return path


# ---------- issue ----------
def render_issue(report: dict, diagnosis: dict | None, report_path: str, run_url: str) -> tuple[str, str]:
    qid = report["focus_query"]
    codes = ", ".join(sorted({f.split(":")[1] for f in report["alerting_findings"]}))
    demo = "[fixtures demo] " if report.get("mode") == "fixtures" else ""
    title = f"{demo}[loop] {qid}: {codes}"
    out = [
        f"**Run:** {run_url}  ",
        f"**Report:** `{report_path}`  ",
        f"**Dedupe key:** `{report['dedupe_key']}`  ",
        f"**Other queries alerting today:** {', '.join(report['other_queries_alerting_today']) or 'none'}",
        "",
        "### Deterministic findings (source of truth)",
        "| query | code | severity | message |",
        "|---|---|---|---|",
    ]
    for q in report["queries"]:
        for f in q["findings"]:
            if f["severity"] in ("error", "warn"):
                out.append(f"| `{q['query_id']}` | `{f['code']}` | {f['severity']} | {for_markdown(f['message'], 160)} |")
    out += _provenance_lines(report)
    out += ["", "<details><summary>Finding details (JSON)</summary>", "", "```json"]
    lines = [json.dumps(f, ensure_ascii=False) for q in report["queries"] for f in q["findings"]]
    out += ["\n".join(lines)[:6000].replace("```", "'''"), "```", "</details>", ""]

    out.append("### Proposed diagnosis (LLM, unverified)")
    predicted = "none"
    if diagnosis and diagnosis.get("status") == "ok":
        predicted = diagnosis["category"]
        out += [f"- **Category:** `{predicted}` ({diagnosis['confidence']} confidence)",
                f"- **Summary:** {for_markdown(diagnosis['summary'])}",
                f"- **Next check:** {for_markdown(diagnosis['next_step'], 400)}",
                "- **Evidence:**"]
        out += [f"  - {for_markdown(e, 300)}" for e in diagnosis.get("evidence", [])]
        if diagnosis.get("suspected_injection"):
            out.append("- ⚠️ The model reports a prompt-injection attempt in the scraped data.")
        basis = "API-equivalent (subscription)" if diagnosis.get("billing") == "subscription" else "billed"
        out.append(f"\n_Model `{diagnosis.get('model')}` · cost ${diagnosis.get('cost_usd', 0):.4f} {basis} · "
                   f"{diagnosis.get('num_turns')} turns_")
    else:
        reason = (diagnosis or {}).get("reason", "disabled")
        out.append(f"_Unavailable: {for_markdown(reason, 200)}. The findings above still stand._")

    out += ["", "### Feedback loop",
            "Once triaged, add **one** `verdict:<category>` label with the actual cause "
            "(`api_contract_change`, `parsing_regression`, `empty_or_degraded_results`, `transport_error`, "
            "`monitor_false_positive`, `unknown`). This opens a PR that adds the case to the evals. "
            "Closing the issue with a verdict acknowledges it: the same signature will not be reported again.",
            "", f"<!-- loop-report: {report_path} -->",
            f"<!-- loop-query: {qid} -->",
            f"<!-- loop-predicted: {predicted} -->",
            f"<!-- loop-dedupe: {report['dedupe_key']} -->"]
    return title, "\n".join(out)


def _provenance_lines(report: dict) -> list[str]:
    """Deterministic answer to "parser or engine page?", shown before the LLM's hypothesis."""
    out = []
    for q in report["queries"]:
        for f in q["findings"]:
            if f["code"] != "LINK_PROVENANCE":
                continue
            d = f.get("details") or {}
            out += ["", "### Link provenance (source HTML, deterministic)",
                    f"- {for_markdown(f['message'], 200)}"]
            if d.get("html_url"):
                out.append(f"- Source HTML: {for_markdown(d['html_url'], 200)}")
            for s in (d.get("sample") or [])[:5]:
                out.append(f"  - position {s.get('position')}: `{s.get('origin')}`"
                           + (f" via `{for_markdown(s['matched_by'], 80)}`" if s.get("matched_by") else ""))
    return out


def _gh(method: str, path: str, token: str, **kw):
    r = requests.request(method, f"{API}{path}", timeout=30, headers={
        "Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28"}, **kw)
    r.raise_for_status()
    return r.json() if r.content else None


def decide(issues: list[dict], dedupe_key: str, has_error: bool) -> tuple[str, int | None]:
    """What to do with a failure signature, given the loop's existing issues.

    - open issue, same signature  -> comment only if an error persists (a known warn stays quiet)
    - closed issue carrying a `verdict:*` label -> acknowledged by a human: stay quiet
    - otherwise                    -> open a new issue
    """
    marker = f"<!-- loop-dedupe: {dedupe_key} -->"
    ours = [i for i in issues if marker in (i.get("body") or "")
            and (i.get("user") or {}).get("login") == "github-actions[bot]"]
    for i in ours:
        if i.get("state") == "open":
            return ("comment" if has_error else "skip_known"), i["number"]
    for i in ours:
        if any(lbl.get("name", "").startswith("verdict:") for lbl in i.get("labels") or []):
            return "skip_acknowledged", i["number"]
    return "create", None


QUIET = ("skip_known", "skip_acknowledged")  # publish would post nothing: a diagnosis would be wasted


def has_error(sub: dict) -> bool:
    return any(f["severity"] == "error" for q in sub["queries"] for f in q["findings"])


def list_loop_issues(repo: str, token: str) -> list[dict]:
    # List endpoint rather than /search: no indexing lag, and we only trust issues we labelled.
    return _gh("GET", f"/repos/{repo}/issues", token,
               params={"labels": LABEL, "state": "all", "per_page": 100}) or []


def quiet_queries(report: dict, issues: list[dict]) -> dict[str, dict]:
    """Alerting queries whose issue publish will leave alone: same signature acknowledged by a
    verdict, or still open with only warnings. Same rule as `decide`, applied before the LLM runs."""
    from .check import alerting_queries, focus
    out = {}
    for qid in alerting_queries(report):
        sub = focus(report, qid)
        action, num = decide(issues, sub["dedupe_key"], has_error(sub))
        if action in QUIET:
            out[qid] = {"action": action, "issue": num, "dedupe_key": sub["dedupe_key"]}
    return out


def open_or_update_issue(repo: str, token: str, title: str, body: str, dedupe_key: str,
                         has_error: bool = True) -> dict:
    """One issue per distinct failure signature; repeats never pile up as new issues."""
    action, num = decide(list_loop_issues(repo, token), dedupe_key, has_error)
    if action == "comment":
        _gh("POST", f"/repos/{repo}/issues/{num}/comments", token,
            json={"body": f"Still present in the {datetime.now(timezone.utc):%Y-%m-%d} run.\n\n" + body})
        return {"action": "commented", "number": num}
    if action != "create":
        return {"action": action, "number": num}
    created = _gh("POST", f"/repos/{repo}/issues", token, json={"title": title, "body": body, "labels": [LABEL]})
    return {"action": "created", "number": created["number"]}


def run_url() -> str:
    s, r, i = (os.environ.get(k, "") for k in ("GITHUB_SERVER_URL", "GITHUB_REPOSITORY", "GITHUB_RUN_ID"))
    return f"{s}/{r}/actions/runs/{i}" if s and r and i else "(local)"
