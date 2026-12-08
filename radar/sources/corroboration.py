from dataclasses import replace
import json

from radar.store.db import now_iso


MAX_POINTERS = 20


def match_discovery_pointers(items, pointers, *, db=None):
    pointers = pointers[:MAX_POINTERS]
    matches = {}
    out = []
    for item in items:
        structured = dict(item.structured or {})
        links = []
        if (item.source_key != "bdaily_regional"
                and structured.get("full_text_in_feed") is True
                and len(item.body_text or "") >= 200 and item.published_at):
            title = " ".join(item.title.casefold().split())
            for pointer in pointers:
                if (len(title) >= 40 and title == " ".join(pointer.title.casefold().split())
                        and pointer.published_at == item.published_at
                        and pointer.source_url != item.source_url):
                    links.append({"source_key": pointer.source_key, "url": pointer.source_url})
                    matches[pointer.external_id] = item.source_url
        if links:
            structured["matching_headline_pointers"] = links
            item = replace(item, structured=structured)
        out.append(item)
    followup = [{
        "external_id": pointer.external_id, "title": pointer.title,
        "source_url": pointer.source_url,
        "published_at": pointer.published_at.isoformat() if pointer.published_at else None,
        "status": "matching_coverage" if pointer.external_id in matches else "awaiting_accessible_evidence",
        "alternative_source_url": matches.get(pointer.external_id),
    } for pointer in pointers]
    if db is not None and pointers:
        db.set_meta("discovery:bdaily:followup", json.dumps({
            "checked_at": now_iso(), "pointers": followup,
            "limit": MAX_POINTERS, "matched": len(matches),
        }, sort_keys=True))
    return out, len(matches)
