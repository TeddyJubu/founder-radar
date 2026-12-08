from dataclasses import replace
from datetime import date
import json

from radar.sources.base import RawItem
from radar.sources.corroboration import MAX_POINTERS, match_discovery_pointers


TITLE = "Example Instruments launches new research tools for laboratories"


def pointer():
    return RawItem("bdaily_regional", "https://bdaily.co.uk/articles/example", "example", date(2026, 12, 8), TITLE,
                   "Unverified snippet that must not become evidence", {"full_text_in_feed": False})


def evidence():
    return RawItem("businesscloud", "https://businesscloud.co.uk/news/example", "other", date(2026, 12, 8), TITLE,
                   "Retrieved evidence from a permitted article. " * 10, {"full_text_in_feed": True})


def test_matching_coverage_preserves_the_accessible_articles_identity_and_text(db):
    original = evidence()
    items, count = match_discovery_pointers([original], [pointer()], db=db)
    assert count == 1 and len(items) == 1
    assert items[0].source_url == original.source_url
    assert items[0].source_key == original.source_key
    assert items[0].body_text == original.body_text
    assert "Unverified snippet" not in items[0].body_text
    assert items[0].structured["matching_headline_pointers"][0]["url"] == pointer().source_url
    assert json.loads(db.get_meta("discovery:bdaily:followup"))["matched"] == 1


def test_unmatched_pointers_never_create_a_company_or_article(db):
    items, count = match_discovery_pointers([], [pointer()] * 100, db=db)
    assert items == [] and count == 0
    stored = json.loads(db.get_meta("discovery:bdaily:followup"))
    assert len(stored["pointers"]) == MAX_POINTERS
    assert all(row["status"] == "awaiting_accessible_evidence" for row in stored["pointers"])


def test_matching_requires_full_text_same_headline_and_same_publication_date():
    for item in (replace(evidence(), title="Different story"),
                 replace(evidence(), published_at=date(2026, 12, 7)),
                 replace(evidence(), structured={"full_text_in_feed": False})):
        items, count = match_discovery_pointers([item], [pointer()])
        assert count == 0 and "matching_headline_pointers" not in items[0].structured
