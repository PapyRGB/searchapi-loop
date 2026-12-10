"""Link provenance: does a bad link come from the engine page or from SearchApi's extraction?"""
import json
import shutil
from pathlib import Path

from loop import check as check_mod
from loop.engines import get_profile
from loop.provenance import classify_link, extract_hrefs, safe_html_url
from loop.run import main
from loop.validate import validate_response

FX = Path(__file__).parent / "fixtures"
SPACED = "https://www.amazon.com/Cable/dp/B0C6FBVKFC/ref=sr_1_1_sspa?dib=eyJ2&keywords=usb c cable&qid=1"
# Shape of an Amazon sponsored anchor: a redirect whose `url` parameter holds the encoded product link.
SSPA = ('<a class="a-link-normal" href="/sspa/click?ie=UTF8&amp;spc=MTo1&amp;url=%2FCable%2Fdp%2FB0C6FBVKFC'
        '%2Fref%3Dsr_1_1_sspa%3Fdib%3DeyJ2%26keywords%3Dusb%2Bc%2Bcable%26qid%3D1">x</a>')


def test_page_encoded_link_decoded_twice_is_blamed_on_extraction():
    v = classify_link(SPACED, extract_hrefs(SSPA))
    assert v["origin"] == "extraction"
    assert v["matched_by"] == "unwrapped:url/percent_decoded+plus_decoded"  # double decoding, named


def test_link_served_verbatim_by_the_page_is_not_a_parser_bug():
    page = '<a href="/Cable/dp/B0C6FBVKFC/ref=sr_1_1_sspa?dib=eyJ2&amp;keywords=usb c cable&amp;qid=1">x</a>'
    assert classify_link(SPACED, extract_hrefs(page)) == {
        "origin": "engine_page", "matched_by": "as_is",
        "html_form": "/Cable/dp/B0C6FBVKFC/ref=sr_1_1_sspa?dib=eyJ2&keywords=usb c cable&qid=1"}


def test_verbatim_link_in_a_json_blob_counts_as_the_page():
    page = SSPA + '<script>{"u":"\\/Cable\\/dp\\/B0C6FBVKFC\\/ref=sr_1_1_sspa?dib=eyJ2&keywords=usb c cable&qid=1"}</script>'
    v = classify_link(SPACED, extract_hrefs(page), page)
    assert v["origin"] == "engine_page" and v["matched_by"] == "verbatim_outside_href"


def test_no_matching_anchor_is_inconclusive():
    assert classify_link(SPACED, extract_hrefs('<a href="/other/dp/B0ZZZ">y</a>'))["origin"] == "inconclusive"


def test_html_is_only_fetched_from_searchapi():
    ok = "https://www.searchapi.io/api/v1/searches/search_abc.html"
    assert safe_html_url({"search_metadata": {"html_url": ok}}) == ok
    for bad in ["http://www.searchapi.io/x.html", "https://evil.example/x.html",
                "https://www.searchapi.io.evil.example/x", "https://user@www.searchapi.io/x", "", None]:
        assert safe_html_url({"search_metadata": {"html_url": bad}}) is None


def _amazon_with_spaced_link(tmp_path):
    fx = tmp_path / "fx"
    shutil.copytree(FX / "baseline", fx)
    body = json.loads((fx / "amazon-usb-c-cable.json").read_text())
    body["organic_results"][0]["link"] = SPACED
    body["organic_results"][0]["is_sponsored"] = True
    (fx / "amazon-usb-c-cable.json").write_text(json.dumps(body))
    return fx, body


def test_live_path_refuses_foreign_html_url(tmp_path, monkeypatch):
    _, body = _amazon_with_spaced_link(tmp_path)
    body["search_metadata"]["html_url"] = "https://evil.example/steal.html"
    monkeypatch.setattr(check_mod, "fetch_html", lambda *a, **k: (_ for _ in ()).throw(AssertionError("fetched")))
    q, profile = {"id": "amazon-usb-c-cable", "engine": "amazon_search"}, get_profile("amazon_search")
    findings = validate_response(q, profile, 200, body, None)
    (tmp_path / "raw").mkdir()
    acct = check_mod.Accounting()
    [f] = check_mod._provenance(q, profile, body, findings, tmp_path, None, acct)
    assert f.code == "LINK_PROVENANCE" and f.details["html_fetched"] is False and acct.html_fetches == 0


def test_provenance_reaches_report_and_issue_without_changing_the_alert(tmp_path, monkeypatch):
    for k in ("LOOP_ENABLED", "PROVENANCE_ENABLED", "GITHUB_TOKEN", "GITHUB_OUTPUT", "GITHUB_STEP_SUMMARY"):
        monkeypatch.delenv(k, raising=False)
    fx, _ = _amazon_with_spaced_link(tmp_path)
    (fx / "amazon-usb-c-cable.html").write_text(SSPA)
    state, work = tmp_path / "state", tmp_path / "work"
    state.mkdir()
    main(["check", "--fixtures", str(fx), "--out", str(work), "--state", str(state)])
    report = json.loads((work / "report.json").read_text())
    assert report["alerting_findings"] == ["amazon-usb-c-cable:LINK_NOT_PERCENT_ENCODED"]  # info never alerts
    amazon = next(q for q in report["queries"] if q["query_id"] == "amazon-usb-c-cable")
    prov = next(f for f in amazon["findings"] if f["code"] == "LINK_PROVENANCE")
    assert prov["severity"] == "info" and prov["details"]["counts"]["extraction"] == 1
    assert (work / "raw" / "amazon-usb-c-cable.html").exists()  # artifact for a human to check
    main(["publish", "--work", str(work), "--diagnosis", str(work / "none.json"), "--state", str(state), "--dry-run"])
    issue = (work / "issue-amazon-usb-c-cable.md").read_text()
    assert "### Link provenance (source HTML, deterministic)" in issue
    assert "position 1: `extraction` via `unwrapped:url/percent_decoded+plus_decoded`" in issue


def test_switch_off_skips_provenance(tmp_path, monkeypatch):
    monkeypatch.setenv("PROVENANCE_ENABLED", "false")
    monkeypatch.delenv("LOOP_ENABLED", raising=False)
    fx, _ = _amazon_with_spaced_link(tmp_path)
    (fx / "amazon-usb-c-cable.html").write_text(SSPA)
    (tmp_path / "state").mkdir()
    main(["check", "--fixtures", str(fx), "--out", str(tmp_path / "w"), "--state", str(tmp_path / "state")])
    report = json.loads((tmp_path / "w" / "report.json").read_text())
    assert not any(f["code"] == "LINK_PROVENANCE" for q in report["queries"] for f in q["findings"])


def test_fetch_sends_no_credential_and_follows_no_redirect():
    seen = {}

    class Resp:
        status_code, encoding = 200, "utf-8"

        def iter_content(self, n):
            yield b"<a href='/x'>x</a>"

    class Sess:
        def get(self, url, **kw):
            seen.update(kw)
            return Resp()

    from loop.provenance import fetch_html
    page, err = fetch_html("https://www.searchapi.io/api/v1/searches/s.html", session=Sess())
    assert page and err is None
    assert "headers" not in seen and seen["allow_redirects"] is False
