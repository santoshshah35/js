"""Real public data sources for demand evidence (no API keys required).

* Reddit search JSON  -- complaints, requests, "is there a tool for..." posts
* Hacker News (Algolia API) -- builder/business discussions
* Stack Exchange API -- repeated practical questions
* Google Autocomplete -- what people actually type (keyword demand signal;
  it does NOT give search volume, and the scorer treats it accordingly)

Each fetch returns ``RawEvidence`` items with a URL the owner can click to
verify. Failures (rate limits, blocks) are reported, never papered over.
"""
from __future__ import annotations

import html
import re
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from urllib.parse import quote_plus

import httpx

USER_AGENT = "digital-product-research-bot/0.1 (+self-hosted research agent)"


@dataclass
class RawEvidence:
    source: str
    query: str
    url: str
    title: str
    text: str
    engagement: int = 0
    published_at: datetime | None = None


@dataclass
class FetchReport:
    items: list[RawEvidence] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)


class _RateLimiter:
    """Minimum interval between requests per host (process-local)."""

    def __init__(self, min_interval: float = 2.0):
        self.min_interval = min_interval
        self._last: dict[str, float] = {}
        self._lock = threading.Lock()

    def wait(self, host: str) -> None:
        with self._lock:
            now = time.monotonic()
            wait = self._last.get(host, 0) + self.min_interval - now
            if wait > 0:
                time.sleep(wait)
            self._last[host] = time.monotonic()


def _clean(text: str | None, limit: int = 1500) -> str:
    text = html.unescape(re.sub(r"<[^>]+>", " ", text or ""))
    return re.sub(r"\s+", " ", text).strip()[:limit]


def _ts(value) -> datetime | None:
    try:
        return datetime.fromtimestamp(float(value), tz=timezone.utc).replace(tzinfo=None)
    except Exception:
        return None


class Sources:
    def __init__(self, client: httpx.Client | None = None, min_interval: float = 2.0):
        self.client = client or httpx.Client(timeout=20, headers={"User-Agent": USER_AGENT},
                                             follow_redirects=True)
        self.limiter = _RateLimiter(min_interval)

    def _get(self, url: str, params: dict | None = None) -> httpx.Response:
        host = httpx.URL(url).host
        self.limiter.wait(host)
        resp = self.client.get(url, params=params)
        resp.raise_for_status()
        return resp

    # ------------------------------------------------------------------
    def reddit(self, query: str, limit: int = 25) -> list[RawEvidence]:
        data = self._get("https://www.reddit.com/search.json",
                         {"q": query, "sort": "relevance", "t": "year", "limit": limit, "type": "link"}).json()
        out = []
        for child in data.get("data", {}).get("children", []):
            d = child.get("data", {})
            if d.get("over_18"):
                continue
            out.append(RawEvidence(
                source="reddit", query=query,
                url="https://www.reddit.com" + d.get("permalink", ""),
                title=_clean(d.get("title"), 300),
                text=_clean(d.get("selftext")),
                engagement=int(d.get("score", 0)) + int(d.get("num_comments", 0)),
                published_at=_ts(d.get("created_utc")),
            ))
        return out

    def hackernews(self, query: str, limit: int = 20) -> list[RawEvidence]:
        data = self._get("https://hn.algolia.com/api/v1/search",
                         {"query": query, "tags": "(story,comment)", "hitsPerPage": limit}).json()
        out = []
        for h in data.get("hits", []):
            oid = h.get("objectID")
            out.append(RawEvidence(
                source="hackernews", query=query,
                url=f"https://news.ycombinator.com/item?id={oid}",
                title=_clean(h.get("title") or h.get("story_title"), 300),
                text=_clean(h.get("comment_text") or h.get("story_text")),
                engagement=int(h.get("points") or 0) + int(h.get("num_comments") or 0),
                published_at=_ts(h.get("created_at_i")),
            ))
        return out

    def stackexchange(self, query: str, site: str = "webapps", limit: int = 20) -> list[RawEvidence]:
        data = self._get("https://api.stackexchange.com/2.3/search/advanced",
                         {"q": query, "site": site, "order": "desc", "sort": "votes",
                          "pagesize": limit, "filter": "withbody"}).json()
        out = []
        for q in data.get("items", []):
            out.append(RawEvidence(
                source="stackexchange", query=query, url=q.get("link", ""),
                title=_clean(q.get("title"), 300), text=_clean(q.get("body")),
                engagement=int(q.get("score", 0)) + int(q.get("answer_count", 0)) + int(q.get("view_count", 0)) // 100,
                published_at=_ts(q.get("creation_date")),
            ))
        return out

    def google_suggest(self, query: str) -> list[RawEvidence]:
        data = self._get("https://suggestqueries.google.com/complete/search",
                         {"client": "firefox", "q": query}).json()
        suggestions = data[1] if isinstance(data, list) and len(data) > 1 else []
        return [RawEvidence(source="google_suggest", query=query,
                            url=f"https://www.google.com/search?q={quote_plus(s)}",
                            title=s, text=f"Google autocomplete suggestion for '{query}'", engagement=0)
                for s in suggestions]

    # ------------------------------------------------------------------
    def gather(self, query: str, stack_sites: tuple[str, ...] = ("webapps",)) -> FetchReport:
        report = FetchReport()
        fetchers = [("reddit", lambda: self.reddit(query)),
                    ("hackernews", lambda: self.hackernews(query)),
                    ("google_suggest", lambda: self.google_suggest(query))]
        fetchers += [(f"stackexchange:{s}", lambda s=s: self.stackexchange(query, s)) for s in stack_sites]
        for name, fn in fetchers:
            try:
                report.items.extend(fn())
            except Exception as exc:
                report.errors.append(f"{name}: {type(exc).__name__}: {str(exc)[:200]}")
        return report
