#!/usr/bin/env python3
"""Probe public source API endpoints from the current runtime without retaining source content.

This is a connectivity/schema smoke test, not a historical search and not permission to
send retrieved material to an AI service. Use --strict in CI/manual workflow to fail if
any endpoint is unreachable or returns an unexpected response shape.
"""
import argparse
import json
import re
import time
from html import unescape as html_unescape
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from urllib.parse import urlsplit

from grs_catalogue import parse_grs_catalogue_results

USER_AGENT = "hk-history-research-source-probe/1.0 (+https://github.com/zenkio/hk-history-research)"
MAX_BYTES = 64 * 1024
MIN_HOST_INTERVAL_SECONDS = 5
GRS_HOST = "search.grs.gov.hk"


def _is_https_host_url(url, host):
    parsed = urlsplit(url)
    return parsed.scheme == "https" and parsed.hostname == host


def _is_grs_https_url(url):
    return _is_https_host_url(url, GRS_HOST)


def _detail_link_summary(body):
    """Summarise only link counts/types from a bounded archive detail HTML sample."""
    decoded = body.decode("utf-8", errors="replace")
    hrefs = re.findall(r"""(?i)\bhref\s*=\s*["']([^"']+)["']""", decoded)
    asset_links = []
    asset_types = {}
    extensions = (".pdf", ".jpg", ".jpeg", ".png", ".tif", ".tiff", ".jp2", ".djvu")
    for href in hrefs:
        normalized = html_unescape(href).casefold()
        path = urlsplit(normalized).path
        extension = next((item[1:] for item in extensions if path.endswith(item)), None)
        if extension:
            asset_links.append(path)
            asset_types[extension] = asset_types.get(extension, 0) + 1
        elif re.search(r"(?:download|attachment|scan|digitalobject)", normalized):
            asset_links.append(path)
            asset_types["other"] = asset_types.get("other", 0) + 1
    return {
        "is_html": "<html" in decoded.casefold(),
        "anchor_links": len(hrefs),
        "file_like_links": len(asset_links),
        "asset_types": asset_types,
    }


class _SameHostRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Follow redirects only when they remain on the approved HTTPS host."""

    def __init__(self, allowed_host):
        super().__init__()
        self.allowed_host = allowed_host

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if not _is_https_host_url(newurl, self.allowed_host):
            raise urllib.error.HTTPError(
                req.full_url, code, "redirect outside approved HTTPS host", headers, fp
            )
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def probe_record_detail(url, allowed_host, timeout=15):
    """Inspect one record-detail HTML sample; never fetch linked PDFs or images."""
    if not _is_https_host_url(url, allowed_host):
        return f"detail page skipped: URL is not on approved HTTPS host {allowed_host}"
    request = urllib.request.Request(
        url, headers={"User-Agent": USER_AGENT, "Accept": "text/html"}
    )
    opener = urllib.request.build_opener(_SameHostRedirectHandler(allowed_host))
    try:
        with opener.open(request, timeout=timeout) as response:
            body = response.read(MAX_BYTES + 1)
            status = getattr(response, "status", 200)
            content_type = response.headers.get("Content-Type", "")
            sample = body[:MAX_BYTES]
            summary = _detail_link_summary(sample)
            asset_types = ",".join(f"{kind}:{count}" for kind, count in sorted(summary["asset_types"].items())) or "none"
            response_note = "non-success HTTP response" if status < 200 or status >= 300 else "response"
            html_note = "" if summary["is_html"] else "; unexpected non-HTML response"
            return (
                f"detail HTTP {status}; {content_type or 'content type unknown'}; "
                f"inspected {len(sample)} bounded bytes; anchor links={summary['anchor_links']}; "
                f"file-like/asset links={summary['file_like_links']} (types={asset_types}); "
                f"{response_note}{html_note}; no files fetched"
            )
    except (OSError, TimeoutError, urllib.error.URLError, ValueError) as exc:
        return f"detail probe unavailable: {type(exc).__name__}: {str(exc)[:120]}"


def probe_grs_record_detail(url, timeout=15):
    return probe_record_detail(url, GRS_HOST, timeout=timeout)


def probe_tna_record_detail(url, timeout=15):
    return probe_record_detail(url, "discovery.nationalarchives.gov.uk", timeout=timeout)



PROBES = [
    {
        "name": "Hong Kong Public Libraries MMIS legacy hostname", "required": False,
        "url": "https://mmis.hkpl.gov.hk/",
        "format": "html",
        "shape": "Multimedia Information System",
    },
    {
        "name": "HKPL Digital Collection (current MMIS successor)", "required": False,
        "url": "https://sls.hkpl.gov.hk/digital-collection/en/",
        "format": "html",
        "shape": "Digital Collection",
    },
    {
        "name": "Hong Kong Memory official terms", "required": False,
        "url": "https://www.hkmemory.hk/en/terms_of_use.html",
        "format": "html",
        "shape": "Terms of use",
    },
    {
        "name": "Hong Kong Memory pre-war official documents collection", "required": False,
        "url": "https://www.hkmemory.hk/en/collections-education-official_documents.html",
        "format": "html",
        "shape": "Official documents",
    },
    {
        "name": "HKU Scholars Hub OAI-PMH", "required": False,
        "url": "https://hub.hku.hk/oai/request?verb=Identify",
        "format": "xml",
        "shape": "OAI-PMH",
    },

    {
        "name": "CUHK Digital Repository OAI-PMH", "required": False,
        "url": "https://repository.lib.cuhk.edu.hk/oai?verb=Identify",
        "format": "xml",
        "shape": "OAI-PMH",
    },    {
        "name": "Hong Kong Government Records Service catalogue", "required": False,
        "url": "https://search.grs.gov.hk/en/search.xhtml?q=Hong%20Kong",
        "format": "html",
        "shape": "Search Results",
    },
    {
        "name": "HKUL DigitalRepository OAI-PMH candidate endpoint", "required": False,
        "url": "https://digitalrepository.lib.hku.hk/oai2?verb=Identify",
        "format": "xml",
        "shape": "OAI-PMH",
    },
    {
        "name": "HK Historical Laws Omeka API", "required": False,
        "url": "https://oelawhk.lib.hku.hk/api/items?per_page=1",
        "format": "json",
        "shape": "list",
    },
    {
        "name": "LegCo Hansard open data", "required": False,
        "url": "https://app.legco.gov.hk/OpenData/HansardDB/Hansard?$top=1&$format=json",
        "format": "json",
        "shape": "value",
    },
    {
        "name": "LegCo Bills open data (bills since 1844)", "required": False,
        "url": "https://app.legco.gov.hk/BillsDB/odata/Vbills?$top=1&$format=json",
        "format": "json",
        "shape": "value",
    },
    {
        "name": "LegCo Hansard API documentation", "required": False,
        "url": "https://www.legco.gov.hk/en/open-legco/open-data/hansard-database.html",
        "format": "html",
        "shape": "Database on Official Record of Proceedings",
    },
    {
        "name": "Legislation.gov.uk — British Nationality (Hong Kong) Act 1990 text", "required": False,
        "url": "https://www.legislation.gov.uk/ukpga/1990/34",
        "format": "html",
        "shape": "British Nationality (Hong Kong) Act 1990",
    },
    {
        "name": "Legislation.gov.uk title search for Hong Kong Act", "required": False,
        "url": "https://www.legislation.gov.uk/search?title=British+Nationality+Act+1990+Hong+Kong",
        "format": "html",
        "shape": "British Nationality (Hong Kong) Act 1990",
    },
    {
        "name": "UK National Archives Discovery API", "required": True,
        "url": "https://discovery.nationalarchives.gov.uk/API/search/records?sps.searchQuery=Hong%20Kong&sps.resultsPageSize=1&sps.heldByCode=TNA",
        "format": "json",
        "shape": "records",
    },
]


def inspect_response(probe, status, content_type, body):
    if status < 200 or status >= 300:
        return False, f"HTTP {status}"
    if not body:
        return False, "empty response"
    try:
        if probe["format"] == "xml":
            root = ET.fromstring(body)
            ok = probe["shape"] in root.tag
        elif probe["format"] == "html":
            decoded = body.decode("utf-8", errors="replace")
            page = decoded.casefold()
            ok = "<html" in page and probe["shape"].casefold() in page
            if not ok:
                title_match = re.search(r"<title[^>]*>(.*?)</title>", decoded, flags=re.I | re.S)
                title = re.sub(r"<[^>]+>", " ", title_match.group(1)).strip()[:120] if title_match else "no title tag"
                return False, f"unexpected HTML response shape; title={title!r}"
        else:
            data = json.loads(body.decode("utf-8"))
            if probe["shape"] == "list":
                ok = isinstance(data, list)
            else:
                ok = isinstance(data, dict) and any(str(key).casefold() == probe["shape"].casefold() for key in data)
        if not ok:
            return False, f"unexpected {probe['format'].upper()} response shape"
    except (ValueError, ET.ParseError, UnicodeError) as exc:
        return False, f"invalid {probe['format'].upper()} response: {type(exc).__name__}"
    return True, f"HTTP {status}; {content_type or 'content type unknown'}; {len(body)} bytes"


def inspect_bounded_response(probe_spec, status, content_type, body):
    """Validate response shape within the byte budget; HTML probes need only a bounded sample."""
    if len(body) > MAX_BYTES:
        if probe_spec.get("format") == "html":
            ok, detail = inspect_response(probe_spec, status, content_type, body[:MAX_BYTES])
            if ok:
                return True, f"{detail}; inspected first {MAX_BYTES} bytes only (response truncated)"
        return False, f"response exceeded {MAX_BYTES} byte safety limit"
    return inspect_response(probe_spec, status, content_type, body)


def probe(probe_spec, timeout=15):
    request = urllib.request.Request(
        probe_spec["url"],
        headers={"User-Agent": USER_AGENT, "Accept": "application/json, application/xml, text/xml, text/html"},
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            body = response.read(MAX_BYTES + 1)
            ok, detail = inspect_bounded_response(
                probe_spec,
                getattr(response, "status", 200),
                response.headers.get("Content-Type", ""),
                body,
            )
            if probe_spec.get("name") == "Hong Kong Government Records Service catalogue" and ok:
                sample = body[:MAX_BYTES].decode("utf-8", errors="replace")
                candidates = parse_grs_catalogue_results(sample, "Hong Kong")
                count = len(candidates)
                if count == 0:
                    return False, f"{detail}; parser found 0 metadata-only record links in bounded sample"
                detail_probe = probe_grs_record_detail(candidates[0]["url"], timeout=timeout)
                return True, f"{detail}; parser found {count} metadata-only record link(s) in bounded sample; first record detail: {detail_probe}"
            if probe_spec.get("name") == "UK National Archives Discovery API" and ok:
                data = json.loads(body[:MAX_BYTES].decode("utf-8", errors="replace"))
                records = data.get("records") or data.get("Records") or []
                if records:
                    first = records[0]
                    identifier = first.get("id") or first.get("Id")
                    if identifier:
                        url = f"https://discovery.nationalarchives.gov.uk/details/r/{identifier}"
                        detail_probe = probe_tna_record_detail(url, timeout=timeout)
                        return True, f"{detail}; first record detail: {detail_probe}"
            return ok, detail
    except (OSError, TimeoutError, urllib.error.URLError, ValueError) as exc:
        return False, f"{type(exc).__name__}: {str(exc)[:160]}"


def is_upstream_outage(detail):
    """True when the source answered HTTP 5xx: the service is down, its contract did not change."""
    return bool(re.match(r"HTTPError: HTTP Error 5\d\d\b", detail or "")) or bool(re.match(r"HTTP 5\d\d\b", detail or ""))


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--strict", action="store_true", help="exit non-zero if any required probe fails")
    parser.add_argument("--timeout", type=int, default=15)
    parser.add_argument("--tolerate-upstream-outage", action="store_true",
                        help="report a required probe that gets HTTP 5xx as UNAVAILABLE (warning) instead of failing; "
                             "4xx, wrong shape and other errors still fail")
    args = parser.parse_args(argv)
    required_total = sum(1 for item in PROBES if item.get("required", True))
    required_failures = optional_failures = required_passes = optional_passes = 0
    last_host = None
    last_request_started_at = None
    for item in PROBES:
        host = urlsplit(item.get("url", "")).hostname
        if host and host == last_host and last_request_started_at is not None:
            elapsed = time.monotonic() - last_request_started_at
            if elapsed < MIN_HOST_INTERVAL_SECONDS:
                time.sleep(MIN_HOST_INTERVAL_SECONDS - elapsed)
        last_request_started_at = time.monotonic() if host else None
        last_host = host
        ok, detail = probe(item, timeout=args.timeout)
        required = item.get("required", True)
        outage = (not ok and required and args.tolerate_upstream_outage and is_upstream_outage(detail))
        status = "PASS" if ok else ("WARN" if outage or not required else "FAIL")
        if outage:
            detail += " (upstream outage tolerated; not a change in the endpoint's contract)"
        print(f'{status} | {item["name"]} | {detail}')
        if required:
            required_passes += int(ok)
            required_failures += int(not ok and not outage)
            optional_failures += int(outage)
        else:
            optional_passes += int(ok)
            optional_failures += int(not ok)
    print(f"Required endpoints: {required_passes}/{required_total} passed")
    print(f"Optional probes: {optional_passes}/{len(PROBES) - required_total} passed; {optional_failures} warning(s)")
    return 1 if args.strict and required_failures else 0

if __name__ == "__main__":
    raise SystemExit(main())
