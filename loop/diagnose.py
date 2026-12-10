"""Stage 2 — read-only diagnosis with Claude Code headless (`claude -p`).

Hardening, in order of importance:
1. Capability: only Read/Grep/Glob exist in the session (`--tools`), everything else
   is removed (`--disallowedTools`), `dontAsk` denies anything that would prompt,
   `--bare` ignores any hooks/MCP/CLAUDE.md, no network tool, no shell.
2. Secrets: the subprocess gets a minimal env (PATH, HOME, ANTHROPIC_API_KEY). No
   GitHub token, no SearchApi key. In CI this runs in a job with read-only permissions.
3. Blast radius: cwd is a throwaway workspace with copies of the report and checker code.
4. Output: schema-constrained (`--json-schema`), re-validated here, secrets redacted,
   then re-rendered (and neutralised) by issue.py. The model never writes to GitHub.
5. Cost: `--max-budget-usd` and `--max-turns`; actual spend read from `total_cost_usd`.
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
    for name in ("validate.py", "snapshot.py", "engines.py"):
        shutil.copy(ROOT / "loop" / name, ws / "checker" / name)
    for schema in SCHEMAS_DIR.glob("*.schema.json"):
        if schema.name != "diagnosis.schema.json":
            shutil.copy(schema, ws / "checker" / schema.name)
    if history_dir and history_dir.exists():
        past = sorted((p for p in history_dir.glob("*.json") if p.stem != report.get("run_id")), reverse=True)
        for p in past[:max_history]:
            shutil.copy(p, ws / "history" / p.name)
    return ws


def claude_command(claude_bin: str, model: str, budget_usd: float, max_turns: int) -> list[str]:
    return [
        claude_bin, "--bare", "-p", PROMPT,
        "--model", model,
        "--output-format", "json",
        "--json-schema", json.dumps(DIAG_SCHEMA),
        "--tools", "Read,Grep,Glob",
        "--disallowedTools", "Bash,Edit,Write,NotebookEdit,WebFetch,WebSearch",
        "--permission-mode", "dontAsk",
        "--permission-prompts", "none",
        "--strict-mcp-config",
        "--max-turns", str(max_turns),
        "--max-budget-usd", f"{budget_usd:.2f}",
    ]


def unavailable(reason: str, **extra) -> dict:
    return {"status": "unavailable", "reason": truncate(reason, 300), "cost_usd": extra.pop("cost_usd", 0.0), **extra}


def run_diagnosis(report: dict, ws: Path, *, model: str = DEFAULT_MODEL, budget_usd: float = 0.50,
                  max_turns: int = 8, timeout_s: int = 300, claude_bin: str = "claude",
                  history_dir: Path | None = None) -> dict:
    build_workspace(report, ws, history_dir)
    if "/" in claude_bin:  # relative path must survive the cwd change
        claude_bin = str(Path(claude_bin).resolve())
    env = {"PATH": os.environ.get("PATH", ""), "HOME": os.environ.get("HOME", str(ws)),
           "ANTHROPIC_API_KEY": os.environ.get("ANTHROPIC_API_KEY", ""),
           "DISABLE_AUTOUPDATER": "1", "DISABLE_TELEMETRY": "1"}
    t0 = time.monotonic()
    try:
        proc = subprocess.run(claude_command(claude_bin, model, budget_usd, max_turns), cwd=ws, env=env,
                              capture_output=True, text=True, timeout=timeout_s, stdin=subprocess.DEVNULL)
    except FileNotFoundError:
        return unavailable(f"binaire introuvable: {claude_bin}")
    except subprocess.TimeoutExpired:
        return unavailable(f"timeout après {timeout_s}s")
    elapsed = round(time.monotonic() - t0, 1)
    try:
        payload = json.loads(proc.stdout)
    except json.JSONDecodeError:
        return unavailable(f"sortie non-JSON (exit {proc.returncode}): {proc.stderr[-200:]}", elapsed_s=elapsed)

    meta = {"model": model, "cost_usd": float(payload.get("total_cost_usd") or 0.0),
            "num_turns": payload.get("num_turns"), "elapsed_s": elapsed,
            "permission_denials": len(payload.get("permission_denials") or [])}
    if payload.get("is_error") or "structured_output" not in payload:
        return unavailable(f"run en erreur: {str(payload.get('result', ''))[:200]}", **meta)

    diag = payload["structured_output"]
    errors = list(Draft202012Validator(DIAG_SCHEMA).iter_errors(diag))
    if errors:
        return unavailable(f"sortie hors schéma: {errors[0].message[:150]}", **meta)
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
