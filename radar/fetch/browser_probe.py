from __future__ import annotations

import argparse
from collections import Counter
import json
import os
from pathlib import Path
from urllib.parse import urlsplit

from selectolax.parser import HTMLParser

from radar.fetch.http import HttpClient, user_agent
from radar.qa.provenance import _public
from radar.sources._common import header_noindex, meta_noindex

HOSTS = frozenset({"www.durham.ac.uk", "northernaccelerator.org", "bdaily.co.uk", "www.mercia.co.uk"})
MAX_REQUESTS = 40
MAX_HTML_BYTES = 2_000_000


def classify(status, payload, headers=None):
    doc = HTMLParser(payload)
    node = doc.css_first("title")
    title = node.text(strip=True) if node else ""
    challenge = title.casefold().strip() in {"just a moment...", "just a moment…", "bot verification", "attention required! | cloudflare"}
    if challenge:
        state = "challenge"
    elif header_noindex(headers or {}) or meta_noindex(doc):
        state = "noindex"
    elif status is None or not 200 <= status < 300:
        state = "http_error"
    else:
        state = "content_review_required"
    return {"status": status, "title": title, "state": state, "html_bytes": len(payload.encode())}


class RequestPolicy:
    def __init__(self, url, http, *, browser_agent="", resolve=True):
        _public(url, resolve=resolve)
        self.host = urlsplit(url).hostname
        if self.host not in HOSTS:
            raise ValueError("source is outside the diagnostic allowlist")
        self.http = http
        self.agents = [user_agent(), browser_agent or user_agent()]
        self.resolve = resolve
        self.requests = 0
        self.blocked = Counter()

    def allow(self, url, method="GET", resource_type="document"):
        self.requests += 1
        reason = None
        if self.requests > MAX_REQUESTS:
            reason = "request_budget"
        elif method not in ("GET", "HEAD"):
            reason = "non_read_method"
        elif resource_type in ("image", "font", "media", "websocket"):
            reason = "unneeded_resource"
        elif urlsplit(url).hostname != self.host:
            reason = "other_host"
        else:
            try:
                _public(url, resolve=self.resolve)
                if not all(self.http.robots.allowed(url, agent) for agent in self.agents):
                    reason = "robots_denied"
            except (ValueError, OSError):
                reason = "invalid_destination"
        if reason:
            self.blocked[reason] += 1
            return False
        host = urlsplit(url).netloc
        delay = max(self.http.robots.crawl_delay(url, agent) for agent in self.agents)
        self.http.limiter.set_delay(host, delay)
        self.http.limiter.acquire(host)
        return True


def probe(browser, http, url):
    policy = RequestPolicy(url, http)
    if not all(http.robots.allowed(url, agent) for agent in policy.agents):
        return {"url": url, "state": "robots_denied"}, None
    context = browser.new_context(service_workers="block", accept_downloads=False)
    page = context.new_page()
    policy.agents[1] = page.evaluate("navigator.userAgent")
    responses = []

    def route_request(route):
        request = route.request
        if policy.allow(request.url, request.method, request.resource_type):
            route.continue_()
        else:
            route.abort()

    def observe(response):
        if response.request.is_navigation_request() and response.frame == page.main_frame:
            responses.append(response)

    context.route("**/*", route_request)
    context.route_web_socket("**/*", lambda socket: socket.close())
    page.on("response", observe)
    payload = None
    try:
        page.goto(url, timeout=25_000, wait_until="domcontentloaded")
        page.wait_for_timeout(2500)
        payload = page.content()
        if len(payload.encode()) > MAX_HTML_BYTES:
            raise ValueError("rendered document exceeds byte budget")
        response = responses[-1] if responses else None
        result = classify(response.status if response else None, payload,
                          response.headers if response else {})
        result.update(url=url, final_url=page.url)
        if result["state"] != "content_review_required":
            payload = None
    except Exception as exc:
        result = {"url": url, "state": "browser_error", "error": type(exc).__name__}
        payload = None
    finally:
        result.update(requests=policy.requests, blocked=dict(policy.blocked))
        context.close()
    return result, payload


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("urls", nargs="+")
    parser.add_argument("--container-isolated", action="store_true")
    args = parser.parse_args()
    if len(args.urls) > 5:
        parser.error("at most five pages per diagnostic invocation")
    if args.container_isolated and not (
            Path("/.dockerenv").is_file() and os.getuid() != 0
            and os.statvfs("/").f_flag & os.ST_RDONLY):
        parser.error("the approved diagnostic requires a non-root, read-only Docker container")
    from playwright.sync_api import sync_playwright

    http = HttpClient(timeout=10, max_retries=0)
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=True, chromium_sandbox=not args.container_isolated)
        try:
            for url in args.urls:
                result, payload = probe(browser, http, url)
                if payload and urlsplit(url).hostname == "bdaily.co.uk":
                    from radar.sources._article import article_text
                    try:
                        result["article_body_characters"] = len(article_text(payload, "bdaily_regional", url))
                    except Exception as exc:
                        result["article_reader"] = type(exc).__name__
                if payload and urlsplit(url).hostname == "www.mercia.co.uk":
                    from radar.sources.vc_portfolios import ADAPTER, SITES
                    result["portfolio_records"] = len(ADAPTER.parse(payload, site=next(s for s in SITES if s.slug == "mercia")))
                print(json.dumps(result, sort_keys=True), flush=True)
        finally:
            browser.close()
            http.close()


if __name__ == "__main__":
    main()
