"""Where did a bad link come from: the engine's page, or SearchApi's parser?

The parsed JSON alone cannot answer that. SearchApi keeps the HTML it scraped
(`search_metadata.html_url`), so for every flagged link we look for the anchor
it came from in that HTML and ask which transformation reproduces the link:

- `as_is`            the page already carries this exact link -> the engine served it
- `percent_decoded`  the page carries an encoded form; decoding it once gives the link
- `plus_decoded`     same, with `+` read as a space (form encoding)
- `a+b`              two decoding rounds (double decoding)
- `unwrapped:<p>/…`  the page carries a redirect (e.g. Amazon `/sspa/click?url=...`);
                     the link is that redirect's `<p>` parameter, decoded as shown

`as_is` wins over everything else: if the page serves the link verbatim, the parser
only copied it. Any other match means the page had a different (encoded) form and
the extraction step produced the bad one. No match at all is inconclusive.

Deterministic, no LLM. `html_url` is a public link (checked 2026-12-10: HTTP 200 without
any key), so `fetch_html` sends no credential at all, and still refuses any host but
SearchApi's own and any redirect: the loop never fetches a URL a third party chose.
"""
from __future__ import annotations

import html as htmllib
import re
from urllib.parse import unquote, unquote_plus, urlsplit

import requests

from .sanitize import truncate

HTML_HOST = "www.searchapi.io"
MAX_HTML_BYTES = 8 * 1024 * 1024
_HREF = re.compile(r"""href\s*=\s*(?:"([^"]*)"|'([^']*)')""", re.IGNORECASE)

LINK_CODES = ("INVALID_LINKS", "LINK_NOT_PERCENT_ENCODED")


def _path_query(url: str) -> str:
    """Host-independent key: Amazon hrefs are relative, the parsed links absolute."""
    try:
        u = urlsplit(url.strip())
    except ValueError:
        return url
    return u.path + (f"?{u.query}" if u.query else "")


_DECODERS = (("percent_decoded", unquote), ("plus_decoded", unquote_plus))


def _decodings(value: str, prefix: str = ""):
    """One or two decoding rounds: double decoding is a classic extraction bug."""
    for n1, d1 in _DECODERS:
        once = d1(value)
        yield f"{prefix}{n1}", once
        for n2, d2 in _DECODERS:
            yield f"{prefix}{n1}+{n2}", d2(once)


def _candidates(href: str):
    """(transformation, path+query) pairs an extractor could plausibly derive from one href."""
    pq = _path_query(href)
    yield "as_is", pq
    yield from _decodings(pq)
    query = urlsplit(href).query if "?" in href else ""
    for part in query.split("&"):
        name, sep, raw = part.partition("=")
        if not sep or not raw:
            continue
        for how, inner in _decodings(raw, f"unwrapped:{name}/"):
            if inner.startswith(("/", "http://", "https://")):
                yield how, _path_query(inner)


def extract_hrefs(page: str) -> list[str]:
    return [htmllib.unescape(a or b) for a, b in _HREF.findall(page)]


def _verbatim_anywhere(target: str, page_text: str | None) -> bool:
    """The link may sit outside an href (JSON blob, data-* attribute): look for it verbatim,
    plain or JSON-escaped, before blaming the extraction step."""
    if not page_text or len(target) < 12:
        return False
    variants = {target, target.replace("/", "\\/"), target.replace("&", "\\u0026"),
                target.replace("/", "\\/").replace("&", "\\u0026")}
    return any(v in page_text for v in variants)


def classify_link(link: str, hrefs: list[str], page_text: str | None = None) -> dict:
    target = _path_query(link)
    if _verbatim_anywhere(target, page_text) and not any(_path_query(h) == target for h in hrefs):
        return {"origin": "engine_page", "matched_by": "verbatim_outside_href", "html_form": None}
    matches: dict[str, str] = {}
    for href in hrefs:
        for how, cand in _candidates(href):
            if cand == target and how not in matches:
                matches[how] = href
    if "as_is" in matches:
        return {"origin": "engine_page", "matched_by": "as_is", "html_form": truncate(matches["as_is"], 160)}
    if matches:
        how = min(matches, key=lambda m: (m.count("+"), m))  # simplest explanation first
        return {"origin": "extraction", "matched_by": how, "html_form": truncate(matches[how], 160)}
    return {"origin": "inconclusive", "matched_by": None, "html_form": None}


def safe_html_url(body: dict) -> str | None:
    """Only SearchApi's own https URLs, so a tampered field can never point the fetch elsewhere."""
    return safe_metadata_url(body, "html_url")


def safe_metadata_url(body: dict, field: str) -> str | None:
    """`search_metadata[field]` if it is an https URL on SearchApi's own host, else None."""
    url = (body.get("search_metadata") or {}).get(field) if isinstance(body, dict) else None
    if not isinstance(url, str) or not url:
        return None
    try:
        u = urlsplit(url)
    except ValueError:
        return None
    return url if u.scheme == "https" and u.hostname == HTML_HOST and not u.username else None


def fetch_html(url: str, *, timeout: float = 30.0,
               session: requests.Session | None = None) -> tuple[str | None, str | None]:
    """(html, error). No credential: the link is public. Streams, stops at MAX_HTML_BYTES,
    does not follow redirects."""
    sess = session or requests.Session()
    try:
        resp = sess.get(url, timeout=timeout, stream=True, allow_redirects=False)
        if resp.status_code != 200:
            return None, f"HTTP {resp.status_code}"
        chunks, size = [], 0
        for chunk in resp.iter_content(64 * 1024):
            chunks.append(chunk)
            size += len(chunk)
            if size > MAX_HTML_BYTES:
                return None, f"larger than {MAX_HTML_BYTES // (1024 * 1024)} MB"
        return b"".join(chunks).decode(resp.encoding or "utf-8", errors="replace"), None
    except requests.RequestException as exc:
        return None, truncate(f"{type(exc).__name__}: {exc}", 200)


def provenance_finding(query_id: str, items: list, findings: list, page: str | None,
                       error: str | None, html_url: str | None):
    """One info-level finding summarising where the flagged links come from.

    Info on purpose: it adds evidence to an existing alert but never creates one,
    and never changes the dedupe key.
    """
    from .findings import Finding  # local import keeps this module importable on its own

    flagged = [s for f in findings if f.code in LINK_CODES for s in (f.details or {}).get("sample", [])]
    if not flagged:
        return None
    by_pos = {it.get("position"): it for it in items if isinstance(it, dict)}
    if page is None:
        return Finding(query_id, "LINK_PROVENANCE", "info",
                       f"Source HTML unavailable: {error or 'no html_url'}",
                       {"html_url": html_url, "html_fetched": False})
    hrefs = extract_hrefs(page)
    page_text = htmllib.unescape(page)
    sample, counts = [], {"engine_page": 0, "extraction": 0, "inconclusive": 0}
    for s in flagged:
        full = (by_pos.get(s.get("position")) or {}).get("link")
        if not isinstance(full, str):
            continue
        verdict = classify_link(full, hrefs, page_text)
        counts[verdict["origin"]] += 1
        sample.append({"position": s.get("position"), "reason": s.get("reason"), **verdict})
    decided = {k: v for k, v in counts.items() if v and k != "inconclusive"}
    if len(decided) == 1:
        origin = next(iter(decided))
        msg = (f"{decided[origin]}/{len(sample)} flagged links "
               + ("served as-is by the engine page" if origin == "engine_page"
                  else "differ from the engine page: produced during extraction"))
    elif decided:
        msg = f"Mixed origins across {len(sample)} flagged links"
    else:
        msg = f"No anchor in the source HTML reproduces the {len(sample)} flagged links"
    return Finding(query_id, "LINK_PROVENANCE", "info", msg,
                   {"html_url": html_url, "html_fetched": True, "hrefs_in_html": len(hrefs),
                    "counts": counts, "sample": sample})
