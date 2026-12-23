"""SSRF-safe external reference search helpers (Wikipedia + DuckDuckGo Instant Answer)."""

import html
import logging
import re
from typing import Dict, List, Optional
from urllib.parse import quote

import httpx

logger = logging.getLogger(__name__)

_TAG_RE = re.compile(r"<[^>]+>")
_WIKIPEDIA_API = "https://en.wikipedia.org/w/api.php"
_DDG_API = "https://api.duckduckgo.com/"
_USER_AGENT = "TaleTomoResearcher/1.0 (https://github.com/mughir/taletomo)"


def _clean_text(raw: str, max_len: int = 260) -> str:
    txt = html.unescape(_TAG_RE.sub(" ", str(raw or "")))
    txt = re.sub(r"\s+", " ", txt).strip()
    return txt[:max_len]


def _safe_https_url(url: str) -> str:
    cleaned = str(url or "").strip()
    return cleaned if cleaned.startswith("https://") else ""


def search_wikipedia(
    query: str,
    max_results: int = 3,
    transport: Optional[httpx.BaseTransport] = None,
    timeout: float = 8.0,
) -> List[Dict[str, str]]:
    """Queries Wikipedia's public search API with redirects disabled."""
    q = (query or "").strip()
    if not q:
        return []
    params = {
        "action": "query",
        "list": "search",
        "srsearch": q,
        "srlimit": max(1, min(5, int(max_results))),
        "format": "json",
        "utf8": "1",
    }
    try:
        with httpx.Client(
            timeout=timeout,
            follow_redirects=False,
            transport=transport,
            headers={"User-Agent": _USER_AGENT},
        ) as client:
            resp = client.get(_WIKIPEDIA_API, params=params)
        if resp.status_code != 200:
            logger.debug("Wikipedia search HTTP %d for query=%r", resp.status_code, q)
            return []
        data = resp.json()
        items = ((data.get("query") or {}).get("search")) or []
        results: List[Dict[str, str]] = []
        for item in items:
            title = _clean_text(item.get("title", ""), max_len=120)
            if not title:
                continue
            url = f"https://en.wikipedia.org/wiki/{quote(title.replace(' ', '_'))}"
            snippet = _clean_text(item.get("snippet", ""), max_len=280)
            results.append(
                {
                    "title": title,
                    "url": url,
                    "snippet": snippet,
                    "provider": "wikipedia",
                }
            )
        return results
    except Exception as exc:
        logger.warning("Wikipedia search failed for %r: %s", q, exc)
        return []


def search_duckduckgo(
    query: str,
    max_results: int = 2,
    transport: Optional[httpx.BaseTransport] = None,
    timeout: float = 8.0,
) -> List[Dict[str, str]]:
    """Queries DuckDuckGo's Instant Answer JSON API with redirects disabled."""
    q = (query or "").strip()
    if not q:
        return []
    params = {
        "q": q,
        "format": "json",
        "no_html": "1",
        "skip_disambig": "1",
    }
    try:
        with httpx.Client(
            timeout=timeout,
            follow_redirects=False,
            transport=transport,
            headers={"User-Agent": _USER_AGENT},
        ) as client:
            resp = client.get(_DDG_API, params=params)
        if resp.status_code != 200:
            logger.debug("DuckDuckGo search HTTP %d for query=%r", resp.status_code, q)
            return []
        data = resp.json()
        results: List[Dict[str, str]] = []
        abstract_text = _clean_text(data.get("AbstractText", ""), max_len=280)
        abstract_url = _safe_https_url(data.get("AbstractURL", ""))
        heading = _clean_text(data.get("Heading", "") or q, max_len=120)
        if abstract_text and abstract_url:
            results.append(
                {
                    "title": heading,
                    "url": abstract_url,
                    "snippet": abstract_text,
                    "provider": "duckduckgo",
                }
            )
        for topic in data.get("RelatedTopics") or []:
            if len(results) >= max_results:
                break
            if not isinstance(topic, dict):
                continue
            text = _clean_text(topic.get("Text", ""), max_len=240)
            url = _safe_https_url(topic.get("FirstURL", ""))
            if text and url:
                title = text.split(" - ", 1)[0][:100]
                results.append(
                    {
                        "title": title,
                        "url": url,
                        "snippet": text,
                        "provider": "duckduckgo",
                    }
                )
        return results[:max_results]
    except Exception as exc:
        logger.warning("DuckDuckGo search failed for %r: %s", q, exc)
        return []


def run_reference_search(
    queries: List[str],
    max_total: int = 5,
    transport: Optional[httpx.BaseTransport] = None,
) -> List[Dict[str, str]]:
    """Runs deduplicated Wikipedia + DuckDuckGo lookups across up to 3 queries."""
    seen_urls = set()
    sources: List[Dict[str, str]] = []
    clean_queries = [str(q).strip() for q in (queries or []) if str(q).strip()][:3]

    for q in clean_queries:
        for hit in search_wikipedia(q, max_results=2, transport=transport):
            if hit["url"] not in seen_urls:
                seen_urls.add(hit["url"])
                sources.append(hit)
            if len(sources) >= max_total:
                return sources
        for hit in search_duckduckgo(q, max_results=1, transport=transport):
            if hit["url"] not in seen_urls:
                seen_urls.add(hit["url"])
                sources.append(hit)
            if len(sources) >= max_total:
                return sources
    return sources


def format_sources_block(sources: List[Dict[str, str]]) -> str:
    if not sources:
        return ""
    lines = ["VERIFIED EXTERNAL SOURCES (cite as [1], [2], etc.; do NOT invent facts outside these sources or canon):"]
    for idx, src in enumerate(sources, start=1):
        title = _clean_text(src.get("title", "Source"), max_len=100)
        url = _safe_https_url(src.get("url", ""))
        snippet = _clean_text(src.get("snippet", ""), max_len=240)
        provider = src.get("provider", "web")
        lines.append(f"[{idx}] {title} ({provider}) — {url}\n    {snippet}")
    return "\n".join(lines)


def format_sources_for_log(sources: List[Dict[str, str]]) -> str:
    if not sources:
        return ""
    lines = ["Sources:"]
    for idx, src in enumerate(sources[:5], start=1):
        title = _clean_text(src.get("title", "Source"), max_len=80)
        url = _safe_https_url(src.get("url", ""))
        lines.append(f"  [{idx}] {title} — {url}")
    return "\n".join(lines)
