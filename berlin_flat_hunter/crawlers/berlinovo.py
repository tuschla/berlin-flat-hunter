"""berlinovo crawler: the JSON list behind the Wohnungssuche.

``https://www.berlinovo.de/de/wohnen/mieter/wohnungssuche`` renders no flats
server-side; its script loads all of them with one request, without paging,
from ``/de/json/apartments`` and filters them in the browser. We fetch the same
list, so the configured search URL only selects this crawler: its path (the old
``/de/wohnungen/suche`` still works in a config) and query parameters are not
used, and the profile filters decide, as for the other sources.

The list holds the regular unfurnished flats let on an ordinary lease, all
under ``/wohnung-id/``. berlinovo's furnished apartments (staff of the Land
Berlin, students, Azubis, business stays) have their own searches and are not
crawled. The listing id is derived from the ``/de/wohnung-id/...`` detail URL
(``listing_id``), as it was before the site was rebuilt in December 2026.

A list item has the Warmmiete, area, rooms, address and images, but no
Kaltmiete. That and the description come from Drupal's REST view of each
listing node (``<detail URL>?_format=json``). They are cached per URL across
crawls, so only new listings cost a request.

Flats for seniors are kept but named as such in the title, so the ExcludeFilter
drops them for every profile that uses its default keywords. The site's own
"Seniorenfreundlich" flag (``field_seniorengerecht``) cannot tell them: it is
set on family flats and missing on whole senior residences. A flat counts as
one for seniors when its title matches the rule the site's script uses to hide
these flats from ordinary tenants, or when its description says so. Likewise a
flat with the site's WBS flag gets "WBS erforderlich" added to a title that
does not mention a WBS, which is where the WbsFilter looks.

The site sits behind the Sucuri firewall, which answers 403 to the default
python-requests User-Agent; common.SESSION's random browser agent passes.
"""
import html
import re
from concurrent.futures import ThreadPoolExecutor
from typing import Optional

from bs4 import BeautifulSoup

from flathunter.abstract_crawler import Crawler
from flathunter.logging import logger

from berlin_flat_hunter.crawlers.common import (
    absolute_url,
    format_amount,
    format_euro,
    get_with_retry,
    listing_id,
    normalise,
)
from berlin_flat_hunter.filters.keywords import wbs_required

BASE_URL = "https://www.berlinovo.de"
API_URL = f"{BASE_URL}/de/json/apartments"

# Parallel node-JSON fetches; only the first crawl fetches every listing.
_DETAIL_WORKERS = 4

# List item keys the crawler reads. The site sends every key for every flat,
# with an empty string when there is no value.
_ITEM_KEYS = ("title", "url", "images", "basic_total_rent", "basic_net_area",
              "basic_rooms", "location_address", "tag_wbs")
# Entry fields that are filled for practically every flat.
_FILLED_FIELDS = ("title", "address", "rooms", "size", "price")

_FLAT_PATH_RE = re.compile(r"(?:/de)?(/wohnung-id/[^/?#]+)")

# The site script's title rule for "not for ordinary tenants" (data-zielgruppe "-SE").
_SENIOR_TITLE_RE = re.compile(r"senior|55 plus|ab 55", re.IGNORECASE)
# Descriptions of the senior residences ("360 Wohnungen für Senior:innen", "78
# speziell für Senior:innen", "Die barrierearmen Seniorenwohnungen"). A bare
# "Senioren" also occurs for ordinary flats ("Singles und Senioren als auch
# Familien mit Kindern").
_SENIOR_DESCRIPTION_RE = re.compile(r"seniorenwohnung|(?:wohnungen|speziell) für senior",
                                    re.IGNORECASE)


class Berlinovo(Crawler):

    URL_PATTERN = re.compile(r"https://www\.berlinovo\.de")

    # Set by get_results() when the site answered with an empty list, so
    # BerlinHunter._record_health records a healthy empty crawl rather than a
    # scrape failure.
    last_crawl_site_reported_empty: bool = False

    def __init__(self, config):
        super().__init__(config)
        # Detail URL -> (price_cold, for seniors) from the node JSON.
        self._details: dict[str, tuple[str, bool]] = {}

    def get_results(self, search_url: str, max_pages: Optional[int] = None) -> list:
        self.last_crawl_site_reported_empty = False
        items = self._fetch_items()
        if items is None:
            return []
        if not items:
            logger.info("Berlinovo: site reports no listings "
                        "(intentional empty state, not a scrape failure)")
            self.last_crawl_site_reported_empty = True
            return []
        entries = [entry for entry in map(self._parse_item, items) if entry]
        self._warn_on_changed_fields(items, entries)
        self._add_details(entries)
        return entries

    def _fetch_items(self) -> Optional[list]:
        """The site's list of flats, or None (with a warning) on any failure."""
        resp = get_with_retry(API_URL, label="Berlinovo", headers=self.HEADERS, timeout=30)
        if resp is None:
            return None
        if resp.status_code != 200:
            logger.warning("Berlinovo: %s returned HTTP %d", API_URL, resp.status_code)
            return None
        try:
            items = resp.json()
        except ValueError as exc:
            logger.warning("Berlinovo: invalid JSON from %s (block page or moved?): %s",
                           API_URL, exc)
            return None
        if not isinstance(items, list) or not all(isinstance(i, dict) for i in items):
            logger.warning("Berlinovo: unexpected response shape from %s", API_URL)
            return None
        return items

    def _parse_item(self, item: dict) -> Optional[dict]:
        path = _FLAT_PATH_RE.fullmatch(str(item.get("url") or ""))
        if path is None:
            return None
        url = f"{BASE_URL}/de{path.group(1)}"

        title = _text(item.get("title"))
        # Unset flags are "0" or empty, which is how the site's script reads them.
        if str(item.get("tag_wbs") or "0") != "0" and wbs_required(title) is None:
            title = f"{title} (WBS erforderlich)".strip()

        # "Street 1\n12345 Berlin\nDeutschland"
        lines = [_text(line) for line in str(item.get("location_address") or "").split("\n")]
        address = ", ".join(line for line in lines if line and line != "Deutschland")

        # Plain numbers ("699", "621.54"). format_euro writes the decimal comma
        # flathunter's price filters need.
        price = format_euro(item.get("basic_total_rent"))
        image = str(item.get("images") or "").split(",")[0].strip()

        return {
            "id": listing_id(url),
            "url": url,
            "image": absolute_url(BASE_URL, image),
            "title": title,
            "address": address,
            "rooms": format_amount(item.get("basic_rooms"), "Zimmer"),
            "size": format_amount(item.get("basic_net_area"), "m²"),
            "price": price,
            "price_cold": "",
            "price_warm": price,
            "crawler": self.get_name(),
        }

    @staticmethod
    def _warn_on_changed_fields(items: list, entries: list) -> None:
        """Log what the parser could not read, so a renamed or reformatted field
        does not go unnoticed."""
        missing = [key for key in _ITEM_KEYS if any(key not in item for item in items)]
        if missing:
            logger.warning("Berlinovo: list items without %s (fields changed?)",
                           ", ".join(missing))
        if len(entries) < len(items):
            logger.warning("Berlinovo: skipped %d of %d list items without a "
                           "/wohnung-id/ URL", len(items) - len(entries), len(items))
        blank = [field for field in _FILLED_FIELDS
                 if sum(not entry[field] for entry in entries) * 2 > len(entries)]
        if blank:
            logger.warning("Berlinovo: no usable %s for most listings (format changed?)",
                           ", ".join(blank))

    def _add_details(self, entries: list) -> None:
        """Fill ``price_cold`` and mark flats for seniors from the cached or freshly
        fetched node JSON. A failed fetch is retried next crawl."""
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
            price_cold, for_seniors = detail or ("", False)
            entry["price_cold"] = price_cold
            title = entry["title"]
            # A title with "senioren" already matches the ExcludeFilter.
            if (for_seniors or _SENIOR_TITLE_RE.search(title)) and "senioren" not in title.lower():
                entry["title"] = f"{title} (Seniorenwohnung)".strip()
        if failed:
            logger.warning("Berlinovo: no node JSON for %d of %d listings; Kaltmiete left "
                           "empty, flats for seniors recognised by title only",
                           failed, len(entries))

    def _fetch_detail(self, url: str) -> Optional[tuple[str, bool]]:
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
        # Drupal sends unset fields as [], so an absent key is a changed schema.
        if (not isinstance(node, dict) or "field_net_rent" not in node
                or "field_description" not in node):
            logger.debug("Berlinovo: node JSON for %s lacks the expected fields", url)
            return None
        description = normalise(str(_field_value(node, "field_description") or ""))
        return (format_euro(_field_value(node, "field_net_rent")),
                _SENIOR_DESCRIPTION_RE.search(description) is not None)

    def extract_data(self, raw_data: BeautifulSoup) -> list:
        # Listings come from the JSON list, not from HTML; kept for the
        # abstract Crawler interface.
        return []


def _text(value) -> str:
    """Plain text of a list value, which the site HTML-escapes (``&quot;``)."""
    return normalise(html.unescape(str(value or "")))


def _field_value(node: dict, name: str):
    """First ``value`` of a Drupal REST field (serialised as ``[{"value": …}]``)."""
    items = node.get(name)
    if isinstance(items, list) and items and isinstance(items[0], dict):
        return items[0].get("value")
    return None
