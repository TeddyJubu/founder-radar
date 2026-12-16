"""Validating a feed URL before it becomes a source.

`check_feed` is the one fetch-and-parse the Control room runs when an
operator adds a source. Its job is honest errors: a robots denial that was a
*policy* says so, one that was robots.txt *not answering* says that instead,
a site answering 403 is "the site is refusing this crawler" — never "not a
feed" — and an HTML page that is not a feed says "paste the feed URL", not
something that hints ignoring robots might help.

"Use browser" is gated on `radar.fetch.browser.capability()`: when
CloakBrowser is not installed or has no license key, the request is refused
with the real reason instead of recommending a fetch that can only fail.
"""

from __future__ import annotations

import re
from typing import Any

from radar.fetch.http import HttpClient, RobotsDenied

_FEED_LINK = re.compile(
    r"<link\b[^>]*rel=[\"']alternate[\"'][^>]*>",
    re.I,
)
_HREF = re.compile(r"href=[\"']([^\"']+)[\"']", re.I)
_TYPE = re.compile(r"type=[\"']([^\"']+)[\"']", re.I)
_LOOKS_HTML = re.compile(r"<!doctype\s+html|<html[\s>]|<head[\s>]", re.I)


def _feed_link(html: str, page: str) -> str:
    """The RSS/Atom href on an ordinary web page, if the page declares one."""
    from urllib.parse import urljoin

    for tag in _FEED_LINK.findall(html or ""):
        kind = (_TYPE.search(tag).group(1) if _TYPE.search(tag) else "").lower()
        href = _HREF.search(tag)
        if not href:
            continue
        if kind and "rss" not in kind and "atom" not in kind and "xml" not in kind:
            continue
        found = urljoin(page, href.group(1).strip())
        if found.startswith("https://") and found != page:
            return found
    return ""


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
        return (
            "the site's robots.txt could not be read — it did not answer — "
            "so the fetch was refused rather than guessed. Try again later."
        )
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


def _parse_feed(text: str, key: str, page: str) -> Any:
    """Parse `text` as RSS/Atom, or raise the specific reason it is not one.

    An HTML page is named as such — the operator pasted a page URL, and the
    fix is the feed URL, not an override. Any other parse failure is a plain
    "not a feed".
    """
    from radar.fetch.layout import LayoutChanged
    from radar.sources._common import rss_feed

    try:
        return rss_feed(text, key)
    except Exception as exc:  # noqa: BLE001 - the Control room must say why
        if _LOOKS_HTML.search(text or ""):
            raise _source_invalid(
                "that page is an HTML web page, not an RSS or Atom feed. "
                "Paste the feed address itself — it often ends in /feed/ or "
                "/rss.xml."
            ) from exc
        if isinstance(exc, LayoutChanged) and "no entries" in str(exc):
            # A real feed with zero items is valid but useless as a source.
            raise _source_invalid("the feed parsed but has no entries") from exc
        raise _source_invalid(
            f"that URL is not a readable RSS or Atom feed "
            f"({type(exc).__name__}). Paste the feed address itself — it "
            "often ends in /feed/ or /rss.xml."
        ) from exc


def check_feed(key: str, url: str, *, ignore_robots: bool = False,
               use_browser: bool = False, _depth: int = 0) -> str:
    """Fetch `url` once and return the feed URL that actually parsed.

    A company or programme page that declares an `<link rel=alternate>` feed
    is followed once — the feed, not the page, is what gets saved. Anything
    else is a plain `SourceInvalid` naming the real problem: robots policy,
    robots.txt unreachable, an HTTP refusal, an HTML page, or a browser that
    is not configured.
    """
    from radar.fetch import browser as browser_fetch

    if use_browser:
        cap = browser_fetch.capability()
        if not cap["available"]:
            raise _source_invalid(
                f"Use browser cannot run on this install: {cap['reason']}. "
                "Leave it unticked and fetch over HTTP instead."
            )
        try:
            text = browser_fetch.render(url, timeout_ms=20_000)
        except Exception as exc:  # noqa: BLE001
            raise _source_invalid(
                f"the browser could not open that URL ({type(exc).__name__})"
            ) from exc
        try:
            entries, _ = _parse_feed(text, key, url)
        except Exception as exc:
            alt = _feed_link(text, url) if _depth < 1 and _LOOKS_HTML.search(text or "") else ""
            if alt:
                return check_feed(key, alt, ignore_robots=ignore_robots,
                                  use_browser=use_browser, _depth=_depth + 1)
            raise exc
        if not entries:
            raise _source_invalid("the feed has no entries")
        return url

    try:
        with HttpClient(timeout=10, max_retries=0,
                        obey_robots=not ignore_robots) as http:
            # Only pass check_robots when overriding — keep the default path
            # identical so simple test doubles of get(url) still work.
            if ignore_robots:
                resp = http.get(url, check_robots=False)
            else:
                resp = http.get(url)
    except RobotsDenied as exc:
        raise _source_invalid(_robots_message(exc)) from exc
    except Exception as exc:  # noqa: BLE001 - the Control room must say why
        raise _source_invalid(f"could not open that URL ({type(exc).__name__})") from exc
    if resp.status in (401, 403, 429, 451):
        raise _source_invalid(_blocked_message(resp.status))
    if not resp.ok:
        raise _source_invalid(f"the page answered HTTP {resp.status}")
    try:
        entries, _ = _parse_feed(resp.text, key, url)
    except Exception as exc:
        alt = _feed_link(resp.text, url) if _depth < 1 and _LOOKS_HTML.search(resp.text or "") else ""
        if alt:
            return check_feed(key, alt, ignore_robots=ignore_robots,
                              _depth=_depth + 1)
        raise exc
    if not entries:
        raise _source_invalid("the feed has no entries")
    return url


__all__ = ["check_feed"]
