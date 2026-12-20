"""Source-add validation errors and browser capability — offline.

`radar.admin.source_check.check_feed` is the one fetch the Control room runs
before saving a feed; these tests pin the differentiated operator errors:
robots policy vs robots.txt unreachable, HTTP refusals, HTML pages that are
not feeds, and "Use browser" refused when CloakBrowser cannot run — without
ever reading or logging a license key value.
"""

from __future__ import annotations

import sys
import types

import pytest

from radar.admin import source_check
from radar.fetch import browser as browser_fetch
from radar.fetch.http import RobotsDenied
from radar.admin.settings import SourceInvalid

RSS = """<?xml version="1.0"?>
<rss version="2.0"><channel><title>t</title>
<item><title>a</title><link>https://x.test/a</link><pubDate>Mon, 01 Jan 2024 00:00:00 GMT</pubDate></item>
</channel></rss>"""

HTML = "<!doctype html><html><head><title>S</title></head><body><p>Hello</p></body></html>"

HTML_WITH_FEED = (
    '<!doctype html><html><head>'
    '<link rel="alternate" type="application/rss+xml" href="/feed.xml">'
    "</head><body><p>Hello</p></body></html>"
)


class _Resp:
    def __init__(self, status: int, text: str = ""):
        self.status = status
        self.text = text
        self.headers = {}

    @property
    def ok(self) -> bool:
        return 200 <= self.status < 300


class _Client:
    """Stands in for HttpClient — records what the check asked for."""

    def __init__(self, script):
        self._script = script
        self.requested: list[str] = []

    def __call__(self, **_kw):
        return self

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def get(self, url: str, **_kw):
        self.requested.append(url)
        step = self._script(url)
        if isinstance(step, Exception):
            raise step
        return step


@pytest.fixture
def http(monkeypatch):
    """Patch source_check.HttpClient with a scripted fake; returns the maker."""
    made = []

    def factory(script):
        client = _Client(script)
        made.append(client)
        monkeypatch.setattr(source_check, "HttpClient", client)
        return client

    return factory


@pytest.fixture
def browser_ready(monkeypatch):
    monkeypatch.setattr(browser_fetch, "capability",
                        lambda: {"available": True, "installed": True,
                                 "license": True, "reason": None})


@pytest.fixture
def browser_missing(monkeypatch):
    monkeypatch.setattr(browser_fetch, "capability",
                        lambda: {"available": False, "installed": True,
                                 "license": False,
                                 "reason": "no CloakBrowser license key is configured"})


# -------------------------------------------------------------- robots errors


def test_robots_policy_denial_names_the_policy(http, browser_ready):
    http(lambda url: RobotsDenied(url, reason="robots_policy"))
    with pytest.raises(SourceInvalid, match="robots.txt disallows"):
        source_check.check_feed("feed_x", "https://x.test/feed")


def test_robots_unavailable_is_not_called_a_policy(http, browser_ready):
    http(lambda url: RobotsDenied(url, reason="robots_unavailable"))
    with pytest.raises(SourceInvalid) as caught:
        source_check.check_feed("feed_x", "https://x.test/feed")
    msg = str(caught.value)
    assert "did not answer" in msg
    assert "disallows" not in msg           # unreachable ≠ a policy decision
    assert "permission" not in msg          # no bypass offered for a blip


def test_noindex_denial_is_named(http, browser_ready):
    http(lambda url: RobotsDenied(url, reason="noindex"))
    with pytest.raises(SourceInvalid, match="noindex"):
        source_check.check_feed("feed_x", "https://x.test/feed")


def test_robots_denial_does_not_recommend_missing_browser(http, browser_missing):
    http(lambda url: RobotsDenied(url, reason="robots_unavailable"))
    with pytest.raises(SourceInvalid, match="Try again later") as caught:
        source_check.check_feed("feed_x", "https://x.test/feed")
    assert "browser" not in str(caught.value).lower()


# --------------------------------------------------------------- HTTP refuses


def test_403_is_a_refusal_not_a_feed_problem(http, browser_missing):
    http(lambda url: _Resp(403, "blocked"))
    with pytest.raises(SourceInvalid) as caught:
        source_check.check_feed("feed_x", "https://x.test/feed")
    msg = str(caught.value)
    assert "HTTP 403" in msg and "refusing" in msg
    assert "browser" not in msg.lower()   # honest about Use browser


def test_403_recommends_browser_only_when_it_can_run(http, browser_ready):
    http(lambda url: _Resp(403, "blocked"))
    with pytest.raises(SourceInvalid, match="tick Use browser"):
        source_check.check_feed("feed_x", "https://x.test/feed")


def test_401_and_429_get_their_own_words(http, browser_ready):
    http(lambda url: _Resp(401))
    with pytest.raises(SourceInvalid, match="sign-in"):
        source_check.check_feed("feed_x", "https://x.test/feed")
    http(lambda url: _Resp(429))
    with pytest.raises(SourceInvalid, match="rate-limiting"):
        source_check.check_feed("feed_x", "https://x.test/feed")


# ---------------------------------------------------------------- HTML vs feed


def test_a_plain_html_page_is_named_as_a_page(http, browser_ready):
    http(lambda url: _Resp(200, HTML))
    with pytest.raises(SourceInvalid, match="HTML web page"):
        source_check.check_feed("feed_x", "https://x.test/blog")


def test_a_page_declaring_a_feed_resolves_to_the_feed(http, browser_ready):
    client = http(lambda url: _Resp(200, HTML_WITH_FEED if url.endswith("/blog") else RSS))
    resolved = source_check.check_feed("feed_x", "https://x.test/blog")
    assert resolved == "https://x.test/feed.xml"
    assert client.requested == ["https://x.test/blog", "https://x.test/feed.xml"]


def test_unparseable_non_html_is_a_plain_not_a_feed(http, browser_ready):
    http(lambda url: _Resp(200, "just some words"))
    with pytest.raises(SourceInvalid, match="not a readable RSS or Atom"):
        source_check.check_feed("feed_x", "https://x.test/feed")


def test_a_good_feed_passes_through(http, browser_ready):
    http(lambda url: _Resp(200, RSS))
    assert source_check.check_feed("feed_x", "https://x.test/feed") == "https://x.test/feed"


def test_empty_feed_is_refused(http, browser_ready):
    http(lambda url: _Resp(200, "<rss version='2.0'><channel><title>t</title></channel></rss>"))
    with pytest.raises(SourceInvalid, match="no entries"):
        source_check.check_feed("feed_x", "https://x.test/feed")


# ------------------------------------------------------------- Use browser


def test_use_browser_is_refused_with_the_real_reason(http, browser_missing, monkeypatch):
    monkeypatch.setattr(browser_fetch, "render",
                        lambda *a, **k: pytest.fail("render must not be attempted"))
    with pytest.raises(SourceInvalid, match="license key"):
        source_check.check_feed("feed_x", "https://x.test/feed", use_browser=True)


def test_use_browser_renders_when_capable(browser_ready, monkeypatch):
    seen = []
    monkeypatch.setattr(browser_fetch, "render",
                        lambda url, **kw: seen.append(url) or RSS)
    resolved = source_check.check_feed("feed_x", "https://x.test/feed", use_browser=True)
    assert resolved == "https://x.test/feed" and seen == ["https://x.test/feed"]


# -------------------------------------------------------- capability detection


def test_capability_reports_missing_package(monkeypatch):
    monkeypatch.setitem(sys.modules, "cloakbrowser", None)
    cap = browser_fetch.capability()
    assert cap == {"available": False, "installed": False, "license": False,
                   "reason": "the cloakbrowser package is not installed"}


def test_capability_reports_missing_license(monkeypatch, tmp_path):
    monkeypatch.setitem(sys.modules, "cloakbrowser",
                        types.SimpleNamespace(launch=lambda: None))
    monkeypatch.delenv(browser_fetch.LICENSE_KEY_ENV, raising=False)
    monkeypatch.setenv(browser_fetch.CACHE_DIR_ENV, str(tmp_path))
    cap = browser_fetch.capability()
    assert cap["available"] is False and cap["installed"] is True
    assert cap["license"] is False and "license key" in cap["reason"]


def test_capability_sees_env_key_without_reading_it(monkeypatch):
    monkeypatch.setitem(sys.modules, "cloakbrowser",
                        types.SimpleNamespace(launch=lambda: None))
    monkeypatch.setenv(browser_fetch.LICENSE_KEY_ENV, "cb_secret_value")
    cap = browser_fetch.capability()
    assert cap["available"] is True and cap["license"] is True
    assert "cb_secret_value" not in repr(cap)   # the key itself never surfaces


def test_capability_sees_a_license_key_file(monkeypatch, tmp_path):
    monkeypatch.setitem(sys.modules, "cloakbrowser",
                        types.SimpleNamespace(launch=lambda: None))
    monkeypatch.delenv(browser_fetch.LICENSE_KEY_ENV, raising=False)
    monkeypatch.setenv(browser_fetch.CACHE_DIR_ENV, str(tmp_path))
    key = tmp_path / "license.key"
    key.write_text("cb_from_file")
    assert browser_fetch.license_configured() is True
    key.write_text("")
    assert browser_fetch.license_configured() is False  # empty file ≠ a key


@pytest.mark.parametrize("reason", ["robots_policy", "robots_unavailable", "noindex"])
@pytest.mark.parametrize("ready", [True, False])
def test_robots_messages_never_offer_browser(reason, ready, http, monkeypatch):
    monkeypatch.setattr(browser_fetch, "capability", lambda: {"available": ready})
    http(lambda url: RobotsDenied(url, reason=reason))
    with pytest.raises(SourceInvalid) as caught:
        source_check.check_feed("feed_x", "https://x.test/feed")
    assert "browser" not in str(caught.value).lower()
    assert "ignore robots" not in str(caught.value).lower()


@pytest.mark.parametrize("status", [429, 451])
@pytest.mark.parametrize("ready", [True, False])
def test_rate_and_legal_restrictions_never_offer_browser(status, ready, http, monkeypatch):
    monkeypatch.setattr(browser_fetch, "capability", lambda: {"available": ready})
    http(lambda url: _Resp(status))
    with pytest.raises(SourceInvalid) as caught:
        source_check.check_feed("feed_x", "https://x.test/feed")
    assert "browser" not in str(caught.value).lower()
    assert str(status) in str(caught.value)


def test_render_error_redacts_exception_text(browser_ready, monkeypatch):
    def fail(*args, **kwargs):
        raise RuntimeError("secret-license-value")

    monkeypatch.setattr(browser_fetch, "render", fail)
    with pytest.raises(SourceInvalid) as caught:
        source_check.check_feed("feed_x", "https://x.test/feed", use_browser=True)
    assert "RuntimeError" in str(caught.value)
    assert "secret-license-value" not in str(caught.value)


def test_settings_check_feed_delegates(monkeypatch):
    from radar.admin import settings

    seen = []
    monkeypatch.setattr(source_check, "check_feed", lambda *a, **kw: seen.append((a, kw)) or "resolved")
    assert settings._check_feed("feed_x", "https://x.test/feed", use_browser=True) == "resolved"
    assert seen == [(("feed_x", "https://x.test/feed"),
                     {"ignore_robots": False, "use_browser": True})]


def test_ui_qa_messages_use_async_status():
    import json
    import subprocess
    from pathlib import Path

    html = (Path(__file__).resolve().parents[2] / "prototype/admin.html").read_text()
    function = html.split("<script>\n", 1)[1].split("(function ()", 1)[0]
    cases = [{"today_qa": {"status": status}} for status in
             ["queued", "running", "failed", "incomplete", "complete"]]
    cases += [{"rescore": {"today_qa": {"status": "queued"}}}]
    full_script = html.split("<script>\n", 1)[1].split("</script>", 1)[0]
    script = "new Function(" + json.dumps(full_script) + ");\n" + function
    script += "\nconsole.log(JSON.stringify(" + json.dumps(cases) + ".map(todayQaMessage)));"
    result = subprocess.run(["node", "-e", script], text=True, capture_output=True, check=True)
    messages = json.loads(result.stdout)
    for status, message in zip(["queued", "running", "failed", "incomplete", "complete", "queued"], messages):
        assert "Today QA " + status in message
        assert "refreshed" not in message.lower()
    assert "today-qa-status" in html
    assert "var qaText = todayQaMessage(d)" in html
    assert "QA_AGAIN" not in html


def test_broken_declared_feed_falls_through_to_page_rss_probe(http):
    page = "https://x.test/news"
    routes = {
        page: _Resp(200, HTML_WITH_FEED),
        page + "/rss.xml": _Resp(200, RSS),
    }
    client = http(lambda url: routes.get(url, _Resp(404)))
    assert source_check.check_feed("feed_x", page) == page + "/rss.xml"
    assert client.requested[:3] == [page, "https://x.test/feed.xml", page + "/feed/"]


def test_html_listing_can_be_saved_and_parsed(http):
    from datetime import date

    from radar.sources.feed import FeedAdapter

    page = "https://x.test/news"
    html = """<main><nav><h2><a href="/about">About the site</a></h2></nav>
        <article><h2><a href="story.html">A new venture begins</a></h2>
        <time datetime="2026-12-01">1 December</time></article></main>"""
    http(lambda url: _Resp(200, html) if url == page else _Resp(404))
    assert source_check.check_feed("feed_x", page) == page
    item, = FeedAdapter("feed_x", page).parse(html)
    assert (item.source_url, item.title, item.published_at) == (
        "https://x.test/story.html", "A new venture begins", date(2026, 12, 1)
    )


def test_fca_directory_uses_visible_firm_rows(http):
    from radar.sources.feed import FeedAdapter

    page = "https://www.fca.org.uk/firms/innovation/regulatory-sandbox/accepted-firms"
    html = """<main><h1>Regulatory Sandbox accepted firms</h1>
        <table><tbody><tr><th>Example Firm</th><td>Tests a new payment service.</td>
        <td>2026</td></tr></tbody></table></main>"""
    http(lambda url: _Resp(200, html) if url == page else _Resp(404))
    assert source_check.check_feed("feed_fca", page) == page
    item, = FeedAdapter("feed_fca", page).parse(html)
    assert item.title == "Example Firm"
    assert item.source_url == page
    assert item.published_at is None
    assert "Tests a new payment service." in item.body_text


def test_source_retries_and_replays_conditional_listing(db):
    import httpx

    from radar.fetch.http import HttpClient
    from radar.sources.base import FetchContext
    from radar.sources.feed import FeedAdapter

    requested = []
    delays = []
    url = "https://x.test/news"

    class Limiter:
        def acquire(self, host, *, sleep):
            pass

    def response(req):
        requested.append(req)
        if len(requested) == 1:
            return httpx.Response(403)
        if len(requested) == 2:
            return httpx.Response(429, headers={"Retry-After": "4"})
        if len(requested) == 3:
            return httpx.Response(200, text=RSS, headers={"ETag": '"feed-1"'})
        return httpx.Response(304)

    with HttpClient(transport=httpx.MockTransport(response), obey_robots=False,
                    limiter=Limiter(), sleep=delays.append) as client:
        adapter = FeedAdapter("feed_x", url)
        ctx = FetchContext(client, None, db=db)
        first = list(adapter.fetch(ctx))
        assert first and list(adapter.fetch(ctx)) == first
    assert delays[-1] == 4
    assert requested[-1].headers["if-none-match"] == '"feed-1"'


def test_json_feed_discovery_and_runtime_parser_share_a_contract(http):
    from radar.sources.feed import FeedAdapter

    page = "https://x.test/news"
    feed = "https://x.test/updates"
    html = '<html><head><link rel="alternate" type="application/feed+json" href="/updates"></head></html>'
    payload = """{"version":"https://jsonfeed.org/version/1.1","items":[
      {"id":"1","url":"https://x.test/a","title":"New startup",
       "date_published":"2026-12-20T08:00:00Z","content_html":"<p>Company news</p>"}
    ]}"""
    http(lambda url: _Resp(200, payload if url == feed else html))
    assert source_check.check_feed("feed_x", page) == feed
    item, = FeedAdapter("feed_x", feed).parse(payload)
    assert item.body_text == "Company news"
    assert item.published_at.isoformat() == "2026-12-20"
    assert item.source_url == "https://x.test/a"
