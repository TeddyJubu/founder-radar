"""Today QA — Hermes subagent veto on the morning queue.

Scoring is not this module's job. These tests pin the only things it is
allowed to do: parse a subagent verdict, hide a reject from Today and the
digest, leave the score row alone, and fail open when Hermes is down unless
the deterministic pre-check already proved the card is wrong.
"""

from __future__ import annotations

from datetime import date

import pytest

from prototype.server import build_today
from radar.config.defaults import default_config
from radar.qa.today import (
    HermesSubagent,
    HermesUnavailable,
    InvalidVerdict,
    TodayCard,
    TodayCheckResult,
    is_rejected,
    latest_today_verdict,
    load_today_cards,
    parse_verdict,
    record_check,
    rules_precheck,
    run_today_qa,
    subagent_prompt,
)
from tests.fakes import seed_companies, source_link_proof


@pytest.fixture(autouse=True)
def _hermes_comes_from_the_test(monkeypatch):
    """These tests inject a runner. A host with HERMES_HOME or HERMES_BIN set
    — this VPS, via hermes.env — would otherwise wrap the argv in sudo or
    resolve a real binary and the fake runner would never be what ran."""
    for name in ("HERMES_HOME", "HERMES_BIN", "HERMES_USER", "HERMES_ENV_FILE"):
        monkeypatch.delenv(name, raising=False)


def _card(**kw) -> TodayCard:
    base = dict(company_id="c1", name="Kelvin Bio", city="Newcastle",
                region="north_east", stage="pre_seed")
    base.update(kw)
    return TodayCard(**base)


class ScriptedChecker:
    name = "scripted"

    def __init__(self, by_name: dict[str, TodayCheckResult] | None = None,
                 default: TodayCheckResult | None = None) -> None:
        self.by_name = by_name or {}
        self.default = default or TodayCheckResult(verdict="pass", checker="scripted")
        self.calls: list[str] = []

    def review(self, card: TodayCard) -> TodayCheckResult:
        self.calls.append(card.name)
        return self.by_name.get(card.name, self.default)


class BoomChecker:
    name = "hermes"

    def review(self, card: TodayCard) -> TodayCheckResult:
        raise HermesUnavailable("simulated outage")


# ------------------------------------------------------------------ parse


@pytest.mark.parametrize("text,verdict,reason", [
    ("VERDICT: PASS\nSUMMARY: Early-stage Newcastle spinout.", "pass", None),
    ("VERDICT: REJECT\nREASON: already_backed\nSUMMARY: Parkwalk.", "reject",
     "already_backed"),
    ('{"verdict":"reject","reason":"ipo","summary":"Filed for IPO."}',
     "reject", "ipo"),
])
def test_parse_verdict_shapes(text, verdict, reason):
    got = parse_verdict(text)
    assert got.verdict == verdict
    assert got.reason == reason


def test_parse_verdict_unknown_reason_falls_back():
    got = parse_verdict("VERDICT: REJECT\nREASON: vibes\nSUMMARY: No.")
    assert got.verdict == "reject"
    assert got.reason == "not_a_startup"


def test_parse_verdict_rejects_garbage():
    with pytest.raises(InvalidVerdict):
        parse_verdict("looks fine to me")
    with pytest.raises(InvalidVerdict):
        parse_verdict("")


# ------------------------------------------------------------------- rules


def test_rules_precheck_catches_ipo_copy():
    got = rules_precheck(_card(
        name="Spine",
        one_liner="Spine files for IPO on the London Stock Exchange",
    ))
    assert got is not None and got.verdict == "reject"
    assert got.reason == "ipo"
    assert got.checker == "rules"


def test_rules_precheck_ignores_ipo_as_market_context():
    assert rules_precheck(_card(
        one_liner="Seed round as the IPO market thawed",
        headlines=("UK founders wait out the IPO window",),
    )) is None


def test_rules_precheck_catches_series_c():
    got = rules_precheck(_card(headlines=("Unibloom closes Series C",)))
    assert got is not None and got.reason == "late_stage"


def test_rules_precheck_catches_oxford_as_yorkshire():
    got = rules_precheck(_card(
        name="ionSIGHT", city="Oxford", region="uk_wide",
        geo_values=("yorkshire",), vehicle_key="fy_seedcorn",
    ))
    assert got is not None and got.reason == "geography_mismatch"


def test_rules_precheck_lets_a_newcastle_spinout_through():
    assert rules_precheck(_card()) is None


# ---------------------------------------------- hide / score untouched


def test_today_qa_hides_a_rejected_company(db):
    ids = seed_companies(db, count=2, shortlist=2)
    record_check(
        db, _card(company_id=ids[0], name="Dropped Co"),
        TodayCheckResult(
            verdict="reject", reason="already_backed",
            summary="Parkwalk portfolio.", checker="hermes",
        ),
    )
    payload = build_today(db.conn)
    shown = {row["company_id"] for row in payload["companies"]}
    assert ids[0] not in shown
    assert ids[1] in shown
    reasons = {row["key"]: row["count"]
               for row in payload["eligibility_diagnostics"]["reasons"]}
    assert reasons["hermes_rejected"] == 1
    assert db.scalar(
        "SELECT tier FROM score WHERE company_id = ? LIMIT 1", (ids[0],)
    ) == "shortlist"


def test_today_qa_pass_still_shown(db):
    ids = seed_companies(db, count=1, shortlist=1)
    card = load_today_cards(db, default_config(), company_id=ids[0])[0]
    source_link_proof(db, card.source_url)
    record_check(
        db, card,
        TodayCheckResult(verdict="pass", checker="hermes", summary="Looks early."),
    )
    shown = {row["company_id"] for row in build_today(db.conn)["companies"]}
    assert ids[0] in shown


def test_digest_omits_a_rejected_company(db):
    from tests.unit.test_digest import DAY, seed_company, seed_score
    from radar.render.digest import render_digest

    keep = seed_company(db, "Kelvin Bio", domain="kelvinbio.com")
    drop = seed_company(db, "ionSIGHT", domain="ionsight.com")
    seed_score(db, keep, priority=90)
    seed_score(db, drop, priority=89)
    record_check(
        db, _card(company_id=drop, name="ionSIGHT"),
        TodayCheckResult(
            verdict="reject", reason="already_backed",
            summary="Oxford Innovation portfolio.", checker="hermes",
        ),
    )
    text = render_digest(db, period="today", on_date=DAY)
    assert "Kelvin Bio" in text
    assert "ionSIGHT" not in text


# ---------------------------------------------- runner / cache / fallback


def test_rules_reject_without_calling_hermes(db):
    ids = seed_companies(db, count=1, shortlist=1)
    db.execute(
        "UPDATE company SET one_liner = ? WHERE id = ?",
        ("Spine files for IPO on the London Stock Exchange", ids[0]),
    )
    checker = ScriptedChecker()
    report = run_today_qa(db, default_config(), checker=checker, use_hermes=True)
    assert report.rejected == 1
    assert checker.calls == []
    assert is_rejected(db, ids[0])
    assert latest_today_verdict(db, ids[0]) == "reject"


def test_hermes_reject_hides_a_clean_card(db):
    ids = seed_companies(db, count=2, shortlist=2)
    names = {
        db.scalar("SELECT canonical_name FROM company WHERE id = ?", (cid,)): cid
        for cid in ids
    }
    drop_name = next(iter(names))
    checker = ScriptedChecker({
        drop_name: TodayCheckResult(
            verdict="reject", reason="wrong_entity",
            summary="Matched the parent.", checker="scripted",
        ),
    })
    report = run_today_qa(db, default_config(), checker=checker)
    assert report.rejected == 1
    assert report.passed == 1
    assert is_rejected(db, names[drop_name])
    shown = {row["company_id"] for row in build_today(db.conn)["companies"]}
    assert names[drop_name] not in shown
    assert len(shown) == 1


def test_cached_snapshot_does_not_recall_hermes(db):
    ids = seed_companies(db, count=1, shortlist=1)
    checker = ScriptedChecker()
    run_today_qa(db, default_config(), checker=checker)
    run_today_qa(db, default_config(), checker=checker)
    assert checker.calls == [
        db.scalar("SELECT canonical_name FROM company WHERE id = ?", (ids[0],)),
    ]


def test_hermes_down_withholds_unchecked_today(db):
    ids = seed_companies(db, count=1, shortlist=1)
    report = run_today_qa(db, default_config(), checker=BoomChecker())
    assert report.rejected == 0
    assert not is_rejected(db, ids[0])
    shown = {row["company_id"] for row in build_today(db.conn)["companies"]}
    assert ids[0] not in shown


def test_pipeline_invokes_today_qa(db, config, monkeypatch):
    from radar.pipeline import run_pipeline
    from radar.qa.today import TodayQaReport
    from tests.unit.test_pipeline import FakeHttp

    called: dict[str, int] = {"n": 0}

    def fake_qa(*args, **kwargs):
        called["n"] += 1
        return TodayQaReport(checked=0)

    monkeypatch.setattr("radar.qa.today.run_today_qa", fake_qa)
    run_pipeline(
        db, config=config, http=FakeHttp(), use_llm=False, gateway=None,
        now=date(2026, 8, 8),
    )
    assert called["n"] == 1


# ----------------------------------------------------------- hermes runner


def test_hermes_subagent_parses_a_reject():
    seen: list[list[str]] = []

    def runner(argv, **kw):
        seen.append(list(argv))
        assert argv[1:4] == ["chat", "-Q", "--query-file"]
        assert argv[-1] == "-"
        assert "today_card" in (kw.get("input") or "")

        class Completed:
            returncode = 0
            stdout = (
                "VERDICT: REJECT\nREASON: already_backed\n"
                "SUMMARY: Parkwalk portfolio company.\n"
            )
            stderr = ""

        return Completed()

    checker = HermesSubagent(binary="/usr/bin/hermes", runner=runner)
    got = checker.review(_card(name="ionSIGHT", city="Oxford"))
    assert got.verdict == "reject"
    assert got.reason == "already_backed"
    assert "Parkwalk" in got.summary
    assert seen[0][0] == "/usr/bin/hermes"


def test_hermes_subagent_falls_back_to_query_argv():
    seen: list[list[str]] = []

    def runner(argv, **kw):
        seen.append(list(argv))
        if "--query-file" in argv:
            class Failed:
                returncode = 2
                stdout = ""
                stderr = "unrecognized arguments: --query-file"

            return Failed()

        assert "-q" in argv
        assert any("today_card" in str(part) for part in argv)
        assert kw.get("input") is None

        class Completed:
            returncode = 0
            stdout = "VERDICT: PASS\nSUMMARY: Early-stage Newcastle spinout.\n"
            stderr = ""

        return Completed()

    checker = HermesSubagent(binary="/usr/bin/hermes", runner=runner)
    got = checker.review(_card())
    assert got.verdict == "pass"
    assert any("--query-file" in argv for argv in seen)
    assert any("-q" in argv and "today_card" in " ".join(argv) for argv in seen)


def test_a_hermes_timeout_is_not_retried_with_the_other_argv_forms(monkeypatch):
    """A timeout means Hermes took the prompt and was slow. Re-sending it as
    `-q` and `-z` tripled the wait per card (3 x 60 s for SCALR in Oct 2026)."""
    import subprocess

    monkeypatch.setattr("radar.qa.publish._ensure_hermes_acl", lambda: None)
    seen: list[list[str]] = []

    def slow(argv, **kw):
        seen.append(list(argv))
        raise subprocess.TimeoutExpired(argv, kw["timeout"])

    with pytest.raises(HermesUnavailable) as err:
        HermesSubagent(binary="/usr/bin/hermes", runner=slow, timeout=5).review(_card())
    assert len(seen) == 1
    assert "after 5 s" in str(err.value)
    # The prompt is not echoed into the reason that ends up in the log.
    assert "today_card" not in str(err.value)


def test_hermes_timeout_defaults_to_three_minutes_and_reads_the_env(monkeypatch):
    from radar.qa import today as qa_today

    monkeypatch.delenv("TODAY_QA_TIMEOUT_S", raising=False)
    assert HermesSubagent(binary="/usr/bin/hermes").timeout == 180
    monkeypatch.setenv("TODAY_QA_TIMEOUT_S", "240")
    assert HermesSubagent(binary="/usr/bin/hermes").timeout == 240
    for bad in ("soon", "0", "-5"):
        monkeypatch.setenv("TODAY_QA_TIMEOUT_S", bad)
        assert HermesSubagent(binary="/usr/bin/hermes").timeout == qa_today.HERMES_TIMEOUT_S
    assert HermesSubagent(binary="/usr/bin/hermes", timeout=7).timeout == 7


def test_hermes_subagent_heals_acls_before_and_after_the_run(monkeypatch):
    """Today QA runs Hermes as radar under the operator's home and rewrites
    files there. Healing only *before* the next run left the gateway reading a
    broken ~/.hermes in between; heal after every run too, even a failing one.
    """
    events: list[str] = []
    monkeypatch.setattr("radar.qa.publish._ensure_hermes_acl",
                        lambda: events.append("heal"))

    def runner(argv, **kw):
        events.append("run")

        class Completed:
            returncode = 0
            stdout = "VERDICT: PASS\nSUMMARY: fine.\n"
            stderr = ""

        return Completed()

    HermesSubagent(binary="/usr/bin/hermes", runner=runner).review(_card())
    assert events == ["heal", "run", "heal"]

    events.clear()

    def failing(argv, **kw):
        events.append("run")

        class Failed:
            returncode = 1
            stdout = ""
            stderr = "boom"

        return Failed()

    with pytest.raises(HermesUnavailable):
        HermesSubagent(binary="/usr/bin/hermes", runner=failing).review(_card())
    assert events[0] == "heal" and events[-1] == "heal"


def test_acl_refresh_only_runs_the_root_owned_copy(tmp_path, monkeypatch):
    """The checkout is radar-writable, so the repo copy of hermes-acl.sh is not
    something sudo may run as root — and on a dev machine there is nothing to
    heal. Only the installed, root-owned copy is ever executed."""
    import subprocess

    from radar.qa import publish

    ran: list[list[str]] = []
    monkeypatch.setattr(subprocess, "run", lambda argv, **kw: ran.append(list(argv)))
    # Testing path selection, not root behaviour or the heal throttle.
    monkeypatch.setattr(publish.os, "geteuid", lambda: 1000)
    monkeypatch.setattr(publish, "ACL_HEAL_INTERVAL_S", 0.0)
    monkeypatch.setattr(publish, "_acl_last_heal", 0.0)

    monkeypatch.setattr(publish, "TRUSTED_ACL_SCRIPT", tmp_path / "missing.sh")
    publish._ensure_hermes_acl()
    assert ran == []
    assert publish._acl_last_heal == 0.0  # a missing script is not a heal

    installed = tmp_path / "hermes-acl.sh"
    installed.write_text("#!/bin/sh\n")
    monkeypatch.setattr(publish, "TRUSTED_ACL_SCRIPT", installed)
    publish._ensure_hermes_acl()
    assert ran == [[str(installed)]]


def test_acl_refresh_is_skipped_when_running_as_root(tmp_path, monkeypatch):
    """Root can already read/write ~/.hermes; only the radar uid needs the heal."""
    import subprocess

    from radar.qa import publish

    ran: list[list[str]] = []
    monkeypatch.setattr(subprocess, "run", lambda argv, **kw: ran.append(list(argv)))
    monkeypatch.setattr(publish.os, "geteuid", lambda: 0)
    monkeypatch.setattr(publish, "_acl_last_heal", 0.0)
    installed = tmp_path / "hermes-acl.sh"
    installed.write_text("#!/bin/sh\n")
    monkeypatch.setattr(publish, "TRUSTED_ACL_SCRIPT", installed)

    publish._ensure_hermes_acl()
    assert ran == []


def test_hermes_subagent_missing_binary(monkeypatch):
    monkeypatch.setattr("radar.qa.today.shutil.which", lambda name: None)
    checker = HermesSubagent(binary=None, runner=lambda *a, **k: None)
    with pytest.raises(HermesUnavailable):
        checker.review(_card())


def test_subagent_prompt_is_the_skill_brief():
    text = subagent_prompt()
    assert "Today QA subagent" in text
    assert "VERDICT: REJECT" in text
    assert "already_backed" in text


def test_skill_maps_today_qa_to_the_cli():
    from pathlib import Path

    from radar.cli import cli
    from radar.notify.telegram import skill_commands

    argv = skill_commands("hermes/skills/founder-radar/SKILL.md")
    assert any(command and command[0] == "today-qa" for command in argv)
    assert ["today"] in argv
    assert ["search"] in argv
    assert "today-qa" in cli.commands
    assert "today" in cli.commands
    assert "search" in cli.commands
    assert "hydrate-ages" in cli.commands
    prompt = Path("hermes/skills/founder-radar/references/today-check.md")
    assert prompt.is_file()
    assert "WRONG" in prompt.read_text()


# ----------------------------------------------------- Today candidate set


def _watchlist_row(db, company, *, source_key, source_url, priority, fund="dsw"):
    from radar.store.db import now_iso
    from tests.factories import store_company

    cid = store_company(db, company)
    stamp = now_iso()
    db.execute(
        "INSERT INTO company_source(company_id, source_key, external_id, "
        "source_url, first_seen, last_seen) VALUES (?,?,?,?,?,?)",
        (cid, source_key, f"ext-{cid}", source_url, stamp, stamp),
    )
    db.execute(
        """INSERT INTO score
             (company_id, fund_key, vehicle_key, fund_fit_pct, coverage,
              discovery_edge, priority, tier, reject_reason, explanation,
              flags, config_hash, scorer_version, scored_at)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (cid, fund, None, 80.0, 0.8, 70.0, priority, "watchlist", None,
         "Queued for review.", None, "testhash", "1", stamp),
    )
    from tests.factories import approve_cards
    approve_cards(db, [cid])
    return cid


def test_today_qa_checks_registry_watchlist_with_a_share_issue(db, companies_house_on):
    from tests.factories import registry_company

    cid = _watchlist_row(
        db,
        registry_company(
            canonical_name="SH01 Startup Ltd",
            norm_key="sh01startupqa",
            age_months=6,
            has_share_issue=True,
        ),
        source_key="companies_house",
        source_url="https://find-and-update.company-information.service.gov.uk/company/15021885",
        priority=80,
    )
    cards = load_today_cards(db)
    assert cid in {card.company_id for card in cards}
    shown = {row["company_id"] for row in build_today(db.conn)["companies"]}
    assert cid in shown


def test_today_qa_skips_registry_shells_without_a_venture_signal(db, companies_house_on):
    from tests.factories import registry_company

    cid = _watchlist_row(
        db,
        registry_company(
            canonical_name="4DCONSTRUCTIONPLANNING LTD",
            norm_key="4dconstructionplanningqa",
            age_months=6,
        ),
        source_key="companies_house",
        source_url="https://find-and-update.company-information.service.gov.uk/company/15021884",
        priority=99,
    )
    cards = load_today_cards(db)
    assert cid not in {card.company_id for card in cards}


def test_today_qa_ignores_stale_config_hash(db, config):
    from radar.config.loader import save_snapshot

    ids = seed_companies(db, count=1, shortlist=1)
    save_snapshot(db, config, is_last_good=True)
    db.execute("UPDATE score SET config_hash = 'oldhash' WHERE company_id = ?",
               (ids[0],))
    assert load_today_cards(db, config) == []
    db.execute(
        "UPDATE score SET config_hash = ? WHERE company_id = ?",
        (config.hash(), ids[0]),
    )
    assert [card.company_id for card in load_today_cards(db, config)] == ids
