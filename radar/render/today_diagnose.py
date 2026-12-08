"""Explain an empty (or thin) Today list without opening the web UI.

Used by `founder-radar why-today` and `doctor` when the client says there is
nothing to review. Counts only — no company names — so the answer stays safe
to paste into Telegram.
"""

from __future__ import annotations

from typing import Any


def diagnose_today(db: Any) -> dict[str, Any]:
    """Return funnel + config health for the live last-good generation."""
    from radar.config.loader import (
        funds_are_poisoned,
        load_last_good,
        parse_snapshot,
    )
    from radar.config.defaults import default_config

    last_good = load_last_good(db)
    poisoned = bool(last_good and funds_are_poisoned(last_good.funds))
    config_hash = None
    if last_good is not None:
        config_hash = last_good.hash()
    else:
        row = db.one(
            "SELECT config_hash, config_json FROM config_snapshot "
            "WHERE is_last_good = 1 ORDER BY created_at DESC LIMIT 1"
        )
        if row:
            config_hash = row["config_hash"]
            parsed = parse_snapshot(row["config_json"]) if row["config_json"] else None
            if parsed is not None:
                poisoned = funds_are_poisoned(parsed.funds)

    if config_hash:
        tiers = {
            r["tier"]: int(r["n"])
            for r in db.query(
                "SELECT tier, COUNT(*) AS n FROM score "
                "WHERE config_hash = ? GROUP BY tier",
                (config_hash,),
            )
        }
        scored_for_hash = int(db.scalar(
            "SELECT COUNT(*) FROM score WHERE config_hash = ?", (config_hash,)
        ) or 0)
    else:
        tiers = {
            r["tier"]: int(r["n"])
            for r in db.query("SELECT tier, COUNT(*) AS n FROM score GROUP BY tier")
        }
        scored_for_hash = int(db.scalar("SELECT COUNT(*) FROM score") or 0)

    other_hash_scores = 0
    if config_hash:
        other_hash_scores = int(db.scalar(
            "SELECT COUNT(*) FROM score WHERE config_hash != ?",
            (config_hash,),
        ) or 0)

    # Today QA state, read through the same rule every surface uses. (This used
    # to select MAX(id) from a table with no `id` column, fail, and report 0.)
    from radar.qa.today import withheld_company_ids

    withheld = withheld_company_ids(db)        # {} on a pre-migration DB
    hermes_rejected = sum(1 for state in withheld.values() if state == "reject")
    qa_held = {"shortlist": 0, "watchlist": 0}
    qa_incomplete_ids: set[str] = set()
    if withheld:
        reviewable_sql = (
            "SELECT company_id, tier FROM score "
            "WHERE tier IN ('shortlist', 'watchlist')"
        )
        for row in db.query(
            reviewable_sql + (" AND config_hash = ?" if config_hash else ""),
            (config_hash,) if config_hash else (),
        ):
            state = withheld.get(row["company_id"])
            if state:
                qa_held[row["tier"]] += 1
            if state == "incomplete":
                qa_incomplete_ids.add(row["company_id"])

    pending = _pending_today(db, config_hash, withheld)
    shortlist_eligibility = _shortlist_eligibility(db, config_hash, withheld)

    last_run = db.one(
        "SELECT started_at, finished_at, status, items_fetched, gated_out, "
        "shortlisted, error FROM run ORDER BY id DESC LIMIT 1"
    )

    reviewable = int(tiers.get("shortlist", 0)) + int(tiers.get("watchlist", 0))

    likely_causes: list[str] = []
    if shortlist_eligibility["raw_companies"] and not shortlist_eligibility["qa_cleared"]:
        likely_causes.append(
            f"All {shortlist_eligibility['raw_companies']} raw shortlist companies are QA-withheld "
            f"({shortlist_eligibility['rejected']} rejected; "
            f"{shortlist_eligibility['incomplete']} incomplete). Raw scores are not publishable recommendations; "
            "inspect shortlist_eligibility reasons rather than relaxing QA."
        )
    if poisoned:
        likely_causes.append(
            "Fund Criteria last-good is poisoned (vehicle_key looks like "
            "Active YES/TRUE) — run `founder-radar repair-fund-criteria` "
            "then `founder-radar rescore --all`"
        )
    if config_hash and scored_for_hash == 0 and other_hash_scores > 0:
        likely_causes.append(
            "Scores exist only under an older config_hash — Today filters to "
            "last-good and sees zero cards. Run `founder-radar rescore --all`"
        )
    if last_run is not None and (last_run["shortlisted"] or 0) == 0:
        if (last_run["items_fetched"] or 0) == 0:
            likely_causes.append(
                "Last run fetched 0 items — sources may be failing or quiet"
            )
        else:
            likely_causes.append(
                "Last run shortlisted 0 after gates — quiet day or thresholds "
                "too strict (see Settings shortlist_fit / shortlist_edge)"
            )
    if hermes_rejected and reviewable == 0:
        likely_causes.append(
            f"Hermes Today QA has {hermes_rejected} stored rejects — check "
            "`today_check` reasons"
        )
    # Only the Today queue: decided companies, and ones a Today rule hides, are
    # never re-checked, so counting them made this cause permanent (195 when
    # Today itself had 0 unchecked, 18 Oct 2026).
    if pending["incomplete"]:
        likely_causes.append(
            f"Today QA left {pending['incomplete']} company(ies) without a "
            "completed check (Hermes missing, timing out or unparseable) — they "
            "are withheld from Today, the Sheet and the ping until "
            "`founder-radar today-qa` completes"
        )
    if not likely_causes and reviewable == 0:
        likely_causes.append(
            "No shortlist/watchlist rows for the active config — empty Today "
            "is expected until the next successful score write"
        )
    if not likely_causes and reviewable > 0:
        likely_causes.append(
            f"Today should show up to {reviewable} reviewable companies "
            "(shortlist + watchlist). If the web UI is empty, cards may already "
            "be reviewed today, lack an http(s) source URL, or fail a Today "
            "hide rule — open /api/today eligibility_diagnostics"
        )

    vehicle_keys: list[str] = []
    funds = (last_good or default_config()).funds
    for fund in funds:
        for vehicle in fund.vehicles:
            vehicle_keys.append(f"{fund.key}/{vehicle.vehicle_key}")

    return {
        "poisoned_fund_criteria": poisoned,
        "config_hash": config_hash,
        "tiers": {
            "shortlist": int(tiers.get("shortlist", 0)),
            "watchlist": int(tiers.get("watchlist", 0)),
            "reject": int(tiers.get("reject", 0)),
        },
        "scored_for_active_hash": scored_for_hash,
        "scores_on_other_hashes": other_hash_scores,
        "hermes_rejects_latest": hermes_rejected,
        # Reviewable score rows whose company QA withholds, by tier — what the
        # ping subtracts so it counts only cards Today will actually show.
        "shortlist_eligibility": shortlist_eligibility,
        "qa_withheld": qa_held,
        "qa_incomplete": len(qa_incomplete_ids),
        # The same funnel limited to companies nobody has decided yet — what
        # the Today queue actually holds, and so what the ping should count.
        "pending": pending,
        "reviewable": reviewable,
        "vehicle_keys": vehicle_keys,
        "last_run": dict(last_run) if last_run else None,
        "likely_causes": likely_causes,
    }


def _shortlist_eligibility(db, config_hash, withheld):
    rows = db.query(
        "SELECT DISTINCT c.id, c.canonical_name FROM company c JOIN score s ON s.company_id=c.id "
        "WHERE s.tier='shortlist'" + (" AND s.config_hash=?" if config_hash else ""),
        (config_hash,) if config_hash else (),
    )
    out = {"raw_companies": len(rows), "qa_cleared": 0, "rejected": 0, "incomplete": 0, "withheld": []}
    for row in rows:
        state = withheld.get(row["id"])
        if state is None:
            out["qa_cleared"] += 1
            continue
        out["rejected" if state == "reject" else "incomplete"] += 1
        check = db.one(
            "SELECT reason, summary, checked_at FROM today_check WHERE company_id=? "
            "ORDER BY checked_at DESC, rowid DESC LIMIT 1", (row["id"],),
        )
        out["withheld"].append({
            "company_id": row["id"], "company_name": row["canonical_name"], "qa_state": state,
            "reason": check["reason"] if check else "not_checked",
            "summary": check["summary"] if check else None,
            "checked_at": check["checked_at"] if check else None,
        })
    return out


def _pending_today(
    db: Any, config_hash: str | None, withheld: dict[str, str],
) -> dict[str, int]:
    """The Today QA queue by company and best tier, and how many QA withholds.

    The queue is `load_today_cards`: undecided, not hidden by a deterministic
    Today rule, with a usable source — the companies Today can show once they
    pass. Counting every reviewable score row instead told the ping that
    companies Aryan kept or rejected weeks ago, or that Today hides anyway,
    were "held back" (185 on 18 Oct 2026 when Today itself reported 8), and
    left the shortlist at 0 because those rows were QA-withheld.
    """
    out = {"shortlist": 0, "watchlist": 0, "withheld_shortlist": 0,
           "withheld_watchlist": 0, "incomplete": 0}
    from radar.qa.today import load_today_cards

    queue = {card.company_id for card in load_today_cards(db, None, limit=100_000)}
    if not queue:
        return out
    rows = db.query(
        "SELECT company_id, MIN(CASE tier WHEN 'shortlist' THEN 0 ELSE 1 END) AS best "
        "FROM score WHERE tier IN ('shortlist', 'watchlist')"
        + (" AND config_hash = ?" if config_hash else "")
        + " GROUP BY company_id",
        (config_hash,) if config_hash else (),
    )
    for row in rows:
        if row["company_id"] not in queue:
            continue
        tier = "shortlist" if int(row["best"]) == 0 else "watchlist"
        out[tier] += 1
        state = withheld.get(row["company_id"])
        if state:
            out[f"withheld_{tier}"] += 1
        if state == "incomplete":
            out["incomplete"] += 1
    return out


def format_today_diagnosis(report: dict[str, Any]) -> str:
    """Human-readable block for the CLI / Telegram paste."""
    lines = ["📡 Founder Radar — why is Today empty?", ""]
    tiers = report["tiers"]
    lines.append(
        f"Active scores  shortlist {tiers['shortlist']} · "
        f"watchlist {tiers['watchlist']} · reject {tiers['reject']}"
    )
    eligibility = report.get("shortlist_eligibility")
    if eligibility:
        lines.append(
            f"Shortlist companies: {eligibility['raw_companies']} raw · "
            f"{eligibility['qa_cleared']} QA-cleared · {eligibility['rejected']} QA-rejected · "
            f"{eligibility['incomplete']} incomplete (other Today rules still apply)"
        )
        for held in eligibility["withheld"]:
            lines.append(f"  {held['company_name']}: {held['qa_state']} — {held['reason'] or 'stale or incomplete check'}")
    if report.get("config_hash"):
        lines.append(f"config_hash   {report['config_hash'][:12]}…")
    lines.append(
        f"scored rows   {report['scored_for_active_hash']} on active hash · "
        f"{report['scores_on_other_hashes']} on older hashes"
    )
    lines.append(
        f"Fund Criteria {'POISONED' if report['poisoned_fund_criteria'] else 'ok'} · "
        f"Hermes rejects (latest) {report['hermes_rejects_latest']}"
        + (f" · QA incomplete {report['pending']['incomplete']}"
           if (report.get("pending") or {}).get("incomplete") else "")
    )
    last = report.get("last_run")
    if last:
        lines.append(
            f"Last run      {last.get('status')} · "
            f"fetched {last.get('items_fetched') or 0} · "
            f"gated {last.get('gated_out') or 0} · "
            f"shortlisted {last.get('shortlisted') or 0}"
        )
        if last.get("error"):
            lines.append(f"              ⚠️ {last['error']}")
    else:
        lines.append("Last run      none recorded")
    lines.append("")
    lines.append("Likely cause:")
    for cause in report.get("likely_causes") or ["unknown"]:
        lines.append(f"• {cause}")
    keys = report.get("vehicle_keys") or []
    if keys and not report["poisoned_fund_criteria"]:
        lines.append("")
        lines.append("Vehicles: " + ", ".join(keys[:12]))
    return "\n".join(lines)
