"""degewo crawler — server-rendered HTML scrape of the Immosuche listing pages.

degewo's Immosuche lives at ``https://www.degewo.de/immosuche/``. Listings are
server-rendered as ``.c-teaser--apartment`` cards, each carrying a definition
list (Warmmiete, Zimmer, m², "frei ab" date), a title link and an image. There
is a JSON API (``data-openimmo-json-api``) but it only serves the bookmark
widget, so we scrape the HTML. The listing id is derived from the detail URL
(``listing_id``); the bookmark uid is not stable.

The site's default sort ("Anzahl Zimmer") ties listings, so its pages overlap
and a crawl of all of them sees only ~2/3 of the stock. Page 1's sort
``<select>`` offers signed hrefs per sort key
(``…sortBy%5D=immobilie_preise_warmmiete&cHash=…``); we read the Warmmiete one
from the page and restart the crawl from it, which yields a mostly stable
order. Pagination links carry a server-signed ``cHash`` token too, so we follow
the real "next" hrefs found in the page rather than constructing them. The loop
stops once a page yields no new cards or there's no "next" href; MAX_PAGES is
only a safety bound.

Flats with the same rent still tie in the Warmmiete sort, and the server's page
boundaries between them shift from request to request, so a listing can fall
between two pages. Page 1's "N Ergebnisse" count is compared with the unique
listings collected; when short (and not cut by ``max_pages``), the crawl drops
the cookies, refetches page 1, crawls its signed Wohnfläche sort the same way
and adds the listings not seen yet. A shortfall left after both passes is
logged as a warning.

degewo keeps the last search (sort + page) in a year-long ``tx_openimmo_session``
cookie and restores it on every ``/immosuche`` GET — even the bare search URL —
so each crawl drops the site's cookies first and starts from page 1.

degewo advertises the Warmmiete (all-inclusive rent), so we surface that as both
``price`` and ``price_warm`` and leave ``price_cold`` empty.
"""
import re
from typing import Optional
from urllib.parse import urlsplit

from bs4 import BeautifulSoup, Tag

from flathunter.abstract_crawler import Crawler
from flathunter.logging import logger

from berlin_flat_hunter.crawlers.common import (
    SESSION,
    absolute_url,
    format_amount,
    format_euro,
    get_with_retry,
    listing_id,
)

BASE_URL = "https://www.degewo.de"

# degewo paginates 10 listings/page and currently lists around 100. The loop
# stops once a page yields no new cards or there's no "next" href, so this is
# just a safe upper bound (200 listings) on the follow-the-href loop.
MAX_PAGES = 20

_PRICE_RE = re.compile(r"(\d{1,3}(?:[.\s]\d{3})*(?:,\d+)?|\d+(?:,\d+)?)")
_NUM_RE = re.compile(r"(\d+(?:[.,]\d+)?)")
_RESULT_COUNT_RE = re.compile(r"(\d[\d.]*)\s*Ergebnis")
# Sort keys of the sort <select> on page 1; each option's href is server-signed.
WARM_RENT_SORT = "immobilie_preise_warmmiete"
LIVING_AREA_SORT = "immobilie_flaechen_wohnflaeche"


def _parse_amount(text: Optional[str]) -> Optional[float]:
    """Pull the first German-formatted number out of ``text`` (e.g. "812,00 €")."""
    if not text:
        return None
    m = _PRICE_RE.search(text)
    if not m:
        return None
    raw = m.group(1).replace(".", "").replace(" ", "").replace(",", ".")
    try:
        return float(raw)
    except ValueError:
        return None


class Degewo(Crawler):

    URL_PATTERN = re.compile(r"https://www\.degewo\.de")

    def get_results(self, search_url: str, max_pages: Optional[int] = None) -> list:
        search_url = search_url or f"{BASE_URL}/immosuche/"
        self._forget_search_state()
        soup = self._fetch_page(search_url)
        if soup is None:
            return []
        expected = self._result_count(soup)
        sorted_url = self._sort_url(soup, WARM_RENT_SORT)
        if sorted_url:
            soup = self._fetch_page(sorted_url)
        else:
            logger.warning("Degewo: no Warmmiete sort option on page 1 — crawling the "
                           "default sort, whose pages overlap")
        entries, cut_by_max_pages = self._crawl_pages(soup, max_pages)
        if expected is None or len(entries) >= expected or cut_by_max_pages:
            return entries

        # Rent ties let a listing fall between pages; a pass in another order
        # finds it. The cookie holds the last sort and page, so drop it again.
        self._forget_search_state()
        soup = self._fetch_page(search_url)
        area_url = self._sort_url(soup, LIVING_AREA_SORT) if soup is not None else None
        if area_url:
            more, cut_by_max_pages = self._crawl_pages(self._fetch_page(area_url), max_pages)
            seen = {e["id"] for e in entries}
            added = [e for e in more if e["id"] not in seen]
            logger.info("Degewo: Warmmiete pass found %d of %d Ergebnisse, Wohnfläche "
                        "pass added %d", len(entries), expected, len(added))
            entries.extend(added)
        elif soup is not None:
            logger.warning("Degewo: no Wohnfläche sort option on page 1")

        if len(entries) < expected and not cut_by_max_pages:
            logger.warning("Degewo: collected %d unique listings but the site reports "
                           "%d Ergebnisse", len(entries), expected)
        return entries

    def _crawl_pages(self, soup: Optional[BeautifulSoup],
                     max_pages: Optional[int]) -> tuple[list, bool]:
        """Unique listings from ``soup`` and the pages its "next" hrefs lead to,
        and whether ``max_pages`` stopped the crawl with a next page linked."""
        bound = MAX_PAGES if max_pages is None else min(max_pages, MAX_PAGES)
        entries: list = []
        seen: set = set()
        page = 1
        while soup is not None:
            cards = soup.select(
                ".c-teaser--apartment, article.c-teaser--apartment, "
                "article.search-result, .article-list__item"
            )
            if not cards:
                logger.warning("Degewo: no cards on page %d (markup change or block?)", page)
                break

            new_on_page = 0
            for card in cards:
                try:
                    entry = self._parse_card(card)
                except Exception as exc:  # pragma: no cover - defensive
                    logger.warning("Degewo: card parse failed: %s", exc)
                    continue
                if entry is None or entry["id"] in seen:
                    continue
                seen.add(entry["id"])
                entries.append(entry)
                new_on_page += 1

            if new_on_page == 0:
                break
            next_url = self._next_page_url(soup, page + 1)
            if not next_url:
                break
            if page >= bound:
                if max_pages is not None and page >= max_pages:
                    return entries, True
                logger.warning("Degewo: stopped at the %d-page cap with a next page "
                               "still linked", MAX_PAGES)
                break
            page += 1
            soup = self._fetch_page(next_url)
        return entries, False

    @staticmethod
    def _forget_search_state() -> None:
        """Drop degewo's cookies so its stored search (sort + page) can't be
        restored into this crawl's first GET."""
        try:
            SESSION.cookies.clear(domain=urlsplit(BASE_URL).hostname)
        except KeyError:
            pass  # no cookies stored for the site yet

    def _fetch_page(self, url: str) -> Optional[BeautifulSoup]:
        """Parsed soup, or None on hard failure / non-200 so the crawl reads as
        a clean empty cycle rather than raising."""
        resp = get_with_retry(url, label="Degewo", headers=self.HEADERS, timeout=30)
        if resp is None:
            return None
        if resp.status_code != 200:
            logger.warning("Degewo: %s returned HTTP %d", url, resp.status_code)
            return None
        return BeautifulSoup(resp.content, "lxml")

    @staticmethod
    def _result_count(soup: BeautifulSoup) -> Optional[int]:
        """The page's "N Ergebnisse" total, or None when it isn't shown."""
        el = soup.select_one(".results-count")
        if el is None:
            return None
        m = _RESULT_COUNT_RE.search(el.get_text(" ", strip=True))
        return int(m.group(1).replace(".", "")) if m else None

    @staticmethod
    def _sort_url(soup: BeautifulSoup, sort_key: str) -> Optional[str]:
        """The page's own signed href sorting by ``sort_key`` (a ``<select>``
        option value), or None when the page doesn't offer it."""
        pattern = re.compile(rf"sortBy(?:%5D|\])={re.escape(sort_key)}(?!\w)")
        for el in soup.select("option[value], a[href]"):
            href = el.get("value") if el.name == "option" else el.get("href")
            if isinstance(href, str) and pattern.search(href):
                return absolute_url(BASE_URL, href.split("#")[0])
        return None

    def _parse_card(self, card: Tag) -> Optional[dict]:
        # Try selectors in priority order: a CSS selector *group* matches the
        # first element in document order (which is the image anchor, with no
        # text), so we must probe the headline link explicitly first.
        link = None
        for selector in ("h3 a.c-headline--linked", "h3 a", ".c-headline--linked",
                         "a[href*='/details/']"):
            candidate = card.select_one(selector)
            if candidate and candidate.get("href"):
                link = candidate
                break
        if not link or not link.get("href"):
            link = card.find("a", href=True)
        if not link or not link.get("href"):
            return None
        url = absolute_url(BASE_URL, link["href"])
        title = link.get_text(" ", strip=True)

        addr_el = card.select_one(".c-copy > p, p")
        address = addr_el.get_text(" ", strip=True) if addr_el else ""

        price_val = size_val = rooms_val = None
        for item in card.select(".c-definition-list__item"):
            term = item.select_one(".c-definition-list__term")
            defn = item.select_one(".c-definition-list__definition")
            if not term or not defn:
                continue
            value = term.get_text(" ", strip=True)
            label = defn.get_text(" ", strip=True).lower()
            if "miete" in label:
                price_val = _parse_amount(value)
            elif "zimmer" in label:
                m = _NUM_RE.search(value)
                rooms_val = float(m.group(1).replace(",", ".")) if m else None
            elif "m²" in label or "m2" in label or "fläche" in label:
                m = _NUM_RE.search(value)
                size_val = float(m.group(1).replace(",", ".")) if m else None

        img = card.select_one("img.c-img[src], img[src]")
        image = absolute_url(BASE_URL, img["src"]) if img and img.get("src") else ""

        price = format_euro(price_val)
        return {
            "id": listing_id(url),
            "url": url,
            "image": image,
            "title": title,
            "address": address,
            "rooms": format_amount(rooms_val, "Zimmer"),
            "size": format_amount(size_val, "m²"),
            "price": price,
            "price_cold": "",
            "price_warm": price,
            "crawler": self.get_name(),
        }

    def _next_page_url(self, soup: BeautifulSoup, next_page: int) -> Optional[str]:
        # Pagination hrefs encode the target page as "page]=N" (URL-encoded
        # "page%5D=N") and carry a server ``cHash`` token, so we follow the real
        # signed href verbatim rather than constructing it. The digit lookahead
        # keeps page 2 from matching page 20.
        pattern = re.compile(rf"page(?:%5D|\])={next_page}(?!\d)")
        for a in soup.select(
            "a[href*='paginate'], .c-pagination a[href], a[href*='page']"
        ):
            href = a.get("href", "")
            if pattern.search(href):
                return absolute_url(BASE_URL, href.split("#")[0])
        return None

    def extract_data(self, raw_data: BeautifulSoup) -> list:
        # degewo listings are driven directly via ``requests`` in get_results,
        # not through the base-class HTML soup path. Kept as a no-op for API
        # compatibility with the abstract Crawler (mirrors howoge).
        return []
