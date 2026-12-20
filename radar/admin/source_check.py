"""Validate feeds and public HTML sources before adding them."""

from __future__ import annotations

import re
from urllib.parse import urldefrag, urljoin, urlsplit, urlunsplit

import httpx
from selectolax.parser import HTMLParser

from radar.fetch.http import HttpClient, RobotsDenied
from radar.fetch.layout import LayoutChanged
from radar.sources.feed import feed_entries
from radar.sources._web_listing import page_items

_LOOKS_HTML = re.compile(r"<!doctype\s+html|<(?:html|head|body|main|article)[\s>]", re.I)
_PROBES = ("feed/", "rss.xml", "atom.xml", "feed")


def _feed_candidates(html, page):
    doc = HTMLParser(html)
    for tag in doc.css("link[rel][href]"):
        attrs = tag.attributes
        if "alternate" not in attrs["rel"].lower().split():
            continue
        kind = attrs.get("type", "").lower().split(";")[0].strip()
        href = attrs["href"].strip()
        if kind in ("application/rss+xml", "application/atom+xml", "application/feed+json", "application/xml", "text/xml") or (
                not kind and not attrs.get("hreflang") and href.rstrip("/").endswith(("feed", ".xml", ".rss", ".atom"))):
            try:
                yield urldefrag(urljoin(page, href)).url
            except ValueError:
                continue
    parts = urlsplit(page)
    base = urlunsplit((parts.scheme, parts.netloc, parts.path.rstrip("/") + "/", "", ""))
    for suffix in _PROBES:
        yield urljoin(base, suffix)


def _source_invalid(message: str) -> Exception:
    """The error type `add_feed_source` callers already handle — lazy import
    keeps this module independent of the settings module's import weight."""
    from radar.admin.settings import SourceInvalid

    return SourceInvalid(message)


def _browser_hint() -> str:
    """What to say about Use browser — only recommended when it can run."""
    from radar.fetch import browser as browser_fetch

    cap = browser_fetch.capability()
    if cap["available"]:
        return " If the site blocks crawlers outright, tick Use browser."
    return ""


def _robots_message(exc: RobotsDenied) -> str:
    """One message per RobotsDenied.reason — policy and unreachable differ."""
    if exc.reason == "noindex":
        return (
            "that page is marked noindex — the site asks that it not be "
            "read. Pick a different feed page."
        )
    if exc.reason == "robots_unavailable":
        detail = exc.detail or "it did not answer"
        return f"the site's robots.txt could not be read ({detail}). Try again later."
    return (
        "the site's robots.txt disallows this page for the radar crawler. "
        "Ask the publisher for an allowed feed URL."
    )


def _blocked_message(status: int) -> str:
    """HTTP-level refusals, named for what they are — never 'not a feed'."""
    if status == 401:
        return (
            "the page answered HTTP 401 — it needs a sign-in, so it cannot "
            "be a public feed the radar can read."
        )
    if status == 429:
        return (
            "the page answered HTTP 429 — the site is rate-limiting this "
            "crawler. Try again later."
        )
    if status == 451:
        return "the page answered HTTP 451 — access is restricted for legal reasons."
    return (
        f"the page answered HTTP {status} — the site is refusing this "
        "crawler."
        + _browser_hint()
        + " Alternatively, contact the publisher to allowlist the radar "
          "User-Agent."
    )


def _read(url, http, use_browser, ignore_robots):
    if use_browser:
        from radar.fetch import browser as browser_fetch

        try:
            return browser_fetch.render(url, timeout_ms=20_000), url
        except Exception as exc:  # Browser exceptions can contain credentials.
            raise _source_invalid(
                f"the browser could not open that URL ({type(exc).__name__})"
            ) from exc
    try:
        from radar.fetch.http import get_public_source

        response = get_public_source(http, url, ignore_robots=ignore_robots)
    except RobotsDenied as exc:
        raise _source_invalid(_robots_message(exc)) from exc
    except (httpx.HTTPError, OSError, ValueError) as exc:
        raise _source_invalid(f"could not open that URL ({type(exc).__name__}: {exc})") from exc
    if response.status in (401, 403, 429, 451):
        raise _source_invalid(_blocked_message(response.status))
    if not response.ok:
        raise _source_invalid(f"the page answered HTTP {response.status}")
    return response.text, getattr(response, "url", url)


def _resolve(key, url, http, use_browser, ignore_robots):
    payload, page = _read(url, http, use_browser, ignore_robots)
    try:
        feed_entries(payload, key)
        return page
    except LayoutChanged as exc:
        if not _LOOKS_HTML.search(payload):
            raise _source_invalid(f"that URL is not a readable RSS or Atom feed or JSON Feed: {exc}") from exc

    from radar.admin.settings import SourceInvalid
    from radar.sources._common import meta_noindex

    if meta_noindex(HTMLParser(payload)):
        raise _source_invalid(_robots_message(RobotsDenied(page, reason="noindex")))

    tried = []
    items = page_items(payload, key, page)
    candidates = list(_feed_candidates(payload, page))
    if not items:
        candidates.extend(urljoin(page, "/" + suffix) for suffix in _PROBES)
    eligible = dict.fromkeys(c for c in candidates if c.startswith("https://")
                             and c not in (url, page))
    for candidate in list(eligible)[:10]:
        try:
            candidate_payload, resolved = _read(candidate, http, use_browser, ignore_robots)
            feed_entries(candidate_payload, key)
            return resolved
        except (SourceInvalid, LayoutChanged) as exc:
            tried.append(f"{candidate} ({exc})")

    if items:
        return page
    raise _source_invalid(
        "That URL leads to an HTML web page, not an RSS, Atom or JSON Feed. "
        "No readable articles or directory entries were found. Feed URLs tried: "
        + ", ".join(tried)
    )


def check_feed(key: str, url: str, *, ignore_robots: bool = False,
               use_browser: bool = False) -> str:
    """Return the usable feed URL, or the page URL for an HTML source."""
    if use_browser:
        from radar.fetch import browser as browser_fetch

        cap = browser_fetch.capability()
        if not cap["available"]:
            raise _source_invalid(
                f"Use browser cannot run on this install: {cap['reason']}. "
                "Leave it unticked and fetch over HTTP instead."
            )
        return _resolve(key, url, None, True, ignore_robots)

    with HttpClient(timeout=8, max_retries=1, obey_robots=not ignore_robots) as http:
        return _resolve(key, url, http, False, ignore_robots)
