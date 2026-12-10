"""Replay every human-labelled case through the current prompt + model.

Two numbers come out:
- diagnosis accuracy  = LLM category == human category (is the triage helpful?)
- checker precision   = share of cases NOT labelled `monitor_false_positive`
                        (is the deterministic detector paging for real problems?)

Usage: python -m evals.run_evals --model claude-sonnet-5-5 [--min-accuracy 0.7]
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
from pathlib import Path

from loop import ROOT
from loop.diagnose import run_diagnosis

CASES = ROOT / "evals" / "cases"


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--model", default=os.environ.get("DIAGNOSIS_MODEL") or "claude-sonnet-5-5")
    ap.add_argument("--budget", type=float, default=0.5)
    ap.add_argument("--claude-bin", default="claude")
    ap.add_argument("--min-accuracy", type=float, default=0.0)
    ap.add_argument("--cases", default=str(CASES))
    a = ap.parse_args(argv)

    cases = sorted(Path(a.cases).glob("*.json"))
    if not cases:
        print("Aucun cas d'eval.")
        return 0
    rows, cost = [], 0.0
    with tempfile.TemporaryDirectory() as tmp:
        for path in cases:
            case = json.loads(path.read_text())
            diag = run_diagnosis(case["report"], Path(tmp) / "ws", model=a.model,
                                 budget_usd=a.budget, claude_bin=a.claude_bin)
            got = diag.get("category") if diag["status"] == "ok" else f"<{diag['status']}>"
            cost += diag.get("cost_usd", 0.0)
            ok = got == case["expected_category"]
            rows.append((case["id"], case["expected_category"], got, ok, diag.get("cost_usd", 0.0)))

    n = len(rows)
    acc = sum(r[3] for r in rows) / n
    fp = sum(1 for r in rows if r[1] == "monitor_false_positive")
    lines = [f"## Evals — `{a.model}` — {n} cas",
             f"- Exactitude du diagnostic (LLM vs humain) : **{acc:.0%}**",
             f"- Précision du détecteur (alertes non jugées faux positifs) : **{(n - fp) / n:.0%}**",
             f"- Coût total : ${cost:.4f} (moyenne ${cost / n:.4f}/cas)", "",
             "| cas | attendu | obtenu | ok | $ |", "|---|---|---|---|---|"]
    lines += [f"| {i} | {e} | {g} | {'✅' if ok else '❌'} | {c:.4f} |" for i, e, g, ok, c in rows]
    out = "\n".join(lines) + "\n"
    print(out)
    if os.environ.get("GITHUB_STEP_SUMMARY"):
        Path(os.environ["GITHUB_STEP_SUMMARY"]).open("a").write(out)
    return 0 if acc >= a.min_accuracy else 1


if __name__ == "__main__":
    sys.exit(main())
