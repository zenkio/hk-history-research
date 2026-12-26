import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import check_source_connectivity as probe


def test_probe_validates_expected_json_shape():
    spec = {"format": "json", "shape": "records"}
    ok, detail = probe.inspect_response(spec, 200, "application/json", b'{"Records": []}')
    assert ok
    assert "200" in detail


def test_probe_rejects_html_error_page_with_http_200():
    spec = {"format": "json", "shape": "records"}
    ok, detail = probe.inspect_response(spec, 200, "text/html", b"<html>service unavailable</html>")
    assert not ok
    assert "invalid JSON" in detail


def test_probe_rejects_wrong_xml_root():
    spec = {"format": "xml", "shape": "OAI-PMH"}
    ok, detail = probe.inspect_response(spec, 200, "application/xml", b"<Error>not an OAI response</Error>")
    assert not ok
    assert "unexpected XML response shape" in detail


def test_strict_connectivity_mode_only_fails_required_endpoints(monkeypatch):
    monkeypatch.setattr(probe, "PROBES", [
        {"name": "optional", "required": False},
        {"name": "required", "required": True},
    ])
    monkeypatch.setattr(probe, "probe", lambda item, timeout=15: (item["name"] == "required", "mock result"))
    assert probe.main(["--strict"]) == 0
    monkeypatch.setattr(probe, "probe", lambda item, timeout=15: (False, "mock failure"))
    assert probe.main(["--strict"]) == 1


def test_probe_accepts_expected_html_catalogue_page():
    spec = {"format": "html", "shape": "Search Results"}
    ok, detail = probe.inspect_response(
        spec, 200, "text/html; charset=utf-8",
        b"<html><body><h1>Search Results</h1></body></html>",
    )
    assert ok
    assert "200" in detail


def test_probe_rejects_html_without_expected_catalogue_marker():
    spec = {"format": "html", "shape": "Search Results"}
    ok, detail = probe.inspect_response(
        spec, 200, "text/html",
        b"<html><body>Service unavailable</body></html>",
    )
    assert not ok
    assert "unexpected HTML response shape" in detail


def test_bounded_probe_accepts_large_html_when_marker_is_in_sample():
    spec = {"format": "html", "shape": "Search Results"}
    body = b"<html><body>Search Results</body></html>" + b"x" * probe.MAX_BYTES
    ok, detail = probe.inspect_bounded_response(spec, 200, "text/html", body)
    assert ok
    assert "inspected first" in detail


def test_bounded_probe_still_rejects_oversized_json():
    spec = {"format": "json", "shape": "records"}
    body = b'{"records": []}' + b" " * probe.MAX_BYTES
    ok, detail = probe.inspect_bounded_response(spec, 200, "application/json", body)
    assert not ok
    assert "safety limit" in detail


def test_mmis_probe_uses_official_https_homepage_as_optional():
    spec = next(item for item in probe.PROBES if item["name"] == "Hong Kong Public Libraries MMIS legacy hostname")
    assert spec["required"] is False
    assert spec["url"] == "https://mmis.hkpl.gov.hk/"
    assert spec["format"] == "html"



def test_grs_live_probe_reports_metadata_only_record_link_count(monkeypatch):
    spec = next(item for item in probe.PROBES if item["name"] == "Hong Kong Government Records Service catalogue")
    monkeypatch.setattr(
        probe,
        "parse_grs_catalogue_results",
        lambda html, query: [{"passage_status": "metadata_only", "url": "https://search.grs.gov.hk/en/arcview.xhtml?eid=123"}],
    )

    class Response:
        status = 200
        headers = {"Content-Type": "text/html"}

        def __enter__(self):
            return self

        def __exit__(self, *_):
            return False

        def read(self, limit):
            return b"<html><body>Search Results</body></html>"

    monkeypatch.setattr(probe.urllib.request, "urlopen", lambda *args, **kwargs: Response())
    monkeypatch.setattr(probe, "probe_grs_record_detail", lambda url, timeout=15: "detail HTTP 200; file-like/asset links=0; no files fetched")
    ok, detail = probe.probe(spec)
    assert ok
    assert "parser found 1 metadata-only record link" in detail
    assert "file-like/asset links=0" in detail


def test_grs_live_probe_warns_when_parser_finds_no_record_links(monkeypatch):
    spec = next(item for item in probe.PROBES if item["name"] == "Hong Kong Government Records Service catalogue")
    monkeypatch.setattr(probe, "parse_grs_catalogue_results", lambda html, query: [])

    class Response:
        status = 200
        headers = {"Content-Type": "text/html"}

        def __enter__(self):
            return self

        def __exit__(self, *_):
            return False

        def read(self, limit):
            return b"<html><body>Search Results</body></html>"

    monkeypatch.setattr(probe.urllib.request, "urlopen", lambda *args, **kwargs: Response())
    monkeypatch.setattr(probe, "probe_grs_record_detail", lambda url, timeout=15: "not inspected")
    ok, detail = probe.probe(spec)
    assert not ok
    assert "parser found 0 metadata-only record links" in detail



def test_current_hkpl_and_hku_repository_probes_are_optional_https():
    expected = {
        "HKPL Digital Collection (current MMIS successor)": "https://sls.hkpl.gov.hk/digital-collection/en/",
        "HKU Scholars Hub OAI-PMH": "https://hub.hku.hk/oai/request?verb=Identify",
    }
    by_name = {item["name"]: item for item in probe.PROBES}
    for name, url in expected.items():
        assert name in by_name
        assert by_name[name]["url"] == url
        assert by_name[name]["required"] is False
        assert url.startswith("https://")



def test_legco_bills_api_and_hansard_docs_are_optional_https_probes():
    expected = {
        "LegCo Bills open data (bills since 1844)": "https://app.legco.gov.hk/BillsDB/odata/Vbills?$top=1&$format=json",
        "LegCo Hansard API documentation": "https://www.legco.gov.hk/en/open-legco/open-data/hansard-database.html",
    }
    by_name = {item["name"]: item for item in probe.PROBES}
    for name, url in expected.items():
        assert by_name[name]["url"] == url
        assert by_name[name]["required"] is False
        assert url.startswith("https://")


def test_grs_detail_link_summary_counts_file_like_links_without_exposing_urls():
    body = (
        b'<html><body><a href="/en/arcview.xhtml?eid=123">record</a>'
        b'<a href="/download/scan.pdf">scan</a><a href="/search.xhtml">search</a></body></html>'
    )
    summary = probe._detail_link_summary(body)
    assert summary == {"is_html": True, "anchor_links": 3, "file_like_links": 1, "asset_types": {"pdf": 1}}
    assert "scan.pdf" not in str(summary)


def test_grs_detail_probe_only_accepts_official_https_host():
    assert probe._is_grs_https_url("https://search.grs.gov.hk/en/arcview.xhtml?eid=123")
    assert not probe._is_grs_https_url("http://search.grs.gov.hk/en/arcview.xhtml?eid=123")
    assert not probe._is_grs_https_url("https://example.org/record.pdf")




def test_hong_kong_memory_terms_and_official_documents_are_optional_https_probes():
    expected = {
        "Hong Kong Memory official terms": (
            "https://www.hkmemory.hk/en/terms_of_use.html", "Terms of use"
        ),
        "Hong Kong Memory pre-war official documents collection": (
            "https://www.hkmemory.hk/en/collections-education-official_documents.html",
            "Official documents",
        ),
    }
    by_name = {item["name"]: item for item in probe.PROBES}
    for name, (url, marker) in expected.items():
        assert name in by_name
        assert by_name[name]["url"] == url
        assert by_name[name]["shape"] == marker
        assert by_name[name]["format"] == "html"
        assert by_name[name]["required"] is False
        assert url.startswith("https://")




def test_tna_live_probe_inspects_first_record_detail_without_fetching_files(monkeypatch):
    spec = next(item for item in probe.PROBES if item["name"] == "UK National Archives Discovery API")

    class Response:
        status = 200
        headers = {"Content-Type": "application/json"}

        def __enter__(self):
            return self

        def __exit__(self, *_):
            return False

        def read(self, limit):
            return b'{"records": [{"id": "123", "reference": "CO 129"}]}'

    monkeypatch.setattr(probe.urllib.request, "urlopen", lambda *args, **kwargs: Response())
    seen = {}

    def inspect(url, timeout=15):
        seen["url"] = url
        return "detail HTTP 200; file-like/asset links=2 (types=pdf:2); no files fetched"

    monkeypatch.setattr(probe, "probe_tna_record_detail", inspect)
    ok, detail = probe.probe(spec)
    assert ok
    assert seen["url"] == "https://discovery.nationalarchives.gov.uk/details/r/123"
    assert "first record detail: detail HTTP 200" in detail
    assert "no files fetched" in detail


def test_tna_detail_probe_only_accepts_official_https_host():
    assert probe._is_https_host_url(
        "https://discovery.nationalarchives.gov.uk/details/r/123",
        "discovery.nationalarchives.gov.uk",
    )
    assert not probe._is_https_host_url(
        "http://discovery.nationalarchives.gov.uk/details/r/123",
        "discovery.nationalarchives.gov.uk",
    )
    assert not probe._is_https_host_url(
        "https://example.org/details/r/123",
        "discovery.nationalarchives.gov.uk",
    )




def test_detail_probe_reports_shape_for_accepted_html_without_following_assets(monkeypatch):
    class Response:
        status = 202
        headers = {"Content-Type": "text/html"}

        def __enter__(self):
            return self

        def __exit__(self, *_):
            return False

        def read(self, limit):
            return b'<html><a href="/record.pdf">record</a></html>'

    class Opener:
        def open(self, request, timeout=15):
            return Response()

    monkeypatch.setattr(probe.urllib.request, "build_opener", lambda *args: Opener())
    detail = probe.probe_record_detail(
        "https://discovery.nationalarchives.gov.uk/details/r/123",
        "discovery.nationalarchives.gov.uk",
    )
    assert "detail HTTP 202" in detail
    assert "anchor links=1" in detail
    assert "file-like/asset links=1 (types=pdf:1)" in detail
    assert "; response; no files fetched" in detail
    assert "no files fetched" in detail




def test_legislation_gov_uk_known_hong_kong_act_is_an_optional_https_probe():
    spec = next(
        item for item in probe.PROBES
        if item["name"] == "Legislation.gov.uk — British Nationality (Hong Kong) Act 1990 text"
    )
    assert spec["url"] == "https://www.legislation.gov.uk/ukpga/1990/34"
    assert spec["format"] == "html"
    assert spec["shape"] == "British Nationality (Hong Kong) Act 1990"
    assert spec["required"] is False


def test_legislation_title_search_is_an_optional_https_probe():
    spec = next(
        item for item in probe.PROBES
        if item["name"] == "Legislation.gov.uk title search for Hong Kong Act"
    )
    assert spec["url"] == (
        "https://www.legislation.gov.uk/search?title="
        "British+Nationality+Act+1990+Hong+Kong"
    )
    assert spec["format"] == "html"
    assert spec["shape"] == "British Nationality (Hong Kong) Act 1990"
    assert spec["required"] is False


def test_source_probes_respect_five_second_same_host_delay(monkeypatch):
    monkeypatch.setattr(probe, "PROBES", [
        {"name": "first", "required": False, "url": "https://example.org/a"},
        {"name": "second", "required": False, "url": "https://example.org/b"},
    ])
    clock = iter([10.0, 10.0, 10.0])
    monkeypatch.setattr(probe.time, "monotonic", lambda: next(clock))
    sleeps = []
    monkeypatch.setattr(probe.time, "sleep", sleeps.append)
    monkeypatch.setattr(probe, "probe", lambda item, timeout=15: (True, "ok"))
    assert probe.main([]) == 0
    assert sleeps == [5]


def test_cuhk_repository_oai_endpoint_is_optional_metadata_probe():
    spec = next(item for item in probe.PROBES if item["name"] == "CUHK Digital Repository OAI-PMH")
    assert spec["url"] == "https://repository.lib.cuhk.edu.hk/oai?verb=Identify"
    assert spec["format"] == "xml"
    assert spec["shape"] == "OAI-PMH"
    assert spec["required"] is False


def test_pr_runs_tolerate_upstream_5xx_but_not_contract_breaks(monkeypatch):
    # Failed PR checks 2026-12-26 (research #176, #177): TNA Discovery answered 503 and blocked unrelated PRs.
    monkeypatch.setattr(probe, "PROBES", [{"name": "required", "required": True}])
    monkeypatch.setattr(probe, "probe", lambda item, timeout=15: (False, "HTTPError: HTTP Error 503: Service Temporarily Unavailable"))
    assert probe.main(["--strict"]) == 1
    assert probe.main(["--strict", "--tolerate-upstream-outage"]) == 0
    for detail in ("HTTP 404", "unexpected JSON response shape", "URLError: <urlopen error [SSL: CERTIFICATE_VERIFY_FAILED]>"):
        monkeypatch.setattr(probe, "probe", lambda item, timeout=15, d=detail: (False, d))
        assert probe.main(["--strict", "--tolerate-upstream-outage"]) == 1
