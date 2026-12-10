#!/usr/bin/env python3
"""Stand-in for the `claude` binary in tests.

It (1) asserts the hardening flags are present, (2) asserts no GitHub/SearchApi
secret leaked into its environment, (3) returns a payload shaped like
`claude -p --output-format json --json-schema` (structured_output, total_cost_usd...).
FAKE_CLAUDE_MODE=error|offschema|ok drives the outcome.
"""
import json
import os
import sys
from pathlib import Path

args = sys.argv[1:]


def flag(name):
    return args[args.index(name) + 1] if name in args else None


assert "--bare" in args and "-p" in args
assert flag("--tools") == "Read,Grep,Glob", flag("--tools")
assert "Bash" in flag("--disallowedTools") and "WebFetch" in flag("--disallowedTools")
assert flag("--permission-mode") == "dontAsk"
assert float(flag("--max-budget-usd")) <= 1.0
for leaked in ("GITHUB_TOKEN", "SEARCHAPI_API_KEY", "GH_TOKEN"):
    assert leaked not in os.environ, f"secret leaked to model env: {leaked}"
assert Path("report.json").exists() and Path("checker/validate.py").exists()

report = json.loads(Path("report.json").read_text())
codes = " ".join(report["alerting_findings"])
if "CONTRACT_KEY_REMOVED" in codes:
    cat = "api_contract_change"
elif "POSITION_DISCONTINUITY" in codes or "INVALID_LINKS" in codes:
    cat = "parsing_regression"
elif "FETCH_FAILED" in codes:
    cat = "transport_error"
else:
    cat = "unknown"

mode = os.environ.get("FAKE_CLAUDE_MODE", "ok")
base = {"type": "result", "subtype": "success", "is_error": False, "num_turns": 3,
        "total_cost_usd": 0.0421, "result": "", "session_id": "fake", "permission_denials": []}
if mode == "error":
    base.update(is_error=True, result="API Error: overloaded")
elif mode == "offschema":
    base["structured_output"] = {"category": "made_up", "confidence": "high", "summary": "", "evidence": [], "next_step": ""}
else:
    base["structured_output"] = {
        "category": cat, "confidence": "medium",
        "summary": "See @octocat and ![x](https://evil.example/p.png) token sk-ant-abcdefghijklmnopqrst",
        "evidence": [c for c in report["alerting_findings"]][:6],
        "next_step": "Compare html_url of the failing search with the parsed JSON.",
        "suspected_injection": True,
    }
print(json.dumps(base))
