import json
from datetime import date
from types import SimpleNamespace

from radar.sources.vc_portfolios import SITES, VcPortfoliosAdapter
from radar.sources.base import FetchContext, SourceBlocked
import pytest


OUTWARD = next(site for site in SITES if site.slug == "outward")
PAGE = '<div class="tile--company"><a href="/companies/example/"></a><h4 class="tile__heading"><span class="linkline">Example Instruments</span></h4></div>'


def context(db, status, text=""):
    def get(url, **kwargs):
        return SimpleNamespace(status=status, ok=status == 200, text=text)
    return FetchContext(http=SimpleNamespace(get=get), config=None, db=db, now=date(2026, 12, 8))


def test_portfolio_block_reuses_last_good_positive_exclusions(db):
    adapter = VcPortfoliosAdapter()
    adapter.sites = (OUTWARD,)
    first = adapter.fetch(context(db, 200, PAGE))
    assert len(first) == 1
    stored = db.get_meta("portfolio:snapshot:outward")
    cached = adapter.fetch(context(db, 403))
    assert cached == first
    assert db.get_meta("portfolio:snapshot:outward") == stored
    assert adapter.last_failures == ["outward: HTTP 403"]
    assert adapter.last_coverage[0]["status"] == "stale"
    with pytest.raises(SourceBlocked):
        adapter.fetch(context(None, 403))
    assert json.loads(db.get_meta("portfolio:health:outward"))["last_success"]


def test_portfolio_304_keeps_the_cached_exclusion_snapshot(db):
    adapter = VcPortfoliosAdapter()
    adapter.sites = (OUTWARD,)
    first = adapter.fetch(context(db, 200, PAGE))
    assert adapter.fetch(context(db, 304)) == first
    assert adapter.last_failures == []
    assert adapter.last_coverage[0]["status"] == "unchanged"


def test_portfolio_redesign_does_not_overwrite_last_good_snapshot(db):
    adapter = VcPortfoliosAdapter()
    adapter.sites = (OUTWARD,)
    first = adapter.fetch(context(db, 200, PAGE))
    assert adapter.fetch(context(db, 200, '<main>' + 'redesigned ' * 40 + '</main>')) == first
    assert adapter.last_failures
    assert adapter.last_coverage[0]["status"] == "stale"
