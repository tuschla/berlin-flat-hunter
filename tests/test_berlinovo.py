"""Tests for the berlinovo crawler"""
import json
import os
import re
import unittest

import requests
import requests_mock as req_mock

from berlin_flat_hunter.config import BerlinConfig
from berlin_flat_hunter.crawlers.berlinovo import API_URL, Berlinovo
from berlin_flat_hunter.filters.exclude_filter import ExcludeFilter
from berlin_flat_hunter.filters.wbs_filter import WbsFilter

_FIXTURES = os.path.join(os.path.dirname(__file__), "fixtures")
# Captured 2026-12-30 from https://www.berlinovo.de/de/json/apartments: 12 of
# 132 flats, with at most two images each.
APARTMENTS = os.path.join(_FIXTURES, "berlinovo_apartments.json")
# Captured 2026-12-30 (3010-2129-62: 2026-11-28) from
# https://www.berlinovo.de/de/wohnung-id/<key>?_format=json, cut to the fields
# around the ones the crawler reads and to the start of the description.
NODES = os.path.join(_FIXTURES, "berlinovo_nodes.json")
# Captured 2026-11-28: Sucuri's 403 page for the python-requests User-Agent.
BLOCKED = os.path.join(_FIXTURES, "berlinovo_blocked.html")

OLD_SEARCH_URL = "https://www.berlinovo.de/de/wohnungen/suche"
SEARCH_URL = "https://www.berlinovo.de/de/wohnen/mieter/wohnungssuche"
FLAT_URL = "https://www.berlinovo.de/de/wohnung-id/"
DETAIL_RE = re.compile(r"https://www\.berlinovo\.de/de/wohnung-id/[^?]+\?_format=json$")
# Any other listing's node JSON.
OTHER_NODE = {"field_net_rent": [{"value": 400.5}], "field_description": []}

# Ids the crawler of the old Drupal search gave these flats (its own output for
# the search pages captured 2026-11-28). They are in the profiles' "already
# seen" databases, so a different id would announce the flat a second time.
IDS_BEFORE_REBUILD = {
    "3012-2053-146": 2305714554,
    "3012-2133-71": 3489963909,
    "3033-2012-55": 4293991104,
    "3038-2014-414": 2049149430,
    "1814-2601-79": 194089732,
    "1100-2505-1509": 1500935719,
}


class FakeConfig:
    def captcha_enabled(self):
        return False

    def use_proxy(self):
        return False


def _read(path):
    with open(path, encoding="utf-8") as f:
        return f.read()


def _item(slug, **overrides):
    return {**json.loads(_read(APARTMENTS))[0], "url": f"/wohnung-id/{slug}", **overrides}


def _mock_details(m):
    """Node JSON for every listing: the captured ones, a stub for the rest.
    requests_mock tries the latest registration first."""
    m.get(DETAIL_RE, json=OTHER_NODE)
    for slug, node in json.loads(_read(NODES)).items():
        m.get(f"{FLAT_URL}{slug}?_format=json", json=node)


class BerlinovoTestCase(unittest.TestCase):

    def setUp(self):
        self.crawler = Berlinovo(FakeConfig())

    def _crawl(self, items=None, url=SEARCH_URL):
        """Crawl the given list items (default: the captured list)."""
        with req_mock.Mocker() as m:
            m.get(API_URL, text=_read(APARTMENTS) if items is None else json.dumps(items))
            _mock_details(m)
            return self.crawler.get_results(url)

    def _crawl_failing(self, **response):
        """Crawl a broken list response; returns the logged warnings."""
        with req_mock.Mocker() as m:
            m.get(API_URL, **response)
            with self.assertLogs("flathunt", level="WARNING") as cm:
                results = self.crawler.get_results(SEARCH_URL)
        self.assertEqual(results, [])
        # Must reach the schema monitor as a failed crawl, not a quiet day.
        self.assertFalse(self.crawler.last_crawl_site_reported_empty)
        return "\n".join(cm.output)


class TestBerlinovoParsing(BerlinovoTestCase):

    def test_parses_every_flat_quietly(self):
        with self.assertNoLogs("flathunt", level="WARNING"):
            results = self._crawl()
        self.assertEqual(len(results), 12)
        self.assertEqual(len({r["id"] for r in results}), 12)
        for r in results:
            self.assertTrue(r["url"].startswith(FLAT_URL))
            self.assertEqual(r["crawler"], "Berlinovo")
            for key in ("title", "address", "rooms", "size", "price", "price_cold", "image"):
                self.assertTrue(r[key], f"{key} empty for {r['url']}")
        self.assertFalse(self.crawler.last_crawl_site_reported_empty)

    def test_first_listing_fully_parsed(self):
        self.assertEqual(self._crawl()[0], {
            "id": 2206373894,
            "url": FLAT_URL + "3011-2203-52",
            "image": ("https://www.berlinovo.de/sites/default/files/styles/max_325x325/"
                      "public/images/wohnungen/berlinovo_452daec2-1430-42af-8017-"
                      "947340951c84.jpg?itok=Ey2NHgZ8"),
            "title": "Gemütliche 1,5 Zimmerwohnung im Hiltrud-Dudek-Weg 12 (mit Aufzug)",
            "address": "Hiltrud-Dudek-Weg 12, 12355 Berlin",
            "rooms": "1.50 Zimmer",
            "size": "44.06 m²",
            "price": "699 €",
            # From the node JSON: field_net_rent.
            "price_cold": "529 €",
            "price_warm": "699 €",
            "crawler": "Berlinovo",
        })

    def test_ids_unchanged_since_before_the_rebuild(self):
        ids = {r["url"].removeprefix(FLAT_URL): r["id"] for r in self._crawl()}
        for slug, old_id in IDS_BEFORE_REBUILD.items():
            self.assertEqual(ids[slug], old_id, slug)

    def test_language_prefix_does_not_change_the_url(self):
        results = self._crawl([_item("a"), _item("b", url="/de/wohnung-id/b")])
        self.assertEqual([r["url"] for r in results], [FLAT_URL + "a", FLAT_URL + "b"])

    def test_fractional_rent_and_escaped_title(self):
        by_slug = {r["url"].removeprefix(FLAT_URL): r for r in self._crawl()}
        self.assertEqual(by_slug["3033-2012-55"]["price"], "660,92 €")
        self.assertEqual(by_slug["3015-2062-37"]["title"],
                         'Nur mit WBS 100-140 und dem Hinweis "mit besonderem Wohnbedarf" '
                         "- Rosenthaler Weg 63, EG, LI")

    def test_flat_without_image(self):
        self.assertEqual(self._crawl([_item("a", images="")])[0]["image"], "")

    def test_old_and_new_search_url_fetch_the_same_list(self):
        config = BerlinConfig({"urls": [OLD_SEARCH_URL, SEARCH_URL]})
        for url in config.target_urls():
            self.assertIsNotNone(self.crawler.URL_PATTERN.search(url))
        self.assertEqual(self._crawl(url=OLD_SEARCH_URL), self._crawl(url=SEARCH_URL))
        self.assertIsNone(self.crawler.URL_PATTERN.search("https://www.gesobau.de/"))


class TestBerlinovoSeniorsAndWbs(BerlinovoTestCase):

    def _kept(self, processor, items=None):
        return [r["url"].removeprefix(FLAT_URL)
                for r in processor.process_exposes(self._crawl(items))]

    def test_exclude_filter_drops_flats_for_seniors(self):
        kept = self._kept(ExcludeFilter(BerlinConfig({})))
        # By title ("Seniorengerechte ...", "Wohnungen ab 55 ...") and, for
        # 1230-2389-1222, only by the description in its node JSON.
        for slug in ("1100-2505-1509", "1230-2389-1427", "1230-2389-1222"):
            self.assertNotIn(slug, kept)
        self.assertEqual(len(kept), 9)
        # A family flat with field_seniorengerecht "1" stays.
        self.assertIn("3023-2117-46", kept)

    def test_senior_residences_recognised_by_description(self):
        results = self._crawl([_item("1230-2388-3311", title="Iranische Straße 4b"),
                               _item("1100-2505-1512", title="Zuhause für den Ruhestand"),
                               # "Singles und Senioren als auch Familien"
                               _item("3010-2129-62", title="Karow Nord")])
        self.assertEqual([r["title"] for r in results],
                         ["Iranische Straße 4b (Seniorenwohnung)",
                          "Zuhause für den Ruhestand (Seniorenwohnung)",
                          "Karow Nord"])

    def test_profile_without_default_keywords_keeps_flats_for_seniors(self):
        config = BerlinConfig({"exclude": {"use_defaults": False}})
        self.assertEqual(len(self._kept(ExcludeFilter(config))), 12)

    def test_wbs_filter_uses_title_and_site_flag(self):
        wbs_filter = WbsFilter(BerlinConfig({"filters": {"wbs_required": False}}))
        kept = self._kept(wbs_filter, [
            _item("flag-only", title="Schöne Wohnung", tag_wbs="1"),
            _item("title-only", title="Nur mit WBS 140", tag_wbs="0"),
            _item("neither", title="Schöne Wohnung", tag_wbs="0"),
        ])
        self.assertEqual(kept, ["neither"])

    def test_wbs_flag_leaves_a_title_that_mentions_wbs_alone(self):
        results = self._crawl([_item("a", title="Nur mit WBS 140", tag_wbs="1"),
                               _item("b", title="Schöne Wohnung", tag_wbs="1")])
        self.assertEqual([r["title"] for r in results],
                         ["Nur mit WBS 140", "Schöne Wohnung (WBS erforderlich)"])


class TestBerlinovoEmptyAndBroken(BerlinovoTestCase):

    def test_site_reported_empty(self):
        with self.assertNoLogs("flathunt", level="WARNING"):
            self.assertEqual(self._crawl([]), [])
        self.assertTrue(self.crawler.last_crawl_site_reported_empty)

    def test_flag_resets_on_next_crawl(self):
        self._crawl([])
        self.assertEqual(len(self._crawl()), 12)
        self.assertFalse(self.crawler.last_crawl_site_reported_empty)
        self._crawl([])
        self._crawl_failing(status_code=500)

    def test_firewall_block_is_an_empty_crawl(self):
        self.assertIn("HTTP 403", self._crawl_failing(text=_read(BLOCKED), status_code=403))

    def test_html_instead_of_json_warns(self):
        # Also what a redirect to an information page ends in.
        self.assertIn("invalid JSON", self._crawl_failing(text="<html>Wartung</html>"))

    def test_network_error_warns(self):
        self.assertIn("could not fetch",
                      self._crawl_failing(exc=requests.exceptions.ConnectTimeout))

    def test_unexpected_shape_warns(self):
        for payload in ({"error": "x"}, ["a"], 5):
            with self.subTest(payload=payload):
                self.assertIn("unexpected response shape", self._crawl_failing(json=payload))

    def test_changed_url_field_is_not_an_empty_site(self):
        self.assertIn("skipped 1 of 1", self._crawl_failing(json=[_item("a", url="/node/1")]))

    def test_renamed_field_warns(self):
        item = _item("a")
        item["wbs"] = item.pop("tag_wbs")
        with self.assertLogs("flathunt", level="WARNING") as cm:
            self.assertEqual(len(self._crawl([item])), 1)
        self.assertTrue(any("without tag_wbs" in line for line in cm.output))

    def test_reformatted_field_warns(self):
        with self.assertLogs("flathunt", level="WARNING") as cm:
            results = self._crawl([_item("a", basic_net_area="44,06 m²"),
                                   _item("b", basic_net_area="50,00 m²")])
        self.assertEqual([r["size"] for r in results], ["", ""])
        self.assertTrue(any("no usable size" in line for line in cm.output))


class TestBerlinovoDetails(BerlinovoTestCase):

    def test_details_cached_across_crawls(self):
        with req_mock.Mocker() as m:
            m.get(API_URL, json=[_item("a"), _item("b")])
            m.get(DETAIL_RE, json=OTHER_NODE)
            self.crawler.get_results(SEARCH_URL)
            first = m.call_count
            results = self.crawler.get_results(SEARCH_URL)
            second = m.call_count - first
        self.assertEqual((first, second), (3, 1))
        self.assertEqual([r["price_cold"] for r in results], ["400,50 €", "400,50 €"])

    def test_failed_detail_leaves_kaltmiete_empty_and_retries(self):
        bad = f"{FLAT_URL}b?_format=json"
        for failure in ({"status_code": 404}, {"text": "<html>"}, {"json": {"nid": []}}):
            with self.subTest(failure=failure), req_mock.Mocker() as m:
                crawler = Berlinovo(FakeConfig())
                m.get(API_URL, json=[_item("a"), _item("b")])
                m.get(DETAIL_RE, json=OTHER_NODE)
                m.get(bad, [failure, {"json": OTHER_NODE}])
                with self.assertLogs("flathunt", level="WARNING") as cm:
                    results = crawler.get_results(SEARCH_URL)
                self.assertEqual(results[1]["price_cold"], "")
                self.assertEqual((results[1]["price"], results[1]["size"]),
                                 ("699 €", "44.06 m²"))
                self.assertTrue(any("1 of 2 listings" in line for line in cm.output))
                results = crawler.get_results(SEARCH_URL)
                self.assertEqual(results[1]["price_cold"], "400,50 €")

    def test_cache_drops_listings_no_longer_listed(self):
        self._crawl([_item("a"), _item("b")])
        self._crawl([_item("a")])
        self.assertEqual(list(self.crawler._details), [FLAT_URL + "a"])


if __name__ == "__main__":
    unittest.main()
