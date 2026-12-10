"""Deterministic checks on ONE response: JSON Schema + invariants.

No LLM here. "How do I know it's wrong" is answered by this file and compare.py.
"""
from __future__ import annotations

import json
from functools import lru_cache
import re
from urllib.parse import quote, urlparse

from jsonschema import Draft202012Validator

from . import SCHEMAS_DIR
from .engines import EngineProfile
from .findings import Finding
from .sanitize import looks_like_injection, truncate


@lru_cache(maxsize=None)
def _validator(engine: str) -> Draft202012Validator:
    schema = json.loads((SCHEMAS_DIR / f"{engine}.schema.json").read_text())
    return Draft202012Validator(schema)


def check_transport(query_id: str, http_status, error) -> list[Finding]:
    if http_status == 200 and not error:
        return []
    return [Finding(query_id, "FETCH_FAILED", "error",
                    f"Request failed (HTTP {http_status})", {"error": truncate(error or "", 300)})]


def check_schema(query_id: str, engine: str, body: dict) -> list[Finding]:
    errors = sorted(_validator(engine).iter_errors(body), key=lambda e: list(e.absolute_path))
    if not errors:
        return []
    sample = [{"path": "/".join(map(str, e.absolute_path)) or "<root>",
               "rule": e.validator, "msg": truncate(e.message, 160)} for e in errors[:8]]
    return [Finding(query_id, "SCHEMA_VIOLATION", "error",
                    f"{len(errors)} {engine} schema violation(s)", {"count": len(errors), "sample": sample})]


def check_status(query_id: str, body: dict) -> list[Finding]:
    status = (body.get("search_metadata") or {}).get("status")
    if status in (None, "Success"):
        return []  # absence already reported by the schema
    return [Finding(query_id, "STATUS_NOT_SUCCESS", "error",
                    f"search_metadata.status is {truncate(str(status), 40)!r}")]


def check_results(query_id: str, profile: EngineProfile, body: dict) -> list[Finding]:
    items = body.get(profile.results_key)
    if not isinstance(items, list):
        return []  # schema already flagged it
    out: list[Finding] = []
    n = len(items)
    if n == 0:
        return [Finding(query_id, "EMPTY_RESULTS", "error", f"`{profile.results_key}` is empty")]
    if n < profile.min_results:
        out.append(Finding(query_id, "LOW_RESULT_COUNT", "warn",
                           f"{n} results, below expected minimum {profile.min_results}", {"count": n}))

    # Positions must be exactly 1..n, in order (no gap, no duplicate, no reordering).
    positions = [it.get("position") for it in items if isinstance(it, dict)]
    expected = list(range(1, n + 1))
    if profile.position_scope == "page":
        out += _check_page_positions(query_id, profile, body, positions)
    elif positions != expected:
        ints = [p for p in positions if isinstance(p, int)]
        missing = sorted(set(expected) - set(ints))
        dupes = sorted({p for p in ints if ints.count(p) > 1})
        out.append(Finding(query_id, "POSITION_DISCONTINUITY", "error",
                           "Positions are not continuous (expected 1..n in order)",
                           {"positions": positions[:30], "missing": missing[:10], "duplicates": dupes[:10],
                            "first": positions[0] if positions else None}))

    # Links: syntactically valid absolute http(s) URL, expected host when the engine implies one.
    # No live HTTP check on purpose: target sites rate-limit CI IPs -> flaky alerts.
    # Two levels: a broken link (no scheme/host, wrong domain) is an error; a link that is
    # structurally fine but carries raw spaces / non-ASCII instead of %-encoding is a warn:
    # browsers repair it, strict URL parsers (e.g. java.net.URI) reject it.
    broken, unencoded = [], []
    for it in items:
        if not isinstance(it, dict):
            continue
        link = it.get("link")
        level, reason = _link_problem(link, profile.link_hosts)
        if level is None:
            continue
        entry = {"position": it.get("position"), "reason": reason, "link": truncate(str(link), 120)}
        if "is_sponsored" in it:
            entry["is_sponsored"] = bool(it["is_sponsored"])
        (broken if level == "broken" else unencoded).append(entry)
    if broken:
        out.append(Finding(query_id, "INVALID_LINKS", "error",
                           f"{len(broken)}/{n} broken links", {"count": len(broken), "sample": broken[:5]}))
    if unencoded:
        out.append(Finding(query_id, "LINK_NOT_PERCENT_ENCODED", "warn",
                           f"{len(unencoded)}/{n} links with unencoded characters (spaces, non-ASCII)",
                           {"count": len(unencoded), "sample": unencoded[:5]}))

    # Required fields non-empty (the schema checks presence; this catches "" / null).
    empty = {}
    for f in profile.required_fields:
        k = sum(1 for it in items if isinstance(it, dict) and it.get(f) in ("", None))
        if k:
            empty[f] = k
    if empty:
        out.append(Finding(query_id, "EMPTY_REQUIRED_FIELDS", "error",
                           "Required fields are empty", {"empty_counts": empty}))

    # Tripwire on attacker-controlled text. Info only: a weird title is not an API bug.
    flagged = [it.get("position") for it in items if isinstance(it, dict)
               and any(looks_like_injection(str(it.get(k, ""))) for k in ("title", "snippet", "description"))]
    if flagged:
        out.append(Finding(query_id, "SUSPICIOUS_SCRAPED_TEXT", "info",
                           "Scraped text that looks like a prompt injection", {"positions": flagged[:10]}))
    return out


def _check_page_positions(query_id: str, profile: EngineProfile, body: dict, positions: list) -> list[Finding]:
    """Page-wide numbering: the union of every positioned block must be 1..N, and the
    results block itself must be strictly increasing."""
    blocks = {k: [it.get("position") for it in v if isinstance(it, dict)]
              for k, v in body.items()
              if isinstance(v, list) and v and isinstance(v[0], dict) and "position" in v[0]}
    union = [p for ps in blocks.values() for p in ps]
    ints = [p for p in union if isinstance(p, int)]
    expected = set(range(1, len(union) + 1))
    increasing = all(isinstance(a, int) and isinstance(b, int) and a < b for a, b in zip(positions, positions[1:]))
    if len(ints) == len(union) and set(ints) == expected and len(set(ints)) == len(ints) and increasing:
        return []
    return [Finding(query_id, "POSITION_DISCONTINUITY", "error",
                    "Page-wide positions are not continuous (expected 1..N across all blocks)",
                    {"scope": "page", "blocks": {k: v[:30] for k, v in blocks.items()},
                     "missing": sorted(expected - set(ints))[:10],
                     "duplicates": sorted({p for p in ints if ints.count(p) > 1})[:10],
                     "results_increasing": increasing})]


_URL_SAFE = ":/?#[]@!$&'()*+,;=%~-._"
_HOST_RE = re.compile(r"^[a-z0-9.-]+$")


def _link_problem(link, hosts: tuple) -> tuple[str | None, str | None]:
    """(None, None) if fine, ("broken", reason) or ("unencoded", reason)."""
    if not isinstance(link, str) or not link:
        return "broken", "missing"
    encoded = quote(link, safe=_URL_SAFE)  # what a strict client would need
    try:
        u = urlparse(encoded)
    except ValueError:
        return "broken", "unparseable"
    if u.scheme not in ("http", "https"):
        return "broken", f"scheme:{u.scheme or 'none'}"
    host = (u.hostname or "").lower()
    if not host or "." not in host or not _HOST_RE.match(host):
        return "broken", "bad-host"
    if hosts and not any(host == h or host.endswith("." + h) for h in hosts):
        return "broken", "unexpected-host"
    if encoded != link:
        kinds = []
        if any(c.isspace() for c in link):
            kinds.append("whitespace")
        if any(ord(c) > 127 for c in link):
            kinds.append("non-ascii")
        return "unencoded", "+".join(kinds) or "unencoded"
    return None, None


def validate_response(query: dict, profile: EngineProfile, http_status, body, error) -> list[Finding]:
    qid = query["id"]
    findings = check_transport(qid, http_status, error)
    if findings or not isinstance(body, dict):
        return findings
    findings += check_schema(qid, profile.name, body)
    findings += check_status(qid, body)
    findings += check_results(qid, profile, body)
    return findings
