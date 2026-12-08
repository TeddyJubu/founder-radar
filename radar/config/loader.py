"""Stage ① — read the Google Sheet, validate it, never let a typo stop the run.

Four responsibilities, in order (05-pipeline §①):

1. **Coerce**, generously, because humans type inconsistently. `yes`, `Y`, `1`
   and `✓` are all `True`; `£1.5m` and `1,500,000` are both `1500000.0`.
2. **Validate** each setting on its own, so one bad cell costs one value rather
   than the whole configuration.
3. **Fall back** to the last known-good snapshot for exactly the fields that
   failed.
4. **Report in the sheet.** Column D of `Settings`, column Q of `Fund Criteria`,
   column I of `Scoring Weights`. Aryan never reads a log.

The controlled vocabularies are read from the `Lists` tab at runtime
(03-data-model §4). The tuples in `radar.config.models` are used only as the
seed for an empty tab and as the last-resort fallback when `Lists` is missing —
never in preference to what the sheet says.

Nothing here talks to Google. The caller hands in already-read tab grids, which
is what makes the whole stage testable offline.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
from copy import deepcopy
from dataclasses import dataclass, field
from typing import Any, Iterator, Mapping, Sequence

from annotated_types import Ge, Gt, Le, Lt
from pydantic import ValidationError

from radar.config.models import (
    FOUNDER_SIGNALS,
    GATE_ONLY_GEOS,
    GEOGRAPHIES,
    HARD_REJECT_KEYS,
    SECTORS,
    STAGES,
    TIERS,
    TRACTION_SIGNALS,
    VERDICTS,
    Config,
    Fund,
    Settings,
    SourceConfig,
    Vehicle,
    Weights,
    canon_enum,
    suggest_enum,
    unique_sources,
)

# The five tabs stage ① reads. One `values.batchGet`, not five reads.
CONFIG_TABS: tuple[str, ...] = (
    "Settings", "Fund Criteria", "Scoring Weights", "Lists", "Sources",
)

SETTINGS_STATUS_COL = "D"
FUND_CRITERIA_STATUS_COL = "Q"
WEIGHTS_STATUS_COL = "I"

OK = "✅"

# One-shot Lists-tab migrations (client J25, 18 Aug 2026). A sheet seeded
# before these tokens were dropped from the admitting set would otherwise
# undo the bar the moment stage ① started reading the sheet. After the
# rewrite, adding either token back is a deliberate edit and is honoured.
J25_META = "j25_website_not_admitting"
J25B_META = "j25_repeat_founder_not_admitting"
LEGACY_NON_ADMITTING_QUALIFIERS: tuple[tuple[str, str], ...] = (
    (J25_META, "website"),
    (J25B_META, "repeat_founder"),
)

TRUE_TOKENS = frozenset({"yes", "y", "true", "t", "1", "✓", "✔", "on", "x", "☑", "enabled"})
FALSE_TOKENS = frozenset({"no", "n", "false", "f", "0", "off", "", "—", "-", "n/a", "☐"})
# Active?/YES landed in the Vehicle-key column once and poisoned last-good
# (vehicle_key="yes", fund names = geography blurbs). These must never become
# vehicle identities, even when the header row still looks plausible.
BOOLEAN_VEHICLE_TOKENS = frozenset(
    t for t in (TRUE_TOKENS | FALSE_TOKENS) if t and t not in {"—", "-", "n/a", "☐"}
)
_ACTIVE_HEADER_TOKENS = frozenset({
    "active", "active?", "enabled", "enabled?", "on", "on?",
})

_MONEY = re.compile(
    r"^[£$€]?\s*(?P<num>\d{1,3}(?:,\d{3})+(?:\.\d+)?|\d+(?:\.\d+)?)\s*(?P<mult>[kKmMbB])?$"
)
_PLAIN_WORDS = re.compile(r"^[A-Za-z][A-Za-z _\-/]*$")
_SEPARATED = re.compile(r"[,;]")
_MULTIPLIER = {"k": 1_000, "m": 1_000_000, "b": 1_000_000_000}

# A cell holding a note rather than a value: "(agnostic)", "*(as above)*".
_NOTE_CELL = re.compile(r"^[*_(\[].*$")

# The default vocabulary of each list column, used only to seed an empty tab.
DEFAULT_LISTS: dict[str, tuple[str, ...]] = {
    "stage": STAGES,
    "sector": SECTORS,
    "geography": GEOGRAPHIES,
    "founder_signal": FOUNDER_SIGNALS,
    "traction_signal": TRACTION_SIGNALS,
    "tier": TIERS,
    "verdict": VERDICTS,
    "gate_geography": GATE_ONLY_GEOS,
}

ATTRIBUTE_ALIASES: dict[str, str] = {
    "stage": "stage",
    "sector": "sector",
    "geography": "geography",
    "geo": "geography",
    "founder_signal": "founder_signal",
    "founder": "founder_signal",
    "traction_signal": "traction_signal",
    "traction": "traction_signal",
}

ATTRIBUTE_VOCAB_KEY: dict[str, str] = {
    "stage": "stage",
    "sector": "sector",
    "geography": "geography",
    "founder_signal": "founder_signal",
    "traction_signal": "traction_signal",
}

UNKNOWN_POLICIES: tuple[str, ...] = ("neutral", "pessimistic", "assume")


# --------------------------------------------------------------- coercion


def coerce_bool(raw: Any) -> bool:
    """`yes` `y` `TRUE` `1` `✓` `on` → True. `no` `n` `FALSE` `0` blank → False."""
    if isinstance(raw, bool):
        return raw
    token = str(raw or "").strip().lower()
    if token in TRUE_TOKENS:
        return True
    if token in FALSE_TOKENS:
        return False
    raise ValueError(f"{raw!r} is not a yes/no value")


def coerce_number(raw: Any) -> float | int:
    """`£1.5m` `1,500,000` `1.5M` → 1500000.0. Anything else raises."""
    if isinstance(raw, bool):
        raise ValueError(f"{raw!r} is not a number")
    if isinstance(raw, (int, float)):
        return raw
    text = str(raw or "").strip()
    match = _MONEY.match(text)
    if not match:
        raise ValueError(f"{text!r} is not a number")
    number = float(match.group("num").replace(",", ""))
    mult = match.group("mult")
    if mult:
        number *= _MULTIPLIER[mult.lower()]
        return number
    if "," in text or "." in text or text[:1] in "£$€":
        return number
    return int(number)


def coerce_csv(raw: Any) -> list[str]:
    """`GB, IE` and `gb;ie` both become `["GB", "IE"]`. Case is preserved."""
    if isinstance(raw, (list, tuple)):
        return [str(v).strip() for v in raw if str(v).strip()]
    return [p.strip() for p in _SEPARATED.split(str(raw or "")) if p.strip()]


def coerce_weight(raw: Any) -> float | None:
    """Blank means *use the default*; an explicit `0` means *weight at zero*.

    Collapsing those two is how every attribute silently becomes worthless
    (05-pipeline §①). Blank returns None so the caller writes no entry at all,
    which is what makes `Weights.attribute_weight()` return its built-in 1.
    """
    if raw is None:
        return None
    if isinstance(raw, bool):
        raise ValueError(f"{raw!r} is not a weight")
    if isinstance(raw, (int, float)):
        return float(raw)
    text = str(raw).strip()
    if not text:
        return None
    return float(coerce_number(text))


def coerce_value(raw: Any) -> Any:
    """The generous converter, exactly the table in 05-pipeline §①.

    Order matters: the yes/no tokens are checked first, which is why `"1"` is
    `True` and not `1`. Numeric *settings* never come through here — they are
    typed by the `Type` column and go through `coerce_number`.
    """
    if raw is None or isinstance(raw, (bool, int, float, list, tuple)):
        if isinstance(raw, (list, tuple)):
            return [str(v).strip() for v in raw]
        return raw
    text = str(raw).strip()
    lowered = text.lower()
    if lowered in TRUE_TOKENS:
        return True
    if lowered in FALSE_TOKENS:
        return False
    # Numbers first: `1,500,000` uses a comma that the CSV branch would
    # otherwise split into three tokens (09-test-plan §2.6).
    try:
        return coerce_number(text)
    except ValueError:
        pass
    if _SEPARATED.search(text):
        # 09-test-plan §2.6: `("gb;ie", ["GB","IE"])`. CSV cells that come
        # through the generous converter are country/region codes and
        # vocabularies, all conventionally upper-case — `coerce_csv` (the
        # typed path) still preserves case for `regions_enabled` etc.
        return [p.strip().upper() for p in _SEPARATED.split(text) if p.strip()]
    if _PLAIN_WORDS.match(text):
        # "Pre Seed" / "pre-seed" / "PRE_SEED" → pre_seed. Anything with digits
        # or punctuation (a pinned model id, a URL) is left exactly as typed.
        return re.sub(r"[\s\-/]+", "_", lowered).strip("_")
    return text


# ------------------------------------------------------------- constraints


def _bounds(name: str) -> tuple[float | None, float | None]:
    info = Settings.model_fields.get(name)
    if info is None:
        return None, None
    low = high = None
    for meta in info.metadata:
        if isinstance(meta, Ge):
            low = meta.ge
        elif isinstance(meta, Gt):
            low = meta.gt
        elif isinstance(meta, Le):
            high = meta.le
        elif isinstance(meta, Lt):
            high = meta.lt
    return low, high


def _fmt(value: Any) -> str:
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    if isinstance(value, list):
        return ", ".join(str(v) for v in value)
    return str(value)


def _error(raw: Any, problem: str, fallback: Any) -> str:
    return f'{"❌"} "{raw}" {problem} — using last good value {_fmt(fallback)}'


# ------------------------------------------------------------------ result


@dataclass
class StatusCell:
    tab: str
    column: str
    row: int
    text: str
    is_error: bool


@dataclass
class LoadResult:
    """The validated config plus everything the sheet needs to say about it.

    Unpacks as `cfg, errors = load_config(...)` to match 09-test-plan §2.6,
    while still carrying the status cells the renderer writes back.
    """

    config: Config
    errors: dict[str, str] = field(default_factory=dict)
    warnings: dict[str, str] = field(default_factory=dict)
    status_cells: list[StatusCell] = field(default_factory=list)
    used_last_good: bool = False
    seeded: list[str] = field(default_factory=list)
    # True when Fund Criteria was poison and vehicles were taken from code
    # defaults so a new last-good could be written (and the sheet tab rewritten).
    healed_fund_criteria: bool = False

    def __iter__(self) -> Iterator[Any]:
        yield self.config
        yield self.errors


# ------------------------------------------------------------- persistence


def save_snapshot(db: Any, cfg: Config, *, is_last_good: bool = True) -> str:
    """Store the validated config under its hash. Reproducibility, and the
    fallback a typo lands on tomorrow (03-data-model §3)."""
    from radar.store.db import now_iso

    cfg = cfg.model_copy(update={"sources": unique_sources(cfg.sources)})
    digest = cfg.hash()
    payload = json.dumps(cfg.model_dump(mode="json", exclude={"errors"}),
                         sort_keys=True, separators=(",", ":"))
    db.execute(
        """INSERT INTO config_snapshot(config_hash, config_json, is_last_good, created_at)
           VALUES (?,?,?,?)
           ON CONFLICT(config_hash) DO UPDATE SET
             config_json = excluded.config_json,
             is_last_good = excluded.is_last_good""",
        (digest, payload, 1 if is_last_good else 0, now_iso()),
    )
    if is_last_good:
        db.execute("UPDATE config_snapshot SET is_last_good = 0 WHERE config_hash != ?",
                   (digest,))
    return digest


def repair_duplicate_source_snapshot(
    db: Any, *, expected_hash: str | None = None,
    expected_cards: Sequence[tuple[str, str]] | None = None,
) -> dict[str, Any]:
    from radar.render.sheet import today_cards

    with db.tx():
        rows = db.query("SELECT config_hash, config_json FROM config_snapshot WHERE is_last_good=1")
        if len(rows) != 1:
            raise ValueError("duplicate-source repair requires exactly one active configuration")
        old_hash = rows[0]["config_hash"]
        if expected_hash is not None and old_hash != expected_hash:
            raise ValueError("active configuration changed since the repair was rehearsed")
        cfg = Config.model_validate(json.loads(rows[0]["config_json"]))
        sources = unique_sources(cfg.sources)
        removed = len(cfg.sources) - len(sources)
        if not removed:
            return {"duplicates_removed": 0, "old_hash": old_hash, "new_hash": old_hash, "score_rows_rekeyed": 0}
        legacy_payload = cfg.model_dump(mode="json", exclude={"errors": True, "sources": {"__all__": {"note"}}})
        legacy_hash = hashlib.sha256(json.dumps(legacy_payload, sort_keys=True, separators=(",", ":")).encode()).hexdigest()[:16]
        clean = cfg.model_copy(update={"sources": sources})
        new_hash = clean.hash()
        if old_hash not in {legacy_hash, new_hash} or load_last_good(db).hash() != new_hash:
            raise ValueError("configuration drift prevents duplicate-source repair")
        if new_hash != old_hash and db.scalar("SELECT COUNT(*) FROM score WHERE config_hash=?", (new_hash,)):
            raise ValueError("target score generation already exists; refusing to overwrite it")
        if expected_cards is None and old_hash != new_hash:
            raise ValueError("legacy-generation card baseline required before changing configuration identity")
        before = ([tuple(card) for card in expected_cards] if expected_cards is not None else
                  [(c.company_id, c.snapshot_hash()) for c in today_cards(db, cfg)])
        count = 0
        if new_hash != old_hash:
            count = db.execute("UPDATE score SET config_hash=? WHERE config_hash=?", (new_hash, old_hash)).rowcount
        save_snapshot(db, clean, is_last_good=True)
        after = [(c.company_id, c.snapshot_hash()) for c in today_cards(db, clean)]
        if after != before:
            raise ValueError("duplicate-source repair would change visible cards or QA snapshots")
        return {"duplicates_removed": removed, "old_hash": old_hash, "new_hash": new_hash, "score_rows_rekeyed": count}


def parse_snapshot(payload: str) -> Config | None:
    """Rebuild a Config from a stored JSON blob, overlaying new default sources.

    An old snapshot must not hide adapters added to `DEFAULT_SOURCES` after it
    was taken — Aryan's named early sources have to appear without a reseed.
    """
    try:
        cfg = Config.model_validate(json.loads(payload))
    except (ValidationError, ValueError, TypeError):
        return None
    cfg = cfg.model_copy(update={"sources": with_default_sources(list(cfg.sources))})
    return canonicalize_config(cfg)


def load_last_good(db: Any) -> Config | None:
    if db is None:
        return None
    row = db.one(
        "SELECT config_json FROM config_snapshot WHERE is_last_good = 1 "
        "ORDER BY created_at DESC LIMIT 1"
    )
    if row is None:
        return None
    return parse_snapshot(row["config_json"])


def with_default_sources(sources: Sequence[SourceConfig] | None) -> list[SourceConfig]:
    """Append any `DEFAULT_SOURCES` key the sheet (or snapshot) does not list.

    Existing Enabled flags are left alone, so a source Aryan turned off stays
    off. New defaults appear as enabled, which is how Founders Factory and
    UCL Ventures reach an already-seeded Sources tab.
    """
    from radar.config.defaults import DEFAULT_SOURCES

    out = [s.model_copy(deep=True) for s in unique_sources(list(sources or []))]
    have = {s.key for s in out}
    for source in DEFAULT_SOURCES:
        if source.key not in have:
            out.append(SourceConfig(
                key=source.key, track=source.track,
                enabled=source.enabled, note=source.note,
                url=source.url, funds=list(source.funds),
                ignore_robots=bool(source.ignore_robots),
                use_browser=bool(getattr(source, "use_browser", False)),
            ))
    return out


def _slug_identity(raw: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", (raw or "").strip().lower()).strip("_")


def identity_aliases() -> tuple[dict[str, str], dict[tuple[str, str], str]]:
    """Map human Fund Criteria labels onto the canonical keys scoring stores.

    The seeded tab writes `dsw` / `seis_fund`. Aryan's live tab used
    `DSW Ventures` / `DSW SEIS Fund`. Those landed as `dsw ventures` score
    rows, so Today treated them as a *new* fund and kept the old `dsw`
    watchlist cards (J25 / I23 leak after stage ① started reading the sheet).
    """
    from radar.config.defaults import default_config

    fund_alias: dict[str, str] = {}
    vehicle_alias: dict[tuple[str, str], str] = {}

    def add_fund(raw: str, key: str) -> None:
        text = (raw or "").strip().lower()
        if not text:
            return
        fund_alias[text] = key
        slug = _slug_identity(text)
        if slug:
            fund_alias[slug] = key

    for fund in default_config().funds:
        add_fund(fund.key, fund.key)
        add_fund(fund.name, fund.key)
        add_fund(fund.name.split()[0], fund.key)
        for vehicle in fund.vehicles:
            for raw in (vehicle.vehicle_key, vehicle.vehicle_name):
                text = (raw or "").strip().lower()
                if not text:
                    continue
                vehicle_alias[(fund.key, text)] = vehicle.vehicle_key
                slug = _slug_identity(text)
                if slug:
                    vehicle_alias[(fund.key, slug)] = vehicle.vehicle_key
    return fund_alias, vehicle_alias


def canonical_fund_key(raw: str, aliases: Mapping[str, str] | None = None) -> str:
    text = (raw or "").strip().lower()
    if not text:
        return text
    table = aliases if aliases is not None else identity_aliases()[0]
    return table.get(text) or table.get(_slug_identity(text)) or text


def canonicalize_config(cfg: Config) -> Config:
    """Rewrite fund/vehicle keys on a loaded config onto the canonical set."""
    fund_alias, vehicle_alias = identity_aliases()
    merged: dict[str, Fund] = {}
    remap: dict[str, str] = {}
    changed = False
    for fund in cfg.funds:
        key = canonical_fund_key(fund.key, fund_alias)
        remap[fund.key] = key
        if key != fund.key:
            changed = True
        vehicles: list[Vehicle] = []
        for vehicle in fund.vehicles:
            vk = (
                vehicle_alias.get((key, (vehicle.vehicle_key or "").strip().lower()))
                or vehicle_alias.get((key, _slug_identity(vehicle.vehicle_key)))
                or vehicle.vehicle_key
            )
            if vk != vehicle.vehicle_key or key != vehicle.fund_key:
                changed = True
                vehicle = vehicle.model_copy(update={"fund_key": key, "vehicle_key": vk})
            vehicles.append(vehicle)
        existing = merged.get(key)
        if existing is None:
            merged[key] = fund.model_copy(update={"key": key, "vehicles": vehicles})
        else:
            have = {v.vehicle_key for v in existing.vehicles}
            extra = [v for v in vehicles if v.vehicle_key not in have]
            if extra:
                existing.vehicles.extend(extra)
                changed = True

    if not changed and all(k == v for k, v in remap.items()):
        return cfg

    def remap_leaf(table: Mapping[str, Any] | None) -> dict[str, Any]:
        out: dict[str, Any] = {}
        for name, value in (table or {}).items():
            out[remap.get(name, name)] = value
        return out

    matrix: dict[str, dict[str, dict[str, int]]] = {}
    for attribute, values in (cfg.weights.matrix or {}).items():
        matrix[attribute] = {
            value: remap_leaf(per_fund)
            for value, per_fund in (values or {}).items()
        }
    importance = {
        attribute: remap_leaf(per_fund)
        for attribute, per_fund in (cfg.weights.importance or {}).items()
    }
    weights = cfg.weights.model_copy(update={"matrix": matrix, "importance": importance})
    return cfg.model_copy(update={"funds": list(merged.values()), "weights": weights})


def drop_legacy_website_qualifier(
    lists: Mapping[str, Any], db: Any = None,
) -> tuple[dict[str, Any], bool]:
    """Strip `website` from the admitting set until the Lists tab is rewritten."""
    data, stripped = drop_legacy_admitting_qualifiers(lists, db)
    return data, "website" in stripped


def drop_legacy_admitting_qualifiers(
    lists: Mapping[str, Any], db: Any = None,
) -> tuple[dict[str, Any], list[str]]:
    """Strip pre-J25 admitting tokens until each Lists-tab rewrite is stored.

    After the matching `_meta` flag is `1`, adding the token back is a
    deliberate Lists-tab edit and is left untouched.
    """
    data = dict(lists)
    quals = [str(q).strip() for q in (data.get("qualifiers") or [])]
    stripped: list[str] = []
    keep: list[str] = []
    for token in quals:
        drop = False
        for meta_key, name in LEGACY_NON_ADMITTING_QUALIFIERS:
            if token != name:
                continue
            already = db is not None and db.get_meta(meta_key) == "1"
            if already:
                break
            drop = True
            stripped.append(name)
            break
        if not drop:
            keep.append(token)
    if stripped:
        data["qualifiers"] = keep
    return data, stripped


def _with_legacy_qualifier_strips(cfg: Config, db: Any = None) -> Config:
    lists, stripped = drop_legacy_admitting_qualifiers(cfg.lists, db)
    if not stripped:
        return canonicalize_config(cfg)
    cfg = canonicalize_config(cfg.model_copy(update={"lists": lists}))
    if db is not None:
        save_snapshot(db, cfg, is_last_good=True)
    return cfg


_RUNTIME_NOTE = re.compile(
    r"^(?:RobotsDenied|SourceBlocked|LayoutChanged|HTTP \d{3})\b"
)


def _configured_note(key: str, raw: str) -> str:
    """Column H is also where a failed run writes its error. That is not the description."""
    if not _RUNTIME_NOTE.match(raw or ""):
        return raw
    from radar.config.defaults import DEFAULT_SOURCES

    return next((s.note for s in DEFAULT_SOURCES if s.key == key), "")


def _retire_companies_house(db: Any, cfg: Config, gateway: Any) -> Config:
    """Turn the register sweep off once. A later switch in the Control room sticks.

    Registering a company is not evidence of a startup. The morning run used
    to keep reading Companies House because the sheet still said TRUE.
    """
    if db is None:
        return cfg
    try:
        done = db.one("SELECT value FROM _meta WHERE key = ?", ("companies_house_retired",))
    except Exception:  # noqa: BLE001 - a database without _meta cannot record this
        return cfg
    if done:
        return cfg
    source = next((s for s in cfg.sources if s.key == "companies_house"), None)
    if source is None or not source.enabled:
        try:
            db.execute(
                "INSERT OR REPLACE INTO _meta(key, value) VALUES (?, ?)",
                ("companies_house_retired", "1"),
            )
            if hasattr(db, "commit"):
                db.commit()
        except Exception:  # noqa: BLE001
            pass
        return cfg
    from radar.admin.settings import apply_source

    try:
        apply_source(
            db, "companies_house", False,
            note="Off — registering a company is not a startup",
            gateway=gateway if gateway is not None else None,
        )
    except Exception:  # noqa: BLE001 - try again next run; don't hide the old config
        return cfg
    fresh = load_last_good(db)
    return fresh or cfg


def sheet_credentials_present() -> bool:
    sheet_id = os.environ.get("SHEET_ID") or os.environ.get("RADAR_SHEET_ID")
    return bool(sheet_id and os.environ.get("GOOGLE_SA_JSON"))


def load_runtime_config(
    db: Any = None, *, gateway: Any = None,
) -> tuple[Config, Any, list[str]]:
    """Stage ① for a real run: sheet if reachable, else last-good, else defaults.

    Never raises. A missing credential or a dead Sheets API is a warning and a
    fallback, not a stopped run (05-pipeline §1, 02-architecture §7).
    """
    from radar.config.defaults import default_config

    warnings: list[str] = []
    gw = gateway
    if gw is None and sheet_credentials_present():
        try:
            from radar.render.sheet import open_gateway

            gw = open_gateway()
        except Exception as exc:  # noqa: BLE001 — stage ① never kills the run
            warnings.append(f"sheet not opened: {type(exc).__name__}: {exc}")
            gw = None
    if gw is not None:
        try:
            from radar.render.sheet import read_sheet_state

            raw, _, _, _ = read_sheet_state(gw)
            loaded = load_config(raw, db=db)
            cfg = _with_legacy_qualifier_strips(loaded.config, db)
            if loaded.healed_fund_criteria:
                warnings.append(
                    "Fund Criteria was poisoned (Active landed in Vehicle key); "
                    "reseeding vehicles from code defaults"
                )
            elif loaded.used_last_good and "fund_criteria" in loaded.errors:
                warnings.append(loaded.errors["fund_criteria"])
            warnings.extend(
                f"{key}: {text}" for key, text in loaded.warnings.items()
            )
            return _retire_companies_house(db, cfg, gw), gw, warnings
        except Exception as exc:  # noqa: BLE001 — fall through to last-good
            warnings.append(f"sheet not read: {type(exc).__name__}: {exc}")
    cfg = load_last_good(db)
    if cfg is not None and funds_are_poisoned(cfg.funds):
        # Sheet unreachable and last-good still carries vehicle_key="yes" —
        # the Aug 2026 empty-Today failure. Heal here so a Google outage
        # cannot keep serving a poisoned shortlist forever.
        warnings.append(
            "last-good Fund Criteria is poisoned (vehicle_key looks like "
            "Active TRUE/FALSE); reseeding vehicles from code defaults"
        )
        healed = default_config().model_copy(
            update={
                "settings": cfg.settings,
                "weights": cfg.weights,
                "sources": with_default_sources(cfg.sources),
                "lists": cfg.lists,
            },
            deep=True,
        )
        healed = _with_legacy_qualifier_strips(healed, db)
        if db is not None:
            save_snapshot(db, healed, is_last_good=True)
        return _retire_companies_house(db, healed, gw), gw, warnings
    if cfg is not None:
        cfg = _with_legacy_qualifier_strips(cfg, db)
        return _retire_companies_house(db, cfg, gw), gw, warnings
    return _retire_companies_house(db, default_config(), gw), gw, warnings


# ------------------------------------------------------------- tab parsers


def _cell(row: Sequence[Any], index: int) -> str:
    if index < len(row) and row[index] is not None:
        return str(row[index]).strip()
    return ""


def _is_note(text: str) -> bool:
    return bool(text) and bool(_NOTE_CELL.match(text))


def structured_lists_defaults() -> dict[str, Any]:
    """Vocabularies plus the nested maps scoring actually reads.

    The Lists tab is columns of strings. Scoring also needs `sic_sector`
    `{exact, prefix}`, `outcode_region`, `qualifiers`, `discovery_edge`, …
    from `LISTS`. A sheet load that replaced the whole dict with column
    lists made `derive_sector` crash (`list.get`) and fell `qualifiers`
    back to the full vocabulary — including `website`, which is how Track B
    small businesses survived J25 once stage ① actually read the sheet.
    """
    from radar.config.defaults import LISTS

    out: dict[str, Any] = deepcopy(dict(LISTS))
    for name, values in DEFAULT_LISTS.items():
        out.setdefault(name, list(values))
    return out


def sic_map_from_columns(
    codes: Sequence[Any], sectors: Sequence[Any],
) -> dict[str, dict[str, str]] | None:
    """Rebuild `{exact, prefix}` from the Lists-tab paired columns.

    Five-or-more-character codes are exact SIC values; shorter ones are
    prefixes (`86` → healthcare). A leftover stringify of the nested map
    (`sic_sector` = `exact`/`prefix` with no codes) is ignored so the
    default map stays in force.
    """
    exact: dict[str, str] = {}
    prefix: dict[str, str] = {}
    for raw_code, raw_sector in zip(codes, sectors):
        code = str(raw_code or "").strip()
        sector = str(raw_sector or "").strip()
        if not code or not sector:
            continue
        if sector in {"exact", "prefix"}:
            return None
        digits = re.sub(r"\D", "", code)
        if len(digits) >= 5 or len(code) >= 5:
            exact[code] = sector
        else:
            prefix[code] = sector
    if not exact and not prefix:
        return None
    return {"exact": exact, "prefix": prefix}


def sic_columns_from_map(table: Any) -> tuple[list[str], list[str]]:
    """The inverse of `sic_map_from_columns`, for seeding the Lists tab."""
    if not isinstance(table, Mapping):
        return [], []
    nested = "exact" in table or "prefix" in table
    items: list[tuple[str, str]] = []
    if nested:
        items.extend((str(k), str(v)) for k, v in (table.get("exact") or {}).items())
        items.extend((str(k), str(v)) for k, v in (table.get("prefix") or {}).items())
    elif table and all(isinstance(v, str) for v in table.values()):
        items.extend((str(k), str(v)) for k, v in table.items())
    return [k for k, _ in items], [v for _, v in items]


def outcode_columns_from_map(table: Any) -> tuple[list[str], list[str]]:
    if not isinstance(table, Mapping):
        return [], []
    items = [(str(k), str(v)) for k, v in table.items() if not isinstance(v, Mapping)]
    return [k for k, _ in items], [v for _, v in items]


def parse_lists(grid: Sequence[Sequence[Any]]) -> dict[str, Any]:
    """The Lists tab: one column per vocabulary, header in row 1.

    Also carries the SIC → sector map and the ONS region map, as paired
    columns (`sic_code`/`sic_sector`, `region_ons`/`region_value`). Nested
    scoring maps that are not columns stay on the code defaults unless the
    paired columns actually contain rows.
    """
    out = structured_lists_defaults()
    if not grid:
        return out

    header = [str(c).strip() for c in grid[0]]
    columns: dict[str, list[str]] = {name: [] for name in header if name}
    for row in grid[1:]:
        for index, name in enumerate(header):
            if not name:
                continue
            value = _cell(row, index)
            if value:
                columns[name].append(value)

    for name, values in DEFAULT_LISTS.items():
        if columns.get(name):
            out[name] = list(columns[name])
        elif not out.get(name):
            # ponytail: 03-data-model §4 says vocabularies are read at runtime
            # and must not be hard-coded. They still need a value on the very
            # first run, before the Lists tab exists — this is the seed, and it
            # never wins over a populated tab.
            out[name] = list(values)

    rebuilt = sic_map_from_columns(
        columns.get("sic_code") or [], columns.get("sic_sector") or [],
    )
    if rebuilt:
        out["sic_sector"] = rebuilt

    ons = columns.get("region_ons") or []
    vals = columns.get("region_value") or []
    if ons and vals:
        mapping = {
            str(a).strip(): str(b).strip()
            for a, b in zip(ons, vals)
            if str(a).strip() and str(b).strip()
        }
        if mapping:
            out["outcode_region"] = mapping

    if columns.get("qualifiers"):
        out["qualifiers"] = list(columns["qualifiers"])
    return out


def vocab(lists: Mapping[str, Sequence[str]], name: str) -> tuple[str, ...]:
    return tuple(lists.get(name) or DEFAULT_LISTS.get(name, ()))


def parse_settings(
    grid: Sequence[Sequence[Any]],
    *,
    last_good: Config | None,
    lists: Mapping[str, Sequence[str]],
) -> tuple[dict[str, Any], dict[str, str], list[StatusCell]]:
    """Settings tab → a dict of overrides, plus per-key errors and status cells.

    Each key is validated on its own. One typo costs one value, and the message
    names the fallback that was used instead.
    """
    values: dict[str, Any] = {}
    errors: dict[str, str] = {}
    cells: list[StatusCell] = []
    good = last_good.settings if last_good else Settings()

    for offset, row in enumerate(grid[1:], start=2):
        key = _cell(row, 0)
        if not key or key.startswith("#"):
            continue
        raw = _cell(row, 1)
        type_hint = _cell(row, 2).lower()

        if raw == "":
            # Blank means "use the default" — never zero (05-pipeline §①).
            cells.append(StatusCell("Settings", SETTINGS_STATUS_COL, offset, OK, False))
            continue

        fallback = getattr(good, key, None)
        if fallback is None and key in Settings.model_fields:
            fallback = Settings.model_fields[key].get_default(call_default_factory=True)

        try:
            coerced = _coerce_setting(key, raw, type_hint, lists)
        except ValueError as exc:
            errors[key] = _error(raw, str(exc), fallback)
            cells.append(StatusCell("Settings", SETTINGS_STATUS_COL, offset,
                                    errors[key], True))
            if fallback is not None:
                values[key] = fallback
            continue

        try:
            Settings(**{key: coerced}) if key in Settings.model_fields else None
        except ValidationError:
            low, high = _bounds(key)
            span = f"{_fmt(low)}–{_fmt(high)}" if low is not None and high is not None else "range"
            errors[key] = _error(raw, f"is out of {span}", fallback)
            cells.append(StatusCell("Settings", SETTINGS_STATUS_COL, offset,
                                    errors[key], True))
            if fallback is not None:
                values[key] = fallback
            continue

        values[key] = coerced
        cells.append(StatusCell("Settings", SETTINGS_STATUS_COL, offset, OK, False))

    return values, errors, cells


def _coerce_setting(key: str, raw: str, type_hint: str,
                    lists: Mapping[str, Sequence[str]]) -> Any:
    """Type the cell from the `Type` column first, the model annotation second."""
    info = Settings.model_fields.get(key)
    annotation = info.annotation if info else None

    if type_hint.startswith("bool") or annotation is bool:
        return coerce_bool(raw)

    if type_hint.startswith("csv") or annotation == list[str]:
        return coerce_csv(raw)

    if type_hint.startswith("enum") or key == "max_stage":
        allowed = vocab(lists, "stage")
        canon = canon_enum(raw, allowed)
        if canon is None:
            hint = suggest_enum(raw, allowed)
            raise ValueError("is not a valid stage" + (f" — did you mean '{hint}'?" if hint else ""))
        return canon

    if type_hint.startswith("string") or (annotation is str and key != "max_stage"):
        return raw

    if type_hint.startswith(("int", "money", "0", "float")) or annotation in (int, float):
        number = coerce_number(raw)          # raises "… is not a number"
        if annotation is int and float(number) != int(number):
            raise ValueError("is not a whole number")
        return int(number) if annotation is int else float(number)

    return coerce_value(raw)


def default_vehicle_keys() -> frozenset[str]:
    """Canonical vehicle keys from code defaults — used to reject sheet poison."""
    from radar.config.defaults import default_config

    return frozenset(
        vehicle.vehicle_key
        for fund in default_config().funds
        for vehicle in fund.vehicles
    )


def fund_criteria_header_shift(grid: Sequence[Sequence[Any]]) -> str | None:
    """Detect Active?/YES sitting where Vehicle key belongs.

    Headers are otherwise ignored by the positional parser; this is the one
    place we read row 0 so a shifted tab cannot silently become last-good.
    """
    if not grid:
        return None
    header_b = _cell(grid[0], 1).strip().lower().rstrip("?")
    if header_b in _ACTIVE_HEADER_TOKENS or header_b in BOOLEAN_VEHICLE_TOKENS:
        return (
            "Fund Criteria column B looks like Active, not Vehicle key — "
            "columns are shifted; last-good was not updated"
        )
    header_a = _cell(grid[0], 0).strip().lower()
    if header_a and "fund" not in header_a and header_a in _ACTIVE_HEADER_TOKENS:
        return (
            "Fund Criteria column A is not Fund key — columns are shifted; "
            "last-good was not updated"
        )
    return None


def _vehicle_identity_is_poison(raw_vehicle: str, vehicle_key: str) -> bool:
    """True when Active YES/NO (or similar) was parsed as a vehicle key."""
    raw = (raw_vehicle or "").strip().lower()
    key = (vehicle_key or "").strip().lower()
    if raw in BOOLEAN_VEHICLE_TOKENS or key in BOOLEAN_VEHICLE_TOKENS:
        return True
    return False


def funds_are_poisoned(funds: Sequence[Fund]) -> bool:
    """True when any vehicle key is Active TRUE/FALSE residue."""
    for fund in funds:
        for vehicle in fund.vehicles:
            key = (vehicle.vehicle_key or "").strip().lower()
            if key in BOOLEAN_VEHICLE_TOKENS:
                return True
    return False


def fund_criteria_blocks_last_good(
    funds: Sequence[Fund],
    *,
    layout_error: str | None = None,
) -> str | None:
    """Refuse last-good promotion when Fund Criteria is layout-poisoned.

    Custom vehicle keys Aryan adds later are allowed; boolean tokens and the
    known Active-in-B signature are not.
    """
    if layout_error:
        return layout_error
    for fund in funds:
        for vehicle in fund.vehicles:
            key = (vehicle.vehicle_key or "").strip().lower()
            if key in BOOLEAN_VEHICLE_TOKENS:
                return (
                    f"Fund Criteria vehicle key '{vehicle.vehicle_key}' looks "
                    "like Active TRUE/FALSE — columns are shifted; "
                    "last-good was not updated"
                )
    return None


@dataclass
class HardGeoFault:
    """A HARD geography rule whose Geo values cell held an unrecognised value.

    Dropping the value is not safe for a HARD rule: if it was the only one the
    list ends up empty and the gate reads that as "no rule" (06-scoring §4.7).
    `load_config` therefore holds or blocks the vehicle instead.
    """

    values: list[str]
    cell: StatusCell


def parse_fund_criteria(
    grid: Sequence[Sequence[Any]],
    *,
    lists: Mapping[str, Sequence[str]],
    invalid_hard_geo: dict[tuple[str, str], HardGeoFault] | None = None,
) -> tuple[list[Fund], dict[str, str], list[StatusCell], str | None]:
    """One row per vehicle. Eleven of them by default (07-interfaces tab 4).

    Returns ``(funds, warnings, status_cells, layout_error)``. A non-None
    ``layout_error`` means the tab must not become last-good.

    ``invalid_hard_geo``, when given, is filled with one `HardGeoFault` per
    ``(fund_key, vehicle_key)`` whose HARD Geo values held an invalid entry, so
    the caller can fail that vehicle closed.
    """
    funds: dict[str, Fund] = {}
    warnings: dict[str, str] = {}
    cells: list[StatusCell] = []
    stages = vocab(lists, "stage")
    sectors = vocab(lists, "sector")
    geos = tuple(vocab(lists, "geography")) + tuple(vocab(lists, "gate_geography"))
    fund_alias, vehicle_alias = identity_aliases()
    layout_error = fund_criteria_header_shift(grid)
    data_rows_seen = 0
    rows_kept = 0

    for offset, row in enumerate(grid[1:], start=2):
        raw_fund = _cell(row, 0).strip()
        raw_vehicle = _cell(row, 1).strip()
        if not raw_fund or not raw_vehicle:
            continue
        data_rows_seen += 1
        fund_key = canonical_fund_key(raw_fund, fund_alias)
        vehicle_key = (
            vehicle_alias.get((fund_key, raw_vehicle.lower()))
            or vehicle_alias.get((fund_key, _slug_identity(raw_vehicle)))
            or raw_vehicle.lower()
        )

        notes: list[str] = []
        if _vehicle_identity_is_poison(raw_vehicle, vehicle_key):
            text = (
                f"❌ '{raw_vehicle}' is not a vehicle key (looks like Active "
                "TRUE/FALSE) — row ignored; fix column order"
            )
            cells.append(StatusCell(
                "Fund Criteria", FUND_CRITERIA_STATUS_COL, offset, text, True,
            ))
            warnings[f"{fund_key}.{raw_vehicle.lower()}"] = text
            if layout_error is None:
                layout_error = (
                    "Fund Criteria has Active TRUE/FALSE in the Vehicle key "
                    "column — last-good was not updated"
                )
            continue

        raw_rejects = _cell(row, 12)
        for part in re.split(r"\s*·\s*|\s*;\s*", raw_rejects):
            part = part.strip().strip("`")
            if not part or ":" not in part:
                continue
            name = part.split(":", 1)[0].strip()
            if name not in HARD_REJECT_KEYS:
                # Never an error. Warn and ignore (07-interfaces tab 4).
                notes.append(f"⚠️ unknown hard-reject key '{name}' ignored")

        stage_min = _enum_or_note(_cell(row, 5), stages, "stage", notes)
        stage_max = _enum_or_note(_cell(row, 6), stages, "stage", notes)
        geo_rejected: list[str] = []
        geo_values = _enum_list(_cell(row, 10), geos, "geo value", notes,
                                rejected=geo_rejected)
        sectors_plus = _enum_list(_cell(row, 13), sectors, "sector", notes)
        sectors_minus = _enum_list(_cell(row, 14), sectors, "sector", notes)

        try:
            active = coerce_bool(_cell(row, 4))
        except ValueError:
            notes.append(f"⚠️ '{_cell(row, 4)}' is not TRUE/FALSE — treated as TRUE")
            active = True

        geo_rule = (_cell(row, 9) or "HARD").upper()
        if geo_rule not in {"HARD", "SOFT"}:
            notes.append(f"⚠️ geo rule '{geo_rule}' unknown — treated as HARD")
            geo_rule = "HARD"
        hard_geo_rejected = geo_rejected if geo_rule == "HARD" else []
        if hard_geo_rejected:
            # Still never an error that stops the run (07-interfaces tab 4),
            # but a HARD rule must not be loosened by a typo either.
            notes.append(
                "❌ HARD geography rule has invalid value(s) "
                + ", ".join(f"'{v}'" for v in hard_geo_rejected)
                + " — the rule is not loosened; fix the cell"
            )

        vehicle = Vehicle(
            fund_key=fund_key,
            vehicle_key=vehicle_key,
            fund_name=_cell(row, 2) or fund_key,
            vehicle_name=_cell(row, 3) or vehicle_key,
            active=active,
            stage_min=stage_min,
            stage_max=stage_max,
            cheque_min=_money_or_none(_cell(row, 7), notes, "cheque min"),
            cheque_max=_money_or_none(_cell(row, 8), notes, "cheque max"),
            geo_rule=geo_rule,
            geo_values=geo_values,
            max_age_years=_int_or_none(_cell(row, 11), notes, "max age"),
            hard_rejects=raw_rejects,
            sectors_plus=sectors_plus,
            sectors_minus=sectors_minus,
            one_liner=_cell(row, 15),
            warnings=notes,
        )

        fund = funds.get(fund_key)
        if fund is None:
            fund = funds[fund_key] = Fund(key=fund_key, name=vehicle.fund_name)
        fund.vehicles.append(vehicle)
        rows_kept += 1

        text = " · ".join(notes) if notes else OK
        cell = StatusCell("Fund Criteria", FUND_CRITERIA_STATUS_COL, offset,
                          text, bool(notes))
        cells.append(cell)
        if notes:
            warnings[f"{fund_key}.{vehicle_key}"] = text
        if hard_geo_rejected and invalid_hard_geo is not None:
            invalid_hard_geo[(fund_key, vehicle_key)] = HardGeoFault(
                list(hard_geo_rejected), cell)

    if data_rows_seen and rows_kept == 0 and layout_error is None:
        layout_error = (
            "Fund Criteria rows were all invalid — last-good was not updated"
        )

    return list(funds.values()), warnings, cells, layout_error


def _enum_or_note(raw: str, allowed: Sequence[str], label: str,
                  notes: list[str]) -> str | None:
    if not raw or _is_note(raw):
        return None
    canon = canon_enum(raw, tuple(allowed))
    if canon is None:
        hint = suggest_enum(raw, tuple(allowed))
        notes.append(f"⚠️ '{raw}' is not a {label}" + (f" — did you mean '{hint}'?" if hint else ""))
        return None
    return canon


def _enum_list(raw: str, allowed: Sequence[str], label: str,
               notes: list[str], rejected: list[str] | None = None) -> list[str]:
    out: list[str] = []
    for part in coerce_csv(raw):
        if _is_note(part):
            continue                      # "*(agnostic)*" is a comment, not a value
        canon = canon_enum(part, tuple(allowed))
        if canon is None:
            if rejected is not None:
                rejected.append(part)
            hint = suggest_enum(part, tuple(allowed))
            notes.append(f"⚠️ '{part}' is not a {label}"
                         + (f" — did you mean '{hint}'?" if hint else ""))
            continue
        out.append(canon)
    return out


def _money_or_none(raw: str, notes: list[str], label: str) -> float | None:
    if not raw or _is_note(raw):
        return None
    try:
        return float(coerce_number(raw))
    except ValueError:
        notes.append(f"⚠️ {label} '{raw}' is not a number — ignored")
        return None


def _int_or_none(raw: str, notes: list[str], label: str) -> int | None:
    value = _money_or_none(raw, notes, label)
    return int(value) if value is not None else None


def parse_weights(
    grid: Sequence[Sequence[Any]],
    *,
    fund_keys: Mapping[str, str],
    lists: Mapping[str, Sequence[str]],
    last_good: Config | None,
) -> tuple[Weights, dict[str, str], list[StatusCell]]:
    """Two blocks, two tables, two functions.

    Block 1 (0–4) feeds `matrix_value()`. Block 2, under the
    `ATTRIBUTE IMPORTANCE` banner (0–10), feeds `attribute_weight()`. A blank
    importance cell means 1, not 0 — so it is simply not written, and the
    model's own default supplies the 1.
    """
    from radar.render.formatting import IMPORTANCE_BANNER

    weights = Weights()
    warnings: dict[str, str] = {}
    cells: list[StatusCell] = []
    good = last_good.weights if last_good else None

    if not grid:
        return weights, warnings, cells

    header = [str(c).strip() for c in grid[0]]
    matrix_funds = _fund_columns(header, fund_keys, start=2)

    banner_at = None
    for index, row in enumerate(grid):
        if _cell(row, 0).strip().upper() == IMPORTANCE_BANNER:
            banner_at = index
            break

    attribute: str | None = None
    end = banner_at if banner_at is not None else len(grid)
    for offset in range(1, end):
        row = grid[offset]
        raw_attr = _cell(row, 0)
        if raw_attr:
            attribute = ATTRIBUTE_ALIASES.get(
                re.sub(r"[\s\-/]+", "_", raw_attr.strip().lower()))
        category = _cell(row, 1)
        if attribute is None or not category:
            continue

        allowed = vocab(lists, ATTRIBUTE_VOCAB_KEY.get(attribute, attribute))
        value = canon_enum(category, allowed)
        notes: list[str] = []
        if value is None:
            hint = suggest_enum(category, allowed)
            notes.append(f"⚠️ '{category}' is not a known {attribute} value"
                         + (f" — did you mean '{hint}'?" if hint else ""))
        else:
            for index, key in matrix_funds.items():
                raw = _cell(row, index)
                try:
                    parsed = coerce_weight(raw)
                except ValueError:
                    parsed = None
                    notes.append(f"⚠️ '{raw}' is not a number — ignored")
                if parsed is None:
                    continue
                if not 0 <= parsed <= 4:
                    fallback = (good.matrix_value(attribute, value, key) if good else None)
                    notes.append(_error(raw, "is outside 0–4",
                                        fallback if fallback is not None else 0))
                    parsed = float(fallback) if fallback is not None else 0.0
                weights.matrix.setdefault(attribute, {}).setdefault(value, {})[key] = int(parsed)

        policy_raw = _cell(row, 6)
        if policy_raw:
            policy = canon_enum(policy_raw, UNKNOWN_POLICIES)
            if policy is None:
                notes.append(f"⚠️ unknown policy '{policy_raw}' — using neutral")
            else:
                weights.unknown_policy[attribute] = policy

        text = " · ".join(notes) if notes else OK
        cells.append(StatusCell("Scoring Weights", WEIGHTS_STATUS_COL, offset + 1,
                                text, bool(notes)))
        if notes:
            warnings[f"matrix.{attribute}.{category}"] = text

    if banner_at is None:
        return weights, warnings, cells

    importance_funds: dict[int, str] = {}
    for offset in range(banner_at + 1, len(grid)):
        row = grid[offset]
        first = _cell(row, 0)
        if not first:
            continue
        if first.lower() == "attribute":
            importance_funds = _fund_columns(
                [str(c).strip() for c in row], fund_keys, start=1)
            continue
        if not importance_funds:
            importance_funds = _fund_columns(list(header), fund_keys, start=1)
        attribute = ATTRIBUTE_ALIASES.get(re.sub(r"[\s\-/]+", "_", first.strip().lower()))
        if attribute is None:
            continue
        notes = []
        for index, key in importance_funds.items():
            raw = _cell(row, index)
            try:
                parsed = coerce_weight(raw)
            except ValueError:
                notes.append(f"⚠️ '{raw}' is not a number — ignored")
                continue
            if parsed is None:
                continue                  # blank means 1, supplied by the model
            if not 0 <= parsed <= 10:
                fallback = good.attribute_weight(attribute, key) if good else 1
                notes.append(_error(raw, "is outside 0–10", fallback))
                parsed = float(fallback)
            weights.importance.setdefault(attribute, {})[key] = int(parsed)
        text = " · ".join(notes) if notes else OK
        cells.append(StatusCell("Scoring Weights", WEIGHTS_STATUS_COL, offset + 1,
                                text, bool(notes)))
        if notes:
            warnings[f"importance.{attribute}"] = text

    return weights, warnings, cells


def _fund_columns(header: Sequence[str], fund_keys: Mapping[str, str],
                  *, start: int) -> dict[int, str]:
    """Map the `DSW | Northstar | Outward | Anticus` header cells to fund keys.

    The keys come from the Fund Criteria tab, so adding a fifth fund there is
    all it takes to add a fifth column here.
    """
    out: dict[int, str] = {}
    for index in range(start, len(header)):
        name = header[index].strip()
        if not name or name.lower() in {"unknown policy", "notes", "status", "category"}:
            continue
        key = fund_keys.get(name.strip().lower())
        if key is None:
            key = fund_keys.get(re.sub(r"[\s\-]+", "_", name.strip().lower()))
        if key is None and re.fullmatch(r"[a-z_]+", name.lower()):
            key = name.lower()
        if key:
            out[index] = key
    return out


def parse_sources(grid: Sequence[Sequence[Any]]) -> list[SourceConfig]:
    """`Enabled` is user-editable so Aryan can switch a noisy source off."""
    out: list[SourceConfig] = []
    for row in grid[1:]:
        name = _cell(row, 0)
        if not name:
            continue
        # ponytail: 07-interfaces tab 8 shows a display name in column A. The
        # adapter key is its snake_case form, which round-trips for every key
        # in 04-sources.
        key = re.sub(r"[^a-z0-9]+", "_", name.strip().lower()).strip("_")
        track = (_cell(row, 1) or "A").upper()
        try:
            enabled = coerce_bool(_cell(row, 2))
        except ValueError:
            enabled = True
        funds = [f.strip().lower() for f in re.split(r"[,\s]+", _cell(row, 9) or "") if f.strip()]
        try:
            ignore_robots = coerce_bool(_cell(row, 10))
        except ValueError:
            ignore_robots = False
        try:
            use_browser = coerce_bool(_cell(row, 11))
        except ValueError:
            use_browser = False
        out.append(SourceConfig(key=key, track=track if track in {"A", "B"} else "A",
                                enabled=enabled, note=_configured_note(key, _cell(row, 7)),
                                url=(_cell(row, 8) or "").strip(), funds=funds,
                                ignore_robots=ignore_robots, use_browser=use_browser))
    return out


# ------------------------------------------------------------------- entry


def _fail_closed_hard_geography(
    funds: Sequence[Fund],
    faults: Mapping[tuple[str, str], HardGeoFault],
    last_good: Config | None,
    warnings: dict[str, str],
    errors: dict[str, str],
) -> bool:
    """Fail closed every vehicle whose HARD geography rule held an invalid value.

    The vehicle is replaced, in place, by its last valid configuration. With no
    usable one (never seen, or itself a HARD rule with no values) it is blocked:
    `active=False`, so it is not scored, rather than left as an empty rule the
    gate would read as "no rule". Either way the outcome is written next to the
    invalid value in the status cell and the run warnings, and the result goes
    in `errors` so the config is not promoted to last-good. Geography policy and
    values are untouched. Returns True when any vehicle was held.
    """
    prior = {
        (v.fund_key, v.vehicle_key): v
        for v in (last_good.all_vehicles() if last_good else [])
    }
    held_any = False
    for fund in funds:
        for index, vehicle in enumerate(fund.vehicles):
            key = (vehicle.fund_key, vehicle.vehicle_key)
            fault = faults.get(key)
            if fault is None:
                continue
            previous = prior.get(key)
            if previous is not None and not (
                    previous.geo_rule == "HARD" and not previous.geo_values):
                fund.vehicles[index] = previous.model_copy(deep=True)
                outcome = "vehicle held at its last valid configuration"
                held_any = True
            else:
                fund.vehicles[index] = vehicle.model_copy(update={"active": False})
                outcome = ("vehicle BLOCKED (not scored): no last valid "
                           "configuration to fall back on")
            label = f"{key[0]}.{key[1]}"
            values = ", ".join(f"'{v}'" for v in fault.values)
            fault.cell.text = f"{fault.cell.text} · ❌ {outcome}"
            fault.cell.is_error = True
            warnings[label] = fault.cell.text
            errors[f"fund_criteria.{label}.geo_values"] = (
                f"❌ {label}: HARD geography value(s) {values} invalid — {outcome}"
            )
    return held_any


def load_config(raw: Mapping[str, Sequence[Sequence[Any]]], db: Any = None) -> LoadResult:
    """Read, coerce, validate, fall back, and report — in that order.

    Returns a `LoadResult`, which unpacks as `cfg, errors` for the test-plan
    signature. A bad cell never raises: the offending field falls back to the
    last known-good value and the reason is written into the sheet.
    """
    last_good = load_last_good(db) if db is not None else None

    lists = parse_lists(raw.get("Lists") or [])
    hard_geo_faults: dict[tuple[str, str], HardGeoFault] = {}
    funds, fund_warnings, criteria_cells, layout_error = parse_fund_criteria(
        raw.get("Fund Criteria") or [], lists=lists,
        invalid_hard_geo=hard_geo_faults)

    fund_alias, _ = identity_aliases()
    fund_keys: dict[str, str] = dict(fund_alias)
    for fund in funds:
        fund_keys[fund.key] = fund.key
        fund_keys[fund.name.strip().lower()] = fund.key
        fund_keys[fund.name.split()[0].strip().lower()] = fund.key

    weights, weight_warnings, weight_cells = parse_weights(
        raw.get("Scoring Weights") or [], fund_keys=fund_keys, lists=lists,
        last_good=last_good)

    overrides, errors, settings_cells = parse_settings(
        raw.get("Settings") or [], last_good=last_good, lists=lists)

    block = fund_criteria_blocks_last_good(funds, layout_error=layout_error)
    healed_from_defaults = False
    used_last_good = False
    if block:
        prior_ok = (
            last_good is not None
            and last_good.funds
            and not funds_are_poisoned(last_good.funds)
        )
        if prior_ok:
            funds = list(last_good.funds)
            used_last_good = True
            errors["fund_criteria"] = f"❌ {block}"
        else:
            # Sheet is poison and last-good is missing or also poison — the
            # live Aug 2026 failure mode. Fall back to code defaults and allow
            # them to become the new last-good so Today can recover.
            from radar.config.defaults import default_config

            funds = list(default_config().funds)
            healed_from_defaults = True
            fund_warnings["fund_criteria"] = (
                f"⚠️ {block}; reseeding vehicles from code defaults"
            )
    elif hard_geo_faults:
        # A HARD rule with an invalid value must fail closed: hold the vehicle
        # at its last valid configuration, or block it. Never empty the rule.
        if _fail_closed_hard_geography(
                funds, hard_geo_faults, last_good, fund_warnings, errors):
            used_last_good = True

    sources = parse_sources(raw.get("Sources") or [])
    if not sources:
        sources = list(last_good.sources) if last_good else []
    sources = with_default_sources(sources)

    try:
        settings = Settings(**overrides)
    except ValidationError as exc:
        # Every individual field already validated, so this can only be a
        # cross-field rule. Fall back wholesale, exactly as 05-pipeline ①.
        if last_good is None:
            raise
        settings = last_good.settings
        used_last_good = True
        errors["settings"] = f"❌ {exc.error_count()} settings could not be validated together"

    cfg = canonicalize_config(Config(
        settings=settings,
        funds=funds or (last_good.funds if last_good else []),
        weights=weights if (weights.matrix or weights.importance)
        else (last_good.weights if last_good else weights),
        sources=sources,
        lists=dict(lists),
        errors=sorted(errors.values()),
    ))

    if db is not None and not errors:
        save_snapshot(db, cfg, is_last_good=True)

    warnings = {**fund_warnings, **weight_warnings}
    return LoadResult(
        config=cfg,
        errors=errors,
        warnings=warnings,
        status_cells=settings_cells + criteria_cells + weight_cells,
        used_last_good=used_last_good,
        healed_fund_criteria=healed_from_defaults,
    )
