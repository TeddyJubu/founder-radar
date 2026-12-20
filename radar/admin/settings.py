"""Settings and Sources edits from the Control room.

The Google Sheet stays the editable brain. An edit here is the same edit as
typing in the Sheet, made safely:

1. **Validate** with the exact rules stage ① uses (`parse_settings`), so a
   value the morning run would reject is refused here instead.
2. **Write the Sheet first**, when one is configured. If that write fails,
   nothing else changes and the caller is told so — otherwise tomorrow's run
   would read the old cell and silently undo the edit.
3. **Save the last-good snapshot**, which is what this surface, Today and a
   sheet-less install read.
4. **Rescore at once.** The snapshot's `config_hash` is the score generation
   Today reads; without a rescore Today would be empty until the next run
   (the hash-drift failure `founder-radar doctor` warns about). Rescoring is
   stage ⑥: deterministic, no network, no AI.

Every rescore durably queues non-publishing Today QA against the same
snapshot. A background worker owns its own connection; Settings reads resume
queued/interrupted jobs after restart. Responses expose queued, incomplete or
failed QA separately from the applied edit; unchecked cards remain withheld.

Every applied change is a row in `admin_change`.
"""

from __future__ import annotations

import inspect
import json
import re
import threading
from pathlib import Path
from uuid import uuid4
from dataclasses import dataclass
from typing import Any, Mapping

from radar.config.loader import (
    parse_settings,
    parse_snapshot,
    save_snapshot,
    sheet_credentials_present,
)
from radar.config.models import STAGES, Config
from radar.store.db import now_iso

AUTO = object()          # "open the real Sheet if credentials are present"

SETTINGS_TAB = "Settings"
SOURCES_TAB = "Sources"


class SettingsInvalid(ValueError):
    def __init__(self, errors: Mapping[str, str]) -> None:
        super().__init__("invalid settings")
        self.errors = dict(errors)


class SheetUnavailable(RuntimeError):
    """The Sheet is configured but could not be written. Nothing changed."""


class UnknownSource(KeyError):
    pass


# ------------------------------------------------------------------- reads


def current_config(db: Any) -> tuple[Config, str]:
    """(config, 'snapshot' | 'defaults') — the same source Today reads."""
    from radar.config.defaults import default_config

    row = db.one(
        "SELECT config_json FROM config_snapshot WHERE is_last_good = 1 "
        "ORDER BY created_at DESC LIMIT 1"
    )
    if row is not None:
        cfg = parse_snapshot(row["config_json"])
        if cfg is not None:
            return cfg, "snapshot"
    return default_config(), "defaults"


def _display(value: Any) -> str:
    from radar.render.sheet import _txt

    if isinstance(value, (list, tuple)):
        return ", ".join(str(v) for v in value)
    return _txt(value)


def _stage_of() -> dict[str, str]:
    from radar.admin.flow import STAGES as FLOW_STAGES

    out: dict[str, str] = {}
    for stage in FLOW_STAGES:
        for key in stage.settings:
            out.setdefault(key, stage.id)
    return out


def _choices(key: str) -> list[str] | None:
    if key == "max_stage":
        return list(STAGES)
    if key == "llm_enabled":
        return ["TRUE", "FALSE"]
    return None


#: Plain-language help for every setting: what it does, then an example change.
#: Shown behind the ⓘ next to each row in the Control room.
SETTING_HELP: dict[str, str] = {
    "max_company_age_months": "Companies older than this are rejected. Example: lower it to 24 to see only companies under two years old.",
    "max_total_funding_gbp": "Companies that have already raised more than this (in £, foreign amounts converted) are rejected. Example: £1,500,000 keeps only the earliest rounds.",
    "max_stage": "The latest funding stage allowed through. Example: set it to seed to drop Series A companies.",
    "shortlist_fit": "How well a company must fit a fund (0–100) to be shortlisted. Example: raise it to 80 for fewer, stronger shortlist picks.",
    "shortlist_edge": "How fresh a company must be (0–100: young, little press, not yet funded) to be shortlisted. Example: lower it to 45 to shortlist better-known companies too.",
    "min_coverage": "How complete a company's record must be (0–1) before it is scored. Example: 0.4 lets in companies with more unknowns.",
    "watchlist_fit": "Fund fit (0–100) needed for the watchlist, below the shortlist. Example: raise it to 55 for a shorter, better watchlist.",
    "min_qualifiers": "How many signals (a grant, press, an accelerator, a share issue) a Companies House-only company needs before it is scored. Example: 2 keeps out more bare registrations.",
    "weight_fit": "How much fund fit counts in the ranking (0–1). It and weight_edge should add up to 1. Example: 0.7 ranks by fit more than freshness.",
    "weight_edge": "How much freshness counts in the ranking (0–1). It and weight_fit should add up to 1. Example: 0.5 gives freshness equal weight.",
    "regions_enabled": "Which UK regions the Companies House sweep covers, comma-separated. Example: add london to include London companies.",
    "ch_backfill_days": "How many days back the very first Companies House sweep reads. Example: 30 for a quicker first run.",
    "ch_daily_window_days": "How many recent days each daily Companies House sweep re-reads. Example: 5 for a lighter daily sweep.",
    "max_enrichment_requests_per_run": "Most Companies House look-ups (officers, filings) per run. Example: 200 for a faster, lighter run.",
    "daily_digest_max": "Most companies listed in the written daily digest. Example: 5 for a shorter digest.",
    "max_source_share": "Most of one fund's Today list a single source may fill after its first three cards; extra cards wait behind the rest. Example: 0.3 for a more varied list.",
    "max_registry_share": "The same limit for companies found only on Companies House, kept stricter. Example: 0 puts every Companies House-only card behind all others.",
    "llm_model": "A label for the model that reads articles; the provider itself is set on the server. Change it only to force every article to be read again.",
    "llm_enabled": "Off means articles are read by simple rules only, with no AI. Example: FALSE to pause AI use entirely.",
}


def _shown(key: str, type_hint: str, value: Any) -> str:
    """Money settings read as £3,000,000, not 3000000.0."""
    if type_hint == "money" and isinstance(value, (int, float)) and not isinstance(value, bool):
        return f"£{value:,.0f}"
    return _display(value)


def source_health_view(db: Any) -> dict[str, dict[str, str]]:
    """Latest health row per source, so a failure is not the only description."""
    seen: dict[str, dict[str, str]] = {}
    try:
        rows = db.query(
            "SELECT source_key, status, note FROM source_health ORDER BY observed_on DESC")
    except Exception:  # noqa: BLE001 - older databases have no health table
        return seen
    for row in rows:
        seen.setdefault(row["source_key"], {
            "status": row["status"] or "",
            "note": row["note"] or "",
        })
    return seen


def source_quality(db: Any) -> dict[str, dict[str, int]]:
    """Per source: companies Aryan decided, and how many he kept.

    Kept is `worth contacting` or `unsure`; `not for me` is a reject. A
    company found by several sources counts for each of them.
    """
    out: dict[str, dict[str, int]] = {}
    for row in db.query(
        """SELECT cs.source_key, COUNT(DISTINCT u.company_id) AS decided,
                  COUNT(DISTINCT CASE WHEN lower(u.value) != 'not for me'
                                      THEN u.company_id END) AS kept
             FROM user_field u
             JOIN company_source cs ON cs.company_id = u.company_id
            WHERE u.field = 'verdict' AND TRIM(COALESCE(u.value, '')) != ''
            GROUP BY cs.source_key"""):
        out[row["source_key"]] = {"decided": int(row["decided"]), "kept": int(row["kept"])}
    return out


def settings_view(db: Any) -> dict[str, Any]:
    from radar.config.models import Settings
    from radar.render.sheet import SETTING_SPECS

    from radar.config.defaults import DEFAULT_SOURCES

    cfg, source = current_config(db)
    defaults = Settings()
    stages = _stage_of()
    builtin = {s.key for s in DEFAULT_SOURCES}
    quality = source_quality(db)
    health = source_health_view(db)
    return {
        "config_hash": cfg.hash(),
        "config_source": source,
        "today_qa": _today_qa_status(db),
        "sheet_configured": sheet_credentials_present(),
        "settings": [
            {
                "key": key,
                "value": _shown(key, type_hint, getattr(cfg.settings, key, None)),
                "default": _shown(key, type_hint, getattr(defaults, key, None)),
                "type": type_hint,
                "description": description,
                "help": SETTING_HELP.get(key, ""),
                "stage": stages.get(key),
                "choices": _choices(key),
            }
            for key, type_hint, description in SETTING_SPECS
        ],
        "sources": [
            {"key": s.key, "track": s.track, "enabled": s.enabled, "note": s.note,
             "url": s.url, "funds": list(s.funds),
             "ignore_robots": bool(s.ignore_robots),
             "use_browser": bool(getattr(s, "use_browser", False)),
             "removable": s.key not in builtin,
             "health": health.get(s.key),
             **quality.get(s.key, {"decided": 0, "kept": 0})}
            for s in cfg.sources
        ],
        "fund_keys": [f.key for f in cfg.funds] or list(FUND_KEYS),
        "funds": [{"key": f.key, "name": f.name} for f in cfg.funds],
    }


def changes_view(db: Any, limit: int = 100) -> list[dict[str, Any]]:
    rows = db.query(
        "SELECT id, at, kind, key, old_value, new_value, note, sheet_sync "
        "FROM admin_change ORDER BY id DESC LIMIT ?", (limit,))
    return [dict(r) for r in rows]


# ------------------------------------------------------------------ writes


def _gateway(gateway: Any) -> Any:
    if gateway is not AUTO:
        return gateway
    if not sheet_credentials_present():
        return None
    from radar.render.sheet import open_gateway

    try:
        return open_gateway()
    except Exception as exc:  # noqa: BLE001 - configured but unreachable
        raise SheetUnavailable(f"{type(exc).__name__}: {exc}") from exc


def _quote(tab: str) -> str:
    return f"'{tab}'"


def _write_settings_cells(gw: Any, values: Mapping[str, str]) -> None:
    from radar.render.sheet import SETTING_SPECS, ValueRange

    rng = f"{_quote(SETTINGS_TAB)}!A1:A200"
    grid = gw.batch_get([rng]).get(rng, [])
    rows = {(_cell(r, 0)): i for i, r in enumerate(grid, start=1) if _cell(r, 0)}
    hints = {k: (t, d) for k, t, d in SETTING_SPECS}
    next_row = max(len(grid), 1) + 1
    data = []
    for key, raw in values.items():
        if key in rows:
            data.append(ValueRange(f"{_quote(SETTINGS_TAB)}!B{rows[key]}:B{rows[key]}", [[raw]]))
        else:
            type_hint, description = hints.get(key, ("", ""))
            data.append(ValueRange(f"{_quote(SETTINGS_TAB)}!A{next_row}:E{next_row}",
                                   [[key, raw, type_hint, "", description]]))
            next_row += 1
    gw.batch_set(data, "USER_ENTERED")


def _cell(row: Any, index: int) -> str:
    try:
        return str(row[index]).strip()
    except IndexError:
        return ""


def _source_slug(name: str) -> str:
    # The same slug `parse_sources` derives from the Sources tab's column A.
    return re.sub(r"[^a-z0-9]+", "_", name.strip().lower()).strip("_")


def _write_source_cell(gw: Any, key: str, enabled: bool) -> bool:
    """Set Sources!C for `key`. False when the tab has no row for it."""
    from radar.render.sheet import ValueRange

    rng = f"{_quote(SOURCES_TAB)}!A1:A200"
    grid = gw.batch_get([rng]).get(rng, [])
    for i, row in enumerate(grid, start=1):
        if i > 1 and _source_slug(_cell(row, 0)) == key:
            gw.batch_set([ValueRange(f"{_quote(SOURCES_TAB)}!C{i}:C{i}",
                                     [["TRUE" if enabled else "FALSE"]])],
                         "USER_ENTERED")
            return True
    return False


@dataclass
class Applied:
    applied: dict[str, str]
    config_hash: str
    sheet_sync: str
    rescore: dict[str, Any]
    today_qa_needed: bool

    def as_dict(self) -> dict[str, Any]:
        return {
            "ok": True,
            "applied": self.applied,
            "config_hash": self.config_hash,
            "sheet_sync": self.sheet_sync,
            "rescore": self.rescore,
            "today_qa": self.rescore.get("today_qa"),
            "today_qa_needed": self.today_qa_needed,
        }


_QA_JOB_KEY = "admin:today_qa"
_QA_MAX_BATCHES = 10


class _StaleQaJob(RuntimeError):
    pass


class _GuardedDb:
    def __init__(self, db: Any, job: Mapping[str, Any]) -> None:
        self._db = db
        self._job = job

    def _check(self) -> None:
        if _snapshot_hash(self._db) != self._job.get("snapshot_hash"):
            raise _StaleQaJob("newer config")

    def __getattr__(self, name: str) -> Any:
        value = getattr(self._db, name)
        if not inspect.ismethod(value):
            return value

        def guarded(*args: Any, **kwargs: Any) -> Any:
            self._check()
            return value(*args, **kwargs)

        return guarded


def _snapshot_hash(db: Any) -> str | None:
    row = db.one("SELECT config_hash FROM config_snapshot WHERE is_last_good = 1 "
                 "ORDER BY created_at DESC LIMIT 1")
    return row["config_hash"] if row else None


def _qa_job(db: Any) -> dict[str, Any] | None:
    raw = db.get_meta(_QA_JOB_KEY)
    if not raw:
        return None
    try:
        job = json.loads(raw)
    except ValueError:
        job = None
    if not isinstance(job, dict):
        return {"status": "failed", "needed": True, "error": "InvalidJob"}
    return job


def _start_qa_worker(path: str) -> None:
    threading.Thread(target=_run_qa_worker, args=(path,), daemon=True,
                     name="admin-today-qa").start()


def _run_qa_worker(path: str) -> None:
    import fcntl
    from radar.store.db import Db

    with open(path + ".admin-qa.lock", "a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return
        db = Db(path)
        try:
            while True:
                job = _qa_job(db)
                if not job or job.get("status") not in {"queued", "running"}:
                    return
                cfg = parse_snapshot(job.get("config_json") or "")
                if cfg is None:
                    result = {"status": "failed", "needed": True, "error": "InvalidConfig"}
                elif _snapshot_hash(db) != job.get("snapshot_hash"):
                    result = {"status": "failed", "needed": True, "error": "StaleConfig"}
                else:
                    running = {**job, "status": "running", "started_at": now_iso()}
                    changed = db.execute("UPDATE _meta SET value = ? WHERE key = ? AND value = ?",
                                         (json.dumps(running), _QA_JOB_KEY, json.dumps(job)))
                    if changed.rowcount != 1:
                        continue
                    job = running
                    result = _refresh_today_qa(_GuardedDb(db, job), cfg)
                    if _snapshot_hash(db) != job.get("snapshot_hash"):
                        result = {"status": "failed", "needed": True, "error": "StaleConfig"}
                finished = {**job, **result, "finished_at": now_iso()}
                db.execute("UPDATE _meta SET value = ? WHERE key = ? AND value = ?",
                           (json.dumps(finished), _QA_JOB_KEY, json.dumps(job)))
        finally:
            db.close()


def _schedule_today_qa(db: Any, cfg: Config) -> dict[str, Any]:
    job = {"id": uuid4().hex, "status": "queued", "needed": True,
           "config_hash": cfg.hash(), "snapshot_hash": _snapshot_hash(db),
           "queued_at": now_iso(), "config_json": cfg.model_dump_json()}
    db.set_meta(_QA_JOB_KEY, json.dumps(job))
    status = {key: value for key, value in job.items() if key != "config_json"}
    try:
        path = str(Path(db.path).resolve()) if db.path != ":memory:" else None
        if path is None:
            raise ValueError("file database required")
        _start_qa_worker(path)
    except Exception as exc:
        job.update(status="failed", error=type(exc).__name__)
        db.set_meta(_QA_JOB_KEY, json.dumps(job))
        status.update(status="failed", error=type(exc).__name__)
    return status


def _today_qa_status(db: Any) -> dict[str, Any] | None:
    job = _qa_job(db)
    if not job:
        return None
    status = {key: value for key, value in job.items() if key != "config_json"}
    if job.get("status") in {"queued", "running"} and db.path != ":memory:":
        try:
            _start_qa_worker(str(Path(db.path).resolve()))
        except Exception as exc:
            failed = {**job, "status": "failed", "error": type(exc).__name__}
            db.execute("UPDATE _meta SET value = ? WHERE key = ? AND value = ?",
                       (json.dumps(failed), _QA_JOB_KEY, json.dumps(job)))
            status.update(status="failed", error=type(exc).__name__)
    return status


def _qa_continue(report: Mapping[str, Any]) -> bool:
    return bool(
        report["uncovered"] > 0
        and report["incomplete"] == report["uncovered"]
        and not report["aborted"]
        and not report["skipped"]
        and not report["rules_only"]
        and report["checked"] > report["cached"]
    )


def _merge_qa_batches(reports: list[dict[str, Any]]) -> dict[str, Any]:
    merged = reports[-1].copy()
    merged["new_checks"] = sum(
        max(0, int(report["checked"]) - int(report["cached"])) for report in reports)
    merged["batch_rejections"] = sum(int(report["rejected"]) for report in reports)
    merged["rules_only"] = any(report["rules_only"] for report in reports)
    providers = sorted({provider for report in reports
                        for provider in report["review_providers"]})
    merged["review_providers"] = providers
    merged["warnings"] = list(reports[-1]["warnings"])
    earlier_rejections = merged["batch_rejections"] - merged["rejected"]
    if earlier_rejections:
        merged["warnings"].append(
            f"Earlier QA batches rejected {earlier_rejections} additional companies")
    merged["batches"] = len(reports)
    merged["model_used"] = bool(providers and merged["incomplete"] == 0)
    merged["hermes_used"] = bool(
        merged.get("checker_name") == "hermes" and merged["incomplete"] == 0)
    return merged


def _refresh_today_qa(db: Any, cfg: Config) -> dict[str, Any]:
    """Non-publishing, bounded QA; never misreport a persisted edit as rolled back.

    QA catches its own operational errors, so a returned report is not by itself
    success. Keep the full report for callers, including normal veto warnings.
    No Sheet/runtime config reload: use exactly the generation just rescored.
    """
    from dataclasses import asdict
    from radar.qa.today import run_today_qa

    try:
        reports = []
        for _ in range(_QA_MAX_BATCHES):
            report = asdict(run_today_qa(db, cfg))
            reports.append(report)
            if not _qa_continue(report):
                break
        report = _merge_qa_batches(reports)
    except Exception as exc:
        return {"status": "failed", "needed": True,
                "error": type(exc).__name__,
                "warnings": ["Today QA failed; unchecked cards remain withheld. Retry today-qa."]}
    needed = bool(report["aborted"] or report["incomplete"] or report["uncovered"]
                  or report["skipped"] or report["rules_only"])
    return {**report, "status": "incomplete" if needed else "complete", "needed": needed}


def _commit(db: Any, new_cfg: Config, *, kind: str, rows: list[tuple[str, str, str]],
            note: str | None, sheet_sync: str) -> tuple[str, dict[str, Any], bool]:
    """Snapshot, rescore, audit. Returns (config_hash, rescore summary, qa needed)."""
    from radar.pipeline import rescore_all

    digest = save_snapshot(db, new_cfg, is_last_good=True)
    # Rescore with the config *as Today will parse it back*, so the score
    # generation and Today's active hash are the same string.
    stored = db.one("SELECT config_json FROM config_snapshot WHERE config_hash = ?",
                    (digest,))
    cfg = parse_snapshot(stored["config_json"]) if stored else None
    cfg = cfg or new_cfg
    summary = rescore_all(db, cfg)
    stamp = now_iso()
    clean_note = (note or "").strip() or None
    db.executemany(
        "INSERT INTO admin_change(at, kind, key, old_value, new_value, note, sheet_sync) "
        "VALUES (?,?,?,?,?,?,?)",
        [(stamp, kind, key, old, new, clean_note, sheet_sync) for key, old, new in rows],
    )
    qa = _schedule_today_qa(db, cfg)
    return cfg.hash(), {k: summary.get(k) for k in ("scored", "shortlisted")
                        if k in summary} | {"config_hash": cfg.hash(), "today_qa": qa}, qa["needed"]


def apply_settings(db: Any, changes: Mapping[str, Any], *, note: str | None = None,
                   gateway: Any = AUTO) -> Applied:
    """Validate, write Sheet, snapshot, rescore, then report non-publishing QA.

    Validation/Sheet failures apply nothing. QA failures leave the applied edit
    intact and explicitly marked as still needing QA.
    """
    from radar.render.sheet import SETTING_SPECS

    known = {k: t for k, t, _ in SETTING_SPECS}
    errors: dict[str, str] = {}
    raw: dict[str, str] = {}
    for key, value in (changes or {}).items():
        if key not in known:
            errors[key] = "is not a setting"
            continue
        text = "" if value is None else str(value).strip()
        if text == "":
            errors[key] = "cannot be blank here — type the value you want"
            continue
        raw[key] = text
    if not raw and not errors:
        raise SettingsInvalid({"": "no changes"})

    cfg, _ = current_config(db)
    grid = [["Key", "Value", "Type", "Status"]]
    grid += [[key, text, known[key]] for key, text in raw.items()]
    values, parse_errors, _cells = parse_settings(grid, last_good=cfg, lists=cfg.lists)
    # The Sheet's wording ends "— using last good value X"; here nothing is
    # applied, so keep only the problem.
    errors.update({k: re.sub(r"\s+—\s+using .*$", "", v.lstrip("❌ ")).strip()
                   for k, v in parse_errors.items()})
    if errors:
        raise SettingsInvalid(errors)

    merged = cfg.settings.model_dump() | values
    try:
        new_settings = type(cfg.settings)(**merged)
    except ValueError as exc:
        raise SettingsInvalid({"": str(exc)}) from exc
    if new_settings.weight_fit + new_settings.weight_edge <= 0:
        raise SettingsInvalid({"weight_fit": "weight_fit and weight_edge cannot both be 0"})

    rows = [(key, _display(getattr(cfg.settings, key, None)),
             _display(getattr(new_settings, key, None))) for key in raw]
    rows = [r for r in rows if r[1] != r[2]]
    if not rows:
        return Applied({}, cfg.hash(), "skipped", {}, False)

    gw = _gateway(gateway)
    sheet_sync = "skipped"
    if gw is not None:
        try:
            _write_settings_cells(gw, {key: raw[key] for key, _, _ in rows})
        except Exception as exc:  # noqa: BLE001 - reported; nothing else changed
            raise SheetUnavailable(f"{type(exc).__name__}: {exc}") from exc
        sheet_sync = "synced"

    new_cfg = cfg.model_copy(update={"settings": new_settings}, deep=True)
    digest, summary, qa_needed = _commit(db, new_cfg, kind="setting", rows=rows,
                                         note=note, sheet_sync=sheet_sync)
    return Applied({key: new for key, _, new in rows}, digest, sheet_sync,
                   summary, qa_needed)


def apply_source(db: Any, key: str, enabled: bool, *, note: str | None = None,
                 gateway: Any = AUTO) -> Applied:
    """Switch one source on or off: the Sources tab's `Enabled` column."""
    cfg, _ = current_config(db)
    sources = list(cfg.sources)
    index = next((i for i, s in enumerate(sources) if s.key == key), None)
    if index is None:
        raise UnknownSource(key)
    before = sources[index]
    if before.enabled == bool(enabled):
        return Applied({}, cfg.hash(), "skipped", {}, False)

    gw = _gateway(gateway)
    sheet_sync = "skipped"
    if gw is not None:
        try:
            found = _write_source_cell(gw, key, bool(enabled))
        except Exception as exc:  # noqa: BLE001
            raise SheetUnavailable(f"{type(exc).__name__}: {exc}") from exc
        # A source missing from the tab is a code default the sheet has not
        # listed yet; the snapshot carries the switch until it is.
        sheet_sync = "synced" if found else "not_in_sheet"

    sources[index] = before.model_copy(update={"enabled": bool(enabled)})
    new_cfg = cfg.model_copy(update={"sources": sources}, deep=True)
    word = "on" if enabled else "off"
    digest, summary, qa_needed = _commit(
        db, new_cfg, kind="source",
        rows=[(key, "on" if before.enabled else "off", word)],
        note=note, sheet_sync=sheet_sync)
    return Applied({key: word}, digest, sheet_sync, summary, qa_needed)


class SourceInvalid(ValueError):
    pass


FUND_KEYS = ("dsw", "northstar", "outward", "anticus")


def _clean_funds(funds: Any, known: Any = None) -> list[str]:
    allowed = tuple(known) if known else FUND_KEYS
    raw = funds if isinstance(funds, (list, tuple)) else re.split(r"[,\s]+", str(funds or ""))
    out = []
    for f in raw:
        f = str(f).strip().lower()
        if not f:
            continue
        if f not in allowed:
            raise SourceInvalid(f"unknown fund {f!r} — use {', '.join(allowed)}")
        if f not in out:
            out.append(f)
    return out


def _write_source_row(gw: Any, key: str, cells: Mapping[str, str] | None) -> bool:
    """Write columns of `key`'s Sources row; `cells=None` blanks the row.

    A missing row is appended when `cells` names column A. Returns False only
    when there is no row to change and none was added.
    """
    from radar.render.sheet import ValueRange

    tab = _quote(SOURCES_TAB)
    rng = f"{tab}!A1:A200"
    grid = gw.batch_get([rng]).get(rng, [])
    row_no = next((i for i, row in enumerate(grid, start=1)
                   if i > 1 and _source_slug(_cell(row, 0)) == key), None)
    if row_no is None:
        if not cells or "A" not in cells:
            return False
        row_no = next((i for i, row in enumerate(grid, start=1)
                       if i > 1 and not _cell(row, 0)), max(len(grid) + 1, 2))
        if row_no > 200:
            raise SourceInvalid("The Sources sheet is full. Remove a custom source before adding another.")
    if cells is None:
        gw.batch_set([ValueRange(f"{tab}!A{row_no}:L{row_no}", [[""] * 12])], "USER_ENTERED")
        return True
    gw.batch_set([ValueRange(f"{tab}!{col}{row_no}:{col}{row_no}", [[value]])
                  for col, value in cells.items()], "RAW")
    return True


def _sheet_write(gateway: Any, fn) -> str:
    gw = _gateway(gateway)
    if gw is None:
        return "skipped"
    try:
        return "synced" if fn(gw) else "not_in_sheet"
    except SourceInvalid:
        raise
    except Exception as exc:  # noqa: BLE001
        raise SheetUnavailable(f"{type(exc).__name__}: {exc}") from exc


def _source_url(raw: str) -> str:
    from urllib.parse import urldefrag, urlsplit

    from radar.qa.provenance import _public

    url = (raw or "").strip()
    if url and "://" not in url:
        url = "https://" + url
    try:
        if len(url) > 2048 or re.search(r"[\s\\]", url) or urlsplit(url).scheme != "https":
            raise ValueError
        _public(url, resolve=False)
        if "." not in (urlsplit(url).hostname or "") and ":" not in (urlsplit(url).hostname or ""):
            raise ValueError
    except ValueError as exc:
        raise SourceInvalid("Enter a public https:// URL without credentials.") from exc
    return urldefrag(url).url


def _resolve_source_url(key, url, ignore_robots, use_browser, check=None):
    if check is not None:
        resolved = check(key, url)
    elif use_browser:
        resolved = _check_feed(key, url, ignore_robots=ignore_robots, use_browser=True)
    else:
        resolved = _check_feed(key, url, ignore_robots=ignore_robots)
    return _source_url(resolved) if isinstance(resolved, str) and resolved else url


def add_feed_source(db: Any, name: str, url: str, *, funds: Any = None,
                    note: str | None = None, ignore_robots: bool = False,
                    use_browser: bool = False,
                    gateway: Any = AUTO, check: Any = None) -> Applied:
    """Validate and add a public page or feed as an enabled source."""
    from urllib.parse import urlsplit

    from radar.sources.feed import PREFIX

    url = _source_url(url)
    hostname = urlsplit(url).hostname or ""
    slug = _source_slug(name or hostname.removeprefix("www."))
    if not slug:
        raise SourceInvalid("give the source a name")
    key = slug if slug.startswith(PREFIX) else PREFIX + slug
    cfg, _ = current_config(db)
    fund_list = _clean_funds(funds, [f.key for f in cfg.funds])
    if not (name or "").strip() and any(s.key == key for s in cfg.sources):
        from radar.fetch.http import sha256_text

        key += "_" + sha256_text(url)[:10]
    if any(s.key == key for s in cfg.sources):
        raise SourceInvalid(f"a source called {key} already exists")
    if any(s.url == url for s in cfg.sources):
        raise SourceInvalid("This URL is already configured.")
    override = bool(ignore_robots) or bool(use_browser)
    browser = bool(use_browser)
    url = _resolve_source_url(key, url, override, browser, check)
    if any(s.url == url for s in cfg.sources):
        raise SourceInvalid("This resolves to a URL already configured.")

    from radar.config.models import SourceConfig

    sheet_sync = _sheet_write(gateway, lambda gw: _write_source_row(gw, key, {
        "A": key, "B": "A", "C": "TRUE", "H": (note or "").strip(), "I": url,
        "J": ", ".join(fund_list),
        "K": "TRUE" if override else "FALSE",
        "L": "TRUE" if browser else "FALSE"}))
    source = SourceConfig(key=key, track="A", enabled=True, note=(note or "").strip(),
                          url=url, funds=fund_list, ignore_robots=override,
                          use_browser=browser)
    new_cfg = cfg.model_copy(update={"sources": [*cfg.sources, source]}, deep=True)
    audit_note = (note or "").strip()
    if override:
        audit_note = (audit_note + "; " if audit_note else "") + "ignore_robots=true"
    if browser:
        audit_note = (audit_note + "; " if audit_note else "") + "use_browser=true"
    digest, summary, qa_needed = _commit(
        db, new_cfg, kind="source", rows=[(key, "", f"added {url}")],
        note=audit_note or None, sheet_sync=sheet_sync)
    return Applied({key: "added"}, digest, sheet_sync, summary, qa_needed)


_FEED_LINK = re.compile(
    r"<link\b[^>]*rel=[\"']alternate[\"'][^>]*>",
    re.I,
)
_HREF = re.compile(r"href=[\"']([^\"']+)[\"']", re.I)
_TYPE = re.compile(r"type=[\"']([^\"']+)[\"']", re.I)


def _feed_link(html: str, page: str) -> str:
    """The RSS/Atom href on an ordinary web page, if the page declares one."""
    from urllib.parse import urljoin

    for tag in _FEED_LINK.findall(html or ""):
        kind = (_TYPE.search(tag).group(1) if _TYPE.search(tag) else "").lower()
        href = _HREF.search(tag)
        if not href:
            continue
        if kind and "rss" not in kind and "atom" not in kind and "xml" not in kind:
            continue
        found = urljoin(page, href.group(1).strip())
        if found.startswith("https://") and found != page:
            return found
    return ""


def _check_feed(key: str, url: str, *, ignore_robots: bool = False,
                use_browser: bool = False) -> str:
    """Return the feed or HTML URL that passed validation."""
    from radar.admin.source_check import check_feed

    return check_feed(key, url, ignore_robots=ignore_robots, use_browser=use_browser)


def edit_feed_source(db: Any, key: str, url: str, *, funds: Any,
                     source_note: str = "", note: str | None = None,
                     ignore_robots: bool = False, use_browser: bool = False,
                     gateway: Any = AUTO) -> Applied:
    """Update a custom source without changing its identity or past evidence."""
    from radar.config.defaults import DEFAULT_SOURCES
    from radar.sources.feed import PREFIX

    cfg, _ = current_config(db)
    source = next((s for s in cfg.sources if s.key == key), None)
    if source is None:
        raise UnknownSource(key)
    if not key.startswith(PREFIX) or any(s.key == key for s in DEFAULT_SOURCES):
        raise SourceInvalid("This source uses a built-in adapter. Use its existing controls.")
    url = _source_url(url)
    funds = _clean_funds(funds, [f.key for f in cfg.funds])
    source_note = source_note.strip()
    if len(source_note) > 300:
        raise SourceInvalid("Keep the source note under 300 characters.")
    override = bool(ignore_robots) or bool(use_browser)
    browser = bool(use_browser)
    if (url, override, browser) != (source.url, source.ignore_robots, source.use_browser):
        url = _resolve_source_url(key, url, override, browser)
    if url != source.url and any(s.url == url for s in cfg.sources if s.key != key):
        raise SourceInvalid("This resolves to a URL already configured.")
    fields = {"url": url, "funds": funds, "note": source_note,
              "ignore_robots": override, "use_browser": browser}
    rows = [(f"{key}.{field}", str(getattr(source, field)), str(value))
            for field, value in fields.items() if getattr(source, field) != value]
    if not rows:
        return Applied({}, cfg.hash(), "skipped", {}, False)
    updated = source.model_copy(update=fields)
    sheet_sync = _sheet_write(gateway, lambda gw: _write_source_row(gw, key, {
        "A": key, "B": source.track, "C": "TRUE" if source.enabled else "FALSE",
        "H": source_note, "I": url, "J": ", ".join(funds),
        "K": "TRUE" if override else "FALSE", "L": "TRUE" if browser else "FALSE",
    }))
    new_cfg = cfg.model_copy(update={"sources": [
        updated if s.key == key else s for s in cfg.sources
    ]}, deep=True)
    digest, summary, qa_needed = _commit(db, new_cfg, kind="source", rows=rows,
                                         note=note, sheet_sync=sheet_sync)
    if url != source.url or browser != source.use_browser:
        from radar.fetch.layout import forget_fingerprints

        forget_fingerprints(db, key)
    return Applied({key: "updated"}, digest, sheet_sync, summary, qa_needed)


def remove_source(db: Any, key: str, *, note: str | None = None,
                  gateway: Any = AUTO) -> Applied:
    """Remove a source the Control room added, or a built-in no longer shipped.

    Built-in sources in `DEFAULT_SOURCES` come back on the next load, so they
    are switched off instead (`apply_source`), never removed.
    """
    from radar.config.defaults import DEFAULT_SOURCES

    cfg, _ = current_config(db)
    if not any(s.key == key for s in cfg.sources):
        raise UnknownSource(key)
    if any(s.key == key for s in DEFAULT_SOURCES):
        raise SourceInvalid(f"{key} is built in — switch it off instead")
    sheet_sync = _sheet_write(gateway, lambda gw: _write_source_row(gw, key, None))
    new_cfg = cfg.model_copy(update={"sources": [s for s in cfg.sources if s.key != key]},
                             deep=True)
    digest, summary, qa_needed = _commit(
        db, new_cfg, kind="source", rows=[(key, "present", "removed")],
        note=note, sheet_sync=sheet_sync)
    from radar.fetch.layout import forget_fingerprints

    forget_fingerprints(db, key)
    return Applied({key: "removed"}, digest, sheet_sync, summary, qa_needed)


def set_source_funds(db: Any, key: str, funds: Any, *, note: str | None = None,
                     gateway: Any = AUTO) -> Applied:
    """Which funds a source feeds (the Sources tab's Funds column). Empty = all."""
    cfg, _ = current_config(db)
    sources = list(cfg.sources)
    index = next((i for i, s in enumerate(sources) if s.key == key), None)
    if index is None:
        raise UnknownSource(key)
    fund_list = _clean_funds(funds, [f.key for f in cfg.funds])
    before = sources[index]
    if list(before.funds) == fund_list:
        return Applied({}, cfg.hash(), "skipped", {}, False)
    sheet_sync = _sheet_write(gateway, lambda gw: _write_source_row(
        gw, key, {"J": ", ".join(fund_list)}))
    sources[index] = before.model_copy(update={"funds": fund_list})
    new_cfg = cfg.model_copy(update={"sources": sources}, deep=True)
    digest, summary, qa_needed = _commit(
        db, new_cfg, kind="source", rows=[(f"{key}.funds", ", ".join(before.funds) or "all",
                                           ", ".join(fund_list) or "all")],
        note=note, sheet_sync=sheet_sync)
    return Applied({key: ", ".join(fund_list) or "all"}, digest, sheet_sync, summary, qa_needed)


def set_source_use_browser(db: Any, key: str, use_browser: bool, *,
                           note: str | None = None,
                           gateway: Any = AUTO) -> Applied:
    """Toggle Sources column L — render this feed in CloakBrowser.

    Turning it on also turns column K (ignore_robots) on: a rendered page is
    not checked against robots.txt at all, so recording both keeps the Sheet
    honest about what the morning run does.
    """
    cfg, _ = current_config(db)
    sources = list(cfg.sources)
    index = next((i for i, s in enumerate(sources) if s.key == key), None)
    if index is None:
        raise UnknownSource(key)
    before = sources[index]
    browser = bool(use_browser)
    if before.use_browser == browser:
        return Applied({}, cfg.hash(), "skipped", {}, False)
    cells = {"L": "TRUE" if browser else "FALSE"}
    if browser and not before.ignore_robots:
        cells["K"] = "TRUE"
    sheet_sync = _sheet_write(gateway, lambda gw: _write_source_row(gw, key, cells))
    update = {"use_browser": browser}
    if browser:
        update["ignore_robots"] = True
    sources[index] = before.model_copy(update=update)
    new_cfg = cfg.model_copy(update={"sources": sources}, deep=True)
    word = "on" if browser else "off"
    audit_note = (note or "").strip()
    if browser:
        audit_note = (audit_note + "; " if audit_note else "") + "use_browser=true"
    digest, summary, qa_needed = _commit(
        db, new_cfg, kind="source",
        rows=[(f"{key}.use_browser", "on" if before.use_browser else "off", word)],
        note=audit_note or None, sheet_sync=sheet_sync)
    return Applied({key: word}, digest, sheet_sync, summary, qa_needed)


def set_source_ignore_robots(db: Any, key: str, ignore_robots: bool, *,
                             note: str | None = None,
                             gateway: Any = AUTO) -> Applied:
    """Toggle Sources column K — operator override for robots.txt only."""
    cfg, _ = current_config(db)
    sources = list(cfg.sources)
    index = next((i for i, s in enumerate(sources) if s.key == key), None)
    if index is None:
        raise UnknownSource(key)
    before = sources[index]
    override = bool(ignore_robots)
    if before.ignore_robots == override:
        return Applied({}, cfg.hash(), "skipped", {}, False)
    sheet_sync = _sheet_write(gateway, lambda gw: _write_source_row(
        gw, key, {"K": "TRUE" if override else "FALSE"}))
    sources[index] = before.model_copy(update={"ignore_robots": override})
    new_cfg = cfg.model_copy(update={"sources": sources}, deep=True)
    word = "on" if override else "off"
    audit_note = (note or "").strip()
    if override:
        audit_note = (audit_note + "; " if audit_note else "") + "ignore_robots=true"
    digest, summary, qa_needed = _commit(
        db, new_cfg, kind="source",
        rows=[(f"{key}.ignore_robots", "on" if before.ignore_robots else "off", word)],
        note=audit_note or None, sheet_sync=sheet_sync)
    return Applied({key: word}, digest, sheet_sync, summary, qa_needed)


FUND_CRITERIA_TAB = "Fund Criteria"
#: Vehicle fields the Control room may edit → Fund Criteria column.
#: Geography and sectors are editable here too (Oct 2026): every value is run
#: through `canon_enum` against the same GEOGRAPHIES/SECTORS the loader uses,
#: and a HARD geography rule may not be left without places, so a typo is
#: refused here rather than reaching the morning run.
VEHICLE_FIELDS: dict[str, str] = {
    "active": "E", "stage_min": "F", "stage_max": "G", "cheque_min": "H",
    "cheque_max": "I", "geo_rule": "J", "geo_values": "K", "max_age_years": "L",
    "sectors_plus": "N", "sectors_minus": "O", "one_liner": "P",
}


class FundInvalid(ValueError):
    def __init__(self, errors: Mapping[str, str]) -> None:
        super().__init__("invalid fund criteria")
        self.errors = dict(errors)


class UnknownVehicle(KeyError):
    pass


def _vehicle_value(field: str, raw: Any) -> tuple[Any, str]:
    """(model value, sheet text) for one edited vehicle field, or ValueError."""
    from radar.config.loader import coerce_bool, coerce_number
    from radar.config.models import canon_enum

    text = "" if raw is None else str(raw).strip()
    if field == "active":
        value = raw if isinstance(raw, bool) else coerce_bool(text)
        return value, "TRUE" if value else "FALSE"
    if field in ("stage_min", "stage_max"):
        if not text:
            return None, ""
        canon = canon_enum(text, STAGES)
        if canon is None:
            raise ValueError(f"is not a stage ({', '.join(STAGES)})")
        return canon, canon
    if field in ("cheque_min", "cheque_max"):
        if not text:
            return None, ""
        value = float(coerce_number(text))
        if value < 0:
            raise ValueError("cannot be negative")
        return value, f"{value:.0f}"
    if field == "max_age_years":
        if not text:
            return None, ""
        value = coerce_number(text)
        if float(value) != int(value) or not 0 < int(value) <= 30:
            raise ValueError("must be a whole number of years, 1–30")
        return int(value), str(int(value))
    if field == "geo_rule":
        rule = (text or "HARD").upper()
        if rule not in {"HARD", "SOFT"}:
            raise ValueError("must be HARD or SOFT")
        return rule, rule
    if field in ("geo_values", "sectors_plus", "sectors_minus"):
        from radar.config.models import GATE_ONLY_GEOS, GEOGRAPHIES, SECTORS

        allowed = GEOGRAPHIES + GATE_ONLY_GEOS if field == "geo_values" else SECTORS
        items = [p.strip().lower().replace(" ", "_") for p in re.split(r"[,;\n]+", text) if p.strip()]
        canon: list[str] = []
        bad: list[str] = []
        for item in items:
            mapped = canon_enum(item, allowed)
            if mapped is None:
                bad.append(item)
            else:
                canon.append(mapped)
        if bad:
            raise ValueError("unknown value(s): " + ", ".join(bad))
        return canon, ", ".join(canon)
    return text, text            # one_liner


def funds_view(db: Any) -> list[dict[str, Any]]:
    cfg, _ = current_config(db)
    return [
        {"fund_key": v.fund_key, "vehicle_key": v.vehicle_key, "fund_name": v.fund_name,
         "vehicle_name": v.vehicle_name, "active": v.active, "stage_min": v.stage_min,
         "stage_max": v.stage_max, "cheque_min": v.cheque_min, "cheque_max": v.cheque_max,
         "max_age_years": v.max_age_years, "geo_rule": v.geo_rule,
         "geo_values": list(v.geo_values), "sectors_plus": list(v.sectors_plus),
         "sectors_minus": list(v.sectors_minus),
         "hard_rejects": dict(v.hard_rejects), "one_liner": v.one_liner}
        for v in cfg.all_vehicles()
    ]


def _write_vehicle_cells(gw: Any, fund_key: str, vehicle_key: str,
                         cells: Mapping[str, str]) -> bool:
    from radar.render.sheet import ValueRange

    tab = _quote(FUND_CRITERIA_TAB)
    rng = f"{tab}!A1:B200"
    grid = gw.batch_get([rng]).get(rng, [])
    row_no = next((i for i, row in enumerate(grid, start=1) if i > 1
                   and _cell(row, 0).lower() == fund_key and _cell(row, 1).lower() == vehicle_key),
                  None)
    if row_no is None:
        return False
    gw.batch_set([ValueRange(f"{tab}!{col}{row_no}:{col}{row_no}", [[value]])
                  for col, value in cells.items()], "RAW")
    return True


def apply_vehicle(db: Any, fund_key: str, vehicle_key: str, changes: Mapping[str, Any], *,
                  note: str | None = None, gateway: Any = AUTO) -> Applied:
    """Edit one Fund Criteria row: Sheet first, then snapshot and rescore."""
    cfg, _ = current_config(db)
    found = next(((fi, vi) for fi, f in enumerate(cfg.funds) for vi, v in enumerate(f.vehicles)
                  if v.fund_key == fund_key and v.vehicle_key == vehicle_key), None)
    if found is None:
        raise UnknownVehicle(f"{fund_key}/{vehicle_key}")
    fi, vi = found
    vehicle = cfg.funds[fi].vehicles[vi]
    errors: dict[str, str] = {}
    updates: dict[str, Any] = {}
    cells: dict[str, str] = {}
    for field, raw in (changes or {}).items():
        if field not in VEHICLE_FIELDS:
            errors[field] = "cannot be edited here — change it in the Fund Criteria tab"
            continue
        try:
            value, text = _vehicle_value(field, raw)
        except ValueError as exc:
            errors[field] = str(exc)
            continue
        if getattr(vehicle, field) != value:
            updates[field] = value
            cells[VEHICLE_FIELDS[field]] = text
    merged = vehicle.model_copy(update=updates)
    if (merged.cheque_min is not None and merged.cheque_max is not None
            and merged.cheque_min > merged.cheque_max):
        errors["cheque_min"] = "is above cheque_max"
    if (merged.stage_min and merged.stage_max
            and STAGES.index(merged.stage_min) > STAGES.index(merged.stage_max)):
        errors["stage_min"] = "is later than stage_max"
    if merged.geo_rule == "HARD" and not merged.geo_values:
        errors["geo_values"] = "a HARD geography rule needs at least one place"
    if errors:
        raise FundInvalid(errors)
    if not updates:
        return Applied({}, cfg.hash(), "skipped", {}, False)

    sheet_sync = _sheet_write(gateway, lambda gw: _write_vehicle_cells(
        gw, fund_key, vehicle_key, cells))
    funds = [f.model_copy(deep=True) for f in cfg.funds]
    funds[fi].vehicles[vi] = merged
    new_cfg = cfg.model_copy(update={"funds": funds}, deep=True)
    label = f"{fund_key}/{vehicle_key}"
    digest, summary, qa_needed = _commit(
        db, new_cfg, kind="fund",
        rows=[(f"{label}.{k}", _display(getattr(vehicle, k)), _display(v)) for k, v in updates.items()],
        note=note, sheet_sync=sheet_sync)
    return Applied({f"{label}.{k}": _display(v) for k, v in updates.items()},
                   digest, sheet_sync, summary, qa_needed)


def _copy_weights(weights: Any, new_key: str, template: str = "outward") -> Any:
    """A new fund scores with the template fund's weights until they're edited."""
    matrix: dict[str, dict[str, dict[str, int]]] = {}
    for attr, values in weights.matrix.items():
        matrix[attr] = {}
        for value, by_fund in values.items():
            copied = dict(by_fund)
            if new_key not in copied:
                copied[new_key] = int(copied.get(template, next(iter(copied.values()), 1)))
            matrix[attr][value] = copied
    importance: dict[str, dict[str, int]] = {}
    for attr, by_fund in weights.importance.items():
        copied = dict(by_fund)
        if new_key not in copied:
            copied[new_key] = int(copied.get(template, 1))
        importance[attr] = copied
    return weights.model_copy(update={"matrix": matrix, "importance": importance})


def _fund_slug(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", (name or "").strip().lower()).strip("_")[:40]


def set_fund_paused(db: Any, fund_key: str, paused: bool, *, note: str | None = None,
                    gateway: Any = AUTO) -> Applied:
    """Pause or resume every vehicle of a fund. Pausing does not delete it."""
    cfg, _ = current_config(db)
    fund = next((f for f in cfg.funds if f.key == fund_key), None)
    if fund is None:
        raise UnknownVehicle(fund_key)
    active = not bool(paused)
    changed = [v for v in fund.vehicles if v.active != active]
    if not changed:
        return Applied({}, cfg.hash(), "skipped", {}, False)

    def write(gw: Any) -> bool:
        ok = True
        for vehicle in changed:
            wrote = _write_vehicle_cells(
                gw, vehicle.fund_key, vehicle.vehicle_key,
                {"E": "TRUE" if active else "FALSE"})
            ok = wrote and ok
        return ok

    sheet_sync = _sheet_write(gateway, write)
    funds = [f.model_copy(deep=True) for f in cfg.funds]
    target = next(f for f in funds if f.key == fund_key)
    target.vehicles = [
        v.model_copy(update={"active": active}) for v in target.vehicles
    ]
    new_cfg = cfg.model_copy(update={"funds": funds}, deep=True)
    word = "paused" if paused else "on"
    digest, summary, qa_needed = _commit(
        db, new_cfg, kind="fund",
        rows=[(f"{fund_key}.active", "on" if paused else "paused", word)],
        note=note, sheet_sync=sheet_sync)
    return Applied({fund_key: word}, digest, sheet_sync, summary, qa_needed)


def add_fund(db: Any, name: str, *, stage_min: str | None = None, stage_max: str | None = None,
             cheque_min: Any = None, cheque_max: Any = None, geo_rule: str = "HARD",
             geo_values: Any = None, sectors_plus: Any = None, sectors_minus: Any = None,
             one_liner: str = "", note: str | None = None, gateway: Any = AUTO) -> Applied:
    """Add a fund and one vehicle. There is no cap on how many funds exist."""
    from radar.config.models import Fund, Vehicle

    cfg, _ = current_config(db)
    label = (name or "").strip()
    key = _fund_slug(label)
    errors: dict[str, str] = {}
    if not key:
        errors["name"] = "give the fund a name"
    elif any(f.key == key for f in cfg.funds):
        errors["name"] = "a fund with that name already exists"
    fields = {
        "stage_min": stage_min, "stage_max": stage_max,
        "cheque_min": cheque_min, "cheque_max": cheque_max,
        "geo_rule": geo_rule, "geo_values": geo_values,
        "sectors_plus": sectors_plus, "sectors_minus": sectors_minus,
        "one_liner": one_liner,
    }
    parsed: dict[str, Any] = {}
    sheet: dict[str, str] = {}
    for field, raw in fields.items():
        try:
            value, text = _vehicle_value(field, raw)
        except ValueError as exc:
            errors[field] = str(exc)
            continue
        parsed[field] = value
        sheet[VEHICLE_FIELDS[field]] = text
    if parsed.get("geo_rule", "HARD") == "HARD" and not parsed.get("geo_values"):
        errors["geo_values"] = "say where this fund invests, for example yorkshire or uk_wide"
    if (parsed.get("cheque_min") is not None and parsed.get("cheque_max") is not None
            and parsed["cheque_min"] > parsed["cheque_max"]):
        errors["cheque_min"] = "is above cheque_max"
    if (parsed.get("stage_min") and parsed.get("stage_max")
            and STAGES.index(parsed["stage_min"]) > STAGES.index(parsed["stage_max"])):
        errors["stage_min"] = "is later than stage_max"
    if errors:
        raise FundInvalid(errors)

    vehicle_key = "main"
    vehicle = Vehicle(
        fund_key=key, vehicle_key=vehicle_key, fund_name=label, vehicle_name=label,
        active=True, stage_min=parsed.get("stage_min"), stage_max=parsed.get("stage_max"),
        cheque_min=parsed.get("cheque_min"), cheque_max=parsed.get("cheque_max"),
        geo_rule=parsed.get("geo_rule") or "HARD", geo_values=parsed.get("geo_values") or [],
        sectors_plus=parsed.get("sectors_plus") or [],
        sectors_minus=parsed.get("sectors_minus") or [],
        one_liner=parsed.get("one_liner") or "",
    )
    row = {
        "A": key, "B": vehicle_key, "C": label, "D": label, "E": "TRUE",
        **sheet,
    }

    def write(gw: Any) -> bool:
        from radar.render.sheet import ValueRange

        letters = list("ABCDEFGHIJKLMNOP")
        values = [row.get(col, "") for col in letters]
        tab = _quote(FUND_CRITERIA_TAB)
        grid = gw.batch_get([f"{tab}!A1:A300"]).get(f"{tab}!A1:A300", [])
        row_no = max(len(grid) + 1, 2)
        gw.batch_set([ValueRange(f"{tab}!A{row_no}:P{row_no}", [values])], "USER_ENTERED")
        return True

    sheet_sync = _sheet_write(gateway, write)
    funds = [f.model_copy(deep=True) for f in cfg.funds]
    funds.append(Fund(key=key, name=label, vehicles=[vehicle]))
    new_cfg = cfg.model_copy(update={
        "funds": funds,
        "weights": _copy_weights(cfg.weights, key),
    }, deep=True)
    digest, summary, qa_needed = _commit(
        db, new_cfg, kind="fund", rows=[(key, "", "added")],
        note=note, sheet_sync=sheet_sync)
    return Applied({key: "added"}, digest, sheet_sync, summary, qa_needed)


def rescore_now(db: Any, *, note: str | None = None) -> dict[str, Any]:
    """`founder-radar rescore --all` against the current snapshot, logged."""
    from radar.pipeline import rescore_all

    cfg, _ = current_config(db)
    summary = rescore_all(db, cfg)
    db.execute(
        "INSERT INTO admin_change(at, kind, key, old_value, new_value, note, sheet_sync) "
        "VALUES (?, 'rescore', NULL, NULL, ?, ?, 'n/a')",
        (now_iso(), cfg.hash(), (note or "").strip() or None),
    )
    qa = _schedule_today_qa(db, cfg)
    return {
        "scored": summary.get("scored"),
        "shortlisted": summary.get("shortlisted"),
        "config_hash": cfg.hash(),
        "today_qa": qa,
        "today_qa_needed": qa["needed"],
    }


__all__ = [
    "AUTO", "Applied", "SettingsInvalid", "SheetUnavailable", "SourceInvalid",
    "UnknownSource", "add_feed_source", "apply_settings", "apply_source",
    "FundInvalid", "UnknownVehicle", "add_fund", "apply_vehicle", "funds_view",
    "set_fund_paused",
    "changes_view", "current_config", "remove_source", "rescore_now",
    "set_source_funds", "set_source_ignore_robots", "set_source_use_browser",
    "settings_view",
]
