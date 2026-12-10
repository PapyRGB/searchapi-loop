"""Fingerprint a response (structure, not content) and diff it against yesterday.

Why structure and not content: SERPs legitimately reshuffle every day. Diffing
titles/ranks would page someone daily for nothing. What should NOT change
silently is the *shape* a client depends on: keys, field coverage, counts.
Content churn is recorded as info so a human can still see it.
"""
from __future__ import annotations

from collections import Counter
from datetime import datetime, timezone
from urllib.parse import urlparse

from .engines import EngineProfile
from .findings import Finding

COVERAGE_WAS = 0.9      # a field present on >=90% of items yesterday...
COVERAGE_NOW = 0.5      # ...and on <50% today = drift
COUNT_DROP_RATIO = 0.5  # today's count < 50% of yesterday's = drift
CHURN_INFO = 0.1        # id overlap (Jaccard) below this = noteworthy (info only)


def fingerprint(query: dict, profile: EngineProfile, http_status, body) -> dict:
    body = body if isinstance(body, dict) else {}
    items = body.get(profile.results_key)
    items = [it for it in items if isinstance(it, dict)] if isinstance(items, list) else []
    n = len(items)
    key_counts = Counter(k for it in items for k, v in it.items() if v not in (None, ""))
    ids = [str(it.get(profile.id_field)) for it in items if it.get(profile.id_field)]
    hosts = sorted({(urlparse(it["link"]).hostname or "") for it in items
                    if isinstance(it.get("link"), str)} - {""})
    return {
        "query_id": query["id"],
        "engine": query["engine"],
        "captured_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "http_status": http_status,
        "status": (body.get("search_metadata") or {}).get("status"),
        "top_level_keys": sorted(body.keys()),
        "result_count": n,
        "positions": [it.get("position") for it in items],
        "item_key_coverage": {k: round(c / n, 3) for k, c in sorted(key_counts.items())} if n else {},
        "ids": ids[:50],
        "hosts": hosts[:50],
    }


def compare(prev: dict | None, cur: dict, profile: EngineProfile) -> list[Finding]:
    qid = cur["query_id"]
    if not prev:
        return [Finding(qid, "NO_BASELINE", "info", "Pas de snapshot précédent : baseline créée")]
    if cur["http_status"] != 200:
        return []  # transport failure already reported; nothing to diff
    out: list[Finding] = []

    lost = sorted(set(prev["top_level_keys"]) - set(cur["top_level_keys"]))
    contract_lost = [k for k in lost if k in profile.contract_keys or k == profile.results_key]
    if contract_lost:
        out.append(Finding(qid, "CONTRACT_KEY_REMOVED", "error",
                           "Clé(s) de premier niveau du contrat disparue(s)", {"keys": contract_lost,
                            "new_keys": sorted(set(cur["top_level_keys"]) - set(prev["top_level_keys"]))}))
        if profile.results_key in contract_lost:
            return out  # coverage/count drops would only be consequences of the same root cause
    feature_lost = [k for k in lost if k not in contract_lost]
    if feature_lost:  # SERP features (knowledge_graph, ads...) come and go
        out.append(Finding(qid, "SERP_FEATURE_CHANGED", "info", "Blocs SERP absents aujourd'hui",
                           {"removed": feature_lost[:10]}))

    pc, cc = prev.get("item_key_coverage", {}), cur.get("item_key_coverage", {})
    dropped = {k: {"before": v, "now": cc.get(k, 0.0)} for k, v in pc.items()
               if v >= COVERAGE_WAS and cc.get(k, 0.0) < COVERAGE_NOW}
    if dropped:
        sev = "error" if any(k in profile.required_fields for k in dropped) else "warn"
        out.append(Finding(qid, "FIELD_COVERAGE_DROP", sev,
                           "Champ(s) qui disparaissent des résultats", {"fields": dropped}))
    added = sorted(k for k, v in cc.items() if v >= COVERAGE_WAS and pc.get(k, 0.0) < COVERAGE_NOW)
    if added:
        out.append(Finding(qid, "FIELD_ADDED", "info", "Nouveau(x) champ(s) systématique(s)", {"fields": added}))

    if prev["result_count"] and cur["result_count"] < prev["result_count"] * COUNT_DROP_RATIO:
        out.append(Finding(qid, "RESULT_COUNT_DROP", "warn", "Chute du nombre de résultats",
                           {"before": prev["result_count"], "now": cur["result_count"]}))

    a, b = set(prev.get("ids", [])), set(cur.get("ids", []))
    if a and b:
        jacc = len(a & b) / len(a | b)
        if jacc < CHURN_INFO:
            out.append(Finding(qid, "CONTENT_CHURN", "info", "Résultats presque entièrement renouvelés",
                               {"jaccard": round(jacc, 3)}))
    return out
