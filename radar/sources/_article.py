"""Bounded, permitted article hydration before prose extraction.

Unread excerpts are withheld, never promoted to complete article evidence.
Only named content wrappers are read; navigation/full-page fallback is forbidden.
"""
from dataclasses import replace
from urllib.parse import urlsplit, urljoin

from radar.sources._common import clean_text, html_doc, header_noindex

MAX_ARTICLES = 20
ARTICLE_TIMEOUT = 8.0
NO_BODY = 'no substantive article content in reviewed wrappers'
SELECTORS = {
    'govuk_search': ('main .gem-c-govspeak',),
    'businesscloud': ('div.post-content',),
    'bdaily_regional': ('div.Artivent__content',),
    'startups_magazine': ('div.post-content.entry-content',),
    'cambridge_enterprise': ('main section.block--text div.prose',),
    'newcastle_innovations': ('#mainContentWrapper section.textArea',),
    'ucl_ventures': ('main .sidebar-content-page__left-content .basic-content__column',),
    # sheffield.ac.uk (Oct 2026) renders the body as Drupal's `field--node--body`;
    # the layout-builder block before it is kept for pages not yet migrated.
    'sheffield': ('main .field-node--body', 'main .block-field-blocknodenews-articlebody'),
    'edinburgh_innovations': ('main .content-block--body-copy .content-block-wysiwyg',
                              'div[data-block="contentBlock"] div.prose'),
    # fintechnorth.uk (Nov 2026) renders the whole story inside one article
    # wrapper; the feed's `?p=` permalinks redirect there.
    'fintech_north': ('article.article-news',),
    'uktn': ('div.js-post-content', 'article .entry-content', 'div.article-content', 'div.post-content'),
}
DEFAULT_SELECTORS = ('article .entry-content', 'div.article-content', 'div.post-content')
#: Reviewed article wrappers by site, for feeds added from the Control room
#: (their keys are not known in advance). Checked Oct 2026 by hand.
HOST_SELECTORS = {
    'www.maddyness.com': ('div.article-text',),
    'iuk-business-connect.org.uk': ('div.wysiwyg-block div.prose',),
}


def _selectors(source_key, url=None):
    if source_key in SELECTORS:
        return SELECTORS[source_key]
    host = (urlsplit(url).hostname or '').lower() if url else ''
    if source_key.startswith("feed_"):
        return HOST_SELECTORS.get(host, DEFAULT_SELECTORS + ('main article', 'article'))
    return HOST_SELECTORS.get(host, DEFAULT_SELECTORS)


def article_text(payload, source_key, url=None):
    doc = html_doc(payload, source_key)  # strips scripts and honors meta noindex
    for selector in _selectors(source_key, url):
        nodes = doc.css(selector)
        text = clean_text(' '.join(node.text(separator=' ', strip=True) for node in nodes))
        if len(text) >= 200:
            return text
    raise ValueError(NO_BODY)


def article_links(payload, source_key, base_url):
    """Retain labelled links only from the same reviewed article wrappers."""
    doc = html_doc(payload, source_key)
    for selector in _selectors(source_key, base_url):
        nodes = doc.css(selector)
        if len(clean_text(' '.join(n.text(separator=' ', strip=True) for n in nodes))) < 200:
            continue
        links = []
        for node in nodes:
            for anchor in node.css('a[href]'):
                label = clean_text(anchor.text(separator=' ', strip=True))
                url = urljoin(base_url, anchor.attributes['href'])
                if label and urlsplit(url).scheme in ('http', 'https'):
                    evidence = {'label': label, 'url': url}
                    if evidence not in links:
                        links.append(evidence)
        return links[:100]
    return []


#: Failure prefix for an article the site asked us not to index, or a page with
#: no article body (UKTN's regional "tech report" hubs). The registry reports
#: these as a warning, like `budget:`, because nothing is broken: honouring
#: noindex is the policy, and a hub page is not a story.
SKIPPED = 'skipped: '


def _source_ignores_robots(ctx, source_key: str) -> bool:
    """True when the operator set Ignore robots on this source."""
    sources = getattr(getattr(ctx, 'config', None), 'sources', None) or []
    return any(
        getattr(s, 'key', None) == source_key
        and bool(getattr(s, 'ignore_robots', False))
        for s in sources
    )


def _is_noindex(exc):
    from radar.fetch.http import RobotsDenied
    return exc.reason == 'noindex' if isinstance(exc, RobotsDenied) else 'noindex' in str(exc)


def hydrate_articles(items, ctx, *, kind, limit=MAX_ARTICLES):
    if kind not in ('news', 'spinout', 'grant'):
        return items, []
    out, failures, fetched = [], [], 0
    hydrated, empty = 0, []
    for item in items:
        structured = dict(item.structured or {})
        if kind == 'grant' and structured.get('needs_article_fetch') is not True:
            out.append(item)
            continue
        if structured.get('full_text_in_feed') is not False or structured.get('needs_article_fetch') is False:
            out.append(item)
            continue
        if fetched >= limit:
            failures.append(f'budget: {item.external_id}: article fetch limit reached; excerpt withheld')
            continue
        fetched += 1
        try:
            parts = urlsplit(item.source_url)
            if parts.scheme not in ('http', 'https') or not parts.hostname:
                raise ValueError('invalid article URL')
            if item.source_key == 'uktn' and (parts.query or parts.fragment):
                raise ValueError('UKTN query/fragment prohibited')
            from radar.qa.provenance import _public
            current = item.source_url
            for hop in range(4):
                if item.source_key == 'govuk_search':
                    official = urlsplit(current)
                    if official.scheme != 'https' or official.hostname != 'www.gov.uk' or official.port not in (None, 443):
                        raise ValueError('GOV.UK article must stay on official HTTPS host')
                # Injected offline clients do not resolve fixture hosts; real
                # HttpClient always rejects private DNS answers before GET.
                _public(current, resolve=hasattr(ctx.http, '_client'))
                if item.source_key == 'uktn' and (urlsplit(current).query or urlsplit(current).fragment):
                    raise ValueError('UKTN query/fragment prohibited')
                retries = 1 if item.source_key.startswith("feed_") else 0
                get_kw = dict(timeout=ARTICLE_TIMEOUT, max_retries=retries,
                              follow_redirects=False)
                if _source_ignores_robots(ctx, item.source_key):
                    get_kw['check_robots'] = False
                resp = ctx.http.get(current, **get_kw)
                if resp.status in (301, 302, 303, 307, 308):
                    location = resp.headers.get('location')
                    if not location:
                        raise ValueError('redirect without destination')
                    current = urljoin(current, location)
                    continue
                if resp.status == 304:
                    resp = ctx.http.get(
                        current, headers={'Cache-Control': 'no-cache'}, **get_kw)
                    if resp.status in (301, 302, 303, 307, 308):
                        current = urljoin(current, resp.headers.get('location', ''))
                        continue
                break
            else:
                raise ValueError('article redirect limit exceeded')
            if not resp.ok:
                raise ValueError(f'HTTP {resp.status}; article unavailable')
            if header_noindex(resp.headers):
                raise ValueError('article requests noindex')
            text = article_text(resp.text, item.source_key, current)
            structured.update(full_text_in_feed=True, needs_article_fetch=False,
                              article_body_hydrated=True,
                              company_link_evidence=article_links(resp.text, item.source_key, current))
            out.append(replace(item, body_text=text, structured=structured))
            hydrated += 1
        except Exception as exc:  # isolate one article; preserve the healthy feed
            reason = f' ({exc.reason})' if hasattr(exc, 'reason') else ''
            note = f'{item.source_url}: {type(exc).__name__}{reason}: {exc}; excerpt withheld'
            if _is_noindex(exc):
                failures.append(SKIPPED + note)
            elif str(exc) == NO_BODY:
                empty.append(note)
            else:
                failures.append(note)
    # A page without a body among readable articles is a hub, not a broken
    # reader. When nothing read at all, the wrappers may have changed: fail.
    failures.extend((SKIPPED + note) if hydrated else note for note in empty)
    return out, failures
