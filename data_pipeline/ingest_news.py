"""News ingestion — backs search_news (Step 3).

Fetch recent headlines for a company from Google News RSS (free, no key, rich Indian-
source coverage), embed them with gemini-embedding-001 (768-dim, matching the
news_items.embedding vector(768) column), and cache into Supabase. A freshness check
(fetched_at within FRESHNESS_HOURS) skips re-fetching to stay inside free quotas as
query volume grows.
"""

from __future__ import annotations

import calendar
import datetime as dt
import os
import urllib.parse
from functools import lru_cache

import feedparser
import requests
from bs4 import BeautifulSoup
from dotenv import load_dotenv

from db.client import get_instrument_id, get_or_create_instrument, get_supabase

load_dotenv()

EMBED_MODEL = os.environ.get("EMBED_MODEL", "gemini-embedding-001")
EMBED_DIM = 768
FRESHNESS_HOURS = 12
MAX_ARTICLES = 8
_UA = {"User-Agent": "Mozilla/5.0 (compatible; StockAI/1.0)"}


@lru_cache(maxsize=1)
def _genai_client():
    from google import genai
    key = os.environ.get("GEMINI_API_KEY")
    if not key:
        raise RuntimeError("GEMINI_API_KEY missing — fill it in .env")
    return genai.Client(api_key=key)


def _display_name(symbol: str, instrument_id: int | None) -> str:
    """Company name for a better news query — instruments.name, else resolved name, else ticker.

    Matters for BSE-code symbols (e.g. '540135'): querying news by the code is useless, so we
    fall back to the resolved company name ('ARC Finance Ltd') captured during resolution.
    """
    if instrument_id is not None:
        row = (get_supabase().table("instruments").select("name")
               .eq("id", instrument_id).limit(1).execute())
        if row.data and row.data[0].get("name"):
            return row.data[0]["name"]
    from data_pipeline.resolve import resolved_name
    return resolved_name(symbol) or symbol


def _query_url(symbol: str, name: str) -> str:
    """Google News RSS search URL biased toward Indian stock coverage."""
    term = name if name != symbol else f"{symbol} stock"
    q = urllib.parse.quote(f"{term} share price NSE")
    return f"https://news.google.com/rss/search?q={q}&hl=en-IN&gl=IN&ceid=IN:en"


def _published_at(entry) -> str | None:
    """ISO-8601 UTC timestamp from a feed entry's parsed date, or None."""
    tm = entry.get("published_parsed") or entry.get("updated_parsed")
    if not tm:
        return None
    return dt.datetime.fromtimestamp(calendar.timegm(tm), tz=dt.timezone.utc).isoformat()


def _fetch(url: str) -> list[dict]:
    """Fetch + parse up to MAX_ARTICLES headlines from a Google News RSS URL."""
    resp = requests.get(url, headers=_UA, timeout=15)
    feed = feedparser.parse(resp.content)
    items = []
    for e in feed.entries[:MAX_ARTICLES]:
        summary = BeautifulSoup(e.get("summary", ""), "html.parser").get_text(" ", strip=True)
        source = getattr(getattr(e, "source", None), "title", None)
        items.append({
            "title": e.get("title", "").strip(),
            "url": e.get("link"),
            "source": source,
            "published_at": _published_at(e),
            "content": summary[:2000] or None,
        })
    # Drop entries without a URL (needed for the unique key / dedup).
    return [it for it in items if it["url"]]


def _embed(texts: list[str]) -> list[list[float] | None]:
    """Batch-embed texts to 768-dim vectors. Best-effort: return Nones on failure."""
    try:
        from google.genai import types
        resp = _genai_client().models.embed_content(
            model=EMBED_MODEL, contents=texts,
            config=types.EmbedContentConfig(output_dimensionality=EMBED_DIM),
        )
        return [list(e.values) for e in resp.embeddings]
    except Exception:
        return [None] * len(texts)


def _vec_literal(vec: list[float] | None) -> str | None:
    """pgvector text literal, e.g. '[0.1,0.2,...]' — or None when embedding failed."""
    return None if vec is None else "[" + ",".join(f"{x:.6f}" for x in vec) + "]"


def has_fresh_news(instrument_id: int) -> bool:
    """True if news_items has a row for this instrument fetched within FRESHNESS_HOURS."""
    res = (get_supabase().table("news_items").select("fetched_at")
           .eq("instrument_id", instrument_id)
           .order("fetched_at", desc=True).limit(1).execute())
    if not res.data or not res.data[0].get("fetched_at"):
        return False
    last = dt.datetime.fromisoformat(res.data[0]["fetched_at"])
    return (dt.datetime.now(dt.timezone.utc) - last) < dt.timedelta(hours=FRESHNESS_HOURS)


def ingest_symbol(symbol: str) -> int:
    """Fetch → embed → cache recent news for `symbol`. Returns rows written.

    Mirrors Step 1's pattern: never creates an instrument row until real news is found,
    so bogus tickers leave nothing behind. Skips the fetch entirely when news is fresh.
    """
    symbol = symbol.strip().upper()
    sb = get_supabase()
    instrument_id = get_instrument_id(symbol)

    if instrument_id is not None and has_fresh_news(instrument_id):
        return 0

    items = _fetch(_query_url(symbol, _display_name(symbol, instrument_id)))
    if not items:
        return 0

    if instrument_id is None:
        instrument_id = get_or_create_instrument(symbol)

    embeddings = _embed([it["title"] + ". " + (it["content"] or "") for it in items])
    now = dt.datetime.now(dt.timezone.utc).isoformat()
    rows = [
        {
            "instrument_id": instrument_id,
            "title": it["title"], "content": it["content"],
            "source": it["source"], "published_at": it["published_at"],
            "url": it["url"], "fetched_at": now,
            "embedding": _vec_literal(emb),
        }
        for it, emb in zip(items, embeddings)
    ]
    sb.table("news_items").upsert(rows, on_conflict="instrument_id,url").execute()
    return len(rows)
