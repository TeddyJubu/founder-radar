"""THE interface. Telegram calls it, the sheet is rendered by it, humans use it.

Nothing is trapped inside the chat layer (07-interfaces §3).

Exit codes: 0 success · 1 partial (some sources failed) · 2 fatal.

Commands import their implementation lazily and inside the function body. That
keeps `founder-radar doctor` working while other phases are still being built,
and it keeps startup fast — a CLI that imports gspread and trafilatura up front
takes a second to print `--help`.
"""

from __future__ import annotations

import json as jsonlib
import os
import shutil
import sys
from pathlib import Path

import click

from radar import __version__
from radar.store.db import Db, default_db_path

EXIT_OK, EXIT_PARTIAL, EXIT_FATAL = 0, 1, 2

# The installed copies. The no-argument CLI load reads these so `doctor`
# matches the systemd unit. An explicit path must not: a caller who named a
# file is loading that file, and merging the installed hermes.env changes the
# count and leaks HERMES_BIN into the process.
_INSTALLED_ENV = Path("/opt/founder-radar/.env")
_INSTALLED_HERMES_ENV = Path("/opt/founder-radar/hermes.env")


class NotBuilt(click.ClickException):
    def __init__(self, what: str) -> None:
        super().__init__(f"{what} is not implemented yet")


def load_env_file(path: Path | None = None) -> int:
    """Read `.env` (and optional hermes.env) into the environment.

    Returns how many names it set. A real environment variable always wins.
    Systemd also loads these via EnvironmentFile=; this keeps `doctor` and
    manual CLI invocations seeing HERMES_BIN the same way the timer does.

    Pass a path to load that file only, plus a `hermes.env` sitting next to
    it. The installed files under `/opt/founder-radar` are the fallback for
    the no-argument call the CLI makes at startup, not for a named file.
    """
    def _is_file(file_path: Path) -> bool:
        try:
            return file_path.is_file()
        except PermissionError:
            return False

    def _load(file_path: Path) -> int:
        if not _is_file(file_path):
            return 0
        count = 0
        for line in file_path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            name, _, value = line.removeprefix("export ").partition("=")
            name, value = name.strip(), value.strip().strip('"').strip("'")
            if not name or not value or name in os.environ:
                continue
            os.environ[name] = value
            count += 1
        return count

    loaded = 0
    if path is not None:
        target = path if _is_file(path) else Path(path)
        loaded += _load(target)
        hermes_beside = target.parent / "hermes.env"
        installed_hermes = None
    else:
        hermes_beside = Path.cwd() / "hermes.env"
        installed_hermes = _INSTALLED_HERMES_ENV
        for candidate in (Path.cwd() / ".env", _INSTALLED_ENV):
            if _is_file(candidate):
                loaded += _load(candidate)
                break
    named = (os.environ.get("HERMES_ENV_FILE") or "").strip()
    hermes_candidates = [
        Path(named) if named else None,
        hermes_beside,
        installed_hermes,
    ]
    for candidate in hermes_candidates:
        if candidate is not None and _is_file(candidate):
            loaded += _load(candidate)
            break
    return loaded


def _db(ctx: click.Context) -> Db:
    db = Db(ctx.obj["db_path"])
    if not db.tables():
        db.migrate()
    return db


def _emit(data, as_json: bool) -> None:
    if as_json:
        click.echo(jsonlib.dumps(data, indent=2, default=str))
    elif isinstance(data, str):
        click.echo(data)
    else:
        click.echo(jsonlib.dumps(data, indent=2, default=str))


@click.group()
@click.option("--db", "db_path", default=None, help="SQLite path (default: $RADAR_DB)")
@click.option("--json", "as_json", is_flag=True, help="Machine-readable output")
@click.version_option(__version__, prog_name="founder-radar")
@click.pass_context
def cli(ctx: click.Context, db_path: str | None, as_json: bool) -> None:
    ctx.ensure_object(dict)
    ctx.obj["db_path"] = db_path or str(default_db_path())
    ctx.obj["json"] = as_json


# ------------------------------------------------------------------- the run


def _run_pipeline_from_cli(ctx, fund_key, source_key, since, dry_run, no_llm):
    from radar.extract.llm import build_llm
    from radar.pipeline import run_pipeline

    try:
        return run_pipeline(
            # `click.DateTime` hands back a datetime; the adapters compare it
            # against `published_at`, which is a date. Mixing the two raises.
            _db(ctx), fund_key=fund_key, source_key=source_key,
            since=since.date() if since else None,
            dry_run=dry_run, use_llm=not no_llm,
            # `--no-llm` is the explicit switch; otherwise the provider comes
            # from env (LLM_PROVIDER/LLM_API_KEY/LLM_MODEL/LLM_BASE_URL), and
            # no key at all means the documented heuristic-only mode.
            llm=None if no_llm else build_llm(),
        )
    except ValueError as exc:                 # unknown --fund, before any crawl
        raise click.BadParameter(str(exc), param_hint="--fund") from exc


@cli.command('verify-identities')
@click.option('--limit', type=click.IntRange(1, 20), default=20, show_default=True)
@click.option('--request-budget', type=click.IntRange(0, 100), default=60, show_default=True)
@click.option('--company', 'company_ids', multiple=True, help='Restrict to these existing company IDs')
@click.option('--collect-links', is_flag=True, help='Reread existing cited news articles for exact company links')
@click.option('--apply', is_flag=True, help='Persist verified identity/evidence; default previews in memory')
@click.pass_context
def verify_identities(ctx, limit, request_budget, company_ids, collect_links, apply):
    """Verify missing CRNs against named company sites and Companies House.

    Does not change verdicts, merge companies, rescore or publish.
    Preview makes bounded read-only HTTP requests but no live database writes.
    """
    import sqlite3
    from radar.config.defaults import default_config
    from radar.config.loader import load_last_good
    from radar.enrich import RequestBudget
    from radar.enrich.website_identity import collect_source_links, verify_missing_crns
    from radar.pipeline import _make_http
    from radar.selection import source_enabled
    from radar.sources.companies_house import api_key_from_env

    key = api_key_from_env()
    if not key:
        raise click.ClickException('no Companies House API key; no requests made')
    if apply:
        db = _db(ctx)
    else:
        db = Db(':memory:')
        source = sqlite3.connect(Path(ctx.obj['db_path']).resolve().as_uri() + '?mode=ro', uri=True)
        try:
            source.backup(db.conn)
        finally:
            source.close()
    http = _make_http()
    budget = RequestBudget(request_budget)
    try:
        cfg = load_last_good(db) or default_config()
        collected = collect_source_links(db, http, budget=budget, limit=limit, company_ids=company_ids) if collect_links else {}
        result = verify_missing_crns(
            db, http, api_key=key, budget=budget, limit=limit, company_ids=company_ids,
            attach_ch_source=source_enabled(cfg, "companies_house"),
        )
        _emit({'applied': apply, 'links': collected, 'verification': result,
               'budget_spent': budget.spent, 'budget_limit': budget.limit,
               'companies': [dict(r) for r in db.query('SELECT id,canonical_name,companies_house_no,incorporated_on,country_iso2 FROM company WHERE id IN (' + ','.join('?' for _ in company_ids) + ')', company_ids)] if company_ids else []}, ctx.obj['json'])
    finally:
        http.close()
        db.close()


@cli.command()
@click.option("--fund", "fund_key", default=None, help="Scope the run to one fund")
@click.option("--source", "source_key", default=None, help="Run one adapter in isolation")
@click.option("--since", type=click.DateTime(formats=["%Y-%m-%d"]), default=None,
              help="Only items published on or after YYYY-MM-DD")
@click.option("--dry-run", is_flag=True, help="Do everything, write nothing")
@click.option("--no-llm", is_flag=True, help="Heuristic extraction only. No AI calls.")
@click.pass_context
def run(ctx, fund_key, source_key, since, dry_run, no_llm):
    """The daily run: fetch → extract → resolve → enrich → score → render."""
    result = _run_pipeline_from_cli(ctx, fund_key, source_key, since, dry_run, no_llm)
    _emit(result.summary(), ctx.obj["json"])
    sys.exit(EXIT_FATAL if result.status == "failed" else
             EXIT_PARTIAL if result.status == "partial" else EXIT_OK)


@cli.command("search")
@click.option("--fund", "fund_key", default=None, help="Scope the run to one fund")
@click.option("--source", "source_key", default=None, help="Run one adapter in isolation")
@click.option("--since", type=click.DateTime(formats=["%Y-%m-%d"]), default=None,
              help="Only items published on or after YYYY-MM-DD")
@click.option("--dry-run", is_flag=True, help="Do everything, write nothing")
@click.option("--no-llm", is_flag=True, help="Heuristic extraction only. No AI calls.")
@click.option("--send", "send_ping", is_flag=True,
              help="Also push the dashboard ping to Telegram when the scan finishes")
@click.option("--background", is_flag=True,
              help="Start the scan and print the dashboard ping immediately")
@click.pass_context
def search(ctx, fund_key, source_key, since, dry_run, no_llm, send_ping, background):
    """Telegram-facing scan: run the pipeline, then print the dashboard ping.

    stdout is the Today URL + counts, never a company list. Hermes "search now"
    / "start" / `/run` must call this so the dashboard is the product, not chat.
    """
    from radar.notify.telegram_intercept import kickoff_search, mark_search_done
    from radar.render.digest import render_today_ping

    if background:
        since_s = since.date().isoformat() if since else None
        _started, text = kickoff_search(
            fund_key=fund_key, source_key=source_key, since=since_s,
            dry_run=dry_run, no_llm=no_llm,
        )
        click.echo(text)
        return

    db = _db(ctx)
    try:
        result = _run_pipeline_from_cli(ctx, fund_key, source_key, since, dry_run, no_llm)
        if result.status == "failed":
            click.echo(f"search failed: {result.error}", err=True)
            sys.exit(EXIT_FATAL)
        if fund_key and not dry_run:
            # Check this fund's finds now; in the global queue they could sit
            # below the QA limit and stay hidden from Today.
            from radar.qa.today import run_today_qa
            from radar.render.digest import render_fund_scan_ping

            qa = run_today_qa(db, None, use_hermes=not no_llm, fund_key=fund_key)
            for line in qa.warnings:
                click.echo(line, err=True)
            ping = render_fund_scan_ping(db, fund_key)
        else:
            ping = render_today_ping(db)
        if send_ping:
            from radar.notify.telegram import send_message

            send_message(ping)
        if ctx.obj["json"]:
            _emit({"run": result.summary(), "ping": ping}, True)
        else:
            click.echo(ping)
        sys.exit(EXIT_FATAL if result.status == "failed" else
             EXIT_PARTIAL if result.status == "partial" else EXIT_OK)
    finally:
        mark_search_done()


@cli.command("hydrate-ages")
@click.option("--limit", type=int, default=None,
              help="Max Companies House profile requests this call")
@click.pass_context
def hydrate_ages(ctx, limit):
    """Fill incorporated_on from Companies House for companies that already have a CRN.

    Does not crawl sources. Follow with `rescore --all` so Today can use the dates.
    """
    from radar.config.loader import load_runtime_config
    from radar.enrich import RequestBudget, hydrate_missing_ages, missing_age_queue
    from radar.enrich.ch_officers import CH_API_BASE
    from radar.pipeline import _make_http
    from radar.sources.companies_house import api_key_from_env

    db = _db(ctx)
    cfg, _, _ = load_runtime_config(db)
    key = api_key_from_env()
    if not key:
        click.echo("no Companies House API key", err=True)
        sys.exit(EXIT_FATAL)
    default_limit = int(getattr(cfg.settings, "max_enrichment_requests_per_run", 500) or 500)
    budget = RequestBudget(limit if limit is not None else default_limit)
    result = hydrate_missing_ages(
        db, _make_http(), api_key=key, budget=budget, base_url=CH_API_BASE,
    )
    _emit(
        {
            "ages_hydrated": result.ages_hydrated,
            "budget_spent": budget.spent,
            "budget_limit": budget.limit,
            "still_missing": len(missing_age_queue(db)),
        },
        ctx.obj["json"],
    )


@cli.command()
@click.option("--days", default=90, help="Companies House first-run sweep window")
@click.pass_context
def backfill(ctx, days):
    """First-run Companies House sweep."""
    from radar.pipeline import run_backfill

    _emit(run_backfill(_db(ctx), days=days), ctx.obj["json"])


@cli.command()
@click.option("--all", "all_", is_flag=True, help="Re-score every company, not just today's")
@click.pass_context
def rescore(ctx, all_):
    """Recompute scores after a weights change. No network, no AI."""
    from radar.pipeline import run_rescore

    _emit(run_rescore(_db(ctx), all_companies=all_), ctx.obj["json"])


# --------------------------------------------------------------------- views


@cli.command()
@click.option("--alert-if-stale", "stale_after", default=None, metavar="DURATION",
              help="Send one Telegram alert if no successful run finished within "
                   "DURATION (e.g. 26h). FR-9.3.")
@click.pass_context
def status(ctx, stale_after):
    """Last run and source health.

    With `--alert-if-stale` this is also the heartbeat the systemd timer runs
    (FR-9.3, 08-deployment §4). The check itself lives in
    `radar.notify.heartbeat` — one implementation, two entry points — so the
    threshold, the three alert conditions and the single Telegram message are
    identical however it is invoked. Exit 1 means an alert fired, which is
    information rather than a broken unit.
    """
    from radar.render.digest import render_status

    conn = _db(ctx)
    report = render_status(conn)

    if stale_after is None:
        _emit(report, ctx.obj["json"])
        return

    from radar.notify.heartbeat import check, parse_duration

    try:
        threshold = parse_duration(stale_after)
    except ValueError as exc:
        raise click.BadParameter(str(exc), param_hint="--alert-if-stale") from exc

    result = check(conn, stale_after=threshold)
    if ctx.obj["json"]:
        _emit({"status": report, "stale": result.stale, "alerts": result.alerts,
               "still_open": result.suppressed or [], "alert_sent": result.sent}, True)
    else:
        _emit(report, False)
        for line in result.lines():
            click.echo(line)
    sys.exit(EXIT_PARTIAL if result.alerts else EXIT_OK)


@cli.command()
@click.argument("name")
@click.pass_context
def show(ctx, name):
    """Full record, signals and score breakdown for one company."""
    from radar.render.digest import render_show

    _emit(render_show(_db(ctx), name), ctx.obj["json"])


@cli.command()
@click.argument("fund_key")
@click.option("--top", default=10)
@click.pass_context
def fund(ctx, fund_key, top):
    """Top current matches for one fund."""
    from radar.render.digest import render_fund

    _emit(render_fund(_db(ctx), fund_key, top=top), ctx.obj["json"])


@cli.command("decide")
@click.argument("name")
@click.option(
    "--verdict",
    type=click.Choice(["worth contacting", "not for me", "unsure"],
                      case_sensitive=False),
    required=True,
    help="Lasting decision — same values as the Today web UI",
)
@click.pass_context
def decide(ctx, name, verdict):
    """Record a lasting verdict so Today / Kept / the Sheet stay in sync.

    Telegram and Hermes must call this (not just reply in chat) when Aryan
    rejects or keeps a company — otherwise the dashboard never sees it.
    """
    from radar.render.sheet import mirror_verdict
    from radar.verdict import record_verdict, resolve_company_id

    db = _db(ctx)
    company_id, candidates = resolve_company_id(db, name)
    if company_id is None:
        if candidates:
            listed = "\n".join(f"  · {c}" for c in candidates)
            msg = (f'{len(candidates)} companies match "{name}":\n{listed}\n\n'
                   "Ask again with a full name.")
        else:
            msg = f'No company matching "{name}".'
        _emit(msg, ctx.obj["json"])
        sys.exit(EXIT_PARTIAL)

    kept = record_verdict(db, company_id, verdict)
    sheet_sync = "not_configured"
    try:
        sheet_sync = str(mirror_verdict(company_id, verdict)["status"])
    except Exception as exc:  # noqa: BLE001 — mirror must not fail the decide
        sheet_sync = f"failed:{exc.__class__.__name__}"

    row = db.one("SELECT canonical_name FROM company WHERE id = ?", (company_id,))
    label = row["canonical_name"] if row else name
    msg = (f"✓ {label} → {verdict}\n"
           f"  Kept total: {kept} · sheet: {sheet_sync}")
    _emit(msg, ctx.obj["json"])


@cli.command()
@click.option("--today", "period", flag_value="today", default=True)
@click.option("--week", "period", flag_value="week")
@click.option("--date", "on_date", default=None)
@click.option("--send", is_flag=True, help="Push to Telegram as well as printing")
@click.option("--force", is_flag=True,
              help="Send even if the publish gate would BLOCK "
                   "(also requires RADAR_ALLOW_FORCE_PUBLISH=1)")
@click.option("--no-hermes", is_flag=True, help="Skip Hermes publish-check subagent")
@click.option("--no-heal", is_flag=True, help="Do not auto-rescore on hash drift")
@click.pass_context
def digest(ctx, period, on_date, send, force, no_hermes, no_heal):
    """The Telegram digest, printed (and optionally sent).

    `--send` runs the publish gate first (hash drift, poison, Hermes) and
    auto-heals by default. Prefer `founder-radar publish --send` (gate +
    Today QA + send). `--force` bypasses the gate only when
    `RADAR_ALLOW_FORCE_PUBLISH=1` is also set — last resort.
    """
    from radar.render.digest import render_digest

    db = _db(ctx)
    if send and force:
        allow = (os.environ.get("RADAR_ALLOW_FORCE_PUBLISH") or "").strip().lower()
        if allow not in ("1", "true", "yes"):
            click.echo(
                "digest --send --force refused: set RADAR_ALLOW_FORCE_PUBLISH=1 "
                "(ops escape hatch; not set in systemd)",
                err=True,
            )
            sys.exit(EXIT_FATAL)
        click.echo(
            "⚠️  digest --send --force: publish gate bypassed "
            "(RADAR_ALLOW_FORCE_PUBLISH=1)",
            err=True,
        )
    elif send:
        from radar.qa.publish import format_publish_report, pre_publish_check

        report = pre_publish_check(db, use_hermes=not no_hermes, heal=not no_heal)
        click.echo(format_publish_report(report))
        if not report.ok:
            click.echo("digest --send refused: publish gate BLOCK", err=True)
            sys.exit(EXIT_FATAL)

    text = render_digest(db, period=period, on_date=on_date)
    if send:
        from radar.notify.telegram import send_message

        send_message(text)
    _emit(text, ctx.obj["json"])


@cli.command("publish-check")
@click.option("--no-hermes", is_flag=True, help="Deterministic checks only")
@click.option("--no-heal", is_flag=True, help="Do not auto-rescore / repair")
@click.pass_context
def publish_check(ctx, no_hermes, no_heal):
    """Hermes + deterministic gate: is it safe to publish to Aryan?

    Exit 0 = PASS, exit 2 = BLOCK. Auto-heals config_hash drift when it can.
    """
    from radar.qa.publish import format_publish_report, pre_publish_check

    report = pre_publish_check(
        _db(ctx), use_hermes=not no_hermes, heal=not no_heal,
    )
    if ctx.obj["json"]:
        _emit(report.as_dict(), True)
    else:
        click.echo(format_publish_report(report))
    sys.exit(EXIT_OK if report.ok else EXIT_FATAL)


@cli.command("publish")
@click.option("--send", is_flag=True, help="Push a dashboard ping to Telegram on PASS")
@click.option("--no-hermes", is_flag=True, help="Skip Hermes subagents")
@click.option("--no-heal", is_flag=True, help="Do not auto-rescore / repair")
@click.option("--skip-today-qa", is_flag=True, help="Skip per-card Today QA")
@click.pass_context
def publish(ctx, send, no_hermes, no_heal, skip_today_qa):
    """Agent-native publish: gate → Today QA → dashboard ping (optional --send).

    This is the only path systemd and Hermes should use to message Aryan.
    Telegram gets a short Today URL, not company cards.
    """
    from radar.config.loader import load_runtime_config
    from radar.qa.publish import format_publish_report, pre_publish_check
    from radar.render.digest import render_today_ping

    db = _db(ctx)
    report = pre_publish_check(db, use_hermes=not no_hermes, heal=not no_heal)
    click.echo(format_publish_report(report))
    if not report.ok:
        click.echo("publish refused: gate BLOCK", err=True)
        _send_delayed_notice(send)
        sys.exit(EXIT_FATAL)

    # Unchecked cards are withheld from Today, the Sheet and the ping's counts
    # (H-03), so the ping is still safe to send: it says how many are held
    # back. Refusing outright left Aryan with no morning message at all on
    # any day one Hermes check timed out (13 and 15 Oct 2026). Exit 1 marks
    # the run partial; systemd counts that as success.
    partial = False
    if not skip_today_qa:
        from radar.qa.today import run_today_qa

        cfg, gateway, warnings = load_runtime_config(db)
        before_qa = db.conn.total_changes
        qa = run_today_qa(db, cfg, use_hermes=not no_hermes)
        click.echo(
            f"today QA: {qa.cards} cards · {qa.checked} checked, {qa.passed} pass, "
            f"{qa.rejected} rejected, {qa.cached} cached"
            + f" · {_qa_label(qa)}"
        )
        for line in [*warnings, *qa.warnings]:
            click.echo(line)
        if gateway is not None and db.conn.total_changes != before_qa:
            from radar.render.sheet import sync_sheet
            try:
                sync_sheet(db, gateway=gateway)
            except Exception as exc:
                click.echo(f"sheet sync warning: {type(exc).__name__}: {exc}", err=True)
        if qa.incomplete or qa.aborted:
            partial = True
            click.echo("publish partial: cards without a completed check stay "
                       "withheld; the ping counts only checked cards", err=True)

    report2 = pre_publish_check(db, use_hermes=False, heal=not no_heal)
    if not report2.ok:
        click.echo(format_publish_report(report2))
        click.echo("publish refused after Today QA: gate BLOCK", err=True)
        _send_delayed_notice(send)
        sys.exit(EXIT_FATAL)

    ping = render_today_ping(db)
    if send:
        from radar.notify.telegram import send_message

        send_message(ping)
        click.echo("dashboard ping sent")
    _emit(ping, ctx.obj["json"])
    if partial:
        sys.exit(EXIT_PARTIAL)


def _send_delayed_notice(send: bool) -> None:
    """A blocked morning still tells Aryan something; the alert tells the operator why."""
    if not send:
        return
    from radar.notify.telegram import send_message
    from radar.render.digest import review_url

    url = review_url()
    send_message(
        "📡 UK Founder Radar\n\nToday's list is delayed: a morning check found a "
        "problem and it has been flagged for fixing. The dashboard still shows "
        "every company that has been checked."
        + (f"\n{url}" if url else "")
    )
    click.echo("delay notice sent")


@cli.command("today")
@click.pass_context
def today(ctx):
    """Dashboard ping: counts + Today URL. No company list.

    Telegram /today and Hermes "what's new" must call this, not digest --today.
    """
    from radar.render.digest import render_today_ping

    _emit(render_today_ping(_db(ctx)), ctx.obj["json"])


@cli.command("refresh-source-evidence")
@click.option("--company-id", multiple=True, help="Existing company ID; repeat to target specific cards")
@click.option("--apply", is_flag=True, help="Store exactly matched row receipts; default is preview only")
@click.pass_context
def refresh_source_evidence(ctx, company_id, apply):
    """Read the current official Innovate UK workbook once for selected cards.

    Preview does not write. Apply adds source evidence observations only;
    company facts, scores and review decisions stay unchanged. New evidence
    invalidates an old card approval, so run today-qa before publishing.
    """
    from radar.fetch.http import HttpClient
    from radar.qa.evidence import refresh_innovate_receipts
    from radar.qa.today import load_today_cards

    if apply:
        db = _db(ctx)
    else:
        import sqlite3
        db = Db(':memory:')
        source = sqlite3.connect(Path(ctx.obj['db_path']).resolve().as_uri() + '?mode=ro', uri=True)
        try:
            source.backup(db.conn)
        finally:
            source.close()
    ids = list(company_id) or [c.company_id for c in load_today_cards(db, limit=500)
                              if c.source_key == "innovate_uk"]
    if not apply:
        db.conn.execute("PRAGMA query_only = ON")
    try:
        with HttpClient(timeout=30, max_retries=1) as http:
            result = refresh_innovate_receipts(db, http, ids, apply=apply)
        _emit(result, ctx.obj["json"])
    finally:
        db.close()


def _qa_label(report):
    if report.aborted or report.incomplete or report.skipped:
        return "incomplete"
    if report.rules_only:
        return "rules-only"
    if report.model_used:
        return "/".join(report.review_providers) or report.checker_name or "model"
    if report.hermes_used:
        return "hermes"
    return "no model review"


@cli.command("today-qa")
@click.option("--no-hermes", is_flag=True,
              help="Rules only — skip the Hermes subagent")
@click.option("--limit", type=click.IntRange(1, 500), default=24, show_default=True,
              help="Maximum new company checks; completed approvals do not use these slots")
@click.option("--fund", "fund_key", default=None,
              help="Only that fund's matches (what a fund focus or scan needs first)")
@click.pass_context
def today_qa(ctx, no_hermes, limit, fund_key):
    """Re-run the Hermes Today QA subagent on Today's list.

    Veto only: a reject hides the card from Today. Scores are not rewritten.
    """
    from radar.config.loader import load_runtime_config
    from radar.qa.today import run_today_qa

    db = _db(ctx)
    cfg, _, warnings = load_runtime_config(db)
    report = run_today_qa(db, cfg, use_hermes=not no_hermes, limit=limit,
                          fund_key=fund_key)
    payload = {
        "checked": report.checked,
        "passed": report.passed,
        "rejected": report.rejected,
        "cached": report.cached,
        "skipped": report.skipped,
        "cards": report.cards,
        "hermes_used": report.hermes_used,
        "model_used": report.model_used,
        "checker_name": report.checker_name,
        "review_providers": report.review_providers,
        "rules_only": report.rules_only,
        "incomplete": report.incomplete,
        "uncovered": report.uncovered,
        "aborted": report.aborted,
        "warnings": [*warnings, *report.warnings],
    }
    if ctx.obj["json"]:
        _emit(payload, True)
        return
    click.echo(
        f"today QA: {report.cards} cards · {report.checked} checked, "
        f"{report.passed} pass, {report.rejected} rejected, "
        f"{report.cached} cached"
        + f" · {_qa_label(report)}"
    )
    for line in payload["warnings"]:
        click.echo(line)


@cli.command("focus")
@click.argument("fund", required=False)
@click.option("--days", type=int, default=7, show_default=True, help="How long the focus lasts")
@click.option("--clear", "clear", is_flag=True, help="End the focus (the weekly rotation applies again)")
@click.option("--note", default=None, help="Why (kept in the change log)")
@click.pass_context
def focus_cmd(ctx, fund, days, clear, note):
    """Focus Today, the ping and the Sheet on one fund for N days.

    `founder-radar focus outward --days 7` · `founder-radar focus --clear` ·
    `founder-radar focus` shows the current focus. Scores are not changed.
    """
    from radar import focus as focus_mod
    from radar.render.digest import _fund_today, review_url

    db = _db(ctx)
    try:
        if clear:
            focus_mod.clear_focus(db, note=note)
        elif fund:
            focus_mod.set_focus(db, fund, days, note=note)
    except focus_mod.FocusInvalid as exc:
        raise click.ClickException(str(exc)) from None
    current = focus_mod.active(db)
    if ctx.obj["json"]:
        _emit({"focus": current.as_dict() if current else None,
               "rotation": focus_mod.rotation(db)}, True)
        return
    if current is None:
        click.echo("🎯 No focus — Today shows every fund."
                   + (" Focus cleared." if clear else ""))
        return
    shown, held = _fund_today(db, current.fund)
    lines = [f"🎯 Focus: {current.describe()}",
             f"Today shows only {current.name} matches: {len(shown)} right now"
             + (f" ({held} more awaiting their check)" if held else "") + "."]
    if not shown:
        lines.append("Zero is a fine answer — new matches appear as the morning scans find them.")
    url = review_url()
    if url:
        lines += ["", url]
    click.echo("\n".join(lines))


@cli.command("rotation")
@click.argument("plan", required=False, nargs=-1)
@click.option("--clear", "clear", is_flag=True, help="No rotation: every fund, every day")
@click.option("--note", default=None, help="Why (kept in the change log)")
@click.pass_context
def rotation_cmd(ctx, plan, clear, note):
    """The weekly fund rotation, e.g. `rotation mon=outward tue=outward wed=dsw`.

    Days not named show every fund. An explicit `focus` wins while it runs.
    With no arguments, prints the current plan.
    """
    from radar import focus as focus_mod

    db = _db(ctx)
    try:
        if clear:
            focus_mod.set_rotation(db, {}, note=note)
        elif plan:
            focus_mod.set_rotation(db, focus_mod.parse_rotation(" ".join(plan)), note=note)
    except focus_mod.FocusInvalid as exc:
        raise click.ClickException(str(exc)) from None
    current = focus_mod.rotation(db)
    if ctx.obj["json"]:
        _emit({"rotation": current}, True)
        return
    click.echo("🗓 Weekly rotation: " + focus_mod.describe_rotation(current))
    today = focus_mod.active(db)
    click.echo(f"Today: {today.describe()}" if today else "Today: every fund")


@cli.command("why-today")
@click.pass_context
def why_today(ctx):
    """Explain an empty or thin Today list (funnel + Fund Criteria health).

    Paste this into Telegram when the client asks why there is nothing to
    review. Counts only — no company names.
    """
    from radar.render.today_diagnose import (
        diagnose_today,
        format_today_diagnosis,
    )

    report = diagnose_today(_db(ctx))
    if ctx.obj["json"]:
        _emit(report, True)
        return
    click.echo(format_today_diagnosis(report))
    if report.get("poisoned_fund_criteria") or (
        report.get("scored_for_active_hash") == 0
        and (report.get("scores_on_other_hashes") or 0) > 0
    ):
        sys.exit(EXIT_PARTIAL)


# ---------------------------------------------------------------- the sheet


@cli.command("sync-sheet")
@click.pass_context
def sync_sheet(ctx):
    """Re-render the Google Sheet without fetching anything."""
    from radar.render.sheet import sync_sheet as _sync

    _emit(_sync(_db(ctx)), ctx.obj["json"])


@cli.command("repair-fund-criteria")
@click.option(
    "--force-sheet", is_flag=True,
    help="Overwrite the Fund Criteria tab even when last-good looks healthy",
)
@click.pass_context
def repair_fund_criteria(ctx, force_sheet):
    """Reseed Fund Criteria from code defaults and refresh last-good.

    Use after a column-shifted sheet wrote vehicle_key='yes' into scores.
    Without --force-sheet, the Google tab is only rewritten when the loaded
    config is poisoned (or last-good was healed from defaults).
    """
    from radar.config.defaults import default_config
    from radar.config.loader import (
        funds_are_poisoned,
        load_last_good,
        load_runtime_config,
        save_snapshot,
    )
    from radar.render.sheet import (
        FUND_CRITERIA,
        ValueRange,
        a1,
        col_letter,
        fund_criteria_seed_grid,
        open_gateway,
    )

    db = _db(ctx)
    warn_list: list[str] = []
    cfg, _gateway, warnings = load_runtime_config(db)
    warn_list.extend(warnings)
    poisoned = funds_are_poisoned(cfg.funds)
    last = load_last_good(db)
    last_poisoned = last is not None and funds_are_poisoned(last.funds)

    needs_repair = poisoned or last_poisoned or force_sheet
    if needs_repair:
        cfg = default_config()
        save_snapshot(db, cfg, is_last_good=True)

    sheet_written = False
    if needs_repair:
        try:
            gw = open_gateway()
        except Exception as exc:  # noqa: BLE001 — sheet is optional for DB heal
            warn_list.append(f"sheet not rewritten: {exc}")
        else:
            grid = fund_criteria_seed_grid(cfg)
            # Blank the used range first so leftover shifted columns disappear,
            # then write the canonical seed.
            blank = [[""] * 17 for _ in range(200)]
            gw.batch_set(
                [ValueRange(a1(FUND_CRITERIA, "A", 1, "Q", 200), blank)],
                value_input_option="USER_ENTERED",
            )
            width = col_letter(max(len(r) for r in grid) - 1)
            gw.batch_set(
                [ValueRange(a1(FUND_CRITERIA, "A", 1, width, len(grid)), grid)],
                value_input_option="USER_ENTERED",
            )
            sheet_written = True

    payload = {
        "repaired": needs_repair,
        "sheet_written": sheet_written,
        "funds": [f.name for f in cfg.funds],
        "vehicle_keys": [
            v.vehicle_key for f in cfg.funds for v in f.vehicles
        ],
        "warnings": warn_list,
    }
    _emit(payload, ctx.obj["json"])
    if not payload["repaired"]:
        click.echo("Fund Criteria already healthy — pass --force-sheet to reseed")

# -------------------------------------------------------------------- upkeep


@cli.command()
@click.option("--list", "list_", is_flag=True, help="Every source with its robots verdict")
@click.option("--test", "test_key", default=None, help="Run one adapter against the live site")
@click.option("--sniff", "sniff_url", default=None, help="Find a CMS JSON endpoint on a site")
@click.option("--accept-layout", "accept_key", default=None,
              help="After checking a 'layout changed' source by hand: forget its stored "
                   "structure so the next run learns the current one")
@click.pass_context
def sources(ctx, list_, test_key, sniff_url, accept_key):
    """Inspect, test and discover sources."""
    from radar.sources import cli_sources

    db = _db(ctx)
    extra = {}
    if test_key and test_key.startswith("feed_"):
        # Feed sources exist only in the config (the Sources tab), not the registry.
        from radar.admin.settings import current_config

        extra["config"], _ = current_config(db)
    _emit(cli_sources(db, list_=list_, test_key=test_key, sniff_url=sniff_url,
                      accept_layout=accept_key, **extra),
          ctx.obj["json"])


@cli.command()
@click.pass_context
def tune(ctx):
    """Threshold sweep against Aryan's own verdicts."""
    from radar.score.tune import sweep

    _emit(sweep(_db(ctx)), ctx.obj["json"])


@cli.command()
@click.pass_context
def review(ctx):
    """Work the fuzzy-match review queue."""
    from radar.resolve.review import review_queue

    _emit(review_queue(_db(ctx)), ctx.obj["json"])


@cli.command()
@click.argument("name")
@click.pass_context
def forget(ctx, name):
    """GDPR erasure: delete the person and suppress re-ingestion."""
    from radar.privacy import forget_person

    _emit(forget_person(_db(ctx), name), ctx.obj["json"])


# ------------------------------------------------------------------ database


@cli.group()
def db():
    """Database maintenance."""


@db.command("migrate")
@click.pass_context
def db_migrate(ctx):
    """Create or update every table."""
    conn = Db(ctx.obj["db_path"])
    conn.migrate()
    click.echo(f"migrated {ctx.obj['db_path']} — {len(conn.tables())} tables")


@db.command("backup")
@click.option("--to", "dest", default=None)
@click.option("--retain-days", default=14, show_default=True,
              help="Delete older snapshots once this one has succeeded. 0 keeps everything.")
@click.pass_context
def db_backup(ctx, dest, retain_days):
    """Snapshot the database with SQLite's own backup API, then prune.

    FR-9.4 is "backed up daily, with 14 days retained" — both halves. The
    retention window matches `deploy/backup.sh` and is applied the same way, by
    modification time and only over our own `radar-*.db` filenames, and only
    *after* the new snapshot is safely on disk: never delete history to make
    room for nothing.
    """
    import sqlite3
    import time
    from datetime import date

    src = Path(ctx.obj["db_path"])
    dest_path = Path(dest) if dest else src.parent / "backups" / f"radar-{date.today()}.db"
    dest_path.parent.mkdir(parents=True, exist_ok=True)

    conn = Db(src)
    out = sqlite3.connect(dest_path)
    try:
        conn.conn.backup(out)
    finally:
        out.close()
        conn.close()

    pruned = 0
    if retain_days > 0:
        cutoff = time.time() - retain_days * 86_400
        for old in dest_path.parent.glob("radar-*.db"):
            if old != dest_path and old.is_file() and old.stat().st_mtime < cutoff:
                old.unlink()
                pruned += 1
    click.echo(f"backed up to {dest_path}"
               + (f" ({pruned} older than {retain_days}d pruned)" if pruned else ""))


@db.command("restore")
@click.argument("src")
@click.pass_context
def db_restore(ctx, src):
    """Replace the live database with a backup.

    The backup is verified (PRAGMA integrity_check) before anything is replaced,
    and the restore is refused while another process is writing to the live
    database — stop the daily run and the web service first.
    """
    from radar.store.db import RestoreError, restore_database

    try:
        restore_database(src, ctx.obj["db_path"])
    except RestoreError as exc:
        raise click.ClickException(str(exc)) from exc
    click.echo(f"restored {ctx.obj['db_path']} from {src}")


# -------------------------------------------------------------------- doctor

REQUIRED_ENV = ("COMPANIES_HOUSE_API_KEY",)
OPTIONAL_ENV = ("LLM_API_KEY", "TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID",
                "GOOGLE_SA_JSON", "SHEET_ID", "RADAR_USER_AGENT")


@cli.command()
@click.pass_context
def doctor(ctx):
    """Run this first when anything looks wrong.

    Checks keys, database, disk and sheet access, and prints a pass/fail table.
    Never raises — a diagnostic that crashes is useless.
    """
    checks: list[tuple[str, bool, str]] = []

    for name in REQUIRED_ENV:
        checks.append((f"env {name}", bool(os.environ.get(name)), "required"))
    for name in OPTIONAL_ENV:
        present = bool(os.environ.get(name))
        # Bot token without chat id is a misconfiguration: the morning
        # digest prints locally and the client sees "no result".
        if name == "TELEGRAM_CHAT_ID" and os.environ.get("TELEGRAM_BOT_TOKEN"):
            checks.append((
                f"env {name}", present,
                "required when TELEGRAM_BOT_TOKEN is set — else digest never arrives",
            ))
        else:
            checks.append((f"env {name}", present, "optional — degraded if missing"))

    db_path = Path(ctx.obj["db_path"])
    conn: Db | None = None
    try:
        conn = Db(db_path)
        tables = conn.tables()
        checks.append(("database", bool(tables), f"{len(tables)} tables at {db_path}"))
        version = conn.get_meta("schema_version", "?")
        checks.append(("schema version", version is not None, str(version)))
    except Exception as exc:                    # noqa: BLE001 - diagnostics must not crash
        checks.append(("database", False, str(exc)))

    if conn is not None:
        try:
            from radar.render.today_diagnose import diagnose_today

            report = diagnose_today(conn)
            poisoned = not report["poisoned_fund_criteria"]
            checks.append((
                "Fund Criteria last-good",
                poisoned,
                (
                    "ok"
                    if poisoned
                    else "POISONED vehicle_key — repair-fund-criteria then rescore --all"
                ),
            ))
            hash_ok = not (
                report["scored_for_active_hash"] == 0
                and report["scores_on_other_hashes"] > 0
            )
            checks.append((
                "Today score generation",
                hash_ok,
                (
                    f"shortlist {report['tiers']['shortlist']} · "
                    f"watchlist {report['tiers']['watchlist']}"
                    if hash_ok
                    else "active config_hash has 0 scores — run rescore --all"
                ),
            ))
        except Exception as exc:  # noqa: BLE001 — doctor must not crash
            checks.append(("Today diagnosis", False, str(exc)))

    # Doctor checks the agent binaries the *selected* providers need, not a
    # fixed set: once the runtime marker (or env default) puts Codex in charge
    # of extraction and QA, an install without Hermes is a valid state.
    from radar.agents.providers import selected_provider

    agent_providers: dict[str, str] = {}
    try:
        agent_providers = {kind: selected_provider(kind)
                           for kind in ("extraction", "qa")}
        checks.append((
            "agent provider selection", True,
            f"extraction={agent_providers['extraction']} qa={agent_providers['qa']}",
        ))
    except Exception as exc:  # noqa: BLE001 — doctor must not crash
        checks.append(("agent provider selection", False, str(exc)))

    if "codex" in agent_providers.values():
        from radar.agents.codex import resolve_codex_binary

        codex = resolve_codex_binary()
        checks.append((
            "codex binary", bool(codex),
            codex or "required — provider selection is codex; set CODEX_BIN or "
                     "install the founder-radar-codex wrapper",
        ))

    if agent_providers.get("qa", "hermes") != "codex":
        from radar.qa.today import resolve_hermes_binary

        hermes = resolve_hermes_binary()
        checks.append((
            "hermes binary", bool(hermes),
            hermes or "required for Today QA / publish — set HERMES_BIN in hermes.env",
        ))
    else:
        checks.append((
            "hermes binary", True,
            "not required — codex owns Today QA (kept for rollback only)",
        ))

    from radar.fetch.http import user_agent, user_agent_is_placeholder

    placeholder_ua = user_agent_is_placeholder()
    checks.append((
        "crawler User-Agent", not placeholder_ua,
        "placeholder contact (example.com) — set RADAR_USER_AGENT to a real URL and "
        "address so a blocking site can reach someone"
        if placeholder_ua else user_agent(),
    ))

    try:
        usage = shutil.disk_usage(db_path.parent if db_path.parent.exists() else Path("."))
        free_mb = usage.free // (1024 * 1024)
        checks.append(("disk space", free_mb > 500, f"{free_mb} MB free"))
    except OSError as exc:
        checks.append(("disk space", False, str(exc)))

    sa = os.environ.get("GOOGLE_SA_JSON")
    if sa:
        checks.append(("google service account", Path(sa).is_file(), sa))

    if ctx.obj["json"]:
        _emit([{"check": c, "ok": ok, "detail": d} for c, ok, d in checks], True)
    else:
        width = max(len(c) for c, _, _ in checks)
        for name, ok, detail in checks:
            click.echo(f"{'✅' if ok else '❌'}  {name.ljust(width)}  {detail}")

    required_ok = all(
        ok for name, ok, detail in checks
        if detail == "required"
        or detail.startswith("required when")
    )
    # Poisoned Fund Criteria is also fatal for a useful Today list.
    fund_ok = all(
        ok for name, ok, _ in checks if name == "Fund Criteria last-good"
    )
    sys.exit(EXIT_OK if required_ok and fund_ok else EXIT_PARTIAL)


# ------------------------------------------------------------------- admin


_TODAY_QA_NOTE = ("Today cards need the Hermes check again: "
                  "run `founder-radar today-qa`.")


@cli.group()
def admin():
    """Control room: flow, settings and prompts — the same actions as /admin."""


@admin.group("settings")
def admin_settings():
    """Read and change the Settings tab."""


@admin.group("sources")
def admin_sources():
    """Switch sources on or off."""


@admin.group("prompts")
def admin_prompts():
    """View, edit and reset the AI prompts."""


def _admin_report_applied(applied, as_json: bool) -> None:
    if as_json:
        _emit(applied.as_dict(), True)
        return
    if not applied.applied:
        click.echo("nothing changed — already set that way")
    for key, new in applied.applied.items():
        click.echo(f"applied  {key} = {new}")
    click.echo(f"sheet    {applied.sheet_sync}")
    if applied.rescore:
        click.echo(f"rescore  scored {applied.rescore.get('scored', '?')}, "
                   f"shortlisted {applied.rescore.get('shortlisted', '?')} "
                   f"(config {applied.config_hash})")
    if applied.today_qa_needed:
        click.echo(_TODAY_QA_NOTE)


@admin.command("flow")
@click.pass_context
def admin_flow(ctx):
    """Each stage of the daily run, with what the latest run did."""
    from radar.admin.flow import build_flow

    data = build_flow(_db(ctx).conn)
    if ctx.obj["json"]:
        _emit(data, True)
        return
    for stage in data["stages"]:
        stats = ", ".join(f"{s['label']}: {s['value']}" for s in stage["stats"])
        click.echo(f"{stage['num']} {stage['name']} — {stats}")
    if data["runs"]:
        latest = data["runs"][0]
        click.echo(f"latest run #{latest['id']}: {latest['status']} "
                   f"(started {latest['started_at']})")
    else:
        click.echo("latest run: none yet")


@admin_settings.command("show")
@click.pass_context
def admin_settings_show(ctx):
    """Every setting with its value and default, and each source's switch."""
    from radar.admin.settings import settings_view

    view = settings_view(_db(ctx))
    if ctx.obj["json"]:
        _emit(view, True)
        return
    sheet = "Google Sheet connected" if view["sheet_configured"] else "no Google Sheet"
    click.echo(f"config {view['config_hash']} ({view['config_source']}) — {sheet}")
    for s in view["settings"]:
        click.echo(f"{s['key']} = {s['value']} (default {s['default']})")
    click.echo("")
    click.echo("sources:")
    for s in view["sources"]:
        click.echo(f"  {s['key']} [{s['track']}] {'on' if s['enabled'] else 'off'}")


@admin_settings.command("set")
@click.argument("key")
@click.argument("value")
@click.option("--note", default=None, help="Why this changed (kept in the change log)")
@click.pass_context
def admin_settings_set(ctx, key, value, note):
    """Validate, write the Sheet, snapshot and rescore one setting."""
    from radar.admin.settings import SettingsInvalid, SheetUnavailable, apply_settings

    try:
        applied = apply_settings(_db(ctx), {key: value}, note=note)
    except SettingsInvalid as exc:
        lines = [f"{k}: {v}" if k else v for k, v in exc.errors.items()]
        raise click.ClickException("setting not applied:\n  " + "\n  ".join(lines)) from None
    except SheetUnavailable as exc:
        raise click.ClickException(
            f"Google Sheet could not be updated; nothing was changed: {exc}") from None
    _admin_report_applied(applied, ctx.obj["json"])


@admin_sources.command("set")
@click.argument("key")
@click.argument("state", type=click.Choice(["on", "off"], case_sensitive=False))
@click.option("--note", default=None, help="Why this changed (kept in the change log)")
@click.pass_context
def admin_sources_set(ctx, key, state, note):
    """Switch one source on or off."""
    from radar.admin.settings import SheetUnavailable, UnknownSource, apply_source

    try:
        applied = apply_source(_db(ctx), key, state.lower() == "on", note=note)
    except UnknownSource:
        raise click.ClickException(
            f"unknown source: {key} (see `founder-radar admin settings show`)") from None
    except SheetUnavailable as exc:
        raise click.ClickException(
            f"Google Sheet could not be updated; nothing was changed: {exc}") from None
    _admin_report_applied(applied, ctx.obj["json"])


def _admin_source_call(ctx, fn, *args, **kwargs):
    from radar.admin.settings import SheetUnavailable, SourceInvalid, UnknownSource

    try:
        applied = fn(_db(ctx), *args, **kwargs)
    except UnknownSource as exc:
        raise click.ClickException(
            f"unknown source: {exc.args[0]} (see `founder-radar admin settings show`)") from None
    except SourceInvalid as exc:
        raise click.ClickException(str(exc)) from None
    except SheetUnavailable as exc:
        raise click.ClickException(
            f"Google Sheet could not be updated; nothing was changed: {exc}") from None
    _admin_report_applied(applied, ctx.obj["json"])


@admin_sources.command("add")
@click.argument("name")
@click.argument("url")
@click.option("--funds", default="", help="Comma-separated fund keys it feeds (default: all)")
@click.option("--browser", is_flag=True, help="Fetch via CloakBrowser — for sites that block crawlers")
@click.option("--note", default=None, help="Why this changed (kept in the change log)")
@click.pass_context
def admin_sources_add(ctx, name, url, funds, browser, note):
    """Add an RSS/Atom feed as a source (key feed_<name>)."""
    from radar.admin.settings import add_feed_source

    _admin_source_call(ctx, add_feed_source, name, url, funds=funds,
                       use_browser=browser, note=note)


@admin_sources.command("remove")
@click.argument("key")
@click.option("--note", default=None, help="Why this changed (kept in the change log)")
@click.pass_context
def admin_sources_remove(ctx, key, note):
    """Remove a source added from the Control room (built-ins: switch off)."""
    from radar.admin.settings import remove_source

    _admin_source_call(ctx, remove_source, key, note=note)


@admin_sources.command("funds")
@click.argument("key")
@click.argument("funds", required=False, default="")
@click.option("--note", default=None, help="Why this changed (kept in the change log)")
@click.pass_context
def admin_sources_funds(ctx, key, funds, note):
    """Set which funds a source feeds, e.g. `dsw,northstar`. Empty = all funds."""
    from radar.admin.settings import set_source_funds

    _admin_source_call(ctx, set_source_funds, key, funds, note=note)


@admin_prompts.command("list")
@click.pass_context
def admin_prompts_list(ctx):
    """Every AI prompt, whether it is the default or edited, and its version."""
    from radar.admin.prompts import list_view

    rows = list_view(_db(ctx))
    if ctx.obj["json"]:
        _emit(rows, True)
        return
    for p in rows:
        state = "edited" if p["source"] == "override" else "default"
        click.echo(f"{p['key']}  [{state}]  {p['version']}  {p['label']}")


@admin_prompts.command("show")
@click.argument("key")
@click.option("--default", "use_default", is_flag=True,
              help="Show the shipped default instead of the active text")
@click.pass_context
def admin_prompts_show(ctx, key, use_default):
    """Print the prompt text a run would use."""
    from radar.admin.prompts import UnknownPrompt, effective, spec

    handle = _db(ctx)
    try:
        eff = effective(handle, key)
        if use_default:
            s = spec(key)
            text, version, source = s.default_text(), s.base_version(), "default"
        else:
            text, version, source = eff.text, eff.version, eff.source
    except UnknownPrompt:
        raise click.ClickException(f"unknown prompt: {key}") from None
    if ctx.obj["json"]:
        _emit({"key": key, "source": source, "version": version, "text": text}, True)
        return
    click.echo(text)


@admin_prompts.command("set")
@click.argument("key")
@click.option("--file", "file_path", default=None,
              help="Read the new text from this file ('-' for stdin)")
@click.option("--text", default=None, help="The new text, on the command line")
@click.option("--note", default=None, help="Why this changed (kept in the change log)")
@click.pass_context
def admin_prompts_set(ctx, key, file_path, text, note):
    """Save new text for a prompt. Its version changes, so the next run re-checks."""
    from dataclasses import asdict

    from radar.admin.prompts import UnknownPrompt, save_override

    if (file_path is None) == (text is None):
        raise click.UsageError("give exactly one of --file or --text")
    if file_path is not None:
        try:
            body = (sys.stdin.read() if file_path == "-"
                    else Path(file_path).read_text(encoding="utf-8"))
        except OSError as exc:
            raise click.ClickException(f"cannot read {file_path}: {exc}") from None
    else:
        body = text
    try:
        eff = save_override(_db(ctx), key, body, note=note)
    except UnknownPrompt:
        raise click.ClickException(f"unknown prompt: {key}") from None
    except ValueError as exc:
        raise click.ClickException(str(exc)) from None
    if ctx.obj["json"]:
        _emit(asdict(eff), True)
        return
    click.echo(f"{key} saved — version {eff.version} (source: {eff.source})")


@admin_prompts.command("reset")
@click.argument("key")
@click.option("--note", default=None, help="Why this changed (kept in the change log)")
@click.pass_context
def admin_prompts_reset(ctx, key, note):
    """Go back to the shipped default. History is kept."""
    from dataclasses import asdict

    from radar.admin.prompts import UnknownPrompt, reset

    try:
        eff = reset(_db(ctx), key, note=note)
    except UnknownPrompt:
        raise click.ClickException(f"unknown prompt: {key}") from None
    if ctx.obj["json"]:
        _emit(asdict(eff), True)
        return
    click.echo(f"{key} reset to default — version {eff.version}")


@admin_prompts.command("preview")
@click.argument("key")
@click.pass_context
def admin_prompts_preview(ctx, key):
    """Show exactly what the model would receive. No network, no AI call."""
    from radar.admin.prompts import UnknownPrompt, preview

    try:
        result = preview(_db(ctx), key)
    except UnknownPrompt:
        raise click.ClickException(f"unknown prompt: {key}") from None
    if ctx.obj["json"]:
        _emit(result, True)
        return
    click.echo(result["preview"])


@admin.command("changes")
@click.option("--limit", type=click.IntRange(1, 1000), default=100, show_default=True)
@click.pass_context
def admin_changes(ctx, limit):
    """The audit log of every change made from the Control room or the CLI."""
    from radar.admin.settings import changes_view

    rows = changes_view(_db(ctx), limit)
    if ctx.obj["json"]:
        _emit(rows, True)
        return
    if not rows:
        click.echo("no changes yet")
        return
    for r in rows:
        note = f"  — {r['note']}" if r["note"] else ""
        click.echo(f"{r['at']}  {r['kind']}  {r['key'] or '-'}  "
                   f"{r['old_value'] or '-'} → {r['new_value'] or '-'}  "
                   f"[{r['sheet_sync'] or 'n/a'}]{note}")


@admin.command("rescore")
@click.option("--note", default=None, help="Why this rescore (kept in the change log)")
@click.pass_context
def admin_rescore(ctx, note):
    """Rescore every company against the current settings. No network, no AI."""
    from radar.admin.settings import rescore_now

    result = rescore_now(_db(ctx), note=note)
    if ctx.obj["json"]:
        _emit(result, True)
        return
    click.echo(f"rescored: {result.get('scored', '?')} scored, "
               f"{result.get('shortlisted', '?')} shortlisted "
               f"(config {result['config_hash']})")
    if result["today_qa_needed"]:
        click.echo(_TODAY_QA_NOTE)


def main() -> None:
    load_env_file()
    cli(obj={})


if __name__ == "__main__":
    main()
