"""tools/probe.py, offline. Pages are fabricated, minimal and shaped like Amazon's anchors:
no real Amazon HTML is committed."""
import json
from urllib.parse import quote, quote_plus, unquote, unquote_plus

import pytest

from loop import client
from tools import probe

SID = "search_TESTPROBE0000000000000"
HTML_URL = f"https://www.searchapi.io/api/v1/searches/{SID}.html"
JSON_URL = f"https://www.searchapi.io/api/v1/searches/{SID}"
KEY = "test-key-not-a-secret"


def _inner(asin: str, q: str, ref: str) -> str:
    return f"/Book/dp/{asin}/ref={ref}?keywords={quote_plus(q)}&qid=1"


def fabricate(q: str, *, sponsored: int = 2, organic: int = 2, double_decode: bool = True):
    """(page, body). Sponsored anchors are /sspa/click redirects whose `url` parameter holds the
    encoded product link, as on Amazon. The JSON reproduces SearchApi's extraction: `url` decoded
    once, then once more with `+` read as a space when double_decode is set."""
    anchors, items = [], []
    for i in range(sponsored):
        asin = f"B0SPONS{i:03d}"
        inner = _inner(asin, q, "sr_1_1_sspa")
        anchors.append(f'<a href="/sspa/click?ie=UTF8&amp;spc=MTo1&amp;url={quote(inner, safe="")}">s</a>')
        link = unquote(quote(inner, safe=""))
        if double_decode:
            link = unquote_plus(link)
        items.append({"position": len(items) + 1, "asin": asin, "title": "t", "is_sponsored": True,
                      "link": "https://www.amazon.com" + link})
    for i in range(organic):
        asin = f"B0ORGAN{i:03d}"
        inner = _inner(asin, q, "sr_1_2")
        anchors.append(f'<a href="{inner.replace("&", "&amp;")}">o</a>')
        items.append({"position": len(items) + 1, "asin": asin, "title": "t",
                      "link": "https://www.amazon.com" + inner})
    body = {"search_metadata": {"id": SID, "status": "Success", "html_url": HTML_URL, "json_url": JSON_URL},
            "search_parameters": {"engine": "amazon_search", "q": q}, "organic_results": items}
    return "<html><body>" + "".join(anchors) + "</body></html>", body


class Resp:
    def __init__(self, status=200, payload=None, text=None):
        self.status_code, self._payload, self.encoding = status, payload, "utf-8"
        self.text = text if text is not None else json.dumps(payload)

    def json(self):
        if self._payload is None:
            raise ValueError("no json")
        return self._payload

    def iter_content(self, n):
        yield self.text.encode()


class FakeSession:
    """Routes the four endpoints the probe may call and records every call."""

    def __init__(self, page, body, *, me=None, me_status=200, stored=None):
        self.page, self.body, self.me_status = page, body, me_status
        self.stored = body if stored is None else stored
        self.me = me if me is not None else [
            {"account": {"remaining_searches": 500, "remaining_credits": 0, "current_month_usage": 100},
             "api_usage": {"searches_this_hour": 0, "hourly_rate_limit": 2000}},
            {"account": {"remaining_searches": 499, "remaining_credits": 0, "current_month_usage": 101},
             "api_usage": {"searches_this_hour": 1, "hourly_rate_limit": 2000}}]
        self.calls = []

    def get(self, url, **kw):
        self.calls.append((url, kw))
        if url == probe.ME_ENDPOINT:
            return Resp(self.me_status, self.me.pop(0) if self.me else self.me_status)
        if url == client.ENDPOINT:
            return Resp(200, self.body)
        if url == HTML_URL:
            return Resp(200, text=self.page)
        if url == JSON_URL:
            return Resp(200, text=json.dumps(self.stored))
        raise AssertionError(f"unexpected URL {url}")

    def searches(self):
        return [c for c in self.calls if c[0] == client.ENDPOINT]


def _run(tmp_path, q, sess):
    code = probe.run(q, KEY, tmp_path / "out", session=sess)
    return code, json.loads((tmp_path / "out" / "result.json").read_text())


def test_plus_in_query_double_decoded_is_semantic_corruption_blamed_on_extraction(tmp_path):
    q = "c++ programming book"
    page, body = fabricate(q)
    code, r = _run(tmp_path, q, FakeSession(page, body))
    assert code == 0 and r["verdict"] == "semantic_corruption"
    sp = [x for x in r["links"] if x["kind"] == "sponsored"]
    assert {x["keywords"] for x in sp} == {"c   programming book"}       # what parse_qs reads
    assert all(x["page_keywords"] == q for x in sp)                         # the page was right
    assert all(x["provenance"] == "extraction" and x["matched_by"] == "unwrapped:url/percent_decoded+plus_decoded"
               for x in sp)
    assert all(x["keywords"] == q for x in r["links"] if x["kind"] == "organic")
    assert r["attribution"] == {"altered_sponsored": 2, "page_carries_query": 2, "origin_extraction": 2}
    assert r["links_source"] == "json_url" and r["json_url_matches_api_body"] is True
    assert r["balance_spent"] == 1 and r["search_id"] == SID


def test_spaces_only_is_cosmetic(tmp_path):
    q = "usb c cable"
    page, body = fabricate(q)
    _, r = _run(tmp_path, q, FakeSession(page, body))
    assert r["verdict"] == "cosmetic_only"
    assert all("raw_space" in x["encoding_defects"] for x in r["links"] if x["kind"] == "sponsored")


def test_bare_percent_reads_back_identical_so_it_is_cosmetic(tmp_path):
    """'100% cotton': after double decoding, '% c' is not a valid escape and parse_qs leaves it alone."""
    q = "100% cotton t-shirt"
    page, body = fabricate(q)
    _, r = _run(tmp_path, q, FakeSession(page, body))
    assert r["verdict"] == "cosmetic_only"
    assert all("bare_percent" in x["encoding_defects"] for x in r["links"] if x["kind"] == "sponsored")


def test_single_decoding_is_no_defect(tmp_path):
    q = "c++ programming book"
    page, body = fabricate(q, double_decode=False)
    _, r = _run(tmp_path, q, FakeSession(page, body))
    assert r["verdict"] == "no_defect"


def test_no_sponsored_results(tmp_path):
    q = "c++ programming book"
    page, body = fabricate(q, sponsored=0)
    code, r = _run(tmp_path, q, FakeSession(page, body))
    assert code == 0 and r["verdict"] == "no_sponsored_results"


def test_altered_organic_breaks_the_control(tmp_path):
    q = "c++ programming book"
    page, body = fabricate(q)
    body["organic_results"][-1]["link"] = body["organic_results"][0]["link"].replace("B0SPONS000", "B0ORGAN001")
    body["organic_results"][-1].pop("is_sponsored", None)
    _, r = _run(tmp_path, q, FakeSession(page, body))
    assert r["verdict"] == "inconclusive"


def test_no_organic_control_is_inconclusive(tmp_path):
    q = "c++ programming book"
    page, body = fabricate(q, organic=0)
    _, r = _run(tmp_path, q, FakeSession(page, body))
    assert r["verdict"] == "inconclusive"


@pytest.mark.parametrize("left", [0, 19])
def test_refuses_below_twenty_without_searching(tmp_path, left):
    page, body = fabricate("x")
    me = [{"account": {"remaining_searches": left}, "api_usage": {}}]
    sess = FakeSession(page, body, me=me)
    code, r = _run(tmp_path, "x", sess)
    assert code == 3 and r["verdict"] == "refused" and sess.searches() == []


def test_twenty_left_is_enough(tmp_path):
    page, body = fabricate("x")
    me = [{"account": {"remaining_searches": 20}}, {"account": {"remaining_searches": 19}}]
    sess = FakeSession(page, body, me=me)
    _run(tmp_path, "x", sess)
    assert len(sess.searches()) == 1


def test_paid_plan_balance_is_remaining_searches_not_remaining_credits(tmp_path):
    """Docs example: remaining_credits 0, remaining_searches 5200. The probe must run."""
    page, body = fabricate("x")
    me = [{"account": {"remaining_credits": 0, "remaining_searches": 5200}}] * 2
    sess = FakeSession(page, body, me=list(me))
    _run(tmp_path, "x", sess)
    assert len(sess.searches()) == 1


@pytest.mark.parametrize("me_status", [401, 500])
def test_unreadable_balance_refuses(tmp_path, me_status):
    page, body = fabricate("x")
    sess = FakeSession(page, body, me_status=me_status, me=[])
    code, r = _run(tmp_path, "x", sess)
    assert code == 3 and sess.searches() == []


def test_hourly_limit_refuses(tmp_path):
    page, body = fabricate("x")
    me = [{"account": {"remaining_searches": 500}, "api_usage": {"searches_this_hour": 200, "hourly_rate_limit": 200}}]
    sess = FakeSession(page, body, me=me)
    assert _run(tmp_path, "x", sess)[0] == 3 and sess.searches() == []


def test_missing_key_refuses_before_any_call(tmp_path):
    page, body = fabricate("x")
    sess = FakeSession(page, body)
    assert probe.run("x", "", tmp_path / "o", session=sess) == 3 and sess.calls == []


def test_one_search_and_key_only_sent_to_the_api(tmp_path):
    q = "c++ programming book"
    page, body = fabricate(q)
    sess = FakeSession(page, body)
    _run(tmp_path, q, sess)
    assert len(sess.searches()) == 1
    assert sess.searches()[0][1]["params"] == {"engine": "amazon_search", "q": q, "amazon_domain": "amazon.com"}
    for url, kw in sess.calls:
        sent = json.dumps(kw.get("headers") or {}) + json.dumps(kw.get("params") or {}) + url
        if url in (HTML_URL, JSON_URL):
            assert KEY not in sent and "headers" not in kw and kw["allow_redirects"] is False
        else:
            assert KEY not in url and kw["headers"] == {"Authorization": f"Bearer {KEY}"}
    assert KEY not in (tmp_path / "out" / "result.json").read_text()


def test_foreign_stored_urls_are_never_fetched(tmp_path):
    q = "c++ programming book"
    page, body = fabricate(q)
    body["search_metadata"]["html_url"] = "https://evil.example/x.html"
    body["search_metadata"]["json_url"] = "https://www.searchapi.io.evil.example/x"
    sess = FakeSession(page, body)
    code, r = _run(tmp_path, q, sess)
    assert all(not u.startswith("https://evil") and "evil.example" not in u for u, _ in sess.calls)
    assert code == 2 and r["links_source"] == "api_response" and r["html_url"] is None


@pytest.mark.parametrize("bad", ["", "   ", "a" * 201, "x\ny"])
def test_bad_query_refused(tmp_path, bad):
    page, body = fabricate("x")
    sess = FakeSession(page, body)
    assert probe.run(bad, KEY, tmp_path / "o", session=sess) == 3 and sess.searches() == []


def test_summary_is_inert_markdown(tmp_path, monkeypatch):
    summary = tmp_path / "summary.md"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
    q = "c++ `book` | @someone"
    page, body = fabricate(q)
    _run(tmp_path, q, FakeSession(page, body))
    text = summary.read_text()
    assert "Verdict: `semantic_corruption`" in text
    assert "`book`" not in text and "| @someone" not in text
