"""Backend independence from Hermes.

Three seams, one migration goal: `doctor` validates the provider that is
actually selected (runtime marker or env default), Telegram delivery honours
the same marker rather than only `RADAR_AGENT_PROVIDER`, and the installer can
build a Codex-only host with `INSTALL_HERMES=0` without touching the Hermes
rollback path.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest
from click.testing import CliRunner

from radar.notify import telegram
from radar.store.db import Db

ROOT = Path(__file__).resolve().parents[2]
INSTALLER = ROOT / "deploy" / "install.sh"


def _cli(args, **kw):
    from radar.cli import cli

    return CliRunner().invoke(cli, args, obj={}, **kw)


def _doctor_rows(tmp_path) -> dict:
    path = tmp_path / "radar.db"
    Db(path).migrate()
    out = _cli(["--db", str(path), "--json", "doctor"]).output
    return {row["check"]: row for row in json.loads(out)}


def _select_codex(tmp_path, monkeypatch):
    """Write the runtime marker the Control room activation writes."""
    import os

    state = Path(os.environ["RADAR_PROVIDER_STATE"])
    state.write_text(json.dumps({"version": 1, "provider": "codex"}))
    monkeypatch.delenv("RADAR_AGENT_PROVIDER", raising=False)
    monkeypatch.delenv("LLM_PROVIDER", raising=False)


# ------------------------------------------------------------------- doctor


def test_doctor_still_requires_hermes_under_the_default_provider(tmp_path, monkeypatch):
    monkeypatch.delenv("RADAR_AGENT_PROVIDER", raising=False)
    monkeypatch.delenv("LLM_PROVIDER", raising=False)
    monkeypatch.setattr("radar.qa.today.resolve_hermes_binary", lambda: None)

    rows = _doctor_rows(tmp_path)
    assert rows["agent provider selection"]["ok"] is True
    assert "qa=hermes" in rows["agent provider selection"]["detail"]
    assert rows["hermes binary"]["ok"] is False
    assert "required" in rows["hermes binary"]["detail"]
    assert "codex binary" not in rows


def test_doctor_checks_codex_and_not_hermes_when_marker_selects_codex(tmp_path, monkeypatch):
    _select_codex(tmp_path, monkeypatch)
    monkeypatch.setattr("radar.agents.codex.resolve_codex_binary",
                        lambda: "/usr/local/bin/founder-radar-codex")
    # Hermes being absent must not fail anything under a Codex selection.
    monkeypatch.setattr("radar.qa.today.resolve_hermes_binary", lambda: None)

    rows = _doctor_rows(tmp_path)
    assert "qa=codex" in rows["agent provider selection"]["detail"]
    assert rows["codex binary"]["ok"] is True
    assert rows["codex binary"]["detail"] == "/usr/local/bin/founder-radar-codex"
    assert rows["hermes binary"]["ok"] is True
    assert "not required" in rows["hermes binary"]["detail"]


def test_doctor_flags_a_missing_codex_binary_when_codex_is_selected(tmp_path, monkeypatch):
    _select_codex(tmp_path, monkeypatch)
    monkeypatch.setattr("radar.agents.codex.resolve_codex_binary", lambda: None)

    rows = _doctor_rows(tmp_path)
    assert rows["codex binary"]["ok"] is False
    assert "CODEX_BIN" in rows["codex binary"]["detail"]


def test_doctor_reports_a_corrupt_provider_marker(tmp_path, monkeypatch):
    import os

    Path(os.environ["RADAR_PROVIDER_STATE"]).write_text("{not json")
    rows = _doctor_rows(tmp_path)
    assert rows["agent provider selection"]["ok"] is False


# ------------------------------------------------------- telegram delivery


def test_provider_marker_selects_bot_api_without_env_override(tmp_path, monkeypatch):
    """The marker file, not only RADAR_AGENT_PROVIDER, must route delivery."""
    _select_codex(tmp_path, monkeypatch)
    calls = []
    monkeypatch.setattr(telegram, "hermes_transport", lambda text: calls.append("hermes") or True)
    monkeypatch.setattr(telegram, "bot_api_transport", lambda text: calls.append("bot") or True)
    assert telegram.send_message("Today's review is ready")
    assert calls == ["bot"]


def test_corrupt_provider_marker_falls_back_to_hermes_transport(tmp_path, monkeypatch):
    import os

    Path(os.environ["RADAR_PROVIDER_STATE"]).write_text("{not json")
    monkeypatch.delenv("RADAR_AGENT_PROVIDER", raising=False)
    calls = []
    monkeypatch.setattr(telegram, "hermes_transport", lambda text: calls.append("hermes") or True)
    monkeypatch.setattr(telegram, "bot_api_transport", lambda text: calls.append("bot") or True)
    assert telegram.send_message("Ready")
    assert calls == ["hermes"]


# ----------------------------------------------------------------- installer


def test_installer_makes_hermes_explicitly_optional():
    installer = INSTALLER.read_text()
    assert 'INSTALL_HERMES="${INSTALL_HERMES:-1}"' in installer
    # Hermes discovery, skill/plugin install and ACL wiring are all gated;
    # the default path is byte-for-byte the old behaviour.
    for gated in (
        'if [ "$INSTALL_HERMES" = 1 ]; then\n  pick_hermes_home',
        'if [ "$INSTALL_HERMES" = 1 ] && [ -f "$UNIT_DIR/hermes-gateway.service" ]; then',
        'if [ "$INSTALL_HERMES" = 1 ] && [ -n "$HERMES_HOME" ] && [ -d "$HERMES_HOME/.hermes" ]; then\n'
        '  install_skill "$HERMES_HOME" "$HERMES_USER"',
        'elif [ "$INSTALL_HERMES" = 1 ]; then\n  say "no ~/.hermes yet',
    ):
        assert gated in installer
    # Rollback plumbing is not relaxed: the root-owned helpers and their
    # sudoers rules are installed in both modes.
    assert "founder-radar-hermes-acl" in installer
    assert "founder-radar-hermes-owner" in installer
    assert '"$LIBEXEC/hermes-acl.sh"' in installer


def test_installer_does_not_install_or_enable_the_broker_unit():
    installer = INSTALLER.read_text()
    assert "founder-radar-action-broker" not in installer
    assert "action-broker.enabled" not in installer
    # Still exactly one Telegram gateway unit, still armed off by default.
    assert installer.count("founder-radar-telegram-gateway.service") == 1
    assert "telegram-gateway.enabled" not in installer
    assert "systemctl enable --now founder-radar-telegram-gateway" not in installer


def test_installer_shell_syntax_still_parses():
    subprocess.run(["bash", "-n", str(INSTALLER)], check=True)


# -------------------------------------------------------- broker unit source


def test_broker_unit_is_prepared_armed_off_and_hardened():
    unit_path = ROOT / "deploy" / "founder-radar-action-broker.service"
    unit = unit_path.read_text()
    # Inert until an operator provisions the bridge identity and arms it.
    assert "ConditionPathExists=/etc/founder-radar/action-broker.enabled" in unit
    assert "ConditionPathExists=/etc/founder-radar/action-broker.conf" in unit
    assert "ExecStart=/usr/local/bin/founder-radar-action-broker" in unit
    assert "User=radar" in unit
    assert "Group=radarbridge" in unit
    for directive in ("NoNewPrivileges=true", "PrivateTmp=true", "ProtectHome=true",
                      "ProtectSystem=strict", "UMask=0077"):
        assert directive in unit
    # The private journal lives outside the shared data/ tree (Hermes ACL
    # repair widens access there), and no Telegram token or poller exists here.
    assert "/var/lib/founder-radar-broker" in unit
    assert "/opt/founder-radar/data/broker" not in unit
    assert "TELEGRAM_BOT_TOKEN=" not in unit
    assert "telegram_gateway" not in unit
    assert "getUpdates" not in unit
