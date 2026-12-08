import json
from types import SimpleNamespace

import pytest

from radar.sources.base import FetchContext
from radar.sources.vc_portfolios import SITES, VcPortfoliosAdapter

SITE = next(site for site in SITES if site.slug == "mercia")


def page(number, names, *, pages=2, total=3):
    settings = {"currentPage": number, "maxPages": pages, "postsPerPage": 2, "foundPosts": total}
    state = json.dumps({"queries": {"1": {"settings": settings}}})
    cards = ''.join(f'<div class="list"><a href="/portfolio/{name}/"></a></div>' for name in names)
    return f'<div class="posts">{cards}</div><script id="search-filter-data-js" type="application/json">{state}</script>'


def fetch(db, responses):
    calls = []
    def get(url, **kwargs):
        calls.append(url)
        response = responses[url]
        code, text = response[:2]
        return SimpleNamespace(status=code, ok=code == 200, text=text,
                               headers=response[2] if len(response) > 2 else {})
    adapter = VcPortfoliosAdapter()
    adapter.sites = (SITE,)
    got = adapter.fetch(FetchContext(http=SimpleNamespace(get=get), config=None, db=db))
    return adapter, got, calls


def test_mercia_follows_public_pagination_and_validates_current_page_and_total(db):
    adapter, items, calls = fetch(db, {
        SITE.url: (200, page(1, ["alpha", "beta"])),
        SITE.url + "?paged=2": (200, page(2, ["gamma"])),
    })
    assert len(items) == 3 and len(calls) == 2
    assert adapter.last_failures == []
    health = json.loads(db.get_meta("portfolio:health:mercia"))
    assert health["status"] == "complete_listing"
    assert health["last_complete_snapshot"]
    assert health["pages_fetched"] == 2
    assert health["published_total"] == 3
    assert "filtered" in health["coverage"]


@pytest.mark.parametrize("code,body", [
    (403, "Forbidden"),
    (200, page(1, ["alpha", "beta"])),
    (200, page(2, ["gamma"], total=4)),
    (200, page(2, ["beta"])),
    (200, '<meta name="robots" content="noindex">' + page(2, ["gamma"])),
])
def test_mercia_incomplete_pagination_never_claims_a_complete_snapshot(db, code, body):
    adapter, items, calls = fetch(db, {
        SITE.url: (200, page(1, ["alpha", "beta"])),
        SITE.url + "?paged=2": (code, body),
    })
    assert len(items) >= 2
    assert adapter.last_failures
    health = json.loads(db.get_meta("portfolio:health:mercia"))
    assert health["status"] == "partial"
    assert health["last_complete_snapshot"] is None


def test_mercia_unbounded_metadata_is_not_followed(db):
    adapter, items, calls = fetch(db, {SITE.url: (200, page(1, ["alpha", "beta"], pages=100000, total=200000))})
    assert len(items) == 2 and calls == [SITE.url]
    assert adapter.last_failures


def test_mercia_last_complete_snapshot_and_positive_cache_survive_later_block(db):
    fetch(db, {SITE.url: (200, page(1, ["alpha", "beta"])), SITE.url + "?paged=2": (200, page(2, ["gamma"]))})
    before = json.loads(db.get_meta("portfolio:health:mercia"))["last_complete_snapshot"]
    adapter, items, _ = fetch(db, {SITE.url: (403, "Forbidden")})
    assert len(items) == 3
    assert json.loads(db.get_meta("portfolio:health:mercia"))["last_complete_snapshot"] == before
    assert adapter.last_failures


def test_mercia_follows_only_same_route_canonical_redirects(db):
    destination = SITE.url + "page/2/"
    adapter, items, calls = fetch(db, {
        SITE.url: (200, page(1, ["alpha", "beta"])),
        SITE.url + "?paged=2": (301, "", {"location": destination}),
        destination: (200, page(2, ["gamma"])),
    })
    assert len(items) == 3 and len(calls) == 3
    assert adapter.last_failures == []


@pytest.mark.parametrize("destination", ["http://127.0.0.1/", "https://other.test/portfolio/", "https://www.mercia.co.uk/private/"])
def test_mercia_rejects_redirects_outside_the_published_listing(db, destination):
    adapter, items, calls = fetch(db, {
        SITE.url: (200, page(1, ["alpha", "beta"])),
        SITE.url + "?paged=2": (302, "", {"location": destination}),
    })
    assert len(items) == 2 and destination not in calls
    assert adapter.last_failures
