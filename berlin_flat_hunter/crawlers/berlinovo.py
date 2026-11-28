"""berlinovo crawler: Drupal search page for the regular rental flats.

berlinovo runs two separate searches. ``/de/wohnungen/suche`` lists regular
unfurnished flats (Drupal node type ``apartment``) let on an ordinary lease.
``/de/apartments/suche`` lists furnished ``temporary-apartment`` types in four
segments (``field_angebot``): Beschäftigten-Wohnen (staff of the Land Berlin
only), Studierende, Azubi and Central Home ("Hauptstadtwohnen": business stays
tied to a proven temporary need, at most 12 months). None of those is an
ordinary lease open to the public, and their cards are apartment types rather
than vacant units, so only the Wohnungen search is crawled and cards of any
other node type are skipped.

The search is server-rendered (search_api + facets); there is no JSON list
endpoint and the pager is not AJAX. It shows 10 cards per page and links the
next one with ``rel="next"`` (``?page=N``, zero-based). We follow that link
until a page yields nothing new, there is no next link, or the page cap is
reached; page 1's "N Ergebnisse" is then compared with what was collected. The
listing id is derived from the detail URL (``listing_id``).

The card carries the Warmmiete (``field_total_rent``), rooms, address and image
but no living area. Area and Kaltmiete come from Drupal's REST view of each
listing node (``<detail URL>?_format=json``). They never change for a listing,
so they are cached per URL across crawls and only new listings cost a request.

The site sits behind the Sucuri firewall, which answers 403 to the default
python-requests User-Agent; common.SESSION's random browser agent passes.
"""
import re
from concurrent.futures import ThreadPoolExecutor
from typing import Optional

from bs4 import BeautifulSoup, Tag

from flathunter.abstract_crawler import Crawler
from flathunter.logging import logger

from berlin_flat_hunter.crawlers.common import (
    absolute_url,
    format_amount,
    format_euro,
    get_with_retry,
    listing_id,
    normalise,
    str_attr,
)

BASE_URL = "https://www.berlinovo.de"

# Hard ceiling on pages per crawl when the caller passes no ``max_pages``.
# berlinovo shows 10 listings/page and ~134 in total (14 pages), so hitting
# this means pagination is broken, not that it's busy.
_MAX_PAGES = 30

# Parallel node-JSON fetches; only the first crawl fetches every listing.
_DETAIL_WORKERS = 4

_RESULT_COUNT_RE = re.compile(r"(\d[\d.]*)\s*Ergebnis")


class Berlinovo(Crawler):

    URL_PATTERN = re.compile(r"https://www\.berlinovo\.de")

    # Set by get_results() when the search rendered its "keine Ergebnisse"
    # state with a count of 0, so BerlinHunter._record_health records a healthy
    # empty crawl rather than a scrape failure.
    last_crawl_site_reported_empty: bool = False

    def __init__(self, config):
        super().__init__(config)
        # Detail URL -> (size, price_cold) from the node JSON.
        self._details: dict[str, tuple[str, str]] = {}

    def get_results(self, search_url: str, max_pages: Optional[int] = None) -> list:
        self.last_crawl_site_reported_empty = False
        entries: list = []
        seen: set = set()
        page_cap = max_pages if max_pages is not None else _MAX_PAGES
        expected: Optional[int] = None
        cut_by_caller = False
        url = search_url
        page = 1
        while True:
            soup = self._fetch_page(url)
            if soup is None:
                break
            if page == 1:
                expected = self._result_count(soup)
                if expected is None:
                    logger.warning("Berlinovo: no result count on %s (markup change "
                                   "or block page?)", url)
                elif expected == 0 and soup.select_one(".view-empty"):
                    logger.info("Berlinovo: site reports no listings "
                                "(intentional empty state, not a scrape failure)")
                    self.last_crawl_site_reported_empty = True
                    return []
            new = 0
            for entry in self.extract_data(soup):
                if entry["id"] in seen:
                    continue
                seen.add(entry["id"])
                entries.append(entry)
                new += 1
            if not new:
                break
            next_url = self._next_page_url(soup)
            if not next_url:
                break
            if page >= page_cap:
                if max_pages is None:
                    logger.warning("Berlinovo: stopped at the %d-page cap with every page "
                                   "still returning new listings, pagination may be broken",
                                   _MAX_PAGES)
                else:
                    cut_by_caller = True
                break
            url = next_url
            page += 1
        if expected is not None and len(entries) < expected and not cut_by_caller:
            logger.warning("Berlinovo: collected %d unique listings but the site reports "
                           "%d Ergebnisse", len(entries), expected)
        self._add_details(entries)
        return entries

    def _fetch_page(self, url: str) -> Optional[BeautifulSoup]:
        """Parsed soup, or None on hard failure / non-200 so the crawl reads as a
        clean empty cycle rather than raising."""
        resp = get_with_retry(url, label="Berlinovo", headers=self.HEADERS, timeout=30)
        if resp is None:
            return None
        if resp.status_code != 200:
            logger.warning("Berlinovo: %s returned HTTP %d", url, resp.status_code)
            return None
        return BeautifulSoup(resp.content, "lxml")

    @staticmethod
    def _result_count(soup: BeautifulSoup) -> Optional[int]:
        """Page 1's "N Ergebnisse gefunden" total, or None when it isn't shown."""
        el = soup.select_one(".source-summary-count")
        if el is None:
            return None
        m = _RESULT_COUNT_RE.search(el.get_text(" ", strip=True))
        return int(m.group(1).replace(".", "")) if m else None

    @staticmethod
    def _next_page_url(soup: BeautifulSoup) -> Optional[str]:
        link = soup.select_one('a.page-link[rel~="next"][href]')
        return absolute_url(BASE_URL, str_attr(link, "href")) if link else None

    def extract_data(self, raw_data: BeautifulSoup) -> list:
        if not isinstance(raw_data, Tag):
            return []
        entries = []
        # ``node--type-apartment`` is a whole class token, so furnished
        # ``node--type-temporary-apartment`` cards never match.
        for card in raw_data.select("article.node--type-apartment"):
            entry = self._parse_card(card)
            if entry:
                entries.append(entry)
        return entries

    def _parse_card(self, card: Tag) -> Optional[dict]:
        link = card.select_one(".field--name-title a[href]")
        if link is None:
            return None
        href = str_attr(link, "href")
        # Cards link "/wohnung-id/…", which 301s to the language-prefixed path
        # via plain http; the /de/ path answers directly.
        if href.startswith("/") and not href.startswith("/de/"):
            href = "/de" + href
        url = absolute_url(BASE_URL, href)
        if not url:
            return None

        street = self._text(card, ".address-line1")
        town = f"{self._text(card, '.postal-code')} {self._text(card, '.locality')}".strip()
        address = ", ".join(part for part in (street, town) if part)

        # ``content`` holds the plain number ("698", "660.92"); the text is
        # German-formatted ("698,00 €"). format_euro keeps the decimal comma
        # flathunter's price filters need.
        rent_el = card.select_one(".field--name-field-total-rent .field__item")
        price = format_euro(str_attr(rent_el, "content")) if rent_el else ""
        rooms_el = card.select_one(".field--name-field-rooms .field__item")
        rooms = format_amount(str_attr(rooms_el, "content"), "Zimmer") if rooms_el else ""

        img = card.select_one(".field--name-field-image img[src]")
        image = absolute_url(BASE_URL, str_attr(img, "src")) if img else ""

        return {
            "id": listing_id(url),
            "url": url,
            "image": image,
            "title": normalise(link.get_text(" ", strip=True)),
            "address": address,
            "rooms": rooms,
            "size": "",
            "price": price,
            "price_cold": "",
            "price_warm": price,
            "crawler": self.get_name(),
        }

    @staticmethod
    def _text(card: Tag, selector: str) -> str:
        el = card.select_one(selector)
        return normalise(el.get_text(" ", strip=True)) if el else ""

    def _add_details(self, entries: list) -> None:
        """Fill ``size`` and ``price_cold`` from the cached or freshly fetched node
        JSON. A failed fetch leaves both empty and is retried next crawl."""
        missing = [e["url"] for e in entries if e["url"] not in self._details]
        if missing:
            with ThreadPoolExecutor(max_workers=_DETAIL_WORKERS) as pool:
                for url, detail in zip(missing, pool.map(self._fetch_detail, missing)):
                    if detail is not None:
                        self._details[url] = detail
        # Keep only listings still on the site so the cache cannot grow forever.
        self._details = {e["url"]: self._details[e["url"]]
                         for e in entries if e["url"] in self._details}
        failed = 0
        for entry in entries:
            detail = self._details.get(entry["url"])
            if detail is None:
                failed += 1
                continue
            entry["size"], entry["price_cold"] = detail
        if failed:
            logger.warning("Berlinovo: no node JSON for %d of %d listings; size and "
                           "Kaltmiete left empty", failed, len(entries))

    def _fetch_detail(self, url: str) -> Optional[tuple[str, str]]:
        resp = get_with_retry(url, label="Berlinovo", headers=self.HEADERS, timeout=20,
                              params={"_format": "json"})
        if resp is None or resp.status_code != 200:
            if resp is not None:
                logger.debug("Berlinovo: node JSON for %s returned HTTP %d",
                             url, resp.status_code)
            return None
        try:
            node = resp.json()
        except ValueError:
            logger.debug("Berlinovo: node JSON for %s is not JSON", url)
            return None
        if not isinstance(node, dict):
            return None
        return (format_amount(_field_value(node, "field_net_area"), "m²"),
                format_euro(_field_value(node, "field_net_rent")))


def _field_value(node: dict, name: str):
    """First ``value`` of a Drupal REST field (serialised as ``[{"value": …}]``)."""
    items = node.get(name)
    if isinstance(items, list) and items and isinstance(items[0], dict):
        return items[0].get("value")
    return None
