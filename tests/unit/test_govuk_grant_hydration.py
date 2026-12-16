"""Search pointers are not grants: official body hydration is mandatory."""
import json
from dataclasses import replace
from types import SimpleNamespace

import pytest

from radar.extract import ExtractContext, extract
from radar.fetch.http import Response, RobotsDenied
from radar.sources import fetch_all
from radar.sources._article import hydrate_articles
from radar.sources.base import FetchContext
from radar.sources.govuk_search import GovUkSearchAdapter

URL = 'https://www.gov.uk/government/news/innovation-awards'
QUOTE = 'Northbeam Robotics Ltd has been awarded a £250,000 Innovate UK grant to develop warehouse robots in Cambridge, UK.'
HTML = ('<nav>Unrelated Navigation Ltd</nav><main><div class="gem-c-govspeak">'
        '<p>' + QUOTE + '</p><p>' + ('The project will develop autonomous inspection technology. ' * 8) + '</p>'
        '<a href="https://northbeam.example/">Northbeam Robotics Ltd</a>'
        '<a href="/government/publications/award-results">Award results</a>'
        '</div></main><aside>Unrelated Sidebar Ltd</aside>')


def pointer(n=0):
    return GovUkSearchAdapter().parse(json.dumps({'results': [{
        'title': 'Innovation funding winners announced',
        'link': '/government/news/innovation-awards' + str(n),
        'description': 'New research projects supported across the country.',
        'public_timestamp': '2026-12-15T10:00:00Z', 'format': 'news_story',
    }]}))[0]


class HTTP:
    def __init__(self, *responses):
        self.responses = list(responses)
        self.calls = []

    def get(self, url, **kwargs):
        self.calls.append((url, kwargs))
        result = self.responses.pop(0)
        if isinstance(result, Exception):
            raise result
        return result


def response(status=200, headers=None, text=HTML):
    return Response(URL, status, text, headers or {})


def test_search_uses_exact_phrase_supported_document_filters_and_current_order_fields():
    from radar.sources.govuk_search import ENDPOINT
    payload = json.dumps({'results': [{
        'title': 'Innovation funding winners announced',
        'link': '/government/news/innovation-awards',
        'description': 'Search pointer only.',
    }]})
    http = HTTP(response(text=payload), response(text=payload))
    items = list(GovUkSearchAdapter().fetch(FetchContext(http, {}, db=None)))
    assert len(items) == 1  # Same official result across searches is deduplicated.
    assert http.calls == [
        (ENDPOINT, {'params': {
            'q': '"Innovate UK"',
            'filter_content_store_document_type': document_type,
            'count': 50,
            'order': '-public_timestamp',
            'fields': 'title,link,description,public_timestamp,organisations,format',
        }})
        for document_type in ('press_release', 'news_story')
    ]


def test_official_body_and_links_reach_extraction_not_search_description():
    original = pointer()
    assert 'Northbeam' not in original.body_text
    http = HTTP(response())
    got, failures = hydrate_articles([original], FetchContext(http, {}, db=None), kind='grant')
    assert not failures
    hydrated = got[0]
    assert QUOTE in hydrated.body_text
    assert 'Unrelated' not in hydrated.body_text
    assert hydrated.structured['company_link_evidence'] == [
        {'label': 'Northbeam Robotics Ltd', 'url': 'https://northbeam.example/'},
        {'label': 'Award results', 'url': 'https://www.gov.uk/government/publications/award-results'},
    ]
    assert hydrated.kind_hint == original.kind_hint == 'grant_award'
    # Exercise the real extraction entrypoint with a capture-only model: no
    # model credentials/network and no invented award/verification result.
    class Capture:
        def complete(self, **kwargs):
            assert QUOTE in kwargs['user']
            assert 'New research projects supported across the country.' not in kwargs['user']
            self.called = True
            raise RuntimeError('capture only')
    llm = Capture()
    extract(hydrated, ExtractContext(llm=llm))
    assert llm.called
    assert http.calls[0][1] == {'timeout': 8.0, 'max_retries': 0, 'follow_redirects': False}
    assert 'company_name' not in hydrated.structured


@pytest.mark.parametrize('source_key', ['ukri', 'innovate_uk'])
@pytest.mark.parametrize('metadata', [None, {'company_name': 'Structured Ltd'},
    {'full_text_in_feed': False}, {'full_text_in_feed': False, 'needs_article_fetch': False}])
def test_structured_grants_remain_identical_without_network(metadata, source_key):
    item = replace(pointer(), source_key=source_key, structured=metadata)
    http = HTTP()
    got, failures = hydrate_articles([item], FetchContext(http, {}), kind='grant')
    assert got == [item] and got[0] is item and not failures and not http.calls


@pytest.mark.parametrize('failed', [response(403), RobotsDenied(URL),
    response(headers={'X-Robots-Tag': 'noindex'})])
def test_unread_grant_excerpt_withheld_and_attempt_consumes_budget(failed):
    http = HTTP(failed)
    got, failures = hydrate_articles([pointer(1), pointer(2)], FetchContext(http, {}), kind='grant', limit=1)
    assert not got and len(http.calls) == 1
    assert len(failures) == 2
    assert all('excerpt withheld' in f for f in failures)
    assert any(f.startswith('budget:') for f in failures)


def test_registry_grant_budget_remains_warning_and_does_not_promote_overflow():
    adapter = SimpleNamespace(key='govuk_search', kind='grant', fetch=lambda ctx: [pointer(n) for n in range(21)])
    http = HTTP(*(response() for _ in range(20)))
    result = fetch_all(FetchContext(http, {}, db=None), adapters=[adapter])
    assert len(result.items) == 20 and len(http.calls) == 20
    assert result.sources[0].status == 'ok'
    assert 'budget' in result.sources[0].warning.lower()


def test_offsite_redirect_cannot_supply_official_award_evidence():
    http = HTTP(response(302, {'location': 'https://example.org/story'}))
    got, failures = hydrate_articles([pointer()], FetchContext(http, {}), kind='grant')
    assert not got and len(http.calls) == 1
    assert 'official HTTPS host' in failures[0]


def test_failed_article_does_not_break_healthy_neighbor():
    http = HTTP(response(403), response())
    got, failures = hydrate_articles([pointer(1), pointer(2)], FetchContext(http, {}), kind='grant')
    assert [item.external_id for item in got] == [pointer(2).external_id]
    assert len(failures) == 1 and 'HTTP 403' in failures[0]
