"""The `use_browser` source flag — CloakBrowser fetching, end to end offline.

Everything here runs without a browser, a license key or the network: the
cloakbrowser module is faked in sys.modules and radar.fetch.browser.render is
stubbed. What is under test is the plumbing — column L, the config flag, the
adapter branch, the Control room toggle — plus render()'s retry/close logic
against a fake browser object.
"""
from __future__ import annotations

import sys
import types
from datetime import date
from types import SimpleNamespace

import pytest

from radar.config.loader import parse_sources
from radar.config.models import SourceConfig
from radar.render.sheet import build_sources
from radar.sources.feed import FeedAdapter, feed_adapters

RSS = """<?xml version="1.0"?><rss version="2.0"><channel><title>t</title>
<item><title>Acme raises £2m seed</title><link>https://n.test/acme</link>
<guid>a1</guid><description>Body text long enough.</description>
</item></channel></rss>"""


def _fake_cloakbrowser():
    """A module-shaped stand-in so radar.fetch.browser can import launch."""
    pages = []
    browsers = []

    class Page:
        def __init__(self):
            self.closed = False
            self.visited = None

        def goto(self, url, **kw):
            self.visited = url

        def wait_for_timeout(self, ms):
            pass

        def content(self):
            return RSS

        def close(self):
            self.closed = True

    class Browser:
        def __init__(self):
            self.closed = False

        def new_page(self):
            page = Page()
            pages.append(page)
            return page

        def close(self):
            self.closed = True

    def launch():
        browser = Browser()
        browsers.append(browser)
        return browser

    return types.SimpleNamespace(launch=launch), pages, browsers


def test_column_l_parses_into_use_browser():
    rows = parse_sources([
        ["Source", "Track", "Enabled", "", "", "", "", "", "URL", "Funds",
         "Ignore robots", "Use browser"],
        ["feed_a", "A", "TRUE", "", "", "", "", "", "https://a.test/f", "",
         "FALSE", "TRUE"],
        ["feed_b", "A", "TRUE", "", "", "", "", "", "https://b.test/f", "",
         "FALSE", "FALSE"],
        ["feed_old", "A", "TRUE"],  # sheet without column L defaults off
    ])
    by_key = {s.key: s for s in rows}
    assert by_key["feed_a"].use_browser is True
    assert by_key["feed_b"].use_browser is False
    assert by_key["feed_old"].use_browser is False


def test_column_l_renders_back_to_the_sheet(db):
    cfg = SimpleNamespace(
        funds=[], companies=[],
        sources=[SourceConfig(key="feed_b", url="https://b.test/f",
                              use_browser=True)],
    )
    row = build_sources(db, cfg, today=date(2026, 11, 3))[0]
    assert row.cells["L"] == "TRUE"
    cfg.sources[0] = SourceConfig(key="feed_b", url="https://b.test/f")
    row = build_sources(db, cfg, today=date(2026, 11, 3))[0]
    assert row.cells["L"] == "FALSE"


def test_feed_adapter_uses_the_browser_never_http(monkeypatch):
    from radar.fetch import browser as browser_fetch

    seen = []
    monkeypatch.setattr(browser_fetch, "render", lambda url, **kw: seen.append(url) or RSS)

    class Http:
        def get(self, url, **kw):
            raise AssertionError("use_browser must not touch HttpClient")

    items = list(FeedAdapter("feed_n", "https://n.test/feed",
                             use_browser=True).fetch(
                                 SimpleNamespace(http=Http(), since=None)))
    assert seen == ["https://n.test/feed"]
    assert items[0].source_key == "feed_n"


def test_feed_adapter_without_flag_still_uses_http():
    adapter = feed_adapters([SourceConfig(key="feed_a", url="https://a.test/f",
                                          use_browser=True),
                             SourceConfig(key="feed_b", url="https://b.test/f")])
    assert [a.use_browser for a in adapter] == [True, False]


def test_render_shares_one_browser_and_closes_pages(monkeypatch):
    from radar.fetch import browser as browser_fetch

    fake, pages, browsers = _fake_cloakbrowser()
    monkeypatch.setitem(sys.modules, "cloakbrowser", fake)
    browser_fetch.close()
    try:
        assert browser_fetch.render("https://a.test/f", settle_ms=0) == RSS
        assert browser_fetch.render("https://b.test/f", settle_ms=0) == RSS
        assert len(browsers) == 1                     # launched once, reused
        assert len(pages) == 2 and all(p.closed for p in pages)
    finally:
        browser_fetch.close()


def test_render_relaunches_once_then_fails_loudly(monkeypatch):
    from radar.fetch import browser as browser_fetch

    class DeadBrowser:
        def __init__(self):
            self.closed = False

        def new_page(self):
            raise RuntimeError("crashed")

        def close(self):
            self.closed = True

    launches = []

    def launch():
        browser = DeadBrowser()
        launches.append(browser)
        return browser

    monkeypatch.setitem(sys.modules, "cloakbrowser",
                        types.SimpleNamespace(launch=launch))
    browser_fetch.close()
    try:
        with pytest.raises(RuntimeError, match="crashed"):
            browser_fetch.render("https://dead.test/f", settle_ms=0)
        assert len(launches) == 2                     # one retry, then escape
        assert all(b.closed for b in launches)
    finally:
        browser_fetch.close()


def test_missing_package_is_a_loud_error(monkeypatch):
    from radar.fetch import browser as browser_fetch

    monkeypatch.setitem(sys.modules, "cloakbrowser", None)
    browser_fetch.close()
    try:
        with pytest.raises(browser_fetch.BrowserUnavailable, match="not installed"):
            browser_fetch.render("https://x.test/f")
    finally:
        monkeypatch.delitem(sys.modules, "cloakbrowser")
        browser_fetch.close()


def test_add_feed_with_use_browser(db, monkeypatch):
    from radar.admin import settings

    monkeypatch.setattr(settings, "_check_feed",
                        lambda key, url, ignore_robots=False, use_browser=False: url)
    result = settings.add_feed_source(
        db, "Blocked", "https://blocked.test/feed", use_browser=True, gateway=None)
    assert result.applied == {"feed_blocked": "added"}
    cfg, _ = settings.current_config(db)
    src = next(s for s in cfg.sources if s.key == "feed_blocked")
    assert src.use_browser is True
    assert src.ignore_robots is True     # a rendered page is never robots-checked
    change = next(c for c in settings.changes_view(db) if c["key"] == "feed_blocked")
    assert "use_browser=true" in (change["note"] or "")


def test_use_browser_toggle_audits_and_sets_both_flags(db, monkeypatch):
    from radar.admin import settings

    monkeypatch.setattr(settings, "_check_feed",
                        lambda key, url, ignore_robots=False, use_browser=False: url)
    settings.add_feed_source(db, "Flip", "https://flip.test/feed", gateway=None)
    cfg, _ = settings.current_config(db)
    src = next(s for s in cfg.sources if s.key == "feed_flip")
    assert src.use_browser is False and src.ignore_robots is False

    out = settings.set_source_use_browser(db, "feed_flip", True, gateway=None)
    assert out.applied == {"feed_flip": "on"}
    cfg, _ = settings.current_config(db)
    src = next(s for s in cfg.sources if s.key == "feed_flip")
    assert src.use_browser is True and src.ignore_robots is True

    out = settings.set_source_use_browser(db, "feed_flip", False, gateway=None)
    assert out.applied == {"feed_flip": "off"}
    cfg, _ = settings.current_config(db)
    src = next(s for s in cfg.sources if s.key == "feed_flip")
    assert src.use_browser is False and src.ignore_robots is True  # K stays

    skipped = settings.set_source_use_browser(db, "feed_flip", False, gateway=None)
    assert skipped.sheet_sync == "skipped"
    with pytest.raises(settings.UnknownSource):
        settings.set_source_use_browser(db, "nope", True, gateway=None)
