"""Today screen prototype — a read layer over the real database.

Not part of the shipped system. `radar/` does not import it and it is not in
the package; it exists so the interface can be judged against real rows
instead of a mockup.

Two rules it inherits from 02-architecture §2, and they are the whole reason
this is thin:

* **It computes nothing.** Fit, edge, coverage, tier and the explanation
  sentence are read straight out of `score`. The moment a surface recomputes a
  number, the number has two sources of truth and the scoring stops being
  defensible.
* **One write path.** Verdicts go to `user_field`, the same table the Google
  Sheet writes and `radar/score/tune.py` reads — while a separate daily marker
  controls the review queue. Marking a company here improves the threshold
  sweep, and nothing else in the database is touched.

Stdlib only: no FastAPI, no npm, no build step.

    .venv/bin/python prototype/server.py --db /tmp/demo.db --port 8787
"""

from __future__ import annotations

import argparse
import functools
import json
import logging
import os
import re
import secrets
import sqlite3
import threading
from datetime import date, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

HERE = Path(__file__).resolve().parent
log = logging.getLogger(__name__)

# Tiers a human is asked to look at. `reject` never reaches Today: the gates
# already decided, and re-litigating them is what the Companies tab is for.
REVIEWABLE = ("shortlist", "watchlist")
REGISTRY_ROUTES = ("registry", "", None)
TRACK_A_ROUTES = ("news", "grant", "spinout", "accelerator")

# Today diagnostics deliberately expose counts, not row-level data. The first
# matching key is the one reported for a company, so the rows reconcile to the
# scored-company total instead of counting one company several times.
TODAY_DIAGNOSTIC_LABELS = {
    "merged": "Merged into another company",
    "not_reviewable_tier": "No shortlist or watchlist score",
    "max_company_age_months": "Older than the current age limit",
    "age_unknown": "Age not verified",
    "freshness_gate": "A freshness gate failed",
    "max_total_funding_gbp": "Funding is above the current cap",
    "max_stage": "Stage is later than the current limit",
    "already_on_vc_portfolio": "Already on a tracked VC portfolio",
    "min_uk_presence": "Fails the UK-presence gate",
    "uk_unverified": "UK presence not verified",
    "maturity_unknown": "Age and stage both unknown — could already be funded",
    "geography_unverified": "Region not confirmed for a fund that requires it",
    "geography_mismatch": "Does not meet the fund's region rule",
    "missing_provenance": "No usable source URL",
    "reviewed_today": "Already reviewed today",
    "already_decided": "Already decided (Kept / not for me)",
    "display_limit": "Beyond today's display limit",
    "companies_house_disabled": "Companies House discovery is off",
    "registry_without_venture_signal": "Companies House only, no venture signal",
    "hermes_rejected": "Failed the final Hermes company check",
    "qa_incomplete": "Final Hermes company check did not complete",
}
TODAY_DIAGNOSTIC_ORDER = tuple(TODAY_DIAGNOSTIC_LABELS)


@functools.lru_cache(maxsize=8)
def _parse_config_json(payload: str) -> Any:
    from radar.config.loader import parse_snapshot

    return parse_snapshot(payload)


@functools.lru_cache(maxsize=8)
def _config_hash_json(payload: str) -> str | None:
    cfg = _parse_config_json(payload)
    return cfg.hash() if cfg is not None else None


def _is_http_url(value: str | None) -> bool:
    """Only real web URLs count as provenance links on Today."""
    if not value:
        return False
    text = str(value).strip().lower()
    if text.startswith("http://"):
        rest = text[7:]
    elif text.startswith("https://"):
        rest = text[8:]
    else:
        return False
    return bool(rest) and rest[0] not in "/?#"


_WRITE_GENERATION = 0
_CACHE_LIMIT = 32
_CACHE_LOCK = threading.Lock()
_SOURCE_CACHE: dict[tuple, tuple[sqlite3.Connection, set[str]]] = {}
_TODAY_CACHE: dict[tuple, tuple[sqlite3.Connection, dict]] = {}


def _bump_write_generation() -> None:
    global _WRITE_GENERATION
    _WRITE_GENERATION += 1


def _db_version(conn: sqlite3.Connection) -> tuple[int, int, int]:
    try:
        row = conn.execute("PRAGMA data_version").fetchone()
        external = int(row[0]) if row else 0
    except sqlite3.OperationalError:
        external = 0
    return external, _WRITE_GENERATION, int(getattr(conn, "total_changes", 0))


def _active_config_hash(conn: sqlite3.Connection) -> str | None:
    """The score generation Today should read.

    Older config_hash rows must not fill the queue: after a sheet-driven
    rescore the live box kept `dsw` watchlist cards next to the new
    `dsw ventures` rejects (J25 / I23). When a last-good snapshot exists,
    use the *canonicalized* in-memory hash so remapped fund keys match the
    scores `load_runtime_config` will write. Tests without a snapshot keep
    the historical latest-per-fund behaviour.
    """
    try:
        row = conn.execute(
            "SELECT config_json FROM config_snapshot WHERE is_last_good = 1 "
            "ORDER BY created_at DESC LIMIT 1"
        ).fetchone()
    except sqlite3.OperationalError:
        row = None
    if not row or not row["config_json"]:
        return None
    return _config_hash_json(row["config_json"])


def _is_registry_route(route: str | None) -> bool:
    return (route or "registry") in {"registry", ""}


def _is_track_a_route(route: str | None) -> bool:
    return (route or "") in TRACK_A_ROUTES


def _row_company_id(row: sqlite3.Row) -> str:
    keys = row.keys()
    if "company_id" in keys:
        return row["company_id"]
    return row["id"]


def _has_registry_venture_signal(conn: sqlite3.Connection, company_id: str) -> bool:
    """True when a Companies House card has a real venture signal, not just a Ltd."""
    from radar.qa.today import has_registry_venture_signal

    return has_registry_venture_signal(conn, company_id)


def _row_value(row: sqlite3.Row, key: str, default: Any = None) -> Any:
    """Read a column that may be missing from older Today SQL shapes."""
    try:
        keys = row.keys()
    except Exception:
        return default
    if key not in keys:
        return default
    value = row[key]
    return default if value is None else value


def _winning_vehicle_key(
    conn: sqlite3.Connection, company_id: str, *, config_hash: str | None = None,
) -> str | None:
    sql = (
        "SELECT vehicle_key FROM score WHERE company_id = ? AND tier IN (?, ?) "
    )
    params: list[Any] = [company_id, *REVIEWABLE]
    if config_hash:
        sql += "AND config_hash = ? "
        params.append(config_hash)
    sql += "ORDER BY priority DESC, id DESC LIMIT 1"
    row = conn.execute(sql, params).fetchone()
    return row["vehicle_key"] if row else None


def _vehicle_by_key(config: Any, vehicle_key: str | None) -> Any:
    if not vehicle_key:
        return None
    for fund in getattr(config, "funds", ()):
        for vehicle in fund.vehicles:
            if vehicle.vehicle_key == vehicle_key:
                return vehicle
    return None


def _qa_state(
    conn: sqlite3.Connection,
    company_id: str,
    cache: dict[str, str | None] | None = None,
) -> str | None:
    if cache is not None and company_id in cache:
        return cache[company_id]
    from radar.qa.today import qa_state

    state = qa_state(conn, company_id)
    if cache is not None:
        cache[company_id] = state
    return state


def _today_block_reason(
    conn: sqlite3.Connection,
    row: sqlite3.Row,
    config: Any,
    *,
    today: date,
    config_hash: str | None = None,
    check_qa: bool = True,
    qa_cache: dict[str, str | None] | None = None,
) -> str | None:
    """First freshness / venture-signal reason a company cannot occupy Today.

    Track A (grant / news / spinout / accelerator) may surface with unknown
    age *only when we independently know it is still early* (idea / pre-seed /
    seed). J25 let Innovate UK cards through without a Companies House date;
    that same hole let undated TTO portfolio cards and IPO news occupy the
    queue. Registry cards still need a verified age *and* a real venture
    signal.

    A HARD regional mandate that we could not verify (Oxford stored as
    `uk_wide`, no postcode) — or that we *can* verify and it fails — is also
    not a Today card. Stale watchlist rows scored before city→region existed
    would otherwise keep an Oxford spinout on Finance Yorkshire until rescore.
    """
    from radar.selection import deterministic_block_reason
    reason = deterministic_block_reason(
        conn, row, config, today=today, config_hash=config_hash,
    )
    if reason:
        return reason
    if not check_qa:
        return None

    # Same rule as the Sheet, the digest and the ping (radar.qa.today.is_withheld):
    # a reject, or a check that never completed, keeps the card off Today.
    state = _qa_state(conn, _row_company_id(row), qa_cache)
    if state == "reject":
        return "hermes_rejected"
    if state != "pass":
        return "qa_incomplete"
    return None


def _source_name(key: str | None) -> str:
    """Turn a stored source key into the human-readable label used in links."""
    return str(key or "source").replace("_", " ").title()


def _conn(db_path: str) -> sqlite3.Connection:
    # The prototype is often pointed at an existing demo DB rather than
    # started through the CLI. Apply the normal schema/migrations first so a
    # newly added daily-review table exists before the first page load.
    if db_path != ":memory:":
        from radar.store.db import Db

        bootstrap = Db(db_path)
        try:
            bootstrap.migrate()
        finally:
            bootstrap.close()
    conn = sqlite3.connect(db_path, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    # The daily run writes the same file (WAL). Busy-wait instead of failing
    # when a poll lands mid-write.
    conn.execute("PRAGMA busy_timeout = 10000")
    return conn


def _config(conn: sqlite3.Connection | None = None) -> Any:
    """Fund configuration: last-good snapshot from the daily run, else defaults.

    The sheet is the editable brain. The daily run snapshots it into SQLite;
    this surface reads that snapshot so a Fund Criteria edit shows up here
    without a redeploy. Code defaults are only the fallback for a fresh db.
    """
    from radar.config.defaults import default_config

    if conn is not None:
        try:
            row = conn.execute(
                "SELECT config_json FROM config_snapshot WHERE is_last_good = 1 "
                "ORDER BY created_at DESC LIMIT 1"
            ).fetchone()
        except sqlite3.OperationalError:
            row = None
        payload = row["config_json"] if row else None
        if payload:
            cfg = _parse_config_json(payload)
            if cfg is not None:
                return cfg
    return default_config()


def _vehicles(conn: sqlite3.Connection | None = None) -> dict[str, dict]:
    """`vehicle_key -> display name and cheque range`, from the seeded config.

    The score table stores the key, not the label. Resolving it here rather
    than denormalising into the row keeps the config the single owner of what
    a vehicle is called.
    """
    out: dict[str, dict] = {}
    for fund in _config(conn).funds:
        for v in fund.vehicles:
            out[v.vehicle_key] = {
                "name": v.vehicle_name,
                "fund": fund.name,
                "cheque_min": v.cheque_min,
                "cheque_max": v.cheque_max,
            }
    return out


# ------------------------------------------------- the onboarding fund rules
#
# The onboarding page used to state each fund's hard rules in hand-written
# prose, and twice it was wrong: it called Outward's *company* government-backed
# when it is the fund that takes British Business Bank money, dropped Outward's
# £5m round cap, and said Northstar "must be in North East England" when its
# EIS Growth Fund is only a SOFT preference across the north.
#
# Prose beside a rule table drifts from it, and nothing catches the drift. So
# the page no longer contains any fund rule: it carries a placeholder, and every
# sentence below is derived from the config those rules are actually scored
# from. A rule that changes in the sheet changes here in the same breath, and a
# claim the config cannot support is now unwriteable rather than merely wrong.

# Full phrases including their preposition: `outside_golden_triangle` is not a
# place you are "in", and "Must be in outside London" is how that reads if the
# preposition is bolted on by the caller.
GEO_LABEL = {
    "north_east": "in North East England",
    "north_england": "in the north of England",
    "sunderland": "in the Sunderland city region",
    "yorkshire": "in Yorkshire",
    "uk_wide": "in the UK",
    "uk_regions": "in the UK regions",
    "outside_golden_triangle": "outside London, Oxford and Cambridge",
}

NUMBER_WORD = {1: "one", 2: "two", 3: "three", 4: "four", 5: "five"}


def _money_short(value: float) -> str:
    """£5m / £750k / £250,000 — the form a person reads, not the stored float."""
    v = float(value)
    if v >= 1_000_000:
        m = v / 1_000_000
        return f"£{m:.0f}m" if m == int(m) else f"£{m:.1f}m"
    if v >= 1_000:
        k = v / 1_000
        return f"£{k:.0f}k" if k == int(k) else f"£{k:.1f}k"
    return f"£{v:,.0f}"


def _join(parts: list[str], word: str = "or") -> str:
    parts = [p for p in parts if p]
    if not parts:
        return ""
    if len(parts) == 1:
        return parts[0]
    return ", ".join(parts[:-1]) + f" {word} " + parts[-1]


def _geo_label(values: list[str], *, bare: bool = False) -> str:
    """"in North East England or the Sunderland city region".

    `bare` drops the leading preposition, for verbs that supply their own
    ("prefers the UK regions", not "prefers in the UK regions"). The
    preposition also only leads — repeating it on every branch of an `or`
    reads as a list of separate requirements rather than alternatives.
    """
    labels = [GEO_LABEL.get(v, "in " + str(v).replace("_", " ")) for v in values]
    if not labels:
        return "anywhere"
    trimmed = [labels[0]] + [re.sub(r"^in ", "", x) for x in labels[1:]]
    if bare:
        trimmed[0] = re.sub(r"^in ", "", trimmed[0])
    return _join(trimmed)


def _reject_phrase(key: str, value: Any) -> str | None:
    """One hard-reject key, in words. Unknown keys are skipped, never guessed.

    Mirrors `HARD_REJECT_KEYS` in radar/config/models.py. A key added there and
    not here simply does not appear, which is a silent omission — so
    `test_every_hard_reject_key_has_a_phrase` fails the build instead.
    """
    if key == "round_max":
        return f"the round must be under {_money_short(value)}"
    if key == "prior_total_max":
        return f"it must not have raised more than {_money_short(value)} before"
    if key == "valuation_max":
        return f"it must be valued under {_money_short(value)}"
    if key == "uk_exec_pct_min":
        return f"at least {int(value)}% of the executive team must be UK tax resident"
    if key == "university_spinout_required":
        return f"it must be a spinout from {_join([str(u).title() for u in (value or ())])}"
    if key == "beyond_research_stage":
        return "it must be past pure research" if value else None
    if key == "requires_seis_eis":
        return "it must qualify for SEIS/EIS tax relief" if value else None
    if key == "max_age_years":
        return f"it must be under {int(value)} years old"
    return None


def _scope_phrase(n: int, total: int) -> str:
    """"Every fund" vs "one of its four" — the distinction the prose lost.

    Northstar's page line was wrong precisely because it promoted a rule that
    holds for three of its vehicles into one that holds for all four. Returns
    "" for a single-vehicle fund, where there is no distinction to draw and a
    prefix would only add noise.
    """
    if total == 1:
        return ""
    if n == total:
        return "every fund: "
    return f"{NUMBER_WORD.get(n, n)} of its {NUMBER_WORD.get(total, total)}: "


def fund_rules(cfg: Any) -> list[dict]:
    """Per fund: the hard rules its ACTIVE vehicles actually impose.

    Inactive vehicles are excluded because they are never scored — listing
    `bbi_coinvest`'s terms would describe money that cannot be deployed.
    """
    out: list[dict] = []
    for fund in cfg.funds:
        vehicles = fund.active_vehicles
        if not vehicles:
            continue
        total = len(vehicles)
        rules: list[str] = []

        # --- geography, stated at the strength the config actually gives it
        hard = [v for v in vehicles if v.geo_rule == "HARD"]
        soft = [v for v in vehicles if v.geo_rule != "HARD"]
        if hard:
            places = _geo_label(sorted({g for v in hard for g in v.geo_values}))
            if soft:
                soft_places = _geo_label(
                    sorted({g for v in soft for g in v.geo_values}), bare=True)
                names = _join([v.vehicle_name for v in soft], "and")
                rules.append(
                    f"must be {places} — except {names}, which only prefers "
                    f"{soft_places}")
            else:
                rules.append(f"must be {places}")
        elif soft:
            bare = _geo_label(sorted({g for v in soft for g in v.geo_values}), bare=True)
            rules.append(f"prefers {bare}, but does not require it")

        # --- hard rejects and age caps, grouped by (key, VALUE)
        #
        # Grouping by key alone was itself a drift bug: DSW's two vehicles both
        # cap age, at 3 years and at 7, and reporting the first (or the lowest)
        # under "every fund" states a limit the EIS Investment Service does not
        # have. Two different values are two different rules.
        counts: dict[tuple[str, Any], int] = {}
        for v in vehicles:
            rejects = dict(v.hard_rejects or {})
            if v.max_age_years:
                rejects["max_age_years"] = v.max_age_years
            for key, value in rejects.items():
                frozen = tuple(value) if isinstance(value, list) else value
                counts[(key, frozen)] = counts.get((key, frozen), 0) + 1

        for (key, value), n in sorted(counts.items(), key=lambda kv: str(kv[0])):
            phrase = _reject_phrase(key, value)
            if phrase:
                rules.append(f"{_scope_phrase(n, total)}{phrase}")

        out.append({
            "key": fund.key,
            "name": fund.name,
            # Built lower-case so a scope prefix can lead ("one of its two:
            # …"); capitalised once, here, where they become sentences.
            "rules": [r[:1].upper() + r[1:] for r in rules],
            # The config's own editorial line. Written by whoever owns the rules,
            # so it cannot drift away from them the way the page's prose did.
            "flavour": next((v.one_liner for v in vehicles if v.one_liner), ""),
        })
    return out


def render_fund_rows(cfg: Any) -> str:
    """The `.fund-row` markup the onboarding placeholder is replaced with."""
    from html import escape

    rows = []
    for fund in fund_rules(cfg):
        # Escape the derived text FIRST, then add markup — the other order
        # escapes the <em> this function itself wrote.
        body = escape(". ".join(fund["rules"]))
        if body:
            body += "."
        if fund["flavour"]:
            body += f' <em>{escape(fund["flavour"])}</em>'
        rows.append(
            f'<div class="fund-row" data-testid="fund-row" '
            f'data-fund="{escape(fund["key"])}">'
            f'<span class="nm">{escape(fund["name"])}</span>'
            f'<span class="rule">{body}</span></div>'
        )
    return "\n      ".join(rows)


# ------------------------------------------------------------ the kept list
#
# "If I see a company I like and want to keep it, where does that go?" — until
# now, nowhere he could look at: the verdict landed in `user_field` and the
# only view of it was column Z of the spreadsheet he would rather not open.
#
# Kept means a verdict, not a tier. `tier = 'shortlist'` is the scoring engine's
# opinion and changes every time thresholds move; a verdict is his, and does
# not.

KEPT_VERDICTS = ("worth contacting", "unsure")


def _short_date(stamp: str | None) -> str:
    """`2026-08-11T09:12:00` → `11 Aug`. Blank rather than a guess."""
    if not stamp:
        return ""
    try:
        return datetime.fromisoformat(str(stamp)[:19]).strftime("%-d %b")
    except ValueError:
        return ""


def build_kept(conn: sqlite3.Connection) -> dict[str, list[dict]]:
    """Every company carrying a verdict, newest decision first, by verdict.

    Reads `user_field` — the same table the sheet's column Z mirrors — so a
    decision made here and one typed into the sheet are the same decision.
    """
    rows = conn.execute(
        """SELECT u.company_id, u.value AS verdict, u.updated_at,
                  c.canonical_name, c.one_liner, c.domain, c.website_url,
                  c.hq_city, c.hq_region, c.sector, c.incorporated_on
             FROM user_field u
             JOIN company c ON c.id = u.company_id
            WHERE u.field = 'verdict' AND c.merged_into IS NULL
            ORDER BY u.updated_at DESC, c.canonical_name""").fetchall()

    vehicles = _vehicles(conn)
    out: dict[str, list[dict]] = {v: [] for v in KEPT_VERDICTS}
    for r in rows:
        verdict = (r["verdict"] or "").strip().lower()
        if verdict not in out:
            continue                       # "not for me" is the point of saying it
        best = conn.execute(
            """SELECT fund_key, vehicle_key, fund_fit_pct, discovery_edge, priority
                 FROM score WHERE company_id = ? AND tier != 'reject'
                ORDER BY priority DESC LIMIT 1""", (r["company_id"],)).fetchone()
        vehicle = vehicles.get((best["vehicle_key"] or "") if best else "", {})
        from radar.links import openable_url, primary_source

        rows = conn.execute(
            """SELECT source_key, source_url, external_id, first_seen
                 FROM company_source WHERE company_id = ?
                ORDER BY first_seen DESC""",
            (r["company_id"],),
        ).fetchall()
        source = primary_source(rows)
        out[verdict].append({
            "company_id": r["company_id"],
            "name": r["canonical_name"],
            "one_liner": r["one_liner"],
            "where": r["hq_city"] or (r["hq_region"] or "").replace("_", " "),
            "sector": (r["sector"] or "").replace("_", " "),
            "website": r["website_url"] or (f"https://{r['domain']}" if r["domain"] else ""),
            "source": openable_url(
                source.get("source_url") if source else None,
                source.get("external_id") if source else None,
            ),
            "fund": (vehicle.get("fund") or (best["fund_key"] if best else "")) or "",
            "vehicle": vehicle.get("name") or ((best["vehicle_key"] or "") if best else ""),
            "fit": best["fund_fit_pct"] if best else None,
            "edge": best["discovery_edge"] if best else None,
            "decided": _short_date(r["updated_at"]),
        })
    return out


def kept_count(conn: sqlite3.Connection) -> int:
    """How many companies sit on Kept — badge on Today, total on this page.

    Kept is a *verdict* (`worth contacting` / `unsure`), not the engine's
    `tier = 'shortlist'`. Count only those two so the badge never quietly
    includes a "not for me".
    """
    placeholders = ",".join("?" * len(KEPT_VERDICTS))
    row = conn.execute(
        f"""SELECT COUNT(*) AS n
              FROM user_field u
              JOIN company c ON c.id = u.company_id
             WHERE u.field = 'verdict' AND c.merged_into IS NULL
               AND lower(u.value) IN ({placeholders})""",
        KEPT_VERDICTS,
    ).fetchone()
    return int(row["n"] if row else 0)


def _today_review_date() -> str:
    """The calendar key for the local Today review session."""
    return date.today().isoformat()


def _http_source_company_ids(conn: sqlite3.Connection) -> set[str]:
    key = (id(conn), *_db_version(conn))
    with _CACHE_LOCK:
        cached = _SOURCE_CACHE.get(key)
        if cached is not None and cached[0] is conn:
            return cached[1]
    ids = {
        row["company_id"]
        for row in conn.execute(
            "SELECT company_id, source_url FROM company_source"
        )
        if _is_http_url(row["source_url"])
    }
    with _CACHE_LOCK:
        _SOURCE_CACHE[key] = (conn, ids)
        while len(_SOURCE_CACHE) > _CACHE_LIMIT:
            _SOURCE_CACHE.pop(next(iter(_SOURCE_CACHE)))
    return ids


def _eligible_today_company_ids(
    conn: sqlite3.Connection,
    config: Any,
    *,
    today: date,
    config_hash: str | None,
    include_pending: bool = False,
    qa_cache: dict[str, str | None] | None = None,
) -> set[str]:
    """Companies that can actually appear on Today, before daily decisions.

    Keep this count aligned with the queue's hard gates and provenance guard so
    the completed state can distinguish "nothing surfaced" from "everything
    surfaced has been reviewed".
    """
    hash_sql = "WHERE s.config_hash = ?" if config_hash else ""
    sql = f"""WITH latest AS (
        SELECT s.*, ROW_NUMBER() OVER (PARTITION BY company_id, fund_key
          ORDER BY scored_at DESC, id DESC) rank FROM score s {hash_sql})
        SELECT c.id AS company_id, c.discovery_route, c.incorporated_on,
               c.country_iso2, c.hq_region, c.hq_postcode,
               c.companies_house_no, c.hq_city, c.total_funding_gbp,
               c.stage, c.on_vc_portfolio
          FROM company c JOIN latest s ON s.company_id = c.id
         WHERE s.rank = 1 AND s.tier IN (?, ?) AND s.reject_reason IS NULL
           AND c.merged_into IS NULL GROUP BY c.id"""
    params = [config_hash, *REVIEWABLE] if config_hash else list(REVIEWABLE)
    from radar.selection import recommend_today_rows
    source_ids = _http_source_company_ids(conn)
    eligible: set[str] = set()
    # Use the same recommended vehicle as QA and the rendered card.
    count_rows = list(conn.execute(sql, params))
    for row in recommend_today_rows(conn, count_rows, config, config_hash=config_hash):
        if row["company_id"] not in source_ids:
            continue
        if _today_block_reason(
            conn, row, config, today=today, config_hash=config_hash,
            check_qa=not include_pending, qa_cache=qa_cache,
        ):
            continue
        if include_pending and _qa_state(conn, row["company_id"], qa_cache) == "reject":
            continue
        eligible.add(row["company_id"])
    return eligible


def _today_eligibility_diagnostics(
    conn: sqlite3.Connection,
    config: Any,
    *,
    today: date,
    review_date: str,
    limit: int,
    shown_ids: set[str],
    config_hash: str | None,
    qa_cache: dict[str, str | None] | None = None,
) -> dict:
    """Explain the Today drop-off using the same final gates as the queue.

    This is intentionally an aggregate-only contract. It reads the scored
    company population, applies the same acceptance boundary as
    ``build_today``, and assigns each scored company one first blocking
    reason. Names, URLs, score explanations, and scraped values never leave
    this function.
    """

    rows = conn.execute(
        f"""SELECT c.id AS company_id, c.merged_into, c.incorporated_on,
                         c.country_iso2, c.hq_region, c.hq_postcode,
                         c.companies_house_no, c.hq_city, c.total_funding_gbp,
                         c.stage, c.on_vc_portfolio, c.discovery_route,
                         MAX(CASE WHEN s.tier IN (?, ?) THEN 1 ELSE 0 END)
                             AS has_reviewable_score
                    FROM company c
                    JOIN score s ON s.company_id = c.id
                         {"AND s.config_hash = ?" if config_hash else ""}
                   GROUP BY c.id""",
        (*REVIEWABLE, *([config_hash] if config_hash else [])),
    ).fetchall()

    source_ids = _http_source_company_ids(conn)
    reviewed_ids = {
        row["company_id"]
        for row in conn.execute(
            "SELECT company_id FROM daily_review WHERE review_date = ?",
            (review_date,),
        )
    }

    reason_counts: dict[str, int] = {}
    reviewable_companies = 0
    eligible_before_review = 0

    def exclude(reason: str) -> None:
        reason_counts[reason] = reason_counts.get(reason, 0) + 1

    for row in rows:
        company_id = row["company_id"]
        if row["merged_into"]:
            exclude("merged")
            continue
        if not row["has_reviewable_score"]:
            exclude("not_reviewable_tier")
            continue

        reviewable_companies += 1
        blocked = _today_block_reason(
            conn, row, config, today=today, config_hash=config_hash,
            qa_cache=qa_cache,
        )
        if blocked:
            # QA cannot load a card without provenance. Report that concrete
            # prerequisite rather than asking the operator to retry QA.
            exclude("missing_provenance" if blocked == "qa_incomplete"
                    and company_id not in source_ids else blocked)
            continue
        if company_id not in source_ids:
            exclude("missing_provenance")
            continue

        eligible_before_review += 1
        if company_id in reviewed_ids:
            exclude("reviewed_today")
        elif company_id not in shown_ids:
            # A company that passed every gate but was not returned is outside
            # the requested page size. This keeps the diagnostic honest when
            # a large run produces more candidates than Today displays.
            exclude("display_limit")

    reasons = [
        {
            "key": key,
            "label": TODAY_DIAGNOSTIC_LABELS[key],
            "count": reason_counts[key],
        }
        for key in TODAY_DIAGNOSTIC_ORDER
        if reason_counts.get(key)
    ]
    return {
        "scored_companies": len(rows),
        "reviewable_companies": reviewable_companies,
        "eligible_before_review": eligible_before_review,
        "display_limit": max(0, int(limit)),
        "shown": len(shown_ids),
        "excluded": max(0, len(rows) - len(shown_ids)),
        "reasons": reasons,
    }


def reset_daily_review(conn: sqlite3.Connection, review_date: str | None = None) -> int:
    """Allow an explicit second pass without deleting lasting verdicts."""
    day = review_date or _today_review_date()
    cur = conn.execute("DELETE FROM daily_review WHERE review_date = ?", (day,))
    conn.commit()
    return cur.rowcount


def render_kept_intro(conn: sqlite3.Connection) -> str:
    """Where the list lives, and that each decision is mirrored to Sheets."""
    from html import escape

    n = kept_count(conn)
    return (
        f'<p class="kept-intro" data-testid="kept-intro">'
        f'<span class="count" data-testid="kept-total">{escape(str(n))}</span> '
        f'saved in this app and mirrored to the Google Sheet&rsquo;s Verdict '
        f'column when configured. A full <code>sync-sheet</code> run catches '
        f'up any missed write. '
        f'<a class="lnk" href="/help" data-testid="sync-help">How the parts connect</a>.'
        f'</p>'
    )


def render_kept_rows(conn: sqlite3.Connection) -> str:
    """The markup `<!--KEPT_ROWS-->` is replaced with."""
    from html import escape

    kept = build_kept(conn)
    if not any(kept.values()):
        return (
            '<p class="empty" data-testid="kept-empty">'
            'Nothing kept yet. On <a class="lnk" href="/">Today</a>, press '
            '<b>1</b> (Worth contacting) or <b>2</b> (Unsure) &mdash; the '
            'company lands here immediately and stays through the next daily run.'
            '</p>'
        )

    rows: list[str] = []
    for verdict in KEPT_VERDICTS:
        for c in kept[verdict]:
            facts = " · ".join(f for f in (c["where"], c["sector"]) if f)
            score = (f'{c["fit"]:.0f} / {c["edge"]:.0f}'
                     if c["fit"] is not None and c["edge"] is not None else "")
            description = escape(c["one_liner"] or facts or "No description recorded")
            fund = escape(c["fund"])
            if c["vehicle"]:
                fund += f' · {escape(c["vehicle"])}'
            status_class = (
                "status-contact" if verdict == "worth contacting" else "status-unsure"
            )
            links = "".join(
                f'<a class="lnk kept-action" href="{escape(url)}" target="_blank" '
                f'rel="noopener" data-testid="kept-{kind}">{label} ↗</a>'
                for kind, url, label in (("site", c["website"], "Site"),
                                         ("source", c["source"], "Source"))
                if url.startswith(("http://", "https://")))
            actions = links or '<span class="kept-muted">—</span>'
            rows.append(
                f'<tr class="kept-row" data-testid="kept-row" '
                f'data-kept-table-row="true" '
                f'data-company-id="{escape(c["company_id"])}" '
                f'data-verdict="{escape(verdict)}">'
                f'<th scope="row" class="kept-company">'
                f'<span class="kept-name">{escape(c["name"])}</span>'
                f'<span class="kept-desc">{description}</span></th>'
                f'<td class="kept-status" data-label="Verdict"><span class="status-pill {status_class}" '
                f'data-testid="kept-status">{escape(verdict.capitalize())}</span></td>'
                f'<td class="kept-fund" data-label="Fund / vehicle">{fund}</td>'
                f'<td class="kept-score" data-testid="kept-score" data-label="Match / fresh">'
                f'<span aria-hidden="true">{score or "—"}</span>'
                f'<span class="sr-only">{score or "No scores recorded"}</span></td>'
                f'<td class="kept-when" data-testid="kept-when" data-label="Saved">{escape(c["decided"])}</td>'
                f'<td class="kept-actions" data-label="Links">{actions}</td>'
                f'</tr>')

    return (
        '<div class="table-shell" data-testid="kept-table-shell" role="region" '
        'aria-label="Saved companies table" tabindex="0">'
        '<table class="kept-table" data-testid="kept-table">'
        '<caption class="sr-only" data-testid="kept-table-caption">'
        'Companies saved to Kept, ordered with Worth contacting first.</caption>'
        '<thead><tr>'
        '<th scope="col">Company</th>'
        '<th scope="col">Verdict</th>'
        '<th scope="col">Fund / vehicle</th>'
        '<th scope="col">Match / fresh</th>'
        '<th scope="col">Saved</th>'
        '<th scope="col"><span class="sr-only">Links</span></th>'
        '</tr></thead>'
        f'<tbody>{"".join(rows)}</tbody>'
        '</table></div>'
    )


# ------------------------------------------------------------- the dashboard
#
# Two questions, one page: "what happened, and when" (the calendar) and "what
# have I kept, and where did it come from" (the table).
#
# Every date the schema holds is on the calendar — the day a company was first
# seen, the day it was incorporated, the day a signal is dated to, and the day
# a verdict was made. Coverage is uneven and the calendar says so rather than
# hiding it: `first_seen` exists for every company, but `incorporated_on` and
# `signal.occurred_on` are only as good as what the register and the sources
# gave us, and a day with no marks means nothing happened, not that we failed.

EVENT_LABEL = {
    "found": "found",
    "incorporated": "incorporated",
    "signal": "signal",
    "decided": "decided",
}


def _month_range(year: int, month: int) -> tuple[str, str]:
    """[start, end) as ISO dates — half-open so `< end` needs no leap-year care."""
    start = date(year, month, 1)
    end = date(year + (month == 12), (month % 12) + 1, 1)
    return start.isoformat(), end.isoformat()


def _parse_month(raw: str | None, today: date) -> tuple[int, int]:
    """`?m=2026-08` → (2026, 8). Anything unparseable falls back to today."""
    if raw:
        try:
            parsed = datetime.strptime(raw.strip(), "%Y-%m")
            return parsed.year, parsed.month
        except ValueError:
            pass
    return today.year, today.month


def kept_company_ids(conn: sqlite3.Connection) -> set[str]:
    return {r["company_id"] for r in conn.execute(
        "SELECT company_id FROM user_field WHERE field = 'verdict' AND "
        "LOWER(TRIM(value)) IN (?, ?)", KEPT_VERDICTS)}


def build_calendar(conn: sqlite3.Connection, year: int, month: int) -> dict[str, dict]:
    """`YYYY-MM-DD` → counts per event kind, plus whether a kept company is in it.

    One query per event kind rather than a union: the four live in different
    tables with different date columns, and a union would need each to fake the
    other's shape. Four small indexed scans over one month is cheaper to read
    and cheaper to run than that.
    """
    start, end = _month_range(year, month)
    kept = kept_company_ids(conn)
    days: dict[str, dict] = {}

    def add(day: str | None, kind: str, company_id: str | None) -> None:
        if not day:
            return
        cell = days.setdefault(day, {"found": 0, "incorporated": 0, "signal": 0,
                                     "decided": 0, "kept": 0})
        cell[kind] += 1
        if company_id in kept:
            cell["kept"] += 1

    for r in conn.execute(
        "SELECT id, substr(first_seen,1,10) d FROM company "
        "WHERE merged_into IS NULL AND substr(first_seen,1,10) >= ? "
        "AND substr(first_seen,1,10) < ?", (start, end)):
        add(r["d"], "found", r["id"])

    for r in conn.execute(
        "SELECT id, incorporated_on d FROM company "
        "WHERE merged_into IS NULL AND incorporated_on >= ? AND incorporated_on < ?",
        (start, end)):
        add(r["d"], "incorporated", r["id"])

    for r in conn.execute(
        "SELECT company_id, substr(occurred_on,1,10) d FROM signal "
        "WHERE occurred_on >= ? AND occurred_on < ?", (start, end)):
        add(r["d"], "signal", r["company_id"])

    for r in conn.execute(
        "SELECT company_id, substr(updated_at,1,10) d FROM user_field "
        "WHERE field = 'verdict' AND substr(updated_at,1,10) >= ? "
        "AND substr(updated_at,1,10) < ?", (start, end)):
        add(r["d"], "decided", r["company_id"])

    return days


def render_calendar(conn: sqlite3.Connection, year: int, month: int,
                    today: date) -> str:
    """A month grid. Weeks start Monday, because the client's week does."""
    import calendar as cal
    from html import escape

    days = build_calendar(conn, year, month)
    weeks = cal.Calendar(firstweekday=0).monthdatescalendar(year, month)
    prev_m = date(year, month, 1) - timedelta(days=1)
    next_m = date(year + (month == 12), (month % 12) + 1, 1)

    head = "".join(f"<div class='cal-dow'>{d}</div>"
                   for d in ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"))
    cells: list[str] = []
    for week in weeks:
        for day in week:
            iso = day.isoformat()
            cell = days.get(iso)
            classes = ["cal-day"]
            if day.month != month:
                classes.append("out")
            if day == today:
                classes.append("today")
            if cell and cell["kept"]:
                classes.append("has-kept")
            marks = ""
            if cell:
                marks = "".join(
                    f"<span class='m m-{kind}' title='{cell[kind]} {escape(label)}'>"
                    f"{cell[kind]}<i>{escape(label)}</i></span>"
                    for kind, label in EVENT_LABEL.items() if cell[kind])
            cells.append(
                f"<div class='{' '.join(classes)}' data-testid='cal-day' data-date='{iso}'"
                f"{' data-kept=\"true\"' if cell and cell['kept'] else ''}>"
                f"<span class='cal-n'>{day.day}</span>{marks}</div>")

    title = date(year, month, 1).strftime("%B %Y")
    return (
        f"<div class='cal-head'>"
        f"<a class='cal-nav' aria-label='Previous month' data-testid='cal-prev' "
        f"href='/dashboard?m={prev_m.strftime('%Y-%m')}'>←</a>"
        f"<h2 data-testid='cal-title'>{escape(title)}</h2>"
        "<a class='current' href='/dashboard'>This month</a>"
        f"<a class='cal-nav' aria-label='Next month' data-testid='cal-next' "
        f"href='/dashboard?m={next_m.strftime('%Y-%m')}'>→</a></div>"
        f"<div class='cal-grid' data-testid='calendar'>{head}{''.join(cells)}</div>")


def build_kept_table(conn: sqlite3.Connection) -> list[dict]:
    """Kept companies with every date and source we hold for each."""
    rows = conn.execute(
        """SELECT u.company_id, u.value verdict, u.updated_at,
                  c.canonical_name, c.one_liner, c.incorporated_on,
                  c.first_seen, c.domain, c.website_url
             FROM user_field u JOIN company c ON c.id = u.company_id
            WHERE u.field = 'verdict' AND c.merged_into IS NULL
            ORDER BY u.updated_at DESC, c.canonical_name""").fetchall()

    out: list[dict] = []
    for r in rows:
        if (r["verdict"] or "").strip().lower() not in KEPT_VERDICTS:
            continue
        sources = [dict(s) for s in conn.execute(
            """SELECT source_key, source_url, external_id, substr(first_seen,1,10) seen
                 FROM company_source WHERE company_id = ?
                ORDER BY first_seen""", (r["company_id"],))]
        signals = [dict(s) for s in conn.execute(
            """SELECT kind, occurred_on, headline, source_url
                 FROM signal WHERE company_id = ?
                ORDER BY COALESCE(occurred_on, first_seen)""", (r["company_id"],))]
        out.append({
            "company_id": r["company_id"],
            "name": r["canonical_name"],
            "one_liner": r["one_liner"] or "",
            "verdict": (r["verdict"] or "").strip().lower(),
            "decided": str(r["updated_at"] or "")[:10],
            "found": str(r["first_seen"] or "")[:10],
            "incorporated": r["incorporated_on"] or "",
            "website": r["website_url"] or (f"https://{r['domain']}" if r["domain"] else ""),
            "sources": sources,
            "signals": signals,
        })
    return out


def render_kept_table(conn: sqlite3.Connection) -> str:
    from html import escape

    rows = build_kept_table(conn)
    if not rows:
        return ('<p class="empty" data-testid="table-empty">Nothing kept yet. '
                'Press <b>1</b> on a card in Today to keep one.</p>')

    from radar.links import openable_url, prefer_evidence_sources

    body = []
    for c in rows:
        srcs = "".join(
            f'<a class="lnk" href="{escape(openable_url(s.get("source_url"), s.get("external_id")))}" '
            f'target="_blank" rel="noopener">'
            f'{escape(_source_name(s["source_key"]))} ↗</a>'
            for s in prefer_evidence_sources(c["sources"])) or "—"
        sigs = "<br>".join(
            f'{escape((s["kind"] or "").replace("_", " "))}'
            f'{" · " + escape(str(s["occurred_on"])[:10]) if s["occurred_on"] else ""}'
            for s in c["signals"]) or "—"
        body.append(
            f'<tr data-testid="kept-table-row" data-company-id="{escape(c["company_id"])}" '
            f'data-verdict="{escape(c["verdict"])}">'
            f'<td data-label="Company" class="nm">{escape(c["name"])}'
            f'<span class="sub">{escape(c["one_liner"] or "")}</span></td>'
            f'<td data-label="Verdict"><span class="pill v-{escape(c["verdict"].replace(" ", "-"))}">'
            f'{escape(c["verdict"])}</span></td>'
            f'<td data-label="Decided" class="dt">{escape(c["decided"])}</td>'
            f'<td data-label="Found" class="dt">{escape(c["found"])}</td>'
            f'<td data-label="Incorporated" class="dt">{escape(c["incorporated"]) or "—"}</td>'
            f'<td data-label="Signals" class="sig">{sigs}</td>'
            f'<td data-label="Source">{srcs}</td></tr>')

    return (
        '<table data-testid="kept-table"><thead><tr>'
        '<th>Company</th><th>Verdict</th><th>Decided</th><th>Found</th>'
        '<th>Incorporated</th><th>Signals</th><th>Source</th>'
        f'</tr></thead><tbody>{"".join(body)}</tbody></table>')


def _age_phrase(incorporated_on: str | None, today: date) -> tuple[str, str | None]:
    """Prose first, exact date on hover. The complaint was about age, so it
    reads as a sentence rather than as an ISO string in a table cell."""
    if not incorporated_on:
        return "incorporation date not confirmed", None
    try:
        d = datetime.fromisoformat(str(incorporated_on)[:10]).date()
    except ValueError:
        return "incorporation date not confirmed", None
    months = (today.year - d.year) * 12 + (today.month - d.month)
    exact = d.strftime("%-d %B %Y")
    if months < 1:
        return "incorporated this month", exact
    if months == 1:
        return "incorporated 1 month ago", exact
    if months < 24:
        return f"incorporated {months} months ago", exact
    return f"incorporated {months // 12} years ago", exact


def _is_ch_verification_signal(signal: dict) -> bool:
    """Recognise the explicit Companies House provenance signal.

    The enrichment contract calls the row ``verification`` and records its
    source as ``companies_house``. ``ch_verified`` is accepted as the legacy
    name used by the rollout notes, but a generic verification row is not
    enough to claim a Companies House match.
    """
    kind = str(signal.get("kind") or "")
    source = str(signal.get("source_key") or "")
    return (kind == "verification" and source == "companies_house") or (
        kind == "ch_verified" and source in {"", "companies_house"}
    )


def _ch_verification_payload(
    signal: dict | None,
    incorporated_on: str | None,
    today: date,
) -> dict | None:
    """Return the stable, display-ready badge data for one verified company."""
    if signal is None:
        return None
    raw_date = str(incorporated_on or signal.get("occurred_on") or "")[:10] or None
    _, display_date = _age_phrase(raw_date, today)
    return {
        "incorporated_on": raw_date,
        "incorporated_on_display": display_date,
        "source_url": signal.get("source_url") or "",
    }


# Discovery Edge components live on the same score_id. Fund-bar copy only
# uses Fund Fit attributes so a Fresh factor cannot be read as "why DSW is 82%".
_EDGE_COMPONENT_KEYS = frozenset({
    "press_coverage", "age", "disclosed_funding", "discovery_route",
})
_FIT_POSITIVE_AT = 0.6
_FIT_NEGATIVE_AT = 0.34
_FUND_REJECT_WHY = {
    "max_company_age_months": "Too old for this fund",
    "max_total_funding_gbp": "Already raised more than this fund allows",
    "max_stage": "Later stage than this fund backs",
    "already_on_vc_portfolio": "Already on a tracked VC portfolio",
    "min_uk_presence": "UK presence not confirmed",
    "no_eligible_vehicle": "No vehicle at this fund will take it",
    "geography_mismatch": "Outside this fund's region",
    "geography_unverified": "Region not confirmed for this fund",
}


def _short_evidence(value: str | None, limit: int = 48) -> str:
    text = " ".join(str(value or "").split())
    if not text or text.lower() in {"unknown", "age unknown", "funding unknown"}:
        return ""
    if len(text) <= limit:
        return text
    cut = text[: limit - 1].rsplit(" ", 1)[0] or text[: limit - 1]
    return cut.rstrip(".,;:") + "…"


def _fund_fit_why(
    conn: sqlite3.Connection,
    score_id: int | None,
    *,
    tier: str,
    reject_reason: str | None,
) -> str:
    """One line of existing component evidence — not a new score.

    The four fund bars were being read as slices of 100%. Naming the strongest
    fit (and the strongest miss) is how a reader sees they are four different
    mandates.     Unknown stays unknown; a missing component row is not a 0.
    Vehicle ineligibility is a send-to fact, not a blank match score.
    """
    if score_id is not None:
        rows = conn.execute(
            """SELECT key, label, sub_score, weight, evidence
                 FROM score_component WHERE score_id = ?""",
            (score_id,),
        ).fetchall()
        fit = [row for row in rows if row["key"] not in _EDGE_COMPONENT_KEYS]
        if fit:
            def contribution(row: sqlite3.Row) -> float:
                score = row["sub_score"]
                if score is None:
                    return -1.0
                return float(row["weight"] or 0) * float(score)

            known = [row for row in fit if row["sub_score"] is not None]
            positives = sorted(
                (row for row in known if row["sub_score"] >= _FIT_POSITIVE_AT),
                key=contribution,
                reverse=True,
            )
            negatives = sorted(
                (row for row in known if row["sub_score"] <= _FIT_NEGATIVE_AT),
                key=lambda row: float(row["weight"] or 0) * (1.0 - float(row["sub_score"])),
                reverse=True,
            )
            unknowns = [row for row in fit if row["sub_score"] is None]
            parts: list[str] = []
            if positives:
                top = positives[0]
                name = (top["label"] or top["key"] or "criteria").replace("_", " ").lower()
                evidence = _short_evidence(top["evidence"])
                parts.append(f"Fits {name}" + (f" ({evidence})" if evidence else ""))
            if negatives:
                top = negatives[0]
                name = (top["label"] or top["key"] or "criteria").replace("_", " ").lower()
                evidence = _short_evidence(top["evidence"])
                parts.append("weaker on " + name + (f" ({evidence})" if evidence else ""))
            elif not positives and unknowns:
                name = (unknowns[0]["label"] or unknowns[0]["key"] or "criteria")
                parts.append(f"{name.replace('_', ' ')} not known")
            if parts:
                return "; ".join(parts)

    if tier == "reject":
        key = (reject_reason or "").strip()
        return _FUND_REJECT_WHY.get(key, key.replace("_", " ") or "Not eligible for this fund")
    if tier == "unscored" or score_id is None:
        return "Not scored against this fund yet"
    return "Scored on this fund's own criteria"


_GATE_ZERO_REASONS = frozenset({
    "max_company_age_months",
    "max_total_funding_gbp",
    "max_stage",
    "already_on_vc_portfolio",
    "min_uk_presence",
})


def _visible_fund_fit(row: sqlite3.Row | None) -> float | None:
    """The matrix percentage, or None when a freshness gate wrote a fake 0."""
    if row is None:
        return None
    pct = row["fund_fit_pct"]
    if (
        row["tier"] == "reject"
        and float(pct or 0) == 0.0
        and (row["reject_reason"] or "") in _GATE_ZERO_REASONS
    ):
        return None
    return pct


def _fund_score_payload(
    conn: sqlite3.Connection,
    company_id: str,
    config: Any,
    vehicles: dict[str, dict],
    *,
    config_hash: str | None = None,
) -> list[dict]:
    """Exactly four funds, always, in the same order, for every candidate.

    `config.funds` is not the list: a sheet edit must not add a fifth bar or
    rename DSW into a mandate line. Missing rows stay ``fit: None`` rather
    than a guessed zero. A rejected vehicle still shows its matrix score.
    """
    from radar.config.defaults import BREAKDOWN_FUNDS, FUND_NAMES
    from radar.config.loader import canonical_fund_key

    latest: dict[str, sqlite3.Row] = {}
    sql = """SELECT id, fund_key, vehicle_key, fund_fit_pct, coverage, tier,
                         reject_reason, scored_at
                  FROM score
                 WHERE company_id = ?"""
    params: list[Any] = [company_id]
    if config_hash:
        sql += " AND config_hash = ?"
        params.append(config_hash)
    sql += " ORDER BY scored_at DESC, id DESC"
    for row in conn.execute(sql, params):
        latest.setdefault(canonical_fund_key(row["fund_key"]), row)

    scores: list[dict] = []
    for key in BREAKDOWN_FUNDS:
        row = latest.get(key)
        vehicle = vehicles.get(row["vehicle_key"] or "", {}) if row else {}
        tier = row["tier"] if row else "unscored"
        reject_reason = row["reject_reason"] if row else None
        scores.append({
            "fund_key": key,
            "fund_name": FUND_NAMES[key],
            "fit": _visible_fund_fit(row),
            "coverage": row["coverage"] if row else None,
            "tier": tier,
            "reject_reason": reject_reason,
            "vehicle_key": row["vehicle_key"] if row else None,
            "vehicle_name": vehicle.get("name") if row else None,
            "why": _fund_fit_why(
                conn, row["id"] if row else None,
                tier=tier, reject_reason=reject_reason,
            ),
        })
    return scores


def _funding_phrase(gbp: Any, original: Any) -> str:
    """`£3.0M raised`, or `$4.0M ≈ £3.0M raised` when converted (radar.fx)."""
    from radar.fx import short_money

    if gbp is None:
        return ""
    phrase = short_money(gbp, "GBP")
    code, _, amount = str(original or "").partition(" ")
    if code and amount:
        try:
            phrase = f"{short_money(float(amount), code)} ≈ {phrase}"
        except ValueError:
            pass
    return phrase + " raised"


def build_today(conn: sqlite3.Connection, limit: int = 100, fund: str | None = None) -> dict:
    today = date.today()
    review_date = today.isoformat()
    config_hash = _active_config_hash(conn)
    key = (id(conn), _db_version(conn), today.isoformat(), review_date,
           config_hash, fund, limit)
    with _CACHE_LOCK:
        cached = _TODAY_CACHE.get(key)
        if cached is not None and cached[0] is conn:
            return cached[1]
    result = _build_today(conn, limit, fund, today, review_date, config_hash)
    with _CACHE_LOCK:
        _TODAY_CACHE[key] = (conn, result)
        while len(_TODAY_CACHE) > _CACHE_LIMIT:
            _TODAY_CACHE.pop(next(iter(_TODAY_CACHE)))
    return result


def _build_today(
    conn: sqlite3.Connection,
    limit: int,
    fund: str | None,
    today: date,
    review_date: str,
    config_hash: str | None,
) -> dict:
    config = _config(conn)
    vehicles = _vehicles(conn)
    qa_cache: dict[str, str | None] = {}
    eligible_ids = _eligible_today_company_ids(
        conn, config, today=today, config_hash=config_hash, qa_cache=qa_cache,
    )
    reviewed_ids = {
        row["company_id"] for row in conn.execute(
            "SELECT company_id FROM daily_review WHERE review_date = ?",
            (review_date,),
        ) if row["company_id"] in eligible_ids
    }

    # One row per company: the fund it fits best. The others become "also
    # fits", because the decision Aryan is making is "who do I send this to",
    # and four rows for one company is the version-1 complaint about scanning.
    hash_sql = "WHERE s.config_hash = ?" if config_hash else ""
    hash_params: tuple[Any, ...] = (config_hash,) if config_hash else ()
    rows = conn.execute(
        f"""WITH latest_scores AS (
              SELECT s.*,
                     ROW_NUMBER() OVER (
                       PARTITION BY s.company_id, s.fund_key
                       ORDER BY s.scored_at DESC, s.id DESC
                     ) AS score_rank
                FROM score s
                {hash_sql}
             )
             SELECT s.id sid, s.company_id, s.fund_key, s.vehicle_key, s.tier,
                  s.fund_fit_pct, s.discovery_edge, s.coverage, s.priority,
                  s.explanation, s.flags,
                  c.canonical_name, c.domain, c.website_url, c.hq_city,
                  c.hq_region, c.incorporated_on, c.sector, c.stage,
                  c.one_liner, c.discovery_route, c.companies_house_no,
                  c.hq_postcode, c.country_iso2, c.total_funding_gbp,
                  c.funding_original, c.on_vc_portfolio, c.first_seen
             FROM latest_scores s
             JOIN company c ON c.id = s.company_id
             JOIN (SELECT s2.company_id, MAX(s2.priority) best
                     FROM latest_scores s2
                     JOIN company c2 ON c2.id = s2.company_id
                    WHERE s2.score_rank = 1
                      AND s2.tier IN (?, ?)
                    GROUP BY s2.company_id) t
               ON t.company_id = s.company_id AND t.best = s.priority
            WHERE s.score_rank = 1 AND s.tier IN (?, ?) AND c.merged_into IS NULL
              AND NOT EXISTS (
                    SELECT 1 FROM daily_review dr
                     WHERE dr.company_id = c.id
                       AND dr.review_date = ?
              )
              AND EXISTS (
                    SELECT 1 FROM company_source cs
                     WHERE cs.company_id = c.id
                       AND (cs.source_url LIKE 'http://%' OR
                            cs.source_url LIKE 'https://%')
              )
            GROUP BY s.company_id
            -- Track A first so a pile of Companies House watchlist rows
            -- cannot occupy the page before grant/news/spinout cards.
            ORDER BY CASE WHEN c.discovery_route IN ('news','grant','spinout',
                         'accelerator') THEN 0 ELSE 1 END,
                     s.priority DESC, s.coverage DESC, c.canonical_name
            """,
        (*hash_params, *REVIEWABLE, *REVIEWABLE, review_date),
    ).fetchall()

    verdicts = {
        r["company_id"]: r["value"]
        for r in conn.execute(
            "SELECT company_id, value FROM user_field WHERE field = 'verdict'")
    }

    also_sql = """WITH latest_fund_scores AS (
                  SELECT fund_key, tier, fund_fit_pct,
                         ROW_NUMBER() OVER (
                           PARTITION BY company_id, fund_key
                           ORDER BY scored_at DESC, id DESC
                         ) AS score_rank
                    FROM score
                   WHERE company_id = ? AND fund_key != ?"""
    if config_hash:
        also_sql += " AND config_hash = ?"
    also_sql += """
                )
                SELECT fund_key, tier, fund_fit_pct
                  FROM latest_fund_scores
                 WHERE score_rank = 1 AND tier != 'reject'
                 ORDER BY fund_fit_pct DESC"""

    from radar.selection import recommend_today_rows
    rows = recommend_today_rows(conn, rows, config, config_hash=config_hash)
    passing: list[dict] = []
    for r in rows:
        if _today_block_reason(
            conn, r, config, today=today, config_hash=config_hash,
            qa_cache=qa_cache,
        ):
            continue
        passing.append(r)

    from radar.selection import rank_today_rows
    passing = rank_today_rows(conn, passing, config_hash=config_hash,
                              settings=getattr(config, "settings", None))
    from radar.focus import active as active_focus

    focus = active_focus(conn)
    fund = (fund or "").strip().lower() or None
    if fund == "all":
        fund = None                       # "show all funds" overrides a focus
    elif fund is None and focus is not None:
        fund = focus.fund                 # a focus narrows Today by default
    focused_ids = None
    if fund:
        # `?fund=outward` (the link a Telegram fund scan replies with): only
        # companies with a live shortlist/watchlist match for that fund, even
        # when another fund is their best fit. The name list stays complete
        # so the "N ready to review" count can be opened in full.
        sql = ("SELECT DISTINCT company_id FROM score WHERE fund_key = ? "
               "AND tier IN (?, ?)" + (" AND config_hash = ?" if config_hash else ""))
        focused_ids = {r["company_id"] for r in conn.execute(
            sql, (fund, *REVIEWABLE, *((config_hash,) if config_hash else ())))}

    out = []
    directory = []
    cap = max(0, int(limit))
    for r in passing:
        vehicle = vehicles.get(r["vehicle_key"] or "", {})
        phrase, exact = _age_phrase(r["incorporated_on"], today)

        signals = [dict(s) for s in conn.execute(
            """SELECT kind, headline, source_url, occurred_on, source_key
                 FROM signal WHERE company_id = ?
                 ORDER BY CASE WHEN
                       (kind = 'verification' AND source_key = 'companies_house')
                       OR (kind = 'ch_verified' AND
                           source_key IN ('', 'companies_house')) THEN 0 ELSE 1 END,
                         COALESCE(occurred_on, first_seen) DESC LIMIT 5""",
            (r["company_id"],))]
        verified_signal = next(
            (signal for signal in signals if _is_ch_verification_signal(signal)),
            None,
        )
        if verified_signal is None:
            # Keep the badge contract true even when five newer ordinary signals
            # would otherwise push the verification row out of the API slice.
            row = conn.execute(
                """SELECT kind, headline, source_url, occurred_on, source_key
                 FROM signal WHERE company_id = ?
                   AND ((kind = 'verification' AND source_key = 'companies_house')
                            OR (kind = 'ch_verified' AND
                                source_key IN ('', 'companies_house')))
                    ORDER BY COALESCE(occurred_on, first_seen) DESC LIMIT 1""",
                (r["company_id"],),
            ).fetchone()
            if row is not None:
                verified_signal = dict(row)
                signals.insert(0, verified_signal)
        ch_verified = _ch_verification_payload(
            verified_signal, r["incorporated_on"], today)

        # Where we met the company. `signal` only gets a row when the adapter
        # emitted a `kind_hint` we recognise, but `resolve_item` writes a
        # `company_source` row for *every* mention — so this is the reliable
        # home of the article URL, and the reason the card had no link to
        # anything: 20 of 20 companies on the queue have zero signal rows.
        from radar.links import openable_url, prefer_evidence_sources, primary_source

        sources = prefer_evidence_sources([
            dict(s) for s in conn.execute(
                """SELECT source_key, source_url, external_id, first_seen
                     FROM company_source WHERE company_id = ?
                    ORDER BY first_seen DESC""",
                (r["company_id"],))
        ])
        source = primary_source(sources)
        if source is None:
            # The SQL guard is intentionally cheap; this second check handles
            # malformed values such as `https://` without leaking a card that
            # cannot be verified by a human.
            continue

        directory.append({
            "company_id": r["company_id"],
            "name": r["canonical_name"],
            "fund": r["fund_key"],
            "one_liner": r["one_liner"] or "",
        })
        if focused_ids is not None and r["company_id"] not in focused_ids:
            continue
        if len(out) >= cap:
            continue
        source = dict(source)
        source["open_url"] = openable_url(source["source_url"], source.get("external_id"))
        for item in sources:
            item["open_url"] = openable_url(item["source_url"], item.get("external_id"))

        components = [dict(c) for c in conn.execute(
            """SELECT key, label, sub_score, weight, contribution, evidence
                 FROM score_component WHERE score_id = ? ORDER BY contribution DESC""",
            (r["sid"],))]

        also_params: list[Any] = [r["company_id"], r["fund_key"]]
        if config_hash:
            also_params.append(config_hash)
        also = [dict(a) for a in conn.execute(also_sql, also_params)]
        fund_scores = _fund_score_payload(
            conn, r["company_id"], config, vehicles, config_hash=config_hash,
        )

        from radar.score.derive import derived_facts
        stored = conn.execute("SELECT * FROM company WHERE id = ?", (r["company_id"],)).fetchone()
        display = derived_facts(stored, config)
        out.append({
            "company_id": r["company_id"],
            "name": r["canonical_name"],
            "domain": r["domain"],
            "website": r["website_url"],
            "city": r["hq_city"],
            "region": display.get("hq_region", r["hq_region"]),
            "sector": display.get("sector", r["sector"]),
            "stage": display.get("stage", r["stage"]),
            "one_liner": r["one_liner"],
            "route": r["discovery_route"],
            "ch_number": r["companies_house_no"],
            "source_url": source["source_url"],
            "open_url": source["open_url"],
            "source_key": source["source_key"],
            "source_external_id": source["external_id"],
            "age_phrase": phrase,
            "age_exact": exact,
            "funding": _funding_phrase(r["total_funding_gbp"], r["funding_original"]),
            "found_on": str(r["first_seen"] or "")[:10] or None,
            "ch_verified": ch_verified,
            "fund": r["fund_key"],
            "fund_name": vehicle.get("fund"),
            "vehicle": vehicle.get("name") or r["vehicle_key"],
            "cheque_min": vehicle.get("cheque_min"),
            "cheque_max": vehicle.get("cheque_max"),
            "tier": r["tier"],
            "fit": r["fund_fit_pct"],
            "edge": r["discovery_edge"],
            "coverage": r["coverage"],
            "priority": r["priority"],
            "explanation": r["explanation"],
            "flags": json.loads(r["flags"]) if r["flags"] else [],
            "signals": signals,
            "sources": sources,
            "components": components,
            "also_fits": also,
            "fund_scores": fund_scores,
            "verdict": verdicts.get(r["company_id"]),
            "recommendation_reason": r.get("recommendation_reason"),
            "recommendation_warning": r.get("recommendation_warning"),
        })

    if config_hash:
        counts = dict(conn.execute(
            "SELECT tier, COUNT(*) FROM score WHERE config_hash = ? GROUP BY tier",
            (config_hash,),
        ).fetchall())
    else:
        counts = dict(conn.execute(
            "SELECT tier, COUNT(*) FROM score GROUP BY tier").fetchall())
    run = conn.execute(
        "SELECT started_at, items_fetched, companies_new, shortlisted, status "
        "FROM run ORDER BY id DESC LIMIT 1").fetchone()
    eligibility_diagnostics = _today_eligibility_diagnostics(
        conn,
        config,
        today=today,
        review_date=review_date,
        limit=limit,
        shown_ids={row["company_id"] for row in out},
        config_hash=config_hash,
        qa_cache=qa_cache,
    )

    all_unreviewed = _eligible_today_company_ids(
        conn, config, today=today, config_hash=config_hash, include_pending=True,
        qa_cache=qa_cache,
    )
    daily_ids = {r["company_id"] for r in conn.execute(
        "SELECT company_id FROM daily_review WHERE review_date = ?", (review_date,))}
    all_unreviewed -= daily_ids
    ready = eligible_ids - daily_ids
    awaiting = all_unreviewed - ready

    return {
        "date": today.isoformat(),
        "companies": out,
        "directory": directory,
        "ready_company_ids": sorted(ready),
        "totals": {
            "reviewable": len(out),
            "total_reviewable": len(eligible_ids),
            "reviewed_today": len(reviewed_ids),
            "remaining": len(ready),
            "ready_to_review": len(ready),
            "awaiting_final_check": len(awaiting),
            "remaining_total": len(all_unreviewed),
            "shortlist": counts.get("shortlist", 0),
            "watchlist": counts.get("watchlist", 0),
            "rejected": counts.get("reject", 0),
            "kept": kept_count(conn),
        },
        "run": dict(run) if run else None,
        "eligibility_diagnostics": eligibility_diagnostics,
        "fund_filter": fund,
        "focus": focus.as_dict() if focus else None,
    }


def set_verdict(conn: sqlite3.Connection, company_id: str, verdict: str) -> int:
    """Record one lasting verdict and one dated Today-review decision.

    The lasting verdict uses the same table and field name the Sheet uses, so
    the two surfaces cannot disagree and `tune.py` picks it up unchanged. The
    dated marker is deliberately separate so Review Again never erases it.

    Returns the new Kept count so Today can refresh its badge without a second
    round-trip. Shared with `founder-radar decide` (Telegram / CLI).
    """
    from radar.verdict import record_verdict

    return record_verdict(conn, company_id, verdict, review_date=_today_review_date())


def mirror_verdict_to_sheet(company_id: str, verdict: str) -> str:
    """Best-effort Google Sheet mirror after the local verdict is committed.

    SQLite remains the write-ahead record for the web surface. A Sheets
    outage, missing local configuration, or a stale row must never turn a
    successful user decision into a failed HTTP request; the scheduled full
    render can catch up later.
    """
    # Skip importing radar.render.sheet (and its Google client stack) when the
    # sheet is not configured — the common path for local/browser CI.
    if not (os.environ.get("SHEET_ID") or os.environ.get("RADAR_SHEET_ID")):
        return "not_configured"
    if not os.environ.get("GOOGLE_SA_JSON"):
        return "not_configured"
    try:
        from radar.render.sheet import mirror_verdict

        return str(mirror_verdict(company_id, verdict)["status"])
    except RuntimeError as exc:
        # Missing SHEET_ID/GOOGLE_SA_JSON is expected for local development.
        log.info("Google Sheet mirror unavailable for %s (%s)", company_id, exc)
        return "not_configured"
    except Exception:  # noqa: BLE001 - the mirror cannot block the local save
        log.exception("Google Sheet mirror failed for %s", company_id)
        return "failed"


def set_verdict_receipt(conn: sqlite3.Connection, company_id: str, verdict: str):
    """`set_verdict`, returning the receipt that `POST /api/undo` needs."""
    from radar.verdict import record_verdict_receipt

    return record_verdict_receipt(
        conn, company_id, verdict, review_date=_today_review_date())


def mirror_verdict_restore_to_sheet(company_id: str, verdict: str) -> str:
    """Put the Sheet's Verdict cell back to `verdict` (`""` clears it).

    Undo's counterpart to `mirror_verdict_to_sheet`, with one deliberate
    difference: a failure is raised, not swallowed. The Sheet wins the next
    sync (`save_user_fields`), so a Sheet that still holds the undone verdict
    would silently bring it back. The caller therefore restores the Sheet
    first and touches SQLite only if that worked.
    """
    if not (os.environ.get("SHEET_ID") or os.environ.get("RADAR_SHEET_ID")):
        return "not_configured"
    if not os.environ.get("GOOGLE_SA_JSON"):
        return "not_configured"
    from radar.render.sheet import mirror_verdict

    return str(mirror_verdict(company_id, verdict)["status"])


class UndoLog:
    """Recent web decisions that can still be taken back.

    SQLite keeps only the latest verdict per company, so the state a decision
    replaced is held here, keyed by an unguessable id the page keeps in its
    history. It is bounded and in memory: no schema change, and a restart just
    means "nothing to undo" (the endpoint says so), never a wrong undo.
    """

    LIMIT = 200

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._items: dict[str, tuple[Any, str]] = {}

    def add(self, receipt: Any, sheet_sync: str) -> str:
        token = secrets.token_urlsafe(12)
        with self._lock:
            self._items[token] = (receipt, sheet_sync)
            while len(self._items) > self.LIMIT:
                self._items.pop(next(iter(self._items)))
        return token

    def get(self, token: str) -> tuple[Any, str] | None:
        with self._lock:
            return self._items.get(token)

    def discard(self, token: str) -> None:
        with self._lock:
            self._items.pop(token, None)


MAX_WRITE_BODY = 64 * 1024


def write_request_refusal(headers: Any) -> tuple[int, str] | None:
    """Why a state-changing request must not run, or None to let it through.

    The review UI sits behind HTTP Basic Auth, and a browser re-sends its
    cached Basic credentials on a request another site triggers (a form on a
    hostile page), so authentication alone does not tell us the person meant
    it. Browsers label those requests, and this refuses the ones that are not
    ours:

    * `Sec-Fetch-Site` (sent by current browsers): only `same-origin` passes;
      `same-site` (a sibling subdomain) and `cross-site` do not.
    * Otherwise `Origin` (older browsers), which must be this server's own
      host as the request addressed it. `null` (sandboxed frames) fails.
    * Neither header: not a browser (curl, the test suite, scripts), which
      cannot be tricked into sending a request; let it through.

    Writes must also be `application/json`: an HTML form cannot send that, and
    a script that does needs a CORS preflight this server never grants.
    """
    site = (headers.get("Sec-Fetch-Site") or "").strip().lower()
    origin = headers.get("Origin")
    if site:
        if site != "same-origin":
            return 403, "cross-site request refused"
    elif origin is not None:
        parts = urlsplit(origin.strip())
        host = (headers.get("Host") or "").strip().lower()
        if (parts.scheme not in ("http", "https") or not host
                or parts.netloc.lower() != host):
            return 403, "cross-origin request refused"
    ctype = (headers.get("Content-Type") or "").split(";")[0].strip().lower()
    if ctype != "application/json":
        return 415, "Content-Type must be application/json"
    return None


# ------------------------------------------------------------ control room
#
# `/admin` is the Control room: the flow of the daily run, the Settings and
# Sources the client may tune, and the three AI prompts. The logic lives in
# `radar/admin/` (the CLI calls the same functions); this is only routing.
# Writes go through the same `write_request_refusal` guard as verdicts.

ADMIN_PROMPT_RE = re.compile(r"^/api/admin/prompts/([a-z_.]+)(/preview)?$")


def _db_file(conn: sqlite3.Connection) -> str:
    row = conn.execute("PRAGMA database_list").fetchone()
    return row[2] if row else ""


def codex_auth_response(action: str) -> tuple[int, dict]:
    from radar.admin.codex_auth import get_manager

    if action not in {"status", "connect", "check", "test", "cancel"}:
        return 404, {"error": "not found"}
    try:
        return 200, getattr(get_manager(), action)()
    except Exception as exc:
        log.warning("Codex connection request failed (%s)", type(exc).__name__)
        return 500, {"error": "Could not update the Codex connection. Try again."}


def admin_get(conn: sqlite3.Connection, path: str) -> tuple[int, dict]:
    """GET /api/admin/* → (status, JSON body)."""
    if path == "/api/admin/codex":
        return codex_auth_response("status")
    if path.startswith("/api/admin/codex/"):
        return 404, {"error": "not found"}
    from radar.admin import prompts, settings
    from radar.admin.flow import build_flow

    db = _admin_db(conn)
    try:
        if path == "/api/admin/flow":
            return 200, build_flow(db.conn, active_config_hash=_active_config_hash(conn))
        if path == "/api/admin/settings":
            view = settings.settings_view(db)
            # Whether "Use browser" can actually run here — the UI disables
            # the toggle rather than recommend a fetch that must fail.
            from radar.fetch.browser import capability

            view["browser"] = capability()
            return 200, view
        if path == "/api/admin/funds":
            from radar.config.models import STAGES
            return 200, {"vehicles": settings.funds_view(db), "stages": list(STAGES)}
        if path == "/api/admin/focus":
            from radar import focus as focus_mod

            current = focus_mod.active(db)
            cfg, _ = settings.current_config(db)
            return 200, {"active": current.as_dict() if current else None,
                         "rotation": focus_mod.rotation(db),
                         "funds": [{"key": f.key, "name": f.name} for f in cfg.funds],
                         "weekdays": list(focus_mod.WEEKDAYS)}
        if path == "/api/admin/changes":
            return 200, {"changes": settings.changes_view(db)}
        if path == "/api/admin/backups":
            from radar.admin import backups as backups_mod

            return 200, backups_mod.list_view()
        if path == "/api/admin/prompts":
            return 200, {"prompts": prompts.list_view(db)}
        match = ADMIN_PROMPT_RE.match(path)
        if match:
            key, is_preview = match.group(1), bool(match.group(2))
            try:
                if is_preview:
                    return 200, prompts.preview(db, key)
                return 200, prompts.detail_view(db, key)
            except prompts.UnknownPrompt:
                return 404, {"error": f"unknown prompt {key!r}"}
        return 404, {"error": "not found"}
    finally:
        db.close()


def admin_post(conn: sqlite3.Connection, path: str, body: dict) -> tuple[int, dict]:
    """POST /api/admin/* → (status, JSON body). The caller holds the write lock."""
    if path.startswith("/api/admin/codex/"):
        if body:
            return 400, {"error": "Codex connection actions do not accept arguments"}
        return codex_auth_response(path.removeprefix("/api/admin/codex/"))
    from radar.admin import prompts, settings

    note = body.get("note") if isinstance(body.get("note"), str) else None
    db = _admin_db(conn)
    try:
        if path == "/api/admin/settings":
            changes = body.get("changes")
            if not isinstance(changes, dict) or not changes:
                return 400, {"error": "changes must be a non-empty object"}
            try:
                return 200, settings.apply_settings(db, changes, note=note).as_dict()
            except settings.SettingsInvalid as exc:
                return 400, {"error": "invalid settings", "errors": exc.errors}
            except settings.SheetUnavailable as exc:
                log.warning("admin settings: sheet write failed: %s", exc)
                return 502, {"error": "Google Sheet could not be updated; "
                                      "nothing was changed"}
        if path == "/api/admin/sources":
            key, enabled = body.get("key"), body.get("enabled")
            if not isinstance(key, str) or not isinstance(enabled, bool):
                return 400, {"error": "key (string) and enabled (true/false) are required"}
            try:
                return 200, settings.apply_source(db, key, enabled, note=note).as_dict()
            except settings.UnknownSource:
                return 404, {"error": f"unknown source {key!r}"}
            except settings.SheetUnavailable as exc:
                log.warning("admin sources: sheet write failed: %s", exc)
                return 502, {"error": "Google Sheet could not be updated; "
                                      "nothing was changed"}
        if path == "/api/admin/funds/pause":
            fund_key, paused = body.get("fund_key"), body.get("paused")
            if not isinstance(fund_key, str) or not isinstance(paused, bool):
                return 400, {"error": "fund_key and paused (true/false) are required"}
            try:
                return 200, settings.set_fund_paused(db, fund_key, paused, note=note).as_dict()
            except settings.UnknownVehicle:
                return 404, {"error": f"unknown fund {fund_key!r}"}
            except settings.SheetUnavailable as exc:
                log.warning("admin fund pause: sheet write failed: %s", exc)
                return 502, {"error": "Google Sheet could not be updated; nothing was changed"}
        if path == "/api/admin/funds/add":
            try:
                return 200, settings.add_fund(
                    db, str(body.get("name") or ""),
                    stage_min=body.get("stage_min"), stage_max=body.get("stage_max"),
                    cheque_min=body.get("cheque_min"), cheque_max=body.get("cheque_max"),
                    geo_rule=str(body.get("geo_rule") or "HARD"),
                    geo_values=body.get("geo_values"),
                    sectors_plus=body.get("sectors_plus"),
                    sectors_minus=body.get("sectors_minus"),
                    one_liner=str(body.get("one_liner") or ""),
                    note=note,
                ).as_dict()
            except settings.FundInvalid as exc:
                return 400, {"error": "invalid fund", "errors": exc.errors}
            except settings.SheetUnavailable as exc:
                log.warning("admin add fund: sheet write failed: %s", exc)
                return 502, {"error": "Google Sheet could not be updated; nothing was changed"}
        if path == "/api/admin/funds":
            changes = body.get("changes")
            fund_key, vehicle_key = body.get("fund_key"), body.get("vehicle_key")
            if not isinstance(changes, dict) or not changes or not all(
                    isinstance(x, str) for x in (fund_key, vehicle_key)):
                return 400, {"error": "fund_key, vehicle_key and changes are required"}
            try:
                return 200, settings.apply_vehicle(
                    db, fund_key, vehicle_key, changes, note=note).as_dict()
            except settings.FundInvalid as exc:
                return 400, {"error": "invalid fund criteria", "errors": exc.errors}
            except settings.UnknownVehicle:
                return 404, {"error": f"unknown vehicle {fund_key}/{vehicle_key}"}
            except settings.SheetUnavailable as exc:
                log.warning("admin funds: sheet write failed: %s", exc)
                return 502, {"error": "Google Sheet could not be updated; "
                                      "nothing was changed"}
        if path in ("/api/admin/focus", "/api/admin/rotation"):
            from radar import focus as focus_mod

            try:
                live, _ = settings.current_config(db)
                allowed = [{"key": f.key, "name": f.name} for f in live.funds]
                if path.endswith("/rotation"):
                    plan = body.get("plan")
                    if not isinstance(plan, dict):
                        return 400, {"error": "plan must be an object of weekday → fund"}
                    focus_mod.set_rotation(db, plan, note=note, allowed=allowed)
                elif body.get("clear"):
                    focus_mod.clear_focus(db, note=note)
                else:
                    focus_mod.set_focus(db, str(body.get("fund") or ""),
                                        body.get("days", 7), note=note, allowed=allowed)
            except focus_mod.FocusInvalid as exc:
                return 400, {"error": str(exc)}
            current = focus_mod.active(db)
            return 200, {"ok": True, "active": current.as_dict() if current else None,
                         "rotation": focus_mod.rotation(db)}
        if path in ("/api/admin/sources/add", "/api/admin/sources/edit", "/api/admin/sources/remove",
                    "/api/admin/sources/funds",
                    "/api/admin/sources/ignore-robots",
                    "/api/admin/sources/use-browser"):
            try:
                if path.endswith("/add") or path.endswith("/edit"):
                    if any(flag in body and not isinstance(body[flag], bool)
                           for flag in ("ignore_robots", "use_browser")):
                        return 400, {"error": "Source options must be true or false."}
                    ignore = bool(body.get("ignore_robots"))
                    browser = bool(body.get("use_browser"))
                    unavailable = _browser_unavailable(browser)
                    if unavailable:
                        return 400, {"error": unavailable}
                    url = str(body.get("url") or "")
                    if path.endswith("/edit"):
                        applied = settings.edit_feed_source(
                            db, str(body.get("key") or ""), url, funds=body.get("funds"),
                            source_note=str(body.get("source_note") or ""),
                            ignore_robots=ignore, use_browser=browser, note=note)
                    else:
                        applied = settings.add_feed_source(
                            db, str(body.get("name") or ""), url, funds=body.get("funds"),
                            ignore_robots=ignore, use_browser=browser,
                            note=str(body.get("source_note") or note or "")[:300])
                elif path.endswith("/remove"):
                    applied = settings.remove_source(db, str(body.get("key") or ""), note=note)
                elif path.endswith("/use-browser"):
                    browser = bool(body.get("use_browser"))
                    unavailable = _browser_unavailable(browser)
                    if unavailable:
                        return 400, {"error": unavailable}
                    applied = settings.set_source_use_browser(
                        db, str(body.get("key") or ""),
                        browser, note=note)
                elif path.endswith("/ignore-robots"):
                    applied = settings.set_source_ignore_robots(
                        db, str(body.get("key") or ""),
                        bool(body.get("ignore_robots")), note=note)
                else:
                    applied = settings.set_source_funds(
                        db, str(body.get("key") or ""), body.get("funds"), note=note)
                return 200, applied.as_dict()
            except settings.SourceInvalid as exc:
                return 400, {"error": str(exc)}
            except settings.UnknownSource:
                return 404, {"error": f"unknown source {body.get('key')!r}"}
            except settings.SheetUnavailable as exc:
                log.warning("admin sources: sheet write failed: %s", exc)
                return 502, {"error": "Google Sheet could not be updated; "
                                      "nothing was changed"}
        if path == "/api/admin/rescore":
            return 200, {"ok": True, "rescore": settings.rescore_now(db, note=note)}
        if path in ("/api/admin/prompts", "/api/admin/prompts/reset"):
            key = body.get("key")
            if not isinstance(key, str) or key not in prompts.SPECS:
                return 400, {"error": "unknown prompt"}
            if path.endswith("/reset"):
                eff = prompts.reset(db, key, note)
            else:
                text = body.get("text")
                if not isinstance(text, str) or not text.strip():
                    return 400, {"error": "prompt text is empty"}
                eff = prompts.save_override(db, key, text, note)
            return 200, {"ok": True, "version": eff.version, "source": eff.source}
        if path in ("/api/admin/backups/restore", "/api/admin/backups/rollback",
                    "/api/admin/backups/release"):
            from radar.admin import backups as backups_mod

            action = path.rsplit("/", 1)[-1]
            try:
                return 200, backups_mod.apply_body(db, action, body)
            except backups_mod.BackupError as exc:
                return 400, {"error": str(exc)}
        return 404, {"error": "not found"}
    finally:
        db.close()


def _browser_unavailable(requested: bool) -> str | None:
    """Reject "Use browser" up front when it cannot run on this install.

    Returns the operator-facing reason, or None when the request does not
    need a browser (or CloakBrowser is installed *and* licensed). The check
    only looks at capability — no license value is read or logged.
    """
    if not requested:
        return None
    from radar.fetch.browser import capability

    cap = capability()
    if cap["available"]:
        return None
    return ("Use browser is not available on this install: "
            f"{cap['reason']}. Leave it unticked and fetch over HTTP instead.")


def _admin_db(conn: sqlite3.Connection) -> Any:
    """A short-lived `Db` on the review surface's file, for this request only.

    `Db` connections are bound to the thread that opened them and the server
    answers each request on its own thread, so one is opened per request. WAL
    keeps it consistent with the shared read connection.
    """
    from radar.store.db import Db

    path = _db_file(conn)
    if not path:
        raise RuntimeError("the Control room needs a file database, not :memory:")
    return Db(path)


def make_handler(conn: sqlite3.Connection):
    # The connection is shared by every request thread. A write is a
    # BEGIN..COMMIT on it, so two writes must not interleave.
    write_lock = threading.RLock()
    undo_log = UndoLog()
    from radar.admin.chat import RadarChat

    radar_chat = RadarChat()

    class Handler(BaseHTTPRequestHandler):
        def _json(self, code: int, payload: dict) -> None:
            self._send(code, json.dumps(payload).encode(), "application/json")

        def _read_json(self) -> dict:
            try:
                length = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                raise ValueError("bad Content-Length") from None
            if not 0 <= length <= MAX_WRITE_BODY:
                raise ValueError("body too large")
            raw = self.rfile.read(length) if length else b""
            body = json.loads(raw) if raw.strip() else {}
            if not isinstance(body, dict):
                raise ValueError("a JSON object is expected")
            return body

        def _roles(self) -> set[str]:
            return set((self.headers.get("X-Token-User-Roles") or "").split())

        def _is_demo_user(self) -> bool:
            return (
                "authp/user" in self._roles()
                and (self.headers.get("X-Token-User-Email") or "").strip().lower()
                == "demo@localdomain.local"
            )

        def _send(self, code: int, body: bytes, ctype: str) -> None:
            if ctype.startswith("text/html") and b"<!--APP_HEADER-->" in body:
                path = urlsplit(self.path).path.removesuffix(".html")
                current = {"/": "today", "/index": "today", "/ops": "help"}.get(
                    path, path.lstrip("/")
                )
                header = (HERE / "header.html").read_text(encoding="utf-8")
                header = header.replace(
                    "<!--USERS_LINK-->",
                    '<a href="/admin#users" data-testid="nav-users">Users</a>'
                    if "authp/admin" in self._roles() or self._is_demo_user() else "",
                )
                chat_markup = (
                    (HERE / "radar-chat.html").read_text(encoding="utf-8")
                    if self._chat_identity() else ""
                )
                text_body = body.decode("utf-8").replace("</body>", chat_markup + "</body>", 1)
                body = text_body.encode("utf-8")
                active = f'data-testid="nav-{current}"'
                header = header.replace(active, active + ' aria-current="page"')
                header = header.replace("{{COUNT}}", str(kept_count(conn)))
                body = body.replace(b"<!--APP_HEADER-->", header.encode("utf-8"), 1)
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            # Browsers must never serve a stale shortlist: the run rewrites
            # the score table in place, so the same URL means different data
            # later in the day.
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def _viewer(self) -> dict:
            """Who is looking, from the claims the auth proxy injected.

            caddy-security sets X-Token-* only after a policy admits the
            request and strips client-supplied copies, so the headers are
            trustworthy here. A request with no claims at all came straight
            to the loopback port (tests, curl, local dev) — that path has
            always had full access, so it reports admin rather than member.
            """
            roles = self._roles()
            admin = not roles or "authp/admin" in roles
            return {
                "role": "admin" if admin else "writer" if "radar/writer" in roles else "member",
                "name": self.headers.get("X-Token-User-Name") or "",
                "email": self.headers.get("X-Token-User-Email") or "",
            }

        def _chat_identity(self) -> str:
            if self._roles().intersection({"authp/user", "authp/admin"}):
                return (self.headers.get("X-Token-User-Email") or "").strip()
            return ""

        def _integration(self, path: str, *, write: bool) -> None:
            if "authp/admin" not in self._roles():
                self._json(403, {"error": "Administrator access required."})
                return
            from radar.admin.integrations import connection

            service, _, action = path.removeprefix("/api/admin/integrations/").partition("/")
            if write:
                if action not in {"connect", "disconnect"}:
                    self._json(404, {"error": "Connection action not found."})
                    return
                refusal = write_request_refusal(self.headers)
                if refusal:
                    self._json(refusal[0], {"error": refusal[1]})
                    return
                try:
                    body = self._read_json()
                except ValueError:
                    self._json(400, {"error": "Invalid connection request."})
                    return
            else:
                if action:
                    self._json(404, {"error": "Connection action not found."})
                    return
                action, body = "status", {}
            self._json(*connection(service, action, body))

        def _radar_chat(self, path: str) -> None:
            identity = self._chat_identity()
            admin = "authp/admin" in self._roles()
            if not identity or (path.endswith("/apply") and not admin):
                self._json(403, {"error": "You do not have access to this action."})
                return
            refusal = write_request_refusal(self.headers)
            if refusal:
                self._json(refusal[0], {"error": refusal[1]})
                return
            try:
                body = self._read_json()
            except ValueError:
                self._json(400, {"error": "Invalid chat request."})
                return
            if path.endswith("/apply"):
                with write_lock:
                    _, view = admin_get(conn, "/api/admin/settings")
                    change = radar_chat.take(body.get("token"), identity, view["config_hash"])
                    if not change:
                        self._json(409, {"error": "This proposal expired or settings changed. Ask Radar again."})
                        return
                    route, data = change
                    data["note"] = "Radar chat · " + identity
                    try:
                        code, payload = admin_post(conn, route, data)
                    except Exception:
                        log.exception("Radar chat apply failed")
                        self._json(500, {"error": "Could not finish the change. Check Control room before retrying."})
                        return
                    finally:
                        _bump_write_generation()
                message = "Change applied." if code < 300 else payload.get("error", "The change was rejected.")
                self._json(code, {"reply" if code < 300 else "error": message})
                return

            _, view = admin_get(conn, "/api/admin/settings")
            _, focus = admin_get(conn, "/api/admin/focus")
            today = build_today(conn, limit=12)
            context = {
                "hash": view["config_hash"],
                "settings": {row["key"]: row["value"] for row in view["settings"]},
                "sources": {row["key"]: row["enabled"] for row in view["sources"]},
                "funds": {row["key"]: row["name"] for row in view["funds"]},
                "focus": focus.get("active"),
                "today": today.get("totals", {}),
                "companies": [
                    {key: row.get(key) for key in ("name", "fund_name", "tier", "one_liner")}
                    for row in today.get("companies", [])[:12]
                ],
            }
            if admin:
                from radar.admin.flow import scan_performance

                context["scan_performance"] = scan_performance(conn)
            code, payload = radar_chat.ask(body, context, identity, admin)
            self._json(code, payload)

        def do_GET(self) -> None:          # noqa: N802 - stdlib naming
            if self.path == "/api/me":
                self._json(200, self._viewer())
            elif urlsplit(self.path).path in ("/", "/index.html"):
                self._send(200, (HERE / "index.html").read_bytes(),
                           "text/html; charset=utf-8")
            elif self.path in ("/onboarding", "/onboarding.html"):
                # The fund rules are substituted here rather than fetched by
                # the page: onboarding.html has no JavaScript at all, and the
                # one thing on it that must never be wrong is a poor candidate
                # for the first thing that needs a script to appear.
                page = (HERE / "onboarding.html").read_text(encoding="utf-8")
                page = page.replace("<!--FUND_RULES-->",
                                    render_fund_rows(_config(conn)))
                self._send(200, page.encode("utf-8"), "text/html; charset=utf-8")
            elif self.path in ("/kept", "/kept.html"):
                page = (HERE / "kept.html").read_text(encoding="utf-8")
                page = page.replace("<!--KEPT_INTRO-->", render_kept_intro(conn))
                page = page.replace("<!--KEPT_ROWS-->", render_kept_rows(conn))
                self._send(200, page.encode("utf-8"), "text/html; charset=utf-8")
            elif urlsplit(self.path).path in ("/dashboard", "/dashboard.html"):
                parsed = urlsplit(self.path)
                query = parse_qs(parsed.query)
                year, month = _parse_month(
                    query.get("m", [None])[0], date.today())
                page = (HERE / "dashboard.html").read_text(encoding="utf-8")
                page = page.replace(
                    "<!--CALENDAR-->",
                    render_calendar(conn, year, month, date.today()),
                )
                page = page.replace("<!--KEPT_TABLE-->", render_kept_table(conn))
                admin = "authp/admin" in self._roles()
                page = page.replace(
                    "{{ACCOUNT_MANAGEMENT}}",
                    '<a href="/admin#users" data-testid="manage-users">User management</a>'
                    '<a href="/admin#ai-connection" data-testid="connect-codex">Connect Codex</a>'
                    '<a href="#monid-connection">Monid</a><a href="#agentmail-connection">AgentMail</a>'
                    if admin else "",
                ).replace(
                    "<!--INTEGRATIONS-->",
                    (HERE / "dashboard-integrations.html").read_text(encoding="utf-8") if admin else "",
                )
                self._send(200, page.encode("utf-8"), "text/html; charset=utf-8")
            elif self.path in ("/help", "/help.html", "/ops"):
                self._send(200, (HERE / "help.html").read_bytes(),
                           "text/html; charset=utf-8")
            elif urlsplit(self.path).path in ("/users", "/users.html"):
                if "authp/admin" not in self._roles():
                    self._send(403, b"Administrator access required", "text/plain")
                    return
                page = (HERE / "users.html").read_text(encoding="utf-8")
                panel = (HERE / "users-panel.html").read_text(encoding="utf-8")
                self._send(200, page.replace("<!--USERS_PANEL-->", panel).encode(),
                           "text/html; charset=utf-8")
            elif self.path in ("/radar-chat.css", "/radar-chat.js", "/radar-ui-sdk.js"):
                content_type = "text/css" if self.path.endswith(".css") else "text/javascript"
                self._send(200, (HERE / self.path[1:]).read_bytes(), content_type + "; charset=utf-8")
            elif self.path == "/tokens.css":
                self._send(200, (HERE / "tokens.css").read_bytes(),
                           "text/css; charset=utf-8")
            elif self.path in ("/admin", "/admin.html") or self.path.startswith("/admin#"):
                page = (HERE / "admin.html").read_text(encoding="utf-8")
                administrator = "authp/admin" in self._roles()
                if administrator or self._is_demo_user():
                    filename = "users-panel.html" if administrator else "users-demo.html"
                    panel = (HERE / filename).read_text(encoding="utf-8")
                    page = page.replace(
                        "<!--USERS_TAB-->",
                        '<button type="button" role="tab" class="tab" id="tab-users" '
                        'aria-controls="panel-users" data-tab="users" data-testid="tab-users" '
                        'aria-selected="false" tabindex="-1">User Management</button>',
                    ).replace(
                        "<!--USERS_SECTION-->",
                        '<section class="panel" id="panel-users" role="tabpanel" '
                        'aria-labelledby="tab-users" hidden>' + panel + '</section>',
                    )
                self._send(200, page.encode(), "text/html; charset=utf-8")
            elif self.path.startswith("/api/admin/integrations/"):
                self._integration(urlsplit(self.path).path, write=False)
            elif self.path.startswith("/api/admin/"):
                path = urlsplit(self.path).path
                code, payload = admin_get(conn, path)
                roles = self._roles()
                if path == "/api/admin/codex" and roles and "authp/admin" not in roles:
                    payload = {key: value for key, value in payload.items()
                               if key not in {"user_code", "verification_uri", "expires_at"}}
                self._send(code, json.dumps(payload, default=str).encode(),
                           "application/json")
            elif self.path.startswith("/api/today"):
                query = parse_qs(urlsplit(self.path).query)
                payload = json.dumps(build_today(conn, fund=query.get("fund", [None])[0]),
                                     default=str).encode()
                self._send(200, payload, "application/json")
            else:
                self._send(404, b"not found", "text/plain")

        def do_POST(self) -> None:         # noqa: N802
            if self.path.startswith("/api/admin/integrations/"):
                self._integration(urlsplit(self.path).path, write=True)
                return
            if self.path in ("/api/radar-chat", "/api/radar-chat/apply"):
                self._radar_chat(self.path)
                return
            if self.path == "/api/review-again":
                route = "review-again"
            elif self.path.startswith("/api/verdict"):
                route = "verdict"
            elif self.path == "/api/undo":
                route = "undo"
            elif self.path.startswith("/api/admin/"):
                route = "admin"
            else:
                self._send(404, b"not found", "text/plain")
                return
            roles = self._roles()
            if roles and "authp/admin" not in roles:
                if "radar/writer" not in roles or urlsplit(self.path).path.startswith(
                    ("/api/admin/codex/", "/api/admin/backups/")
                ):
                    self._json(403, {"error": "Insufficient access"})
                    return
            refusal = write_request_refusal(self.headers)
            if refusal is not None:
                self._json(refusal[0], {"error": refusal[1]})
                return
            try:
                body = self._read_json()
            except ValueError as exc:
                self._json(400, {"error": f"bad request: {exc}"})
                return
            if route == "review-again":
                with write_lock:
                    n = reset_daily_review(conn)
                    _bump_write_generation()
                self._json(200, {"ok": True, "reset_count": n})
            elif route == "undo":
                with write_lock:
                    self._undo(body)
            elif route == "admin":
                try:
                    with write_lock:
                        code, payload = admin_post(conn, urlsplit(self.path).path, body)
                except Exception as exc:  # noqa: BLE001 - a dropped connection becomes a blank 502
                    log.exception("admin write failed")
                    self._json(500, {"error": f"Could not save that ({type(exc).__name__})."})
                    return
                finally:
                    _bump_write_generation()
                self._send(code, json.dumps(payload, default=str).encode(),
                           "application/json")
            else:
                with write_lock:
                    self._verdict(body)

        def _verdict(self, body: dict) -> None:
            company_id, verdict = body.get("company_id"), body.get("verdict")
            if (not company_id or not isinstance(company_id, str)
                    or verdict not in ("worth contacting", "not for me", "unsure")):
                self._json(400, {"error": "bad verdict"})
                return
            with write_lock:
                try:
                    receipt = set_verdict_receipt(conn, company_id, verdict)
                finally:
                    _bump_write_generation()
            sheet_sync = mirror_verdict_to_sheet(company_id, verdict)
            self._json(200, {
                "ok": True,
                "kept_count": receipt.kept_count,
                "sheet_sync": sheet_sync,
                "undo_id": undo_log.add(receipt, sheet_sync),
            })

        def _undo(self, body: dict) -> None:
            """Take a decision back: SQLite, today's marker and the Sheet.

            The answer is only `undone: true` once the stored state really is
            back; every other outcome leaves it exactly as it was.
            """
            from radar.verdict import UndoConflict, undo_verdict, verdict_undo_applies

            undo_id, company_id = body.get("undo_id"), body.get("company_id")
            if not isinstance(undo_id, str) or not isinstance(company_id, str):
                self._json(400, {"error": "undo_id and company_id are required"})
                return
            entry = undo_log.get(undo_id)
            if entry is None or entry[0].company_id != company_id:
                self._json(404, {"error": "nothing to undo",
                                 "reason": "unknown_or_expired"})
                return
            receipt, decision_sheet = entry
            if not verdict_undo_applies(conn, receipt):
                self._json(409, {"error": "verdict changed since this decision",
                                 "reason": "changed"})
                return
            # Restore the Sheet first, and only if the decision reached it.
            # SQLite second: if the Sheet cannot be reached nothing has changed
            # and the user can retry, instead of the Sheet later re-imposing
            # the undone verdict over the restored one.
            sheet_sync = "skipped"
            if decision_sheet in ("synced", "already_synced"):
                try:
                    sheet_sync = mirror_verdict_restore_to_sheet(
                        company_id, receipt.prev_verdict or "")
                except Exception:  # noqa: BLE001 - reported, nothing was changed
                    log.exception("Google Sheet restore failed for %s", company_id)
                    self._json(502, {"error": "Google Sheet could not be updated; "
                                              "nothing was changed",
                                     "reason": "sheet_unavailable"})
                    return
            try:
                with write_lock:
                    try:
                        kept = undo_verdict(conn, receipt)
                    finally:
                        _bump_write_generation()
            except UndoConflict:
                self._json(409, {"error": "verdict changed since this decision",
                                 "reason": "changed"})
                return
            undo_log.discard(undo_id)
            self._json(200, {"ok": True, "undone": True, "kept_count": kept,
                             "sheet_sync": sheet_sync})

        def log_message(self, *args) -> None:      # quiet
            pass

    return Handler


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default="/tmp/demo.db")
    ap.add_argument("--port", type=int, default=8787)
    args = ap.parse_args()

    conn = _conn(args.db)
    server = ThreadingHTTPServer(("127.0.0.1", args.port), make_handler(conn))
    print(f"Today prototype on http://127.0.0.1:{args.port}  (db: {args.db})",
          flush=True)
    server.serve_forever()


if __name__ == "__main__":
    main()
