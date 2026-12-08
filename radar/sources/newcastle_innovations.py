from __future__ import annotations

from urllib.parse import urljoin, urlsplit

from radar.sources._common import (
    after, clean_text, guard_nonempty, html_doc, parse_date, require_ok,
    selector_fingerprint, unique_by_id,
)
from radar.sources.base import RawItem

BASE = "https://www.ncl.ac.uk"
NEWS = BASE + "/newcastle-innovations/about/news/"
STORY_PATH = "/newcastle-innovations/about/news/item/"


class NewcastleInnovationsAdapter:
    key = "newcastle_innovations"
    kind = "spinout"
    schedule = "weekly"
    requires_browser = False
    track = "A"
    tier = 2
    endpoint = NEWS
    homepage = BASE

    def fetch(self, ctx):
        response = ctx.http.get(NEWS)
        if response.status == 304:
            return []
        require_ok(response, self.key, NEWS)
        return list(after(unique_by_id(self.parse(response.text)), ctx.since))

    def parse(self, payload):
        doc = html_doc(payload, self.key)
        items = []
        for card in doc.css("main .promo.item"):
            link = card.css_first(f'a[href*="{STORY_PATH}"]')
            heading = link.css_first("h4, h3, h2") if link else None
            if heading is None:
                continue
            url = urljoin(BASE, link.attributes.get("href", ""))
            parts = urlsplit(url)
            if parts.hostname != "www.ncl.ac.uk" or not parts.path.startswith(STORY_PATH):
                continue
            title = clean_text(heading.text(separator=" ", strip=True))
            if not title:
                continue
            time = card.css_first("time")
            published = parse_date(time.attributes.get("datetime") or time.text(strip=True)) if time else None
            items.append(RawItem(
                source_key=self.key, source_url=url, external_id=parts.path.rstrip("/"),
                published_at=published, title=title,
                body_text=clean_text(card.text(separator=" ", strip=True)),
                structured={
                    "university_name": "Newcastle University",
                    "date_confidence": "exact" if published else "unknown",
                    "full_text_in_feed": False,
                }, kind_hint="news_mention",
            ))
        guard_nonempty(self.key, items, detail="no Newcastle Innovations news cards", document=payload)
        self.last_fingerprint = "ncl:" + selector_fingerprint([
            "main .promo.item", "a[href*='/news/item/'] h4,h3,h2",
            "dated" if all(item.published_at for item in items) else "dates-missing",
        ])
        return items


ADAPTER = NewcastleInnovationsAdapter()
