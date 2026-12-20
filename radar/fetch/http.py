"""One HTTP client for the whole system: retries, timeouts, conditional GET.

Every outbound request goes through here so politeness and rate limiting cannot
be forgotten in an adapter. Retries use full jitter and honour `Retry-After`.
"""

from __future__ import annotations

import hashlib
import os
import random
import re
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Any, Mapping
from urllib.parse import urljoin, urlsplit

import httpx

from radar.fetch.ratelimit import RateLimiter
from radar.fetch.robots import RobotsCache

DEFAULT_UA = (
    "founder-radar/2.0 (+https://example.com/privacy-notice; contact@example.com)"
)
DEFAULT_ACCEPT = (
    "text/html,application/xhtml+xml,application/rss+xml,application/atom+xml,"
    "application/xml;q=0.9,application/json;q=0.8,*/*;q=0.7"
)
RETRY_STATUS = {429, 500, 502, 503, 504}
REDIRECT_STATUS = {301, 302, 303, 307, 308}


def user_agent() -> str:
    """Honest UA with a working contact URL. Never disguise the crawler."""
    return os.environ.get("RADAR_USER_AGENT", DEFAULT_UA)


def request_user_agent() -> str:
    agent = user_agent()
    if agent.startswith("Mozilla/"):
        return agent
    return (
        "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
        f"(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36 {agent}"
    )


_PLACEHOLDER_HOST = re.compile(r"(?<![\w.-])example\.(?:com|org|net)\b", re.I)


def user_agent_is_placeholder(agent: str | None = None) -> bool:
    """True while the contact details are the template's `example.com` ones.

    The point of an honest User-Agent is that a webmaster who is being
    crawled can write to someone. A placeholder address reaches nobody, and
    the sites that block the crawler (403 on every request) have no way to
    ask for an allowlisting — so `doctor` says so instead of it staying a
    silent default.
    """
    return bool(_PLACEHOLDER_HOST.search(agent if agent is not None else user_agent()))


def sha256_text(text: str) -> str:
    """Hash the EXTRACTED text, never the raw HTML — raw HTML changes every load."""
    return hashlib.sha256(text.encode("utf-8", "replace")).hexdigest()


class RobotsDenied(Exception):
    """robots.txt disallows this URL. Not an error to retry — a decision."""

    def __init__(self, url: str, *, reason: str = "robots_policy",
                 detail: str | None = None) -> None:
        super().__init__(f"{url} (robots.txt: {detail})" if detail else url)
        self.reason = "noindex" if url.startswith(("X-Robots-Tag noindex:", "HTML meta noindex:")) else reason
        self.detail = detail


@dataclass
class Response:
    url: str
    status: int
    text: str
    headers: Mapping[str, str]
    from_cache: bool = False

    @property
    def ok(self) -> bool:
        return 200 <= self.status < 300

    def json(self) -> Any:
        import json

        return json.loads(self.text)


class HttpClient:
    """Polite, retrying, robots-respecting HTTP.

    `transport` exists purely so tests can inject fixtures — the suite must make
    zero real network calls.
    """

    def __init__(
        self,
        *,
        timeout: float = 20.0,
        max_retries: int = 3,
        limiter: RateLimiter | None = None,
        robots: RobotsCache | None = None,
        transport: httpx.BaseTransport | None = None,
        obey_robots: bool = True,
        sleep=time.sleep,
    ) -> None:
        self.timeout = timeout
        self.max_retries = max_retries
        self.limiter = limiter or RateLimiter()
        self.obey_robots = obey_robots
        self._sleep = sleep
        self._resolve_source_hosts = transport is None
        self._client = httpx.Client(
            timeout=timeout,
            follow_redirects=True,
            headers={"User-Agent": request_user_agent(), "Accept": DEFAULT_ACCEPT},
            transport=transport,
        )
        self.robots = robots if robots is not None else RobotsCache(self._client)
        self.request_count = 0
        self._count_lock = threading.Lock()

    # ---------------------------------------------------------------- public

    def get(
        self,
        url: str,
        *,
        params: Mapping[str, Any] | None = None,
        headers: Mapping[str, str] | None = None,
        auth: tuple[str, str] | None = None,
        check_robots: bool | None = None,
        timeout: float | None = None,
        max_retries: int | None = None,
        follow_redirects: bool | None = None,
        max_bytes: int | None = None,
    ) -> Response:
        host = urlsplit(url).netloc

        if check_robots if check_robots is not None else self.obey_robots:
            if not self.robots.allowed(url, user_agent()):
                reason = getattr(self.robots, "denial_reason", lambda _: "robots_policy")(url)
                detail = getattr(self.robots, "failure", lambda _: None)(url)
                raise RobotsDenied(url, reason=reason, detail=detail)
            delay = self.robots.crawl_delay(url, user_agent())
            if delay:
                self.limiter.set_delay(host, delay)

        retries = self.max_retries if max_retries is None else max_retries
        last_exc: Exception | None = None
        for attempt in range(retries + 1):
            self.limiter.acquire(host, sleep=self._sleep)
            try:
                with self._count_lock:
                    self.request_count += 1
                options = dict(params=params, headers=dict(headers or {}), auth=auth,
                               timeout=self.timeout if timeout is None else timeout,
                               follow_redirects=self._client.follow_redirects if follow_redirects is None else follow_redirects)
                if max_bytes is None:
                    r = self._client.get(url, **options)
                else:
                    if max_bytes <= 0:
                        raise ValueError('max_bytes must be positive')
                    with self._client.stream('GET', url, **options) as streamed:
                        chunks, size = [], 0
                        for chunk in streamed.iter_bytes(chunk_size=16_384):
                            size += len(chunk)
                            if size > max_bytes:
                                raise ValueError('response exceeds byte limit')
                            chunks.append(chunk)
                        # iter_bytes already decodes gzip/deflate. Reconstructing
                        # with Content-Encoding would decode the plain body again.
                        decoded_headers = dict(streamed.headers)
                        decoded_headers.pop('content-encoding', None)
                        decoded_headers.pop('content-length', None)
                        r = httpx.Response(streamed.status_code, headers=decoded_headers,
                                           content=b''.join(chunks), request=streamed.request)
            except httpx.HTTPError as exc:      # transport failure
                last_exc = exc
                if attempt == retries:
                    raise
                self._backoff(attempt, None)
                continue

            retryable = r.status_code in RETRY_STATUS or r.status_code == 403
            if retryable and attempt < retries and (r.status_code != 403 or attempt == 0):
                if self._backoff(attempt, r.headers.get("Retry-After")):
                    continue

            # noindex is a property of a page that was served. Error pages
            # carry it too — Cloudflare's 403 challenge, most 404 templates —
            # and reading theirs reported "HTML meta noindex" for what was
            # really a refusal or a moved page (Outward, Mercia and Sheffield,
            # Oct 2026). Non-2xx answers go back to the adapter as statuses.
            if 200 <= r.status_code < 300 or r.status_code == 304:
                # WordPress sends X-Robots-Tag: noindex by default on feeds
                # and wp-json (Northern Accelerator /feed/ is rss+xml and its
                # wp-json is json; Carbon13 does the same). "Don't index me"
                # only means something for a page, so honour the header --
                # like the meta tag below -- on HTML responses only.
                if "html" in r.headers.get("content-type", "").lower():
                    from radar.sources._common import header_noindex, meta_noindex
                    if header_noindex(r.headers):
                        raise RobotsDenied(f"X-Robots-Tag noindex: {r.url}")
                    from selectolax.parser import HTMLParser
                    if meta_noindex(HTMLParser(r.text)):
                        raise RobotsDenied(f"HTML meta noindex: {r.url}")
            return Response(str(r.url), r.status_code, r.text, dict(r.headers),
                            from_cache=r.status_code == 304)

        raise last_exc or RuntimeError(f"unreachable: {url}")

    def get_conditional(self, url: str, db, *, request=None, replay=False, **kwargs) -> Response | None:
        """Conditional GET via `fetch_log`. Returns None when nothing changed.

        A 304, or a 200 whose response text hashes to the stored value, both
        mean "no new content" — the second case is what catches servers that
        never send an ETag. Replay returns the cached document on a 304 so
        a new scan can retry downstream article processing.
        """
        row = db.one("SELECT * FROM fetch_log WHERE url = ?", (url,))
        headers = dict(kwargs.pop("headers", {}) or {})
        if row and (not replay or row["response_text"] is not None):
            if row["etag"]:
                headers["If-None-Match"] = row["etag"]
            if row["last_modified"]:
                headers["If-Modified-Since"] = row["last_modified"]

        fetch = request or self.get
        resp = fetch(url, headers=headers, **kwargs)
        if resp.status == 304:
            if not replay:
                return None
            if row and row["response_text"] is not None and row["response_url"] == resp.url:
                return Response(resp.url, 200, row["response_text"],
                                resp.headers, from_cache=True)
            return fetch(url, headers={"Cache-Control": "no-cache"}, **kwargs)
        if not resp.ok:
            return resp

        digest = sha256_text(resp.text)
        unchanged = bool(row) and row["content_sha256"] == digest
        has_validator = resp.headers.get("etag") or resp.headers.get("last-modified")
        body = resp.text if replay and has_validator and len(resp.text) <= 1_000_000 else None
        db.execute(
            """INSERT INTO fetch_log(url, etag, last_modified, content_sha256, status,
                                     fetched_at, response_text, response_url)
               VALUES (?,?,?,?,?,datetime('now'),?,?)
               ON CONFLICT(url) DO UPDATE SET
                 etag=excluded.etag, last_modified=excluded.last_modified,
                 content_sha256=excluded.content_sha256, status=excluded.status,
                 fetched_at=excluded.fetched_at, response_text=excluded.response_text,
                 response_url=excluded.response_url""",
            (url, resp.headers.get("etag"), resp.headers.get("last-modified"),
             digest, resp.status, body, resp.url),
        )
        return None if unchanged and not replay else resp

    def close(self) -> None:
        self._client.close()

    def __enter__(self) -> "HttpClient":
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    # --------------------------------------------------------------- private

    def _backoff(self, attempt: int, retry_after: str | None) -> bool:
        if retry_after:
            try:
                delay = float(retry_after)
            except ValueError:
                try:
                    when = parsedate_to_datetime(retry_after)
                    delay = (when - datetime.now(timezone.utc)).total_seconds()
                except (ValueError, TypeError, OverflowError):
                    delay = None
            if delay is not None:
                if delay > 60:
                    return False
                self._sleep(max(0, delay))
                return True
        self._sleep(random.uniform(0, min(2 ** attempt, 30.0)))
        return True


def get_public_source(http, url, *, ignore_robots=False, **kwargs):
    """Follow source redirects after validating each public destination."""
    from radar.qa.provenance import _public

    if ignore_robots:
        kwargs["check_robots"] = False
    if not isinstance(http, HttpClient):
        return http.get(url, **kwargs)
    for _ in range(5):
        _public(url, resolve=http._resolve_source_hosts)
        response = http.get(url, follow_redirects=False, max_bytes=8_000_000, **kwargs)
        if response.status not in REDIRECT_STATUS:
            return response
        location = response.headers.get("location")
        if not location:
            raise ValueError("redirect without a destination")
        url = urljoin(url, location)
    raise ValueError("source redirect limit exceeded")
