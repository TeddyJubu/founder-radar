"""Read visible article listings and the FCA Sandbox directory."""
from urllib.parse import urldefrag, urljoin, urlsplit

from radar.fetch.http import sha256_text
from radar.sources._common import clean_text, html_doc, parse_date
from radar.sources.base import RawItem

FCA_SANDBOX = "/firms/innovation/regulatory-sandbox/accepted-firms"


def page_items(payload, key, url):
    doc = html_doc(payload, key)
    parts = urlsplit(url)
    if parts.hostname == "www.fca.org.uk" and parts.path.rstrip("/") == FCA_SANDBOX:
        items = []
        for row in doc.css("main table tbody tr"):
            cells = [clean_text(n.text(separator=" ", strip=True)) for n in row.css("th, td")]
            if len(cells) == 3 and cells[0] and cells[1]:
                name, description, cohort = cells
                published = parse_date(cohort)
                items.append(RawItem(
                    key, url, f"{name}:{cohort}:{sha256_text(description)[:16]}",
                    published, name,
                    f"{name}: {description} FCA Regulatory Sandbox acceptance: {cohort}.",
                    {"company_name": name, "date_confidence": "exact" if published else "unknown"},
                    "cohort",
                ))
        if items:
            return items

    for node in doc.css("nav, footer, aside, [role=navigation], script, style, template"):
        node.decompose()
    scope = doc.css_first("main, [role=main]") or doc.body
    items = {}
    if scope is None:
        return []
    for anchor in scope.css("article a[href], h2 a[href], h3 a[href], h4 a[href], a[href]:has(h2), a[href]:has(h3)"):
        href = anchor.attributes["href"].strip()
        if not href or href.startswith("#"):
            continue
        try:
            link = urldefrag(urljoin(url, href)).url
            target = urlsplit(link)
        except ValueError:
            continue
        title = clean_text(anchor.text(separator=" ", strip=True))
        if (target.scheme not in ("http", "https") or not target.hostname
                or target.username or target.password or link == urldefrag(url).url
                or len(title) < 5):
            continue
        published = None
        container = anchor
        while container and container != scope:
            if len(container.css("h2, h3, h4")) > 1:
                break
            published = _published(container)
            if published or container.tag in ("article", "li"):
                break
            container = container.parent
        items.setdefault(link, RawItem(
            key, link, link, published, title, structured={
                "date_confidence": "exact" if published else "unknown",
                "full_text_in_feed": False,
            }, kind_hint="news_mention",
        ))
    if items:
        return list(items.values())

    heading = scope.css_first("h1")
    content = scope.css_first("article")
    if content is None and scope.tag == "main" and scope.css_first("p"):
        content = scope
    if content and heading:
        body = clean_text(content.text(separator=" ", strip=True))
        if len(body) >= 200:
            published = _published(content)
            return [RawItem(key, url, url, published, clean_text(heading.text()), body,
                            {"date_confidence": "exact" if published else "unknown"},
                            "news_mention")]
    return []


def _published(node):
    times = node.css("time")
    if len(times) == 1:
        return parse_date(times[0].attributes.get("datetime") or times[0].text())
    return None
