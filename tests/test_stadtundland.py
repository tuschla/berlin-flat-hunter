"""Tests for the STADT UND LAND crawler"""
import json
import os
import unittest

import requests_mock as req_mock
from bs4 import BeautifulSoup

from berlin_flat_hunter.crawlers import stadtundland
from berlin_flat_hunter.crawlers.common import listing_id, url_slug
from berlin_flat_hunter.crawlers.stadtundland import API_URL, StadtUndLand

_FIXTURES = os.path.join(os.path.dirname(__file__), "fixtures")
# Raw responses captured 2026-11-28 from POST
# https://d2396ha8oiavw0.cloudfront.net/sul-main/immoSearch with the JSON bodies
# {"cat": "wohnung", "offset": 0|10|20|30} (the calls the Wohnungssuche at
# https://www.stadtundland.de/wohnungssuche makes). 39 flats in total.
PAGES = [os.path.join(_FIXTURES, f"stadtundland_p{n}.json") for n in range(1, 5)]
SEARCH_URL = "https://www.stadtundland.de/wohnungssuche"
TOTAL = 39


class FakeConfig:
    def captcha_enabled(self):
        return False
    def use_proxy(self):
        return False


def _page(n: int) -> dict:
    with open(PAGES[n], encoding="utf-8") as f:
        return json.load(f)


def _by_offset(request, context):
    """Serve the captured page matching the request's offset, like the API."""
    offset = request.json()["offset"]
    if offset % 10 or offset // 10 >= len(PAGES):
        return {"data": [], "count": TOTAL}
    return _page(offset // 10)


def _flat(n: int, **overrides) -> dict:
    item = {
        "headline": f"Wohnung {n}",
        "address": {"postal_code": "12487", "city": "Berlin",
                    "street": "Teststr.", "house_number": str(n)},
        "details": {"immoNumber": f"1001/0001/{n:05d}", "immoType": "wohnung",
                    "livingSpace": "50.00", "rooms": "2.00"},
        "costs": {"coldRent": "500", "warmRent": "700", "totalRent": "700"},
    }
    item.update(overrides)
    return item


class TestStadtUndLandParsing(unittest.TestCase):

    def setUp(self):
        self.crawler = StadtUndLand(FakeConfig())

    def _crawl(self, max_pages=None):
        with req_mock.Mocker() as m:
            m.post(API_URL, json=_by_offset)
            results = self.crawler.get_results(SEARCH_URL, max_pages=max_pages)
            bodies = [r.json() for r in m.request_history]
            content_types = {r.headers.get("Content-Type") for r in m.request_history}
        return results, bodies, content_types

    def test_collects_every_flat_of_the_captured_pages(self):
        with self.assertNoLogs("flathunt", level="WARNING"):
            results, _, _ = self._crawl()
        self.assertEqual(len(results), TOTAL)
        self.assertEqual(len({r["id"] for r in results}), TOTAL)
        for r in results:
            self.assertEqual(r["id"], listing_id(r["url"]))
            self.assertRegex(r["url"],
                             r"^https://www\.stadtundland\.de/wohnungssuche/\d+%2F\d+%2F\d+$")
            self.assertEqual(r["crawler"], "StadtUndLand")
            for key in ("title", "address", "rooms", "size", "price", "price_warm",
                        "price_cold", "image"):
                self.assertTrue(r[key], f"{key} empty for {r['url']}")

    def test_first_listing_fully_parsed(self):
        results, _, _ = self._crawl()
        self.assertEqual(results[0], {
            "id": listing_id("https://www.stadtundland.de/wohnungssuche/1001%2F5156%2F00090"),
            "url": "https://www.stadtundland.de/wohnungssuche/1001%2F5156%2F00090",
            "image": "https://d2396ha8oiavw0.cloudfront.net/wohnungshelden/"
                     "stadt_und_land_b6b07051-735b-45d9-b4f6-940891ae8a4f.jpg",
            "title": "Geräumige 2-Zimmer-Wohnung mit separater Wohnküche",
            "address": "Vereinsstr. 12A, 12487 Berlin",
            "rooms": "2 Zimmer",
            "size": "72.68 m²",
            "price": "1.499,66 €",
            "price_cold": "1.216,66 €",
            "price_warm": "1.499,66 €",
            "crawler": "StadtUndLand",
        })

    def test_price_is_gesamtmiete_after_discount(self):
        # Porzer Str. 117 carries a Mietnachlass: warmRent 1.358,5, totalRent 851,11.
        results, _, _ = self._crawl()
        porzer = next(r for r in results if "Porzer" in r["title"])
        self.assertEqual(porzer["price"], "851,11 €")
        self.assertEqual(porzer["price_warm"], "851,11 €")
        self.assertEqual(porzer["price_cold"], "1.070,5 €")

    def test_id_keeps_the_whole_immo_number(self):
        # The encoded slashes keep url_slug from cutting the number to its
        # last part, which repeats across estates ("00090").
        results, _, _ = self._crawl()
        self.assertEqual(url_slug(results[0]["url"]), "1001%2F5156%2F00090")

    def test_requests_flats_as_json_and_pages_by_offset(self):
        _, bodies, content_types = self._crawl()
        # Stops once the offset reaches the reported count: no fifth call.
        self.assertEqual(bodies, [{"cat": "wohnung", "offset": o} for o in (0, 10, 20, 30)])
        self.assertEqual(content_types, {"application/json"})

    def test_max_pages_respected(self):
        with self.assertNoLogs("flathunt", level="WARNING"):
            results, bodies, _ = self._crawl(max_pages=1)
        self.assertEqual(len(bodies), 1)
        self.assertEqual(len(results), 10)

    def test_extract_data_is_unused(self):
        soup = BeautifulSoup("<html></html>", "html.parser")
        self.assertEqual(self.crawler.extract_data(soup), [])

    def test_url_pattern(self):
        self.assertIsNotNone(self.crawler.URL_PATTERN.match(SEARCH_URL))
        self.assertIsNone(self.crawler.URL_PATTERN.match("https://www.gesobau.de/"))


class TestStadtUndLandEdgeCases(unittest.TestCase):

    def setUp(self):
        self.crawler = StadtUndLand(FakeConfig())

    def test_runaway_paging_stops_at_page_cap(self):
        def endless(request, context):
            offset = request.json()["offset"]
            return {"data": [_flat(offset + i) for i in range(10)], "count": 100000}
        with req_mock.Mocker() as m:
            m.post(API_URL, json=endless)
            with self.assertLogs("flathunt", level="WARNING") as cm:
                results = self.crawler.get_results(SEARCH_URL)
            calls = m.call_count
        self.assertEqual(calls, stadtundland._MAX_PAGES)
        self.assertEqual(len(results), stadtundland._MAX_PAGES * 10)
        self.assertTrue(any("page cap" in line for line in cm.output))
        self.assertFalse(any("API reports" in line for line in cm.output))

    def test_ignored_offset_stops_and_reports_shortfall(self):
        with req_mock.Mocker() as m:
            m.post(API_URL, json=_page(0))
            with self.assertLogs("flathunt", level="WARNING") as cm:
                results = self.crawler.get_results(SEARCH_URL)
            calls = m.call_count
        self.assertEqual(calls, 2)
        self.assertEqual(len(results), 10)
        self.assertTrue(any("collected 10 flats but the API reports 39" in line
                            for line in cm.output))

    def test_non_flat_items_skipped(self):
        parking = _flat(2, headline="Gensweg 2, Garage",
                        details={"immoNumber": "1001/5147/42028", "immoType": "parken"})
        with req_mock.Mocker() as m:
            m.post(API_URL, json={"data": [_flat(1), parking], "count": 2})
            with self.assertLogs("flathunt", level="WARNING") as cm:
                results = self.crawler.get_results(SEARCH_URL)
        self.assertEqual([r["title"] for r in results], ["Wohnung 1"])
        self.assertTrue(any("API reports 2" in line for line in cm.output))

    def test_missing_image_and_amounts_are_empty(self):
        item = _flat(1, costs={"coldRent": "", "totalRent": "Auf Anfrage"})
        with req_mock.Mocker() as m:
            m.post(API_URL, json={"data": [item], "count": 1})
            results = self.crawler.get_results(SEARCH_URL)
        self.assertEqual(results[0]["image"], "")
        self.assertEqual(results[0]["price"], "")
        self.assertEqual(results[0]["price_warm"], "")
        self.assertEqual(results[0]["price_cold"], "")

    def test_site_reported_empty_returns_nothing_quietly(self):
        # A clean zero is an ordinary empty crawl: the schema monitor counts it.
        with req_mock.Mocker() as m:
            m.post(API_URL, json={"data": [], "count": 0})
            with self.assertNoLogs("flathunt", level="WARNING"):
                results = self.crawler.get_results(SEARCH_URL)
            calls = m.call_count
        self.assertEqual(results, [])
        self.assertEqual(calls, 1)
        self.assertFalse(getattr(self.crawler, "last_crawl_site_reported_empty", False))

    def test_blocked_request_returns_empty_with_warning(self):
        with req_mock.Mocker() as m:
            m.post(API_URL, status_code=403, text="<html>Request blocked</html>")
            with self.assertLogs("flathunt", level="WARNING") as cm:
                results = self.crawler.get_results(SEARCH_URL)
            calls = m.call_count
        self.assertEqual(results, [])
        self.assertEqual(calls, 1)
        self.assertTrue(any("HTTP 403" in line for line in cm.output))

    def test_html_instead_of_json_returns_empty_with_warning(self):
        with req_mock.Mocker() as m:
            m.post(API_URL, text="<html><body>Bitte warten</body></html>")
            with self.assertLogs("flathunt", level="WARNING") as cm:
                results = self.crawler.get_results(SEARCH_URL)
        self.assertEqual(results, [])
        self.assertTrue(any("invalid JSON" in line for line in cm.output))

    def test_unexpected_shape_returns_empty_with_warning(self):
        with req_mock.Mocker() as m:
            m.post(API_URL, status_code=200, json={"message": "Couldn't interpret search parameters"})
            with self.assertLogs("flathunt", level="WARNING") as cm:
                results = self.crawler.get_results(SEARCH_URL)
        self.assertEqual(results, [])
        self.assertTrue(any("unexpected response shape" in line for line in cm.output))

    def test_server_error_retried_once(self):
        with req_mock.Mocker() as m:
            m.post(API_URL, [{"status_code": 502, "text": "bad gateway"},
                             {"json": {"data": [_flat(1)], "count": 1}}])
            results = self.crawler.get_results(SEARCH_URL)
            calls = m.call_count
        self.assertEqual(calls, 2)
        self.assertEqual(len(results), 1)


if __name__ == "__main__":
    unittest.main()
