"""Shared Screener.in page access — backs get_fundamentals AND the price cross-check.

Both live here because they come off the same page:
  - the standard ratios (P/E, ROE, ROCE, ...) that get_fundamentals reads
  - `Current Price` + the date it belongs to, an INDEPENDENT second source for the close

Two things this module exists to get right:

**Consolidated vs standalone.** Screener's default view for a company with subsidiaries is
CONSOLIDATED, and that is the figure investors quote. The base URL `/company/{sym}/` serves
STANDALONE. Reading the base URL reported JSW Steel's P/E as 43.2 when the real consolidated
figure is 32.6, and its ROE as 8.38% when it is 10.2%. We request `/consolidated/` first and
fall back to standalone for single-entity companies (which have no consolidated statements —
e.g. BSE-only smallcaps), recording which basis we actually read.

**The price carries its own date.** Screener labels it "09 Jul - close price". We parse that
date rather than assuming the price is current, so it can only ever repair the session it
actually belongs to.
"""

from __future__ import annotations

import datetime as dt
import re
from dataclasses import dataclass

import requests
from bs4 import BeautifulSoup

CONSOLIDATED_URL = "https://www.screener.in/company/{symbol}/consolidated/"
STANDALONE_URL = "https://www.screener.in/company/{symbol}/"

# Present only on a genuinely consolidated page (it offers the link back to standalone).
_CONSOLIDATED_MARKER = "View Standalone"

_UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                     "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0 Safari/537.36"}

_MONTHS = {m.lower(): i for i, m in enumerate(
    ["Jan", "Feb", "Mar", "Apr", "May", "Jun",
     "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"], start=1)}

_PRICE_DATE_RE = re.compile(r"(\d{1,2})\s+([A-Za-z]{3})")
# The header renders as "₹ 1,226 0.52% 09 Jul - close price" — the price is bare text, not
# a .number span like the ratios below it.
_PRICE_RE = re.compile(r"₹\s*([\d,]+(?:\.\d+)?)")
# Screener labels the header price either "09 Jul - close price" or "... live price".
_PRICE_LABEL_RE = re.compile(r"(close|live)\s+price", re.I)


@dataclass
class CompanyPage:
    soup: BeautifulSoup
    basis: str          # 'consolidated' | 'standalone'
    url: str


@dataclass
class Quote:
    price: float
    as_of: dt.date | None   # the session this price belongs to (None if unparseable)
    is_close: bool          # True when Screener labels it a settled close price


def _num(text: str | None) -> float | None:
    """Parse a Screener value ('₹ 17,64,643 Cr.', '41.3', '0.46 %') to float, else None."""
    if not text:
        return None
    cleaned = re.sub(r"[₹%,]|cr\.?|crores?", "", text, flags=re.I).strip()
    m = re.search(r"-?\d+(?:\.\d+)?", cleaned)
    return float(m.group()) if m else None


def _get(url: str) -> tuple[str, BeautifulSoup] | None:
    """Fetch a company page. None unless it is a real page with populated ratios.

    The value check matters: for a company with no consolidated statements, Screener still
    serves `/consolidated/` with HTTP 200 and the full `#top-ratios` skeleton — every label
    present, every value blank. Testing only for the element would happily return a page of
    NULLs (BSE smallcap 540135 does exactly this).
    """
    try:
        r = requests.get(url, headers=_UA, timeout=20)
    except requests.RequestException:
        return None
    if r.status_code != 200:
        return None
    soup = BeautifulSoup(r.text, "html.parser")
    ul = soup.find("ul", id="top-ratios")
    if not ul or not ul.find("span", class_="number"):
        return None
    return r.text, soup


# One analysis used to hit Screener 3-6 times for the SAME page: repair_close(), cross_check_close()
# and get_fundamentals() each call fetch_company() independently, and each of those costs up to two
# HTTP requests. The page is identical every time within a session, so cache it — keyed by day, so
# a settled close never goes stale and tomorrow's fetch is fresh.
_page_cache: dict[tuple[str, dt.date], CompanyPage | None] = {}


def fetch_company(symbol: str) -> CompanyPage | None:
    """Fetch a company page, preferring consolidated. None if the symbol has no page.

    Consolidated first, because that is Screener's default view and the figure investors
    quote. `_CONSOLIDATED_MARKER` — the link back to the standalone view — is the only
    reliable proof the page we got really is consolidated; a 200 alone is not. Without it
    we re-fetch the standalone page rather than mislabel blank consolidated data.

    Costs one request for the common case (a large cap, which has consolidated statements)
    and two for single-entity companies — then nothing at all for the rest of the day.
    """
    key = (symbol.upper(), dt.date.today())
    if key in _page_cache:
        return _page_cache[key]

    page = None
    got = _get(CONSOLIDATED_URL.format(symbol=symbol))
    if got is not None and _CONSOLIDATED_MARKER in got[0]:
        page = CompanyPage(got[1], "consolidated", CONSOLIDATED_URL.format(symbol=symbol))
    else:
        got = _get(STANDALONE_URL.format(symbol=symbol))
        if got is not None:
            page = CompanyPage(got[1], "standalone", STANDALONE_URL.format(symbol=symbol))

    if len(_page_cache) > 256:            # bounded: this is a long-lived server process
        _page_cache.clear()
    _page_cache[key] = page
    return page


def _parse_price_date(text: str, today: dt.date) -> dt.date | None:
    """'09 Jul - close price' -> date(2026, 7, 9). Screener omits the year, so infer it:
    a month ahead of today can only mean last year."""
    m = _PRICE_DATE_RE.search(text)
    if not m:
        return None
    day, mon = int(m.group(1)), _MONTHS.get(m.group(2).lower())
    if not mon:
        return None
    try:
        d = dt.date(today.year, mon, day)
    except ValueError:
        return None
    if d > today + dt.timedelta(days=1):
        d = dt.date(today.year - 1, mon, day)
    return d


def parse_quote(soup: BeautifulSoup, today: dt.date | None = None) -> Quote | None:
    """`Current Price` and the session it belongs to, from the company header."""
    today = today or dt.date.today()
    label = soup.find(string=_PRICE_LABEL_RE)
    if label is None or label.parent is None or label.parent.parent is None:
        return None

    header = label.parent.parent          # holds "₹ 1,226  0.52%  09 Jul - close price"
    m = _PRICE_RE.search(header.get_text(" ", strip=True))
    if not m:
        return None
    return Quote(price=float(m.group(1).replace(",", "")),
                 as_of=_parse_price_date(label, today),
                 is_close=bool(re.search(r"close\s+price", label, re.I)))


def quote(symbol: str) -> Quote | None:
    """Screener's price for `symbol`, with the session it belongs to. Best-effort."""
    page = fetch_company(symbol)
    return parse_quote(page.soup) if page else None
