"""One-off probe: does SearchApi's double decoding of Amazon sponsored links change the keyword?

Background (README, "Checked on the real Amazon capture"): on the page, a sponsored anchor is a
`/sspa/click?...&url=<encoded product link>` redirect. SearchApi decodes that `url` parameter twice,
so `keywords=usb+c+cable` comes out as `keywords=usb c cable`. Same meaning, non-conforming URL.
With a `+` in the query the second decoding should change the meaning: `c++` is `c%2B%2B` once
decoded, `c++` after one decoding too many, and any client then reads `c  ` (spaces).

This script spends ONE search to find out, and nothing else:

1. reads the account balance (`GET /api/v1/me`) and refuses to search below MIN_SEARCHES;
2. runs one `amazon_search` for the typed query;
3. reads the stored JSON (`json_url`) and the stored HTML (`html_url`), both public, without the key;
4. for every sponsored and organic result, reads `keywords` with `parse_qs` and compares it with the
   typed query, and asks `loop.provenance.classify_link` where the link comes from;
5. prints a verdict.

Verdicts (decision rule fixed before any live run):
- `semantic_corruption`: at least one sponsored link carries a keyword different from the query,
  while every organic link carrying `keywords` matches it (the organic results are the control).
- `cosmetic_only`: every keyword matches the query, but sponsored links are not strictly encoded.
- `no_sponsored_results`: nothing to test.
- `no_defect`: sponsored links present, keywords match and the links are strictly encoded.
- `inconclusive`: the control is missing or broken (no organic `keywords`, organic altered too,
  or no `keywords` parameter on sponsored links). Reported, never rounded up to a bug.

Exit codes: 0 a verdict was produced, 2 the search or a stored copy could not be read, 3 refused
(balance unknown or too low). Run: `SEARCHAPI_API_KEY=... PROBE_Q='c++ book' python -m tools.probe`.
"""
from __future__ import annotations

import argparse
import html as htmllib
import json
import os
import re
import sys
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import requests

from loop.client import Accounting, fetch
from loop.provenance import classify_link, extract_hrefs, fetch_html, safe_metadata_url

ME_ENDPOINT = "https://www.searchapi.io/api/v1/me"
MIN_SEARCHES = 20
MAX_QUERY_CHARS = 200
AMAZON_DOMAIN = "amazon.com"
_BARE_PERCENT = re.compile(r"%(?![0-9A-Fa-f]{2})")


class Refused(Exception):
    """The probe will not spend a search."""


# --- account balance -------------------------------------------------------------------------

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


def _num(v) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def credit_gate(account: dict, minimum: int = MIN_SEARCHES) -> int:
    """Searches left, or Refused.

    `remaining_searches` is the balance (unused monthly allowance + `remaining_credits`, per the
    Account API docs). `remaining_credits` alone is only the part outside the allowance and is 0 on
    most paid plans, so it is used only if `remaining_searches` is missing: it can only be lower,
    so the fallback errs on the side of refusing.
    """
    left = account.get("remaining_searches")
    if not _num(left):
        left = account.get("remaining_credits")
    if not _num(left):
        raise Refused("cannot read the remaining balance from /api/v1/me")
    if left < minimum:
        raise Refused(f"{left} searches left, below the floor of {minimum}")
    hour, limit = account.get("searches_this_hour"), account.get("hourly_rate_limit")
    if _num(hour) and _num(limit) and hour >= limit:
        raise Refused(f"hourly rate limit reached ({hour}/{limit})")
    return int(left)


# --- link analysis -----------------------------------------------------------------------------

def keywords_of(url: str | None) -> str | None:
    """`keywords` as any standard client reads it (`+` and %XX decoded once)."""
    if not isinstance(url, str):
        return None
    try:
        query = urlsplit(url).query
    except ValueError:
        return None
    vals = parse_qs(query, keep_blank_values=True).get("keywords")
    return vals[0] if vals else None


def encoding_defects(url: str) -> list[str]:
    out = []
    if " " in url:
        out.append("raw_space")
    if any(ord(c) > 127 for c in url):
        out.append("non_ascii")
    if _BARE_PERCENT.search(url):
        out.append("bare_percent")
    return out


def page_keywords(href: str | None, matched_by: str | None) -> str | None:
    """The keyword a browser ends up with from the page's own anchor.

    For a redirect (`unwrapped:url/...`) that is the redirect's parameter decoded once, then read
    as a URL: exactly what following `/sspa/click` does.
    """
    if not href:
        return None
    if matched_by and matched_by.startswith("unwrapped:"):
        name = matched_by.split(":", 1)[1].split("/", 1)[0]
        try:
            inner = parse_qs(urlsplit(href).query).get(name)
        except ValueError:
            return None
        return keywords_of(inner[0]) if inner else None
    return keywords_of(href)


def _anchor_for(link: str, hrefs: list[str], matched_by: str | None, asin) -> str | None:
    """The full href behind classify_link's verdict (its `html_form` is truncated for display)."""
    if not matched_by or matched_by == "verbatim_outside_href":
        return None
    pool = [h for h in hrefs if isinstance(asin, str) and asin and asin in h] or hrefs
    for h in pool:
        if classify_link(link, [h])["matched_by"] == matched_by:
            return h
    return None


def analyse(body: dict, page: str | None, query: str) -> list[dict]:
    items = body.get("organic_results") if isinstance(body, dict) else None
    hrefs = extract_hrefs(page) if page else []
    page_text = htmllib.unescape(page) if page else None
    rows = []
    for it in items if isinstance(items, list) else []:
        if not isinstance(it, dict) or not isinstance(it.get("link"), str):
            continue
        link = it["link"]
        kw = keywords_of(link)
        row = {"position": it.get("position"), "asin": it.get("asin"),
               "kind": "sponsored" if it.get("is_sponsored") is True else "organic",
               "link": link, "keywords": kw,
               "keywords_match_query": None if kw is None else kw == query,
               "encoding_defects": encoding_defects(link),
               "provenance": None, "matched_by": None, "page_keywords": None}
        if page is not None:
            v = classify_link(link, hrefs, page_text)
            anchor = _anchor_for(link, hrefs, v["matched_by"], it.get("asin"))
            row.update(provenance=v["origin"], matched_by=v["matched_by"],
                       page_keywords=page_keywords(anchor, v["matched_by"]))
        rows.append(row)
    return rows


def decide(rows: list[dict], query: str) -> tuple[str, str]:
    sp = [r for r in rows if r["kind"] == "sponsored"]
    org = [r for r in rows if r["kind"] == "organic"]
    if not sp:
        return "no_sponsored_results", "no sponsored result in organic_results: nothing to test"
    sp_kw = [r for r in sp if r["keywords"] is not None]
    org_kw = [r for r in org if r["keywords"] is not None]
    altered_sp = [r for r in sp_kw if r["keywords"] != query]
    altered_org = [r for r in org_kw if r["keywords"] != query]
    if not sp_kw:
        return "inconclusive", f"none of the {len(sp)} sponsored links carries a keywords parameter"
    if altered_org:
        return "inconclusive", (f"{len(altered_org)}/{len(org_kw)} organic links also carry a different "
                                "keyword: the control is broken")
    if altered_sp:
        if not org_kw:
            return "inconclusive", (f"{len(altered_sp)}/{len(sp_kw)} sponsored keywords differ from the query, "
                                    "but no organic link carries keywords to serve as a control")
        return "semantic_corruption", (f"{len(altered_sp)}/{len(sp_kw)} sponsored links carry a keyword different "
                                       f"from the query; {len(org_kw)}/{len(org_kw)} organic links match it")
    defective = [r for r in sp if r["encoding_defects"]]
    if defective:
        return "cosmetic_only", (f"all {len(sp_kw)} sponsored keywords match the query, but {len(defective)}/{len(sp)} "
                                 "sponsored links are not strictly %-encoded")
    return "no_defect", f"all {len(sp_kw)} sponsored keywords match the query and the links are strictly encoded"


def attribution(rows: list[dict], query: str) -> dict:
    """For the altered sponsored links: does the engine page itself carry the right keyword?"""
    altered = [r for r in rows if r["kind"] == "sponsored" and r["keywords"] is not None and r["keywords"] != query]
    return {"altered_sponsored": len(altered),
            "page_carries_query": sum(1 for r in altered if r["page_keywords"] == query),
            "origin_extraction": sum(1 for r in altered if r["provenance"] == "extraction")}


# --- output ------------------------------------------------------------------------------------

def _code(value) -> str:
    """Untrusted value -> inert inline code (JSON-escaped, no backtick, no table pipe)."""
    s = json.dumps(value, ensure_ascii=True).replace("`", "\\u0060").replace("|", "\\u007c")
    return f"`{s}`"


def render_summary(result: dict) -> str:
    lines = [f"## SearchApi probe: amazon_search {_code(result['query'])}", ""]
    lines.append(f"**Verdict: `{result['verdict']}`**: {result['reason']}")
    lines.append("")
    if result.get("search_id"):
        lines += [f"- search id: {_code(result['search_id'])}",
                  f"- html_url: {_code(result.get('html_url'))}",
                  f"- json_url: {_code(result.get('json_url'))}",
                  f"- links read from: `{result.get('links_source')}`"
                  + ("" if result.get("json_url_matches_api_body") in (None, True)
                     else " (differs from the live API body)")]
    acc_b, acc_a = result.get("account_before") or {}, result.get("account_after") or {}
    if acc_b:
        lines.append(f"- balance before: {acc_b.get('remaining_searches')} searches; after: "
                     f"{acc_a.get('remaining_searches', 'n/a')} (spent: {result.get('balance_spent', 'n/a')}, "
                     "for 1 search, 2 balance reads and 2 stored-copy reads)")
    if result.get("attribution"):
        a = result["attribution"]
        lines.append(f"- altered sponsored links whose page anchor carries the exact query: "
                     f"{a['page_carries_query']}/{a['altered_sponsored']} (provenance `extraction`: "
                     f"{a['origin_extraction']})")
    rows = result.get("links") or []
    if rows:
        lines += ["", "| pos | kind | keywords in JSON (parse_qs) | = query | keywords on the page | provenance |",
                  "|---|---|---|---|---|---|"]
        for r in rows:
            lines.append(f"| {r['position']} | {r['kind']} | {_code(r['keywords'])} | "
                         f"{'yes' if r['keywords_match_query'] else ('no' if r['keywords_match_query'] is False else 'n/a')} | "
                         f"{_code(r['page_keywords'])} | `{r['provenance']}` via `{r['matched_by']}` |")
    return "\n".join(lines) + "\n"


def _write(out_dir: Path, result: dict) -> None:
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "result.json").write_text(json.dumps(result, indent=2, ensure_ascii=False))
    summary = render_summary(result)
    (out_dir / "summary.md").write_text(summary)
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if path:
        with open(path, "a") as fh:
            fh.write(summary)
    print(summary)


def validate_query(q: str | None) -> str:
    q = (q or "").strip()
    if not q:
        raise Refused("empty query")
    if len(q) > MAX_QUERY_CHARS:
        raise Refused(f"query longer than {MAX_QUERY_CHARS} characters")
    if any(ord(c) < 32 or ord(c) == 127 for c in q):
        raise Refused("control characters in the query")
    return q


def _links(body: dict) -> list:
    items = body.get("organic_results")
    return [it.get("link") for it in items if isinstance(it, dict)] if isinstance(items, list) else []


def run(query: str, api_key: str, out_dir: Path, *, session=None, min_searches: int = MIN_SEARCHES) -> int:
    min_searches = max(min_searches, MIN_SEARCHES)
    started = datetime.now(timezone.utc).isoformat(timespec="seconds")
    result: dict = {"query": query, "engine": "amazon_search", "amazon_domain": AMAZON_DOMAIN,
                    "started_at": started, "min_searches": min_searches}
    sess = session or requests.Session()
    try:
        query = validate_query(query)
        result["query"] = query
        if not api_key:
            raise Refused("SEARCHAPI_API_KEY is missing")
        before = read_account(api_key, sess)
        result["account_before"] = before
        credit_gate(before, min_searches)
    except Refused as exc:
        result.update(verdict="refused", reason=str(exc))
        _write(out_dir, result)
        return 3

    acct = Accounting()
    q = {"id": "probe", "engine": "amazon_search", "params": {"q": query, "amazon_domain": AMAZON_DOMAIN}}
    res = fetch(q, api_key, acct, session=sess)
    result["billable_requests"] = acct.billable_requests
    if res.http_status != 200 or not isinstance(res.body, dict):
        result.update(verdict="error", reason=f"search failed: {res.error}")
        _write(out_dir, result)
        return 2
    api_body = res.body
    meta = api_body.get("search_metadata") or {}
    result["search_id"] = meta.get("id")
    html_url, json_url = safe_metadata_url(api_body, "html_url"), safe_metadata_url(api_body, "json_url")
    result.update(html_url=html_url, json_url=json_url)

    raw = out_dir / "raw"
    raw.mkdir(parents=True, exist_ok=True)
    (raw / "api_response.json").write_text(json.dumps(api_body, indent=1, ensure_ascii=False))

    # Both stored copies are public links on SearchApi's host: fetched without the key, no redirects.
    page, html_err = fetch_html(html_url, session=sess) if html_url else (None, "no html_url on SearchApi's host")
    stored, json_err = None, None
    if json_url:
        text, json_err = fetch_html(json_url, session=sess)
        if text is not None:
            try:
                stored = json.loads(text)
            except ValueError:
                json_err = "json_url did not return JSON"
            else:
                (raw / "stored.json").write_text(text)
    else:
        json_err = "no json_url on SearchApi's host"
    if page is not None:
        (raw / "stored.html").write_text(page)
    result.update(html_error=html_err, json_error=json_err)

    body = stored if isinstance(stored, dict) else api_body
    result["links_source"] = "json_url" if body is stored else "api_response"
    if isinstance(stored, dict):
        result["json_url_matches_api_body"] = _links(stored) == _links(api_body)

    try:
        after = read_account(api_key, sess)
        result["account_after"] = after
        # 1 = only the search was charged: neither /me read nor the stored-copy reads were.
        # The balance is the reliable signal: current_month_usage stays 0 on a credits-only account.
        b, a = result["account_before"].get("remaining_searches"), after.get("remaining_searches")
        if _num(a) and _num(b):
            result["balance_spent"] = b - a
    except Refused as exc:
        result["account_after_error"] = str(exc)

    rows = analyse(body, page, query)
    verdict, reason = decide(rows, query)
    if page is None and verdict == "semantic_corruption":
        reason += " (stored HTML unavailable: attribution not checked)"
    result.update(verdict=verdict, reason=reason, links=rows, attribution=attribution(rows, query))
    _write(out_dir, result)
    return 0 if (page is not None and isinstance(stored, dict)) or verdict == "no_sponsored_results" else 2


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--q", default=os.environ.get("PROBE_Q"), help="query (default: $PROBE_Q)")
    ap.add_argument("--out", default="probe-out")
    a = ap.parse_args(argv)  # no flag lowers the floor: MIN_SEARCHES is fixed on purpose
    return run(a.q or "", os.environ.get("SEARCHAPI_API_KEY", ""), Path(a.out))


if __name__ == "__main__":
    sys.exit(main())
