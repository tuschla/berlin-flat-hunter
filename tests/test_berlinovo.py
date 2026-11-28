"""Tests for the berlinovo crawler"""
import json
import os
import re
import unittest

import requests_mock as req_mock
from bs4 import BeautifulSoup

from berlin_flat_hunter.crawlers import berlinovo
from berlin_flat_hunter.crawlers.berlinovo import Berlinovo
from berlin_flat_hunter.crawlers.common import listing_id

_FIXTURES = os.path.join(os.path.dirname(__file__), "fixtures")
# Captured 2026-11-28 from https://www.berlinovo.de/de/wohnungen/suche (page 1
# of 14, 134 Ergebnisse) and its last page ``?page=13`` (4 cards, no next link).
SEARCH_P1 = os.path.join(_FIXTURES, "berlinovo_search_p1.html")
SEARCH_LAST = os.path.join(_FIXTURES, "berlinovo_search_last.html")
# Captured 2026-11-28: the same search narrowed to a Warmmiete of 1 to 2 EUR,
# which renders the site's zero-result state.
EMPTY = os.path.join(_FIXTURES, "berlinovo_empty.html")
# Captured 2026-11-28: Sucuri's 403 page for the python-requests User-Agent.
BLOCKED = os.path.join(_FIXTURES, "berlinovo_blocked.html")
# Captured 2026-11-28 from
# https://www.berlinovo.de/de/wohnung-id/3010-2129-62?_format=json
NODE_JSON = os.path.join(_FIXTURES, "berlinovo_node.json")

SEARCH_URL = "https://www.berlinovo.de/de/wohnungen/suche"
PAGE2_URL = "https://www.berlinovo.de/de/wohnungen/suche?page=1"
FIRST_URL = "https://www.berlinovo.de/de/wohnung-id/3010-2129-62"
DETAIL_RE = re.compile(r"https://www\.berlinovo\.de/de/wohnung-id/[^?]+\?_format=json$")
# Any other listing's node JSON.
OTHER_NODE = {"field_net_area": [{"value": 50}], "field_net_rent": [{"value": 400.5}]}


class FakeConfig:
    def captcha_enabled(self):
        return False

    def use_proxy(self):
        return False


def _read(path):
    with open(path, encoding="utf-8") as f:
        return f.read()


def _card(n, href, node_type="apartment", rent="700"):
    return (f'<article class="node node--type-{node_type} node--view-mode-list-teaser">'
            f'<span class="field--name-title"><a href="{href}">T{n}</a></span>'
            f'<div class="field--name-field-total-rent"><div content="{rent}" '
            f'class="field__item">x</div></div></article>')


def _page(cards, count, next_href=None):
    nav = (f'<a class="page-link" href="{next_href}" rel="next">next</a>'
           if next_href else "")
    return (f'<html><body><span class="source-summary-count count-{count}">'
            f'{count} Ergebnisse gefunden</span>{cards}{nav}</body></html>')


def _mock_details(m):
    """Node JSON for every listing: the captured one for FIRST_URL, a stub for
    the rest. requests_mock tries the latest registration first."""
    m.get(DETAIL_RE, json=OTHER_NODE)
    m.get(f"{FIRST_URL}?_format=json", text=_read(NODE_JSON))


def _list_requests(m):
    return [r.url for r in m.request_history if "_format=json" not in r.url]


class TestBerlinovoParsing(unittest.TestCase):

    def setUp(self):
        self.crawler = Berlinovo(FakeConfig())

    def _crawl_p1_only(self):
        with req_mock.Mocker() as m:
            m.get(SEARCH_URL, text=_read(SEARCH_P1), complete_qs=True)
            _mock_details(m)
            return self.crawler.get_results(SEARCH_URL, max_pages=1)

    def test_parses_ten_cards(self):
        results = self._crawl_p1_only()
        self.assertEqual(len(results), 10)
        self.assertEqual(len({r["id"] for r in results}), 10)
        for r in results:
            self.assertTrue(r["url"].startswith("https://www.berlinovo.de/de/wohnung-id/"))
            self.assertEqual(r["id"], listing_id(r["url"]))
            self.assertEqual(r["crawler"], "Berlinovo")
            for key in ("title", "address", "rooms", "price", "image"):
                self.assertTrue(r[key], f"{key} empty for {r['url']}")

    def test_first_listing_fully_parsed(self):
        first = self._crawl_p1_only()[0]
        self.assertEqual(first, {
            "id": listing_id(FIRST_URL),
            "url": FIRST_URL,
            "image": ("https://www.berlinovo.de/sites/default/files/styles/list_teaser/"
                      "public/images/wohnungen/berlinovo_89c556c7-bd31-4860-a9bd-"
                      "8498fd5169dd.jpg?itok=fYkVlv79"),
            "title": ('Nur mit WBS 100-140 und dem Hinweis "ältere Menschen" - '
                      'vorzeitig verfügbar!'),
            "address": "Beerbaumstr. 27, 13125 Berlin",
            "rooms": "2 Zimmer",
            # From the node JSON: field_net_area and field_net_rent.
            "size": "54.19 m²",
            "price": "698 €",
            "price_cold": "493 €",
            "price_warm": "698 €",
            "crawler": "Berlinovo",
        })

    def test_fractional_rent_kept(self):
        # Card 4 of page 1: Warmmiete 660,92 €.
        results = self._crawl_p1_only()
        self.assertEqual(results[3]["price"], "660,92 €")
        self.assertEqual(results[3]["size"], "50 m²")
        self.assertEqual(results[3]["price_cold"], "400,50 €")

    def test_temporary_apartment_card_skipped(self):
        html = _page(_card(1, "/de/apartments/x", node_type="temporary-apartment")
                     + _card(2, "/wohnung-id/1-2-3"), 2)
        entries = self.crawler.extract_data(BeautifulSoup(html, "lxml"))
        self.assertEqual([e["url"] for e in entries],
                         ["https://www.berlinovo.de/de/wohnung-id/1-2-3"])

    def test_extract_data_on_empty_soup(self):
        self.assertEqual(
            self.crawler.extract_data(BeautifulSoup("<html></html>", "lxml")), [])

    def test_url_pattern(self):
        self.assertIsNotNone(self.crawler.URL_PATTERN.match(SEARCH_URL))
        self.assertIsNone(self.crawler.URL_PATTERN.match("https://www.gesobau.de/"))


class TestBerlinovoPagination(unittest.TestCase):

    def setUp(self):
        self.crawler = Berlinovo(FakeConfig())

    def test_follows_next_link_to_last_page(self):
        with req_mock.Mocker() as m:
            m.get(SEARCH_URL, text=_read(SEARCH_P1), complete_qs=True)
            m.get(PAGE2_URL, text=_read(SEARCH_LAST), complete_qs=True)
            _mock_details(m)
            with self.assertLogs("flathunt", level="WARNING") as cm:
                results = self.crawler.get_results(SEARCH_URL)
            urls = _list_requests(m)
        # The last page links no further, so the crawl stops there.
        self.assertEqual(urls, [SEARCH_URL, PAGE2_URL])
        self.assertEqual(len(results), 14)
        self.assertEqual(len({r["id"] for r in results}), 14)
        self.assertEqual(results[-1]["url"],
                         "https://www.berlinovo.de/de/wohnung-id/1100-2505-1504")
        # Two of 14 pages stitched together: short of the 134 page 1 reports.
        self.assertTrue(any("134 Ergebnisse" in line for line in cm.output))

    def test_max_pages_respected_without_shortfall_warning(self):
        with req_mock.Mocker() as m:
            m.get(SEARCH_URL, text=_read(SEARCH_P1), complete_qs=True)
            _mock_details(m)
            with self.assertNoLogs("flathunt", level="WARNING"):
                results = self.crawler.get_results(SEARCH_URL, max_pages=1)
            self.assertEqual(_list_requests(m), [SEARCH_URL])
        self.assertEqual(len(results), 10)

    def test_full_crawl_matching_count_is_quiet(self):
        p1 = _page(_card(1, "/wohnung-id/a"), 2, next_href="/de/wohnungen/suche?page=1")
        p2 = _page(_card(2, "/wohnung-id/b"), 2)
        with req_mock.Mocker() as m:
            m.get(SEARCH_URL, text=p1, complete_qs=True)
            m.get(PAGE2_URL, text=p2, complete_qs=True)
            m.get(DETAIL_RE, json=OTHER_NODE)
            with self.assertNoLogs("flathunt", level="WARNING"):
                results = self.crawler.get_results(SEARCH_URL)
        self.assertEqual(len(results), 2)

    def test_runaway_pagination_stops_at_page_cap(self):
        def page(request, context):
            n = int(request.qs.get("page", ["0"])[0])
            return _page(_card(n, f"/wohnung-id/{n}"), 9999,
                         next_href=f"/de/wohnungen/suche?page={n + 1}")
        with req_mock.Mocker() as m:
            m.get(re.compile(r"/de/wohnungen/suche"), text=page)
            m.get(DETAIL_RE, json=OTHER_NODE)
            with self.assertLogs("flathunt", level="WARNING") as cm:
                results = self.crawler.get_results(SEARCH_URL)
            calls = len(_list_requests(m))
        self.assertEqual(calls, berlinovo._MAX_PAGES)
        self.assertEqual(len(results), berlinovo._MAX_PAGES)
        self.assertTrue(any("page cap" in line for line in cm.output))

    def test_stops_when_page_yields_nothing_new(self):
        with req_mock.Mocker() as m:
            m.get(SEARCH_URL, text=_read(SEARCH_P1), complete_qs=True)
            m.get(PAGE2_URL, text=_read(SEARCH_P1), complete_qs=True)
            _mock_details(m)
            with self.assertLogs("flathunt", level="WARNING"):
                results = self.crawler.get_results(SEARCH_URL)
            self.assertEqual(_list_requests(m), [SEARCH_URL, PAGE2_URL])
        self.assertEqual(len(results), 10)


class TestBerlinovoEmptyAndBlocked(unittest.TestCase):

    def setUp(self):
        self.crawler = Berlinovo(FakeConfig())

    def test_site_reported_empty(self):
        with req_mock.Mocker() as m:
            m.get(SEARCH_URL, text=_read(EMPTY))
            results = self.crawler.get_results(SEARCH_URL)
            self.assertEqual(m.call_count, 1)
        self.assertEqual(results, [])
        self.assertTrue(self.crawler.last_crawl_site_reported_empty)

    def test_flag_resets_on_next_crawl(self):
        with req_mock.Mocker() as m:
            m.get(SEARCH_URL, [{"text": _read(EMPTY)},
                               {"text": _read(SEARCH_P1)}], complete_qs=True)
            _mock_details(m)
            self.crawler.get_results(SEARCH_URL)
            results = self.crawler.get_results(SEARCH_URL, max_pages=1)
        self.assertFalse(self.crawler.last_crawl_site_reported_empty)
        self.assertEqual(len(results), 10)

    def test_firewall_block_is_an_empty_crawl(self):
        with req_mock.Mocker() as m:
            m.get(SEARCH_URL, text=_read(BLOCKED), status_code=403)
            with self.assertLogs("flathunt", level="WARNING") as cm:
                results = self.crawler.get_results(SEARCH_URL)
        self.assertEqual(results, [])
        # A block must reach the schema monitor as a failed crawl, not a quiet day.
        self.assertFalse(self.crawler.last_crawl_site_reported_empty)
        self.assertTrue(any("HTTP 403" in line for line in cm.output))

    def test_page_without_results_view_warns(self):
        with req_mock.Mocker() as m:
            m.get(SEARCH_URL, text="<html><body>Wartung</body></html>")
            with self.assertLogs("flathunt", level="WARNING") as cm:
                results = self.crawler.get_results(SEARCH_URL)
        self.assertEqual(results, [])
        self.assertFalse(self.crawler.last_crawl_site_reported_empty)
        self.assertTrue(any("no result count" in line for line in cm.output))


class TestBerlinovoDetails(unittest.TestCase):

    def setUp(self):
        self.crawler = Berlinovo(FakeConfig())
        self.list_html = _page(_card(1, "/wohnung-id/a") + _card(2, "/wohnung-id/b"), 2)

    def test_details_cached_across_crawls(self):
        with req_mock.Mocker() as m:
            m.get(SEARCH_URL, text=self.list_html)
            m.get(DETAIL_RE, json=OTHER_NODE)
            self.crawler.get_results(SEARCH_URL)
            first = m.call_count
            results = self.crawler.get_results(SEARCH_URL)
            second = m.call_count - first
        self.assertEqual(first, 3)
        self.assertEqual(second, 1)
        self.assertEqual([r["size"] for r in results], ["50 m²", "50 m²"])

    def test_failed_detail_leaves_fields_empty_and_retries(self):
        bad = "https://www.berlinovo.de/de/wohnung-id/b?_format=json"
        with req_mock.Mocker() as m:
            m.get(SEARCH_URL, text=self.list_html)
            m.get(DETAIL_RE, json=OTHER_NODE)
            m.get(bad, [{"status_code": 404}, {"json": OTHER_NODE}])
            with self.assertLogs("flathunt", level="WARNING") as cm:
                results = self.crawler.get_results(SEARCH_URL)
            self.assertEqual((results[1]["size"], results[1]["price_cold"]), ("", ""))
            self.assertEqual(results[1]["price"], "700 €")
            self.assertTrue(any("1 of 2 listings" in line for line in cm.output))
            results = self.crawler.get_results(SEARCH_URL)
            detail_calls = [r.url for r in m.request_history if "_format=json" in r.url]
        self.assertEqual(results[1]["size"], "50 m²")
        self.assertEqual(detail_calls.count(bad), 2)

    def test_cache_drops_listings_no_longer_listed(self):
        with req_mock.Mocker() as m:
            m.get(SEARCH_URL, [{"text": self.list_html},
                               {"text": _page(_card(1, "/wohnung-id/a"), 1)}])
            m.get(DETAIL_RE, json=OTHER_NODE)
            self.crawler.get_results(SEARCH_URL)
            self.crawler.get_results(SEARCH_URL)
        self.assertEqual(list(self.crawler._details),
                         ["https://www.berlinovo.de/de/wohnung-id/a"])

    def test_node_json_fixture_values(self):
        node = json.loads(_read(NODE_JSON))
        self.assertEqual(berlinovo._field_value(node, "field_net_area"), 54.19)
        self.assertIsNone(berlinovo._field_value(node, "field_bruttokaltmiete"))


if __name__ == "__main__":
    unittest.main()
