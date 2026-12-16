"""The verbatim-quote hallucination check (05-pipeline §3.2, item 2).

After parsing, assert every evidence quote appears verbatim in the source text
(after whitespace normalisation). If it doesn't, the model invented it — drop
the fields that quote was supporting and log it. This costs ~30 output tokens
and catches a large fraction of extraction errors with no AI involved.

Verbatim text is necessary, but alone does not prove a claim. Additional
checks bind names, amounts and stages to their own supporting passage.
Paraphrased descriptions still require human review; these checks do not prove
arbitrary prose is true.
"""

from __future__ import annotations

import logging
import re
import unicodedata
from dataclasses import dataclass, field

from radar.extract.schema import QUOTE_FIELDS, Extraction

log = logging.getLogger(__name__)

# A quote shorter than this is not evidence — "AI" appears in almost any
# article about startups, so a two-character span would pass the check while
# proving nothing.
# ponytail: the PRD does not name a minimum quote length. 12 characters is the
# assumption; it is long enough to be a real span and short enough to admit
# "raised £2m".
MIN_QUOTE_CHARS = 12

_WS = re.compile(r"\s+")

# Models routinely re-type curly quotes as straight ones and en-dashes as
# hyphens. That is a transcription artefact, not an invention, so normalise it
# away on both sides before comparing. Case is NOT normalised: a quote is
# verbatim or it is not.
_PUNCT = {
    "‘": "'", "’": "'", "‚": "'", "‛": "'",
    "“": '"', "”": '"', "„": '"', "«": '"', "»": '"',
    "‐": "-", "‑": "-", "‒": "-", "–": "-", "—": "-",
    "―": "-", "−": "-",
    "…": "...", " ": " ", " ": " ", " ": " ", "​": "",
}
_PUNCT_TABLE = {ord(k): v for k, v in _PUNCT.items()}


def normalise_ws(text: str | None) -> str:
    """NFKC + punctuation folding + whitespace collapse. Nothing else."""
    if not text:
        return ""
    out = unicodedata.normalize("NFKC", text).translate(_PUNCT_TABLE)
    return _WS.sub(" ", out).strip()


def appears_verbatim(quote: str | None, source_text: str) -> bool:
    """True when `quote` really is a span of `source_text`."""
    needle = normalise_ws(quote)
    if len(needle) < MIN_QUOTE_CHARS:
        return False
    return needle in normalise_ws(source_text)


# Which fields each quote is evidence *for*. Losing a quote drops exactly the
# claims it was supporting — never the whole record.
QUOTE_BINDINGS: dict[str, tuple[str, ...]] = {
    "evidence_quote_company": ("company_name", "company_website", "one_line_description"),
    "evidence_quote_amount": (
        "amount_raised_gbp",
        "amount_original",
        "amount_currency",
        "grant_amount_gbp",
    ),
    "evidence_quote_stage": ("stage",),
    "evidence_quote_spinout": ("is_university_spinout", "university_name"),
    "evidence_quote_hq": ("hq_city", "hq_country_iso2"),
}

#: Country tokens a headquarters quote may carry, keyed by ISO-3166-1 alpha-2.
#: Deliberately short — the quote must prove the *company* is based there, so
#: an unlisted code can only survive via an explicit hq_city mention or the
#: bare code itself. Common markets/customer locations are not synonyms.
COUNTRY_TOKENS: dict[str, tuple[str, ...]] = {
    # The city tokens mirror heuristic._HQ_COUNTRY_PATTERNS so an evidence
    # quote the fallback itself produced is not dropped by its own check.
    "GB": ("uk", "united kingdom", "britain", "british", "england", "scotland",
           "scottish", "wales", "welsh", "northern ireland", "london",
           "manchester", "leeds", "bristol", "newcastle", "edinburgh",
           "glasgow", "cambridge", "oxford"),
    "US": ("us", "usa", "united states", "america", "american", "new york",
           "san francisco", "boston", "austin", "los angeles", "chicago",
           "seattle", "miami", "denver", "palo alto", "silicon valley"),
    "IE": ("ireland", "irish"),
    "DE": ("germany", "german"),
    "FR": ("france", "french"),
    "NL": ("netherlands", "dutch", "amsterdam"),
    "ES": ("spain", "spanish"),
    "IT": ("italy", "italian"),
    "SE": ("sweden", "swedish"),
    "NO": ("norway", "norwegian"),
    "DK": ("denmark", "danish"),
    "FI": ("finland", "finnish"),
    "BE": ("belgium", "belgian"),
    "CH": ("switzerland", "swiss"),
    "AT": ("austria", "austrian"),
    "PL": ("poland", "polish"),
    "PT": ("portugal", "portuguese"),
    "CA": ("canada", "canadian"),
    "AU": ("australia", "australian"),
    "NZ": ("new zealand",),
    "IN": ("india", "indian"),
    "SG": ("singapore", "singaporean"),
    "AE": ("uae", "united arab emirates", "dubai", "abu dhabi"),
    "IL": ("israel", "israeli"),
    "CN": ("china", "chinese"),
    "JP": ("japan", "japanese"),
    "KR": ("south korea", "korea", "korean"),
    "BR": ("brazil", "brazilian"),
    "ZA": ("south africa", "south african"),
    "EE": ("estonia", "estonian"),
    "TR": ("turkey", "turkiye", "turkish"),
}

#: Basing language: a place only counts as HQ evidence when the quote says
#: the company is *of* that place, not merely active in it.
_HQ_BASING = re.compile(
    r"\b(?:based|headquarter\w*|hq|founded|launched|startup|company|firm)\b",
    re.I,
)


def _mentions(value: str | None, passage: str) -> bool:
    if not value:
        return False
    needle = re.sub(r"\W+", " ", normalise_ws(value)).strip().casefold()
    haystack = re.sub(r"\W+", " ", normalise_ws(passage)).strip().casefold()
    return bool(needle) and f" {needle} " in f" {haystack} "


def _supports(quote_field: str, data: dict, quote: str, source_text: str) -> bool:
    """Conservative lexical checks; absence of proof is left unknown."""
    if quote_field == "evidence_quote_company":
        return _mentions(data.get("company_name"), quote)
    # Short extracted spans may omit the subject. Only expand to their own
    # sentence, never borrow the company name from elsewhere in the article.
    source = normalise_ws(source_text)
    needle = normalise_ws(quote)
    passages = [sentence for sentence in re.split(r"(?<=[.!?])\s+", source)
                if needle in sentence]
    if not any(_mentions(data.get("company_name"), passage) for passage in passages):
        return False
    if quote_field == "evidence_quote_amount":
        from radar.extract.heuristic import MONEY, _parse_money
        money = [_parse_money(match) for match in MONEY.finditer(quote)]
        for field, currency in (("amount_raised_gbp", "GBP"), ("grant_amount_gbp", "GBP"),
                                ("amount_original", data.get("amount_currency"))):
            value = data.get(field)
            if value is not None and not any(c == currency and abs(v-value) <= max(0.01, abs(value)*1e-8) for v,c in money):
                return False
        return True
    if quote_field == "evidence_quote_stage":
        aliases = {"pre_seed": ("pre seed", "pre-seed"), "series_a": ("series a",),
                   "series_b_plus": ("series b", "series c", "series d"),
                   "seed": ("seed",), "idea": ("idea",), "growth": ("growth",)}
        if data.get("stage") == "seed" and _mentions("pre seed", quote):
            return False
        return any(_mentions(alias, quote) for alias in aliases.get(data.get("stage"), ()))
    if quote_field == "evidence_quote_spinout":
        return (bool(re.search(r"spin[ -]?(?:out|off)", quote, re.I))
                and (not data.get("university_name") or _mentions(data["university_name"], quote)))
    if quote_field == "evidence_quote_hq":
        # Without basing language a place name is just a market or customer
        # mention ("expands to the UK" does not make a company British). The
        # company-name passage check above already bound the subject.
        if not _HQ_BASING.search(quote):
            return False
        if data.get("hq_city") and _mentions(data["hq_city"], quote):
            return True
        iso2 = (data.get("hq_country_iso2") or "").strip().upper()
        tokens = COUNTRY_TOKENS.get(iso2, ((iso2.lower(),) if iso2 else ()))
        return any(_mentions(token, quote) for token in tokens)
    return False


@dataclass
class GroundingReport:
    extraction: Extraction
    dropped: list[str] = field(default_factory=list)
    unevidenced: list[str] = field(default_factory=list)
    quotes_checked: int = 0
    quotes_failed: int = 0

    @property
    def rate(self) -> float:
        """Hallucinated-quote rate over the quotes the model produced."""
        if not self.quotes_checked:
            return 0.0
        return self.quotes_failed / self.quotes_checked


def ground(extraction: Extraction, source_text: str, *, source_url: str | None = None) -> GroundingReport:
    """Drop every claim the model could not point at. Returns a new record."""
    data = extraction.model_dump()
    dropped: list[str] = []
    unevidenced: list[str] = []
    checked = failed = 0

    for quote_field in QUOTE_FIELDS:
        quote = data.get(quote_field)
        bound = QUOTE_BINDINGS[quote_field]
        has_claim = any(data.get(f) is not None for f in bound)

        if quote:
            checked += 1
            if appears_verbatim(quote, source_text) and _supports(quote_field, data, quote, source_text):
                continue
            failed += 1
            log.warning(
                "ungrounded quote %s=%r dropped %s (%s)",
                quote_field, quote[:80], list(bound), source_url or "?",
            )
            data[quote_field] = None
            for f in bound:
                if data.get(f) is not None:
                    data[f] = None
                    dropped.append(f)
        elif has_claim:
            # A stated fact with no quote is not a hallucination, but it is not
            # evidence either. Keep it and flag the record for review.
            unevidenced.extend(f for f in bound if data.get(f) is not None)

    # Founders carry their own quote; an invented person is dropped whole.
    kept_founders = []
    for i, founder in enumerate(data.get("founders") or []):
        quote = founder.get("evidence_quote")
        if quote:
            checked += 1
            sentences = re.split(r"(?<=[.!?])\s+", normalise_ws(source_text))
            associated = any(normalise_ws(quote) in sentence
                             and _mentions(data.get("company_name"), sentence)
                             for sentence in sentences)
            if (appears_verbatim(quote, source_text)
                    and _mentions(founder.get("name"), quote) and associated):
                kept_founders.append(founder)
                continue
            failed += 1
            log.warning("ungrounded founder quote %r dropped %r", quote[:80], founder.get("name"))
            dropped.append(f"founders[{i}]")
            continue
        unevidenced.append(f"founders[{i}]")
        kept_founders.append(founder)
    data["founders"] = kept_founders

    data["dropped_fields"] = sorted(set(list(data.get("dropped_fields") or []) + dropped))
    if dropped or unevidenced:
        data["needs_review"] = True

    return GroundingReport(
        extraction=Extraction.model_validate(data),
        dropped=dropped,
        unevidenced=sorted(set(unevidenced)),
        quotes_checked=checked,
        quotes_failed=failed,
    )


def hallucination_rate(extraction: Extraction, source_text: str) -> float:
    """Fraction of the record's surviving quotes that are not verbatim.

    On a grounded record this is 0.0 by construction — which is exactly what
    `test_no_hallucinations` asserts.
    """
    quotes = extraction.quotes()
    if not quotes:
        return 0.0
    bad = sum(1 for q in quotes.values() if not appears_verbatim(q, source_text))
    return bad / len(quotes)
