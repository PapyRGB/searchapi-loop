"""Turn a human verdict on a loop issue into an eval case.

Triggered by the `issues: labeled` event when someone with triage rights adds
`verdict:<category>`. Only issues opened by the bot and reports under
state/anomalies/ are accepted, so an outsider cannot inject a case.

Usage (CI):  python -m evals.capture_case "$GITHUB_EVENT_PATH"
"""
from __future__ import annotations

import json
import re
import sys
from datetime import datetime
from pathlib import Path

from loop import ROOT
from loop.check import focus
from loop.diagnose import DIAG_SCHEMA

CATEGORIES = set(DIAG_SCHEMA["properties"]["category"]["enum"])
CASES = ROOT / "evals" / "cases"
REPORT_RE = re.compile(r"<!-- loop-report: (state/anomalies/[\w.\-]+\.json) -->")
PRED_RE = re.compile(r"<!-- loop-predicted: ([a-z_]+) -->")
QUERY_RE = re.compile(r"<!-- loop-query: ([\w\-]+) -->")


def _ts(s: str) -> datetime:
    return datetime.fromisoformat(s.replace("Z", "+00:00"))


def capture(event: dict, root: Path = ROOT) -> Path:
    issue, label = event["issue"], event["label"]["name"]
    if not label.startswith("verdict:"):
        raise SystemExit(f"label ignored: {label}")
    expected = label.split(":", 1)[1]
    if expected not in CATEGORIES:
        raise SystemExit(f"unknown category: {expected!r} (expected one of {sorted(CATEGORIES)})")
    if (issue.get("user") or {}).get("login") != "github-actions[bot]":
        raise SystemExit("issue was not opened by the loop: refusing")
    body = issue.get("body") or ""
    m = REPORT_RE.search(body)
    if not m:
        raise SystemExit("loop-report marker missing")
    report_path = (root / m.group(1)).resolve()
    if (root / "state" / "anomalies").resolve() not in report_path.parents or not report_path.exists():
        raise SystemExit(f"report not found or outside state/anomalies: {m.group(1)}")
    pm, qm = PRED_RE.search(body), QUERY_RE.search(body)
    if not qm:
        raise SystemExit("loop-query marker missing")
    full = json.loads(report_path.read_text())
    case = {
        "id": f"issue-{issue['number']}",
        "query_id": qm.group(1),
        "source": issue.get("html_url"),
        "expected_category": expected,
        "predicted_category_at_runtime": pm.group(1) if pm else None,
        "labeled_by": (event.get("sender") or {}).get("login"),
        # Measured, not asserted: how long a human took to reach a verdict.
        "hours_to_verdict": round((_ts(event.get("issue", {}).get("updated_at") or issue["created_at"])
                                   - _ts(issue["created_at"])).total_seconds() / 3600, 2),
        "report": focus(full, qm.group(1)),
    }
    out_dir = root / "evals" / "cases"
    out_dir.mkdir(parents=True, exist_ok=True)
    out = out_dir / f"{case['id']}.json"
    out.write_text(json.dumps(case, indent=2, ensure_ascii=False))
    return out


if __name__ == "__main__":
    path = capture(json.loads(Path(sys.argv[1]).read_text()))
    print(path.relative_to(ROOT))
