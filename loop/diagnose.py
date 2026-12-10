"""Stage 2 — read-only diagnosis with Claude Code headless (`claude -p`).

Hardening, in order of importance:
1. Capability: only Read/Grep/Glob exist in the session (`--tools`), everything else
   is removed (`--disallowedTools`), `dontAsk` denies anything that would prompt,
   no network tool, no shell, no MCP, no slash commands/skills.
   Isolation from hooks/CLAUDE.md/settings: `--bare` in API-key mode; in subscription
   mode (`--bare` cannot read the OAuth token) an empty throwaway HOME and a workspace
   with no `.claude/` give the same result: there is nothing to load.
2. Secrets: the subprocess gets a minimal env (PATH, an empty HOME, and ONE Anthropic
   credential). No GitHub token, no SearchApi key. In CI this runs in a job with
   read-only permissions.
3. Blast radius: cwd is a throwaway workspace with copies of the report and checker code.
4. Output: schema-constrained (`--json-schema`), re-validated here, secrets redacted,
   then re-rendered (and neutralised) by issue.py. The model never writes to GitHub.
5. Cost: `--max-budget-usd` and `--max-turns`; spend read from `total_cost_usd`.
   With an API key it is billed; with a subscription token it is an API-equivalent
   figure (usage counts against the subscription limits, nothing is billed per call).

Auth: ANTHROPIC_API_KEY (Console credits) wins if both are set, as in Claude Code itself;
otherwise CLAUDE_CODE_OAUTH_TOKEN from `claude setup-token` (Pro/Max subscription).
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import time
from pathlib import Path

from jsonschema import Draft202012Validator

from . import ROOT, SCHEMAS_DIR
from .sanitize import redact_secrets, truncate

DIAG_SCHEMA = json.loads((SCHEMAS_DIR / "diagnosis.schema.json").read_text())
PROMPT = (ROOT / "prompts" / "diagnose.md").read_text()
DEFAULT_MODEL = "claude-sonnet-5-5"


def build_workspace(report: dict, ws: Path, history_dir: Path | None = None, max_history: int = 5) -> Path:
    if ws.exists():
        shutil.rmtree(ws)
    (ws / "checker").mkdir(parents=True)
    (ws / "history").mkdir()
    (ws / "report.json").write_text(json.dumps(report, indent=2, ensure_ascii=False))
    for name in ("validate.py", "snapshot.py", "engines.py", "provenance.py"):
        shutil.copy(ROOT / "loop" / name, ws / "checker" / name)
    for schema in SCHEMAS_DIR.glob("*.schema.json"):
        if schema.name != "diagnosis.schema.json":
            shutil.copy(schema, ws / "checker" / schema.name)
    if history_dir and history_dir.exists():
        past = sorted((p for p in history_dir.glob("*.json") if p.stem != report.get("run_id")), reverse=True)
        for p in past[:max_history]:
            shutil.copy(p, ws / "history" / p.name)
    return ws


def auth_mode(environ=os.environ) -> str | None:
    if environ.get("ANTHROPIC_API_KEY"):
        return "api_key"
    if environ.get("CLAUDE_CODE_OAUTH_TOKEN"):
        return "subscription"
    return None


def claude_command(claude_bin: str, model: str, budget_usd: float, max_turns: int,
                   mode: str = "api_key") -> list[str]:
    isolation = ["--bare"] if mode == "api_key" else []  # --bare ignores CLAUDE_CODE_OAUTH_TOKEN
    return [
        claude_bin, *isolation, "-p", PROMPT,
        "--model", model,
        "--output-format", "json",
        "--json-schema", json.dumps(DIAG_SCHEMA),
        "--tools", "Read,Grep,Glob",
        "--disallowedTools", "Bash,Edit,Write,NotebookEdit,WebFetch,WebSearch",
        "--permission-mode", "dontAsk",
        "--permission-prompts", "none",
        "--strict-mcp-config",
        "--disable-slash-commands",
        "--no-session-persistence",
        "--max-turns", str(max_turns),
        "--max-budget-usd", f"{budget_usd:.2f}",
    ]


def unavailable(reason: str, **extra) -> dict:
    return {"status": "unavailable", "reason": truncate(reason, 300), "cost_usd": extra.pop("cost_usd", 0.0), **extra}


def run_diagnosis(report: dict, ws: Path, *, model: str = DEFAULT_MODEL, budget_usd: float = 0.50,
                  max_turns: int = 8, timeout_s: int = 300, claude_bin: str = "claude",
                  history_dir: Path | None = None) -> dict:
    mode = auth_mode()
    if mode is None:
        return unavailable("no Anthropic credential (ANTHROPIC_API_KEY or CLAUDE_CODE_OAUTH_TOKEN)")
    build_workspace(report, ws, history_dir)
    if "/" in claude_bin:  # relative path must survive the cwd change
        claude_bin = str(Path(claude_bin).resolve())
    home = ws.parent / f"{ws.name}-home"  # empty HOME: no user settings, hooks or credentials to inherit
    if home.exists():
        shutil.rmtree(home)
    home.mkdir(parents=True)
    env = {"PATH": os.environ.get("PATH", ""), "HOME": str(home),
           "DISABLE_AUTOUPDATER": "1", "DISABLE_TELEMETRY": "1"}
    if mode == "api_key":
        env["ANTHROPIC_API_KEY"] = os.environ["ANTHROPIC_API_KEY"]
    else:
        env["CLAUDE_CODE_OAUTH_TOKEN"] = os.environ["CLAUDE_CODE_OAUTH_TOKEN"]
    t0 = time.monotonic()
    try:
        proc = subprocess.run(claude_command(claude_bin, model, budget_usd, max_turns, mode), cwd=ws, env=env,
                              capture_output=True, text=True, timeout=timeout_s, stdin=subprocess.DEVNULL)
    except FileNotFoundError:
        return unavailable(f"binary not found: {claude_bin}")
    except subprocess.TimeoutExpired:
        return unavailable(f"timed out after {timeout_s}s")
    elapsed = round(time.monotonic() - t0, 1)
    try:
        payload = json.loads(proc.stdout)
    except json.JSONDecodeError:
        return unavailable(f"non-JSON output (exit {proc.returncode}): {proc.stderr[-200:]}", elapsed_s=elapsed)

    meta = {"model": model, "billing": mode, "cost_usd": float(payload.get("total_cost_usd") or 0.0),
            "num_turns": payload.get("num_turns"), "elapsed_s": elapsed,
            "permission_denials": len(payload.get("permission_denials") or [])}
    if payload.get("is_error") or "structured_output" not in payload:
        return unavailable(f"run failed: {str(payload.get('result', ''))[:200]}", **meta)

    diag = payload["structured_output"]
    errors = list(Draft202012Validator(DIAG_SCHEMA).iter_errors(diag))
    if errors:
        return unavailable(f"output does not match schema: {errors[0].message[:150]}", **meta)
    diag = _scrub(diag)
    return {"status": "ok", **diag, **meta}


def _scrub(obj):
    if isinstance(obj, str):
        return redact_secrets(obj)
    if isinstance(obj, list):
        return [_scrub(x) for x in obj]
    if isinstance(obj, dict):
        return {k: _scrub(v) for k, v in obj.items()}
    return obj
