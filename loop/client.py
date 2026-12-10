"""Thin SearchApi client with bounded retries and request accounting.

SearchApi bills only successful (HTTP 200) searches, so we count those
separately from failed attempts for the cost log.
"""
from __future__ import annotations

import json
import time
from dataclasses import dataclass, field
from pathlib import Path

import requests

ENDPOINT = "https://www.searchapi.io/api/v1/search"
ME_ENDPOINT = "https://www.searchapi.io/api/v1/me"
RETRYABLE = {429, 500, 502, 503, 504}


@dataclass
class FetchResult:
    query_id: str
    http_status: int | None
    body: dict | None
    error: str | None = None
    attempts: int = 1
    elapsed_s: float = 0.0


@dataclass
class Accounting:
    billable_requests: int = 0
    failed_attempts: int = 0
    html_fetches: int = 0       # public stored-HTML lookups for provenance: no key sent, not billable
    per_query: dict = field(default_factory=dict)


def fetch(query: dict, api_key: str, acct: Accounting, *, max_attempts: int = 3,
          timeout: float = 60.0, session: requests.Session | None = None) -> FetchResult:
    sess = session or requests.Session()
    params = {"engine": query["engine"], **query["params"]}
    headers = {"Authorization": f"Bearer {api_key}"}  # keeps the key out of URLs/logs
    start = time.monotonic()
    last_err, status = None, None
    for attempt in range(1, max_attempts + 1):
        try:
            resp = sess.get(ENDPOINT, params=params, headers=headers, timeout=timeout)
            status = resp.status_code
            if status == 200:
                acct.billable_requests += 1
                acct.per_query[query["id"]] = attempt
                return FetchResult(query["id"], 200, resp.json(), attempts=attempt,
                                   elapsed_s=time.monotonic() - start)
            acct.failed_attempts += 1
            last_err = f"HTTP {status}: {resp.text[:200]}"
            if status not in RETRYABLE:
                break
        except (requests.RequestException, ValueError) as exc:
            acct.failed_attempts += 1
            last_err = f"{type(exc).__name__}: {exc}"[:300]
        if attempt < max_attempts:
            time.sleep(min(2 ** attempt, 20))
    return FetchResult(query["id"], status, None, error=last_err, attempts=attempt,
                       elapsed_s=time.monotonic() - start)


def fetch_from_fixture(query: dict, fixtures_dir: Path, acct: Accounting) -> FetchResult:
    """Offline mode for tests/demos: reads <fixtures_dir>/<query_id>.json.

    A fixture may contain {"__http_status__": 503} to simulate a transport error.
    """
    path = fixtures_dir / f"{query['id']}.json"
    if not path.exists():
        acct.failed_attempts += 1
        return FetchResult(query["id"], None, None, error=f"fixture missing: {path.name}")
    body = json.loads(path.read_text())
    status = body.pop("__http_status__", 200) if isinstance(body, dict) else 200
    if status != 200:
        acct.failed_attempts += 1
        return FetchResult(query["id"], status, None, error=f"HTTP {status} (fixture)")
    acct.billable_requests += 1
    return FetchResult(query["id"], 200, body)


class Refused(Exception):
    """The account balance could not be read, or is too low to spend a search."""


def read_account(api_key: str, session) -> dict:
    """Balance fields of `GET /api/v1/me`. Key in the header, never in the URL; no redirects."""
    try:
        resp = session.get(ME_ENDPOINT, headers={"Authorization": f"Bearer {api_key}"},
                           timeout=30, allow_redirects=False)
    except requests.RequestException as exc:
        raise Refused(f"/api/v1/me unreachable: {type(exc).__name__}") from None
    if resp.status_code != 200:
        raise Refused(f"/api/v1/me returned HTTP {resp.status_code}")
    try:
        body = resp.json()
    except ValueError:
        raise Refused("/api/v1/me did not return JSON") from None
    body = body if isinstance(body, dict) else {}
    acc = body.get("account") if isinstance(body.get("account"), dict) else {}
    use = body.get("api_usage") if isinstance(body.get("api_usage"), dict) else {}
    return {"remaining_searches": acc.get("remaining_searches"),
            "remaining_credits": acc.get("remaining_credits"),
            "current_month_usage": acc.get("current_month_usage"),
            "searches_this_hour": use.get("searches_this_hour"),
            "hourly_rate_limit": use.get("hourly_rate_limit")}
