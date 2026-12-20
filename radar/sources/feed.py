"""Ingest public feeds and HTML pages added in the Control Room."""

from __future__ import annotations

from typing import Iterable
import json

from radar.fetch.layout import LayoutChanged
from radar.sources._common import after, clean_text, parse_date, require_ok, rss_feed, strip_html, unique_by_id
from radar.sources.base import FetchContext, RawItem

PREFIX = "feed_"
#: Below this, the feed carries an excerpt and the article page is fetched.
FULL_TEXT_MIN = 600
FUNDING_WORDS = ("raise", "raises", "raised", "funding", "investment", "seed",
                 "pre-seed", "series a", "backs", "secures", "grant", "cohort")


def feed_entries(payload: str | bytes, key: str) -> tuple[list[dict], str]:
    """Read standard RSS, Atom and JSON Feed using the same runtime parser."""
    text = payload.decode("utf-8-sig", "replace") if isinstance(payload, bytes) else payload
    if not text.lstrip("\ufeff \r\n\t").startswith("{"):
        return rss_feed(payload, key)
    from radar.qa.provenance import _public

    try:
        feed = json.loads(text.lstrip("\ufeff"))
    except ValueError as exc:
        raise LayoutChanged(key, "invalid JSON Feed") from exc
    if (not isinstance(feed, dict)
            or feed.get("version") not in ("https://jsonfeed.org/version/1", "https://jsonfeed.org/version/1.1")
            or not isinstance(feed.get("items"), list)):
        raise LayoutChanged(key, "JSON is not a supported JSON Feed")
    entries = []
    for item in feed["items"]:
        if not isinstance(item, dict):
            continue
        link = item.get("url") or item.get("external_url")
        identity = item.get("id")
        if not isinstance(link, str) or not isinstance(identity, str) or not identity:
            continue
        try:
            _public(link, resolve=False)
        except ValueError:
            continue
        title = item.get("title")
        summary = item.get("summary")
        full = item.get("content_text") or item.get("content_html")
        if isinstance(item.get("content_text"), str) and item["content_text"]:
            body = clean_text(item["content_text"])
        elif isinstance(item.get("content_html"), str) and item["content_html"]:
            body = strip_html(item["content_html"])
        else:
            body = clean_text(summary) if isinstance(summary, str) else ""
        heading = clean_text(title) if isinstance(title, str) else body[:120]
        if not heading:
            continue
        entries.append({
            "id": identity, "link": link, "title": heading, "body": body,
            "date": parse_date(item.get("date_published")), "tags": [],
            "has_full_text": isinstance(full, str) and bool(full),
        })
    if not entries:
        raise LayoutChanged(key, "JSON Feed has no readable public items")
    return entries, "jsonfeed:" + feed["version"].rsplit("/", 1)[-1]


class FeedAdapter:
    kind = "news"
    schedule = "daily"
    requires_browser = False
    track = "A"

    def __init__(self, key: str, url: str, *, ignore_robots: bool = False,
                 use_browser: bool = False) -> None:
        self.key = key
        self.endpoint = url
        self.homepage = url
        self.ignore_robots = bool(ignore_robots)
        self.use_browser = bool(use_browser)

    def fetch(self, ctx: FetchContext) -> Iterable[RawItem]:
        if self.use_browser:
            # Operator opted in: the site refuses non-browser clients, so the
            # feed is read from the rendered page. No conditional GET — a
            # browser cannot send If-None-Match.
            from radar.fetch import browser as browser_fetch
            from radar.sources.base import SourceError

            try:
                html = browser_fetch.render(self.endpoint)
            except Exception as exc:  # noqa: BLE001
                raise SourceError(
                    f"{self.key}: browser fetch failed for {self.endpoint}: {exc}"
                ) from exc
            return list(after(unique_by_id(self.parse(html)), ctx.since))
        from functools import partial

        from radar.fetch.http import HttpClient, get_public_source

        request = partial(get_public_source, ctx.http, ignore_robots=self.ignore_robots)
        if isinstance(ctx.http, HttpClient) and ctx.db is not None:
            resp = ctx.http.get_conditional(self.endpoint, ctx.db, request=request,
                                            replay=True)
        else:
            resp = request(self.endpoint)
        if resp.status == 304:
            return []
        url = getattr(resp, "url", self.endpoint)
        require_ok(resp, self.key, url)
        return list(after(unique_by_id(self.parse(resp.text, url=url)), ctx.since))

    def parse(self, payload: str | bytes, *, url: str | None = None) -> list[RawItem]:
        from radar.sources._web_listing import page_items

        self.last_fingerprint = None
        try:
            entries, self.last_fingerprint = feed_entries(payload, self.key)
        except LayoutChanged:
            items = page_items(payload, self.key, url or self.endpoint)
            if items:
                return items
            raise
        return [self._item(entry) for entry in entries]

    def _item(self, entry: dict) -> RawItem:
        body = entry["body"]
        full = entry["has_full_text"] and len(body) >= FULL_TEXT_MIN
        haystack = f"{entry['title']} {' '.join(entry['tags'])}".lower()
        return RawItem(
            source_key=self.key,
            source_url=entry["link"],
            external_id=str(entry["id"]),
            published_at=entry["date"],
            title=entry["title"],
            body_text=body or None,
            structured={
                "date_confidence": "exact" if entry["date"] else "unknown",
                "full_text_in_feed": full,
                "company_link_evidence": entry.get("company_link_evidence", []),
                "tags": entry["tags"],
            },
            kind_hint="funding_round" if any(w in haystack for w in FUNDING_WORDS)
            else "news_mention",
        )


def feed_adapters(configured) -> list[FeedAdapter]:
    """Adapters for every enabled `feed_*` source that has a URL."""
    return [
        FeedAdapter(s.key, s.url,
                    ignore_robots=bool(getattr(s, "ignore_robots", False)),
                    use_browser=bool(getattr(s, "use_browser", False)))
        for s in configured
        if s.key.startswith(PREFIX) and getattr(s, "url", "") and s.enabled
    ]
