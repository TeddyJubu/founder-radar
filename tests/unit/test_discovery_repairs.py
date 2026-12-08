from datetime import date
from types import SimpleNamespace

import pytest

from radar.fetch.layout import LayoutChanged
from radar.sources.conception_x import ConceptionXAdapter
from radar.sources.edinburgh_innovations import EdinburghInnovationsAdapter
from radar.sources.newcastle_innovations import NewcastleInnovationsAdapter
from radar.sources._article import article_text


EDINBURGH = '''<main><article class="recommended-card changing-colour">
<a href="/expertise/medtech">Medtech</a>
<h3 class="recommended-card__title"><a href="/news/example-spinout">Example spinout raises funding</a></h3>
<time datetime="2026-12-01">1 Dec 2026</time>
<p>University spinout launches its new product.</p></article></main>'''


def test_conception_uses_accessible_canonical_host_without_changing_company_ids():
    adapter = ConceptionXAdapter()
    assert adapter.endpoint == "https://www.conceptionx.org/portfolio"
    html = '<div class="venture-card"><h3>Example Lab</h3><p>Research tools</p></div>'
    assert adapter.parse(html)[0].external_id == "example-lab"


def test_edinburgh_reads_story_link_not_first_category_link():
    item = EdinburghInnovationsAdapter().parse(EDINBURGH)[0]
    assert item.source_url.endswith("/news/example-spinout")
    assert item.published_at == date(2026, 12, 1)


def test_edinburgh_fingerprint_ignores_cosmetic_classes():
    adapter = EdinburghInnovationsAdapter()
    adapter.parse(EDINBURGH)
    before = adapter.last_fingerprint
    adapter.parse(EDINBURGH.replace("changing-colour", "new-palette"))
    assert adapter.last_fingerprint == before
    assert before.startswith("ei:")


def test_edinburgh_does_not_silently_accept_untitled_cards():
    with pytest.raises(LayoutChanged):
        EdinburghInnovationsAdapter().parse('<article>' + 'No story ' * 50 + '</article>')


NEWCASTLE = '''<main><div class="promo item"><time>26 November 2026</time>
<a href="/newcastle-innovations/about/news/item/example-spinout/"><h4>Example spinout launches</h4></a>
<p>A company emerging from university research.</p></div>
<div class="promo item"><a href="https://unrelated.test/news/item/wrong/"><h4>Wrong host</h4></a></div></main>'''


def test_newcastle_listing_preserves_dates_and_does_not_invent_company_hq():
    items = NewcastleInnovationsAdapter().parse(NEWCASTLE)
    assert len(items) == 1
    item = items[0]
    assert item.published_at == date(2026, 11, 26)
    assert item.source_url.startswith("https://www.ncl.ac.uk/")
    assert item.structured["full_text_in_feed"] is False
    assert "hq_region" not in item.structured
    assert "is_university_spinout" not in item.structured


def test_newcastle_hydrates_only_the_reviewed_article_wrapper():
    story = "A university spinout is developing new research tools. " * 8
    page = '<main><nav>Navigation noise</nav><div id="mainContentWrapper"><section class="textArea"><p>' + story + '</p></section></div></main>'
    body = article_text(page, "newcastle_innovations")
    assert "Navigation noise" not in body
    assert "research tools" in body


def test_newcastle_changed_layout_is_not_a_healthy_empty_feed():
    with pytest.raises(LayoutChanged):
        NewcastleInnovationsAdapter().parse('<main>' + 'Redesign ' * 50 + '</main>')


def test_newcastle_fetch_filters_old_articles():
    response = SimpleNamespace(status=200, ok=True, text=NEWCASTLE)
    ctx = SimpleNamespace(http=SimpleNamespace(get=lambda *a, **k: response), since=date(2026, 12, 1))
    assert NewcastleInnovationsAdapter().fetch(ctx) == []
