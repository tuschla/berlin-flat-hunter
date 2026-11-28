"""STADT UND LAND crawler, JSON search API behind the Next.js Wohnungssuche.

``https://www.stadtundland.de/wohnungssuche`` renders no listings server-side
("Ergebnisse werden geladen"); its client POSTs a JSON body to the site's API
gateway ``…/sul-main/immoSearch`` and gets ``{"data": [...], "count": N}``
back, 10 items per call, paged by ``offset`` (the number of items already
received, as the site's "load more" does). ``{"cat": "wohnung"}`` limits the
result to flats; without it parking spaces are mixed in. The body must be
sent as JSON: a form-encoded body is ignored and the API answers with its
unfiltered first page.

The API item carries no URL. The site links each teaser to
``/wohnungssuche/<immoNumber>`` with the number URL-encoded
(``1001%2F5156%2F00090``); the encoded form keeps the slashes out of the path,
so ``listing_id`` sees the whole number as the slug.

The search URL's query parameters (district, rent, rooms) are not mapped onto
the API body: the crawl always fetches every flat and the profile filters
decide, as for the other sources.
"""
import re
from typing import Optional
from urllib.parse import quote

from bs4 import BeautifulSoup

from flathunter.abstract_crawler import Crawler
from flathunter.logging import logger

from berlin_flat_hunter.crawlers.common import (
    amount_or_empty,
    format_amount,
    listing_id,
    normalise,
    post_with_retry,
)

BASE_URL = "https://www.stadtundland.de"
# Hard-coded in the site's bundle as the production API gateway and image host.
API_URL = "https://d2396ha8oiavw0.cloudfront.net/sul-main/immoSearch"
IMAGE_BASE = "https://d2396ha8oiavw0.cloudfront.net"

# Hard ceiling on API calls per crawl when the caller passes no ``max_pages``.
# The API returns 10 items per call and Stadt und Land lists around 40 flats,
# so hitting 30 calls (300 flats) means paging is broken, not that it's busy.
_MAX_PAGES = 30


class StadtUndLand(Crawler):

    URL_PATTERN = re.compile(r"https://www\.stadtundland\.de")

    def get_results(self, search_url: str, max_pages: Optional[int] = None) -> list:
        entries: list = []
        seen: set = set()
        page_cap = max_pages if max_pages is not None else _MAX_PAGES
        expected: Optional[int] = None
        cut_by_cap = False
        offset = 0
        page = 1
        while True:
            fetched = self._fetch_page(offset)
            if fetched is None:
                break
            batch, count = fetched
            if expected is None:
                expected = count
            new = 0
            for item in batch:
                entry = self._parse_item(item)
                if entry is None or entry["id"] in seen:
                    continue
                seen.add(entry["id"])
                entries.append(entry)
                new += 1
            offset += len(batch)
            # Nothing new also covers an empty batch and an API that ignores
            # the offset and replays the same page.
            if not new or offset >= count:
                break
            if page >= page_cap:
                cut_by_cap = True
                if max_pages is None:
                    logger.warning("StadtUndLand: stopped at the %d-page cap with every "
                                   "page still returning new listings, paging may be broken",
                                   _MAX_PAGES)
                break
            page += 1
        # A shortfall means the API dropped items between pages or returned
        # non-flat items despite the cat filter; both are worth a look.
        if expected and len(entries) < expected and not cut_by_cap:
            logger.warning("StadtUndLand: collected %d flats but the API reports %d",
                           len(entries), expected)
        return entries

    def _fetch_page(self, offset: int) -> Optional[tuple[list, int]]:
        resp = post_with_retry(API_URL, label="StadtUndLand", headers=self.HEADERS,
                               timeout=20, json={"cat": "wohnung", "offset": offset})
        if resp is None:
            return None
        if resp.status_code != 200:
            logger.warning("StadtUndLand: HTTP %d for offset %d", resp.status_code, offset)
            return None
        try:
            payload = resp.json()
        except ValueError as exc:
            logger.warning("StadtUndLand: invalid JSON for offset %d: %s", offset, exc)
            return None
        items = payload.get("data") if isinstance(payload, dict) else None
        count = payload.get("count") if isinstance(payload, dict) else None
        if not isinstance(items, list) or not isinstance(count, int):
            logger.warning("StadtUndLand: unexpected response shape for offset %d", offset)
            return None
        return items, count

    def _parse_item(self, item: dict) -> Optional[dict]:
        details = item.get("details") or {}
        immo_number = str(details.get("immoNumber") or "").strip()
        # Parking and commercial units share the API; only flats are wanted.
        if not immo_number or details.get("immoType") != "wohnung":
            return None
        url = f"{BASE_URL}/wohnungssuche/{quote(immo_number, safe='')}"

        addr = item.get("address") or {}
        street = normalise(f"{addr.get('street') or ''} {addr.get('house_number') or ''}")
        town = normalise(f"{addr.get('postal_code') or ''} {addr.get('city') or ''}")
        address = ", ".join(part for part in (street, town) if part)

        # The site shows "Gesamtmiete" (totalRent) as the rent: the warm rent
        # minus any Mietnachlass, i.e. what the tenant pays. It equals warmRent
        # unless a discount applies. Amounts arrive German-formatted
        # ("1.216,66"), which flathunter's price filter reads correctly.
        costs = item.get("costs") or {}
        price_warm = _euro(costs.get("totalRent") or costs.get("warmRent"))
        price_cold = _euro(costs.get("coldRent"))

        image = item.get("image") or {}
        filename = str(image.get("filename") or "").lstrip("/")

        return {
            "id": listing_id(url),
            "url": url,
            "image": f"{IMAGE_BASE}/{filename}" if filename else "",
            "title": normalise(str(item.get("headline") or "")),
            "address": address,
            # rooms and livingSpace are plain decimals ("2.00", "72.68").
            "rooms": format_amount(details.get("rooms"), "Zimmer"),
            "size": format_amount(details.get("livingSpace"), "m²"),
            "price": price_warm,
            "price_cold": price_cold,
            "price_warm": price_warm,
            "crawler": self.get_name(),
        }

    def extract_data(self, raw_data: BeautifulSoup) -> list:
        # Listings come from the JSON API, not from HTML; kept for the
        # abstract Crawler interface.
        return []


def _euro(value) -> str:
    """The API's German-formatted amount with a € suffix, or "" without one."""
    return amount_or_empty(f"{str(value).strip()} €") if value else ""
