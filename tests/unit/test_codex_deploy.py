import importlib.util
import os
from pathlib import Path
import subprocess
from types import SimpleNamespace

import pytest


ROOT = Path(__file__).resolve().parents[2]
UNITS = (
    "founder-radar.service",
    "founder-radar-web.service",
    "founder-radar-chatgpt-actions.service",
    "founder-radar-telegram-gateway.service",
)


@pytest.fixture
def preflight():
    spec = importlib.util.spec_from_file_location("codex_preflight", ROOT / "deploy/codex-preflight.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_provider_defaults_stay_hermes_and_anthropic():
    template = (ROOT / ".env.example").read_text()
    assert "\nLLM_PROVIDER=anthropic\n" in template
    assert "\nRADAR_AGENT_PROVIDER=hermes\n" in template
    assert "\nCODEX_BIN=\n" in template
    assert "\nCODEX_HOME=/var/lib/founder-radar-codex\n" in template


def test_installer_creates_private_runtime_and_installs_only_gateway():
    installer = (ROOT / "deploy/install.sh").read_text()
    assert 'CODEX_HOME_DIR="${CODEX_HOME_DIR:-/var/lib/founder-radar-codex}"' in installer
    assert 'install -d -o "$APP_USER" -g "$APP_USER" -m 700 "$CODEX_HOME_DIR"' in installer
    assert 'if [ -L "$CODEX_HOME_DIR" ]; then' in installer
    assert 'setfacl -b -k "$CODEX_HOME_DIR"' in installer
    assert 'chmod 700 "$CODEX_HOME_DIR"' in installer
    assert installer.index('setfacl -b -k "$CODEX_HOME_DIR"') > installer.index("apt-get install")
    assert "$ROOT/data/codex" not in installer
    assert 'install -o root -g root -m 644 "$HERE/codex-preflight.py" "$LIBEXEC/codex-preflight.py"' in installer
    assert installer.count("founder-radar-telegram-gateway.service") == 1
    assert "telegram-gateway.enabled" not in installer
    assert "@openai/codex@latest" not in installer
    assert "npm install" not in installer
    assert "--require-hashes -r deploy/requirements.lock" in installer


@pytest.mark.parametrize("name", UNITS)
def test_services_wire_codex_without_relaxing_filesystem(name):
    unit = (ROOT / "deploy" / name).read_text()
    assert "EnvironmentFile=/opt/founder-radar/.env" in unit
    assert "Environment=CODEX_HOME=/var/lib/founder-radar-codex" in unit
    assert "Environment=CODEX_BIN=/usr/local/bin/founder-radar-codex" in unit
    assert "ExecStartPre=/opt/founder-radar/venv/bin/python /usr/local/libexec/founder-radar/codex-preflight.py" in unit
    assert "ProtectSystem=strict" in unit
    assert "ReadWritePaths=/opt/founder-radar/data /opt/founder-radar/logs" in unit
    assert "/var/lib/founder-radar-codex" in [
        line for line in unit.splitlines() if line.startswith("ReadWritePaths=")
    ][0]
    assert "User=radar" in unit
    assert "Group=radar" in unit
    assert "RADAR_AGENT_PROVIDER=codex" not in unit
    assert "LLM_PROVIDER=codex" not in unit


@pytest.mark.parametrize("name", UNITS)
def test_units_declare_canonical_codex_bin_default(name):
    unit = (ROOT / "deploy" / name).read_text()
    assert "Environment=CODEX_BIN=/usr/local/bin/founder-radar-codex" in unit


def test_installer_provisions_codex_bin_only_when_blank():
    installer = (ROOT / "deploy/install.sh").read_text()
    assert "grep -q '^CODEX_BIN=' \"$ENV_FILE\"" in installer
    assert "sed -i 's|^CODEX_BIN=.*|CODEX_BIN=/usr/local/bin/founder-radar-codex|' \"$ENV_FILE\"" in installer
    assert 'echo "CODEX_BIN=/usr/local/bin/founder-radar-codex" >> "$ENV_FILE"' in installer


def installer_codex_bin_block() -> str:
    lines = (ROOT / "deploy/install.sh").read_text().splitlines()
    start = next(i for i, line in enumerate(lines) if "grep -q '^CODEX_BIN='" in line)
    end = next(i for i, line in enumerate(lines[start:], start) if line == "fi" and i > start + 1)
    return "\n".join(lines[start : end + 1])


@pytest.mark.parametrize("contents", ["CODEX_BIN=\n", "CODEX_HOME=/var/lib/founder-radar-codex\n"])
def test_installer_codex_bin_provisioning_fills_blank(tmp_path, contents):
    env_file = tmp_path / ".env"
    env_file.write_text(contents)
    subprocess.run(
        ["bash", "-c", f'ENV_FILE="{env_file}"\nsay() {{ :; }}\n{installer_codex_bin_block()}'],
        check=True,
    )
    assert "CODEX_BIN=/usr/local/bin/founder-radar-codex" in env_file.read_text()


def test_installer_codex_bin_provisioning_keeps_operator_value(tmp_path):
    env_file = tmp_path / ".env"
    env_file.write_text("CODEX_BIN=/opt/custom/codex\n")
    subprocess.run(
        ["bash", "-c", f'ENV_FILE="{env_file}"\nsay() {{ :; }}\n{installer_codex_bin_block()}'],
        check=True,
    )
    assert env_file.read_text() == "CODEX_BIN=/opt/custom/codex\n"


def test_gateway_is_explicitly_armed_and_hardened():
    unit = (ROOT / "deploy/founder-radar-telegram-gateway.service").read_text()
    assert "ExecStart=/opt/founder-radar/venv/bin/python -m radar.notify.telegram_gateway" in unit
    assert "ConditionPathExists=/etc/founder-radar/telegram-gateway.enabled" in unit
    for directive in ("NoNewPrivileges=true", "PrivateTmp=true", "ProtectHome=true", "UMask=0077"):
        assert directive in unit
    assert "hermes.env" not in unit
    assert "ExecStartPre=+" not in unit
    assert "TELEGRAM_BOT_TOKEN=" not in unit


@pytest.mark.parametrize("provider_key", ["RADAR_AGENT_PROVIDER", "LLM_PROVIDER"])
def test_codex_requires_explicit_cli_for_either_provider(preflight, monkeypatch, capsys, provider_key):
    monkeypatch.setenv("RADAR_AGENT_PROVIDER", "hermes")
    monkeypatch.setenv("LLM_PROVIDER", "anthropic")
    monkeypatch.setenv(provider_key, "codex")
    monkeypatch.delenv("CODEX_BIN", raising=False)
    assert preflight.main() == 1
    assert "explicit absolute executable" in capsys.readouterr().err


def test_existing_install_needs_no_codex(preflight, monkeypatch):
    monkeypatch.delenv("RADAR_AGENT_PROVIDER", raising=False)
    monkeypatch.delenv("LLM_PROVIDER", raising=False)
    monkeypatch.setenv("CODEX_BIN", "/nonexistent")
    monkeypatch.setenv("CODEX_HOME", "/nonexistent")
    assert preflight.main() == 0


@pytest.mark.parametrize("value", ["", "codex", "/definitely-missing-codex"])
def test_rejects_implicit_or_missing_cli(preflight, value):
    with pytest.raises(ValueError, match="explicit absolute executable"):
        preflight.trusted_cli(value)


def test_cli_checks_symlink_target_and_parent_ownership(preflight, tmp_path, monkeypatch):
    binary = tmp_path / "cli"
    binary.write_text("unused")
    binary.chmod(0o755)
    link = tmp_path / "codex"
    link.symlink_to(binary)
    real_stat = Path.stat
    insecure = set()

    def controlled_stat(path, *args, **kwargs):
        metadata = real_stat(path, *args, **kwargs)
        return SimpleNamespace(st_mode=metadata.st_mode & ~0o022, st_uid=1000 if path in insecure else 0)

    monkeypatch.setattr(Path, "stat", controlled_stat)
    preflight.trusted_cli(str(link))
    for path in (binary, binary.parent, Path("/")):
        insecure.add(path)
        with pytest.raises(ValueError, match="root-owned"):
            preflight.trusted_cli(str(link))
        insecure.clear()


def test_cli_rejects_group_writable_parent(preflight, tmp_path):
    binary = tmp_path / "codex"
    binary.write_text("unused")
    binary.chmod(0o755)
    tmp_path.chmod(0o777)
    with pytest.raises(ValueError, match="root-owned"):
        preflight.trusted_cli(str(binary))


def test_home_must_be_private_service_owned_and_not_shared(preflight, tmp_path, monkeypatch):
    home = tmp_path / "codex"
    home.mkdir(mode=0o700)
    monkeypatch.setattr(preflight, "CODEX_HOME", home)
    preflight.writable_home(str(home))
    home.chmod(0o755)
    with pytest.raises(ValueError, match="0700"):
        preflight.writable_home(str(home))
    home.chmod(0o700)
    monkeypatch.setattr(os, "geteuid", lambda: home.stat().st_uid + 1)
    with pytest.raises(ValueError, match="service-owned"):
        preflight.writable_home(str(home))
    with pytest.raises(ValueError, match="shared auth"):
        preflight.writable_home(str(tmp_path / ".hermes"))


def test_home_cannot_link_to_another_auth_directory(preflight, tmp_path, monkeypatch):
    target = tmp_path / "auth"
    target.mkdir(mode=0o700)
    home = tmp_path / "codex"
    home.symlink_to(target, target_is_directory=True)
    monkeypatch.setattr(preflight, "CODEX_HOME", home)
    with pytest.raises(ValueError, match="linked or shared"):
        preflight.writable_home(str(home))


def test_installer_shell_syntax():
    subprocess.run(["bash", "-n", str(ROOT / "deploy/install.sh")], check=True)
