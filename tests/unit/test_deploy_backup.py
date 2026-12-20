"""FR-9.4 via `deploy/backup.sh` — the script systemd actually runs.

`tests/unit/test_operations.py` covers `founder-radar db backup`, the CLI path.
This file covers the shell script that `founder-radar-backup.service` invokes,
which is a different surface with its own way of going wrong: a missing
database, an unset `BACKUP_DIR`, a non-zero exit that the timer would swallow.

Both are real. Only the CLI test carries the canonical `test_backup_creates_
and_prunes` name, so `pytest -k` still resolves to exactly one test per
09-test-plan §7 gate.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from datetime import datetime, timedelta
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "deploy" / "backup.sh"
CADDYFILE = Path(__file__).resolve().parents[2] / "deploy" / "Caddyfile"
CADDYFILE_HERMES = Path(__file__).resolve().parents[2] / "deploy" / "Caddyfile.hermes"
HERMES_DASHBOARD_SH = Path(__file__).resolve().parents[2] / "deploy" / "hermes-dashboard.sh"
HERMES_DASHBOARD_UNIT = Path(__file__).resolve().parents[2] / "deploy" / "hermes-dashboard.service"
DEPLOY_DIR = Path(__file__).resolve().parents[2] / "deploy"
DEPLOY_WORKFLOW = Path(__file__).resolve().parents[2] / ".github" / "workflows" / "deploy.yml"
UPDATE_SCRIPT = DEPLOY_DIR / "update-from-main.sh"
UPDATE_TIMER = DEPLOY_DIR / "founder-radar-update.timer"


@pytest.fixture
def root_safe_tmp(tmp_path):
    """A directory the root updater will accept as a checkout.

    update-from-main.sh, as root, refuses a path that walks through a
    directory it does not own or that is group/other-writable. pytest's
    tmp_path lives under /tmp, which is 1777, so a root test run dies in
    that guard before the behaviour under test. Non-root runs never enter
    the guard and keep the ordinary temp dir.
    """
    if os.geteuid() != 0:
        yield tmp_path
        return
    base = Path("/root/.cache/founder-radar-pytest-sandboxes")
    base.mkdir(parents=True, exist_ok=True)
    base.chmod(0o700)
    sandbox = base / tmp_path.name
    sandbox.mkdir(mode=0o700)
    try:
        yield sandbox
    finally:
        shutil.rmtree(sandbox, ignore_errors=True)
UPDATE_SERVICE = DEPLOY_DIR / "founder-radar-update.service"
INSTALL_SH = DEPLOY_DIR / "install.sh"


@pytest.fixture
def backup_env(tmp_path):
    """A temp RADAR_DB + BACKUP_DIR. Never the live database."""
    if shutil.which("sqlite3") is None:
        pytest.skip("sqlite3 CLI not available")
    db_path = tmp_path / "radar.db"
    subprocess.run(["sqlite3", str(db_path), "CREATE TABLE t(x);"],
                   check=True, capture_output=True)
    env = dict(os.environ, RADAR_DB=str(db_path),
               BACKUP_DIR=str(tmp_path / "backups"), RETAIN_DAYS="14")
    return env, db_path, tmp_path / "backups"


def test_backup_script_creates_and_prunes(backup_env):
    """The timer's job: a snapshot lands, and last fortnight's goes away."""
    env, _, backup_dir = backup_env

    first = subprocess.run(["bash", str(SCRIPT)], env=env,
                           capture_output=True, text=True)
    assert first.returncode == 0, first.stderr
    snapshots = list(backup_dir.glob("radar-*.db"))
    assert len(snapshots) == 1

    aged = datetime.now() - timedelta(days=15)
    os.utime(snapshots[0], (aged.timestamp(), aged.timestamp()))

    second = subprocess.run(["bash", str(SCRIPT)], env=env,
                            capture_output=True, text=True)
    assert second.returncode == 0, second.stderr

    remaining = list(backup_dir.glob("radar-*.db"))
    assert len(remaining) == 1
    # A same-day snapshot reuses the filename, so "one file" alone proves
    # nothing — assert the survivor is the fresh one, not the aged one.
    cutoff = (datetime.now() - timedelta(minutes=5)).timestamp()
    assert os.path.getmtime(remaining[0]) > cutoff


def test_backup_script_fails_loudly_without_a_database(tmp_path):
    """A backup that silently succeeds against nothing is the worst outcome:
    the timer stays green while the retention window quietly empties."""
    env = dict(os.environ, RADAR_DB=str(tmp_path / "missing.db"),
               BACKUP_DIR=str(tmp_path / "backups"))
    out = subprocess.run(["bash", str(SCRIPT)], env=env,
                         capture_output=True, text=True)
    assert out.returncode != 0
    assert "no database" in out.stderr


def _assert_caddy_has_no_committed_password(text: str) -> None:
    # Login is the caddy-security portal: password factor + required TOTP.
    # Credentials must come from the environment, never the committed file.
    assert "security {" in text, "the web surface lost its auth portal"
    assert "authentication portal radar_portal" in text
    # Separate policies for readers, writers and account administrators.
    assert "authorization policy radar_read_policy" in text
    assert "authorization policy radar_write_policy" in text
    assert "authorization policy radar_admin_policy" in text
    assert "allow roles authp/admin radar/writer" in text
    assert "authorize with radar_admin_policy" in text
    assert "publicIssues" not in text
    assert "password \"{$RADAR_AUTHP_PASS}\" overwrite" not in text
    assert "allow roles authp/user authp/admin" in text
    assert "allow roles authp/admin" in text
    assert "authenticate with radar_portal at /auth" in text
    assert "authorize with radar_read_policy" in text
    assert "authorize with radar_write_policy" in text
    assert "require mfa" in text, "the second factor must be mandatory"
    assert "user {$RADAR_WEB_USER}" in text
    assert '"{$RADAR_AUTHP_PASS}"' in text, \
        "the password hash must come from the environment, not the file"
    assert "{$RADAR_AUTHP_KEY}" in text
    # Comments may mention basic_auth; the site block must not enable it.
    assert "basic_auth {" not in text and "basic_auth{" not in text, \
        "basic auth must not gate the review route alongside the portal"
    # Every bcrypt hash starts with $2a/$2b/$2y; a committed one here would
    # be a credential in the repo. A plaintext password would be worse.
    assert "$2" not in text, "a bcrypt hash leaked into the Caddyfile"


def test_web_surface_requires_a_password():
    """Client-issues plan §3.6 (F17) — the login surface.

    The web app is only ever reachable through the Caddy auth portal
    (password + TOTP), and the password must exist only as the environment
    hash — never as a committed bcrypt hash or plaintext (the client could
    not log in on 16 Aug, and the password-change procedure is the one
    thing he asked to control himself).
    """
    _assert_caddy_has_no_committed_password(CADDYFILE.read_text())


def test_two_factor_portal_is_pinned_and_provisioned():
    """The portal needs the caddy-security build, its own env file and a
    writable identity store — all owned by install.sh, or a deploy quietly
    downgrades the login surface."""
    installer = INSTALL_SH.read_text()
    # Pinned module version; a deploy without the module must fail loudly.
    assert "github.com/greenpau/caddy-security@v" in installer
    assert "caddyserver.com/api/download" in installer
    assert "http.handlers.authorization" in installer
    assert "deploy aborted" in installer
    # The systemd unit must run the pinned build, not the deb's binary.
    assert "ExecStart=/usr/local/bin/caddy run" in installer
    assert "ExecReload=/usr/local/bin/caddy reload" in installer
    # Authcrunch import form bcrypt:COST:<hash> is derived from
    # RADAR_WEB_PASS_HASH without ever writing plaintext.
    assert "RADAR_AUTHP_PASS=bcrypt:%s:%s" in installer
    assert 'cut -d\'$\' -f3' in installer
    # The session signing key persists across deploys; the identity store
    # dir belongs to the caddy user and is private.
    assert "RADAR_AUTHP_KEY" in installer
    assert "chmod 600 /etc/caddy/security.env" in installer
    # ProtectSystem=full mounts /etc read-only; the store lives under /var.
    assert "chown caddy:caddy /var/lib/caddy/authp" in installer
    assert "chmod 700 /var/lib/caddy/authp" in installer
    assert "/etc/caddy/security.env" in installer
    # --environ dumps the auth env (incl. secrets) into the journal.
    assert "caddy run --environ" not in installer
    assert "caddy reload --environ" not in installer


def test_hermes_host_is_tls_alias_to_review_ui():
    """hermes.<host> terminates TLS for the review UI — not :9119.

    The Hermes Agent control plane stays Telegram-only. Publishing
    hermes-dashboard on the public internet was the wrong product surface;
    hermes.* shares the Caddy site address list with RADAR_WEB_DOMAIN and
    reverse-proxies 127.0.0.1:8787 with the same basic auth.
    """
    text = CADDYFILE.read_text()
    _assert_caddy_has_no_committed_password(text)
    assert "{$RADAR_WEB_DOMAIN}, {$HERMES_WEB_DOMAIN}" in text
    assert "reverse_proxy 127.0.0.1:8787" in text
    # Admin, chat, write and read routes all terminate at the same app.
    assert text.count("reverse_proxy 127.0.0.1:8787") == 4
    assert "HERMES_DASHBOARD_UPSTREAM" not in text
    # No second reverse_proxy target (legacy control-plane port).
    assert "127.0.0.1:91" not in text

    installer = INSTALL_SH.read_text()
    assert 'cat "$HERE/Caddyfile.hermes"' not in installer
    assert "leaving existing /etc/caddy/Caddyfile in place" not in installer
    assert 'hermes_domain="hermes.$web_domain"' in installer
    assert "systemctl restart founder-radar-web.service" in installer
    assert "systemctl restart caddy" in installer
    assert "disable --now hermes-dashboard.service" in installer
    assert "probe_hermes_dashboard" not in installer
    # The Hermes dashboard SPA build is gone; the guide's `npm run build`
    # mention is a comment about a manual step, not a hermes build.
    assert "build_hermes_spa" not in installer
    assert "HERMES_DASHBOARD_PUBLIC_URL" in installer
    assert "hermes.env" in installer
    # Still never source .env (bcrypt `$2y$` under `set -u`).
    assert '. "$ENV_FILE"' not in installer


def test_public_caddyfile_has_no_control_plane_port():
    """Public Caddy must only reverse-proxy the review UI."""
    text = CADDYFILE.read_text()
    assert "reverse_proxy 127.0.0.1:8787" in text
    assert "127.0.0.1:91" not in text
    installer = INSTALL_SH.read_text()
    assert "127.0.0.1:91" not in installer
    assert 'cat "$HERE/Caddyfile.hermes"' not in installer
    assert not CADDYFILE_HERMES.is_file(), \
        "Caddyfile.hermes must not ship — hermes.* is in the main Caddyfile"


def test_legacy_hermes_dashboard_unit_stays_unpublished():
    """Unit + wrapper may remain in deploy/ for local ops, but install must
    not enable them. If present, they still bind loopback only."""
    if HERMES_DASHBOARD_UNIT.is_file():
        unit = HERMES_DASHBOARD_UNIT.read_text()
        assert "0.0.0.0" not in unit
        assert "MemoryMax=" in unit
    if HERMES_DASHBOARD_SH.is_file():
        assert os.access(HERMES_DASHBOARD_SH, os.X_OK), \
            "hermes-dashboard.sh is not executable"


_BASH = shutil.which("bash") or "/bin/bash"


def _hermetic_env(tmp_path, **extra):
    """An environment in which `hermes` can only be the fake the test plants.

    The wrapper falls back to `command -v hermes`. With the developer's real
    PATH that resolves to the real Hermes, and "fails without a binary" then
    launches a real dashboard — and its npm/web-UI rebuild — from inside the
    test suite. So: no inherited PATH, no HERMES* variables, a throwaway HOME.
    The wrapper only needs shell builtins, so a PATH holding just the test's
    own directory is enough.
    """
    return {"PATH": str(tmp_path), "HOME": str(tmp_path), "ROOT": str(tmp_path), **extra}


def test_hermes_dashboard_wrapper_execs_loopback(tmp_path):
    """If the legacy wrapper is invoked locally, it must bind loopback."""
    if not HERMES_DASHBOARD_SH.is_file():
        pytest.skip("hermes-dashboard.sh not present")
    fake = tmp_path / "hermes"
    args_path = tmp_path / "args"
    fake.write_text(
        "#!/bin/sh\nprintf '%s\\n' \"$@\" > '" + str(args_path) + "'\n"
    )
    fake.chmod(0o755)
    env_file = tmp_path / "hermes.env"
    env_file.write_text(
        "HERMES_BIN=%s\nHERMES_WEB_DOMAIN=hermes.example.test\n" % fake
    )
    out = subprocess.run(
        [_BASH, str(HERMES_DASHBOARD_SH)],
        env=_hermetic_env(tmp_path, HERMES_ENV_FILE=str(env_file)),
        capture_output=True, text=True,
    )
    assert out.returncode == 0, out.stderr
    args = args_path.read_text()
    assert "dashboard" in args
    assert "--host" in args and "127.0.0.1" in args
    assert "--port" in args and "9119" in args
    assert "--no-open" in args
    assert "--skip-build" in args
    assert "0.0.0.0" not in args


def test_hermes_dashboard_wrapper_fails_without_a_binary(tmp_path):
    """A green unit that execs nothing is how the URL stays blank."""
    if not HERMES_DASHBOARD_SH.is_file():
        pytest.skip("hermes-dashboard.sh not present")
    env_file = tmp_path / "hermes.env"
    env_file.write_text("HERMES_BIN=/no/such/hermes\nHERMES_HOME=%s\n" % tmp_path)
    out = subprocess.run(
        [_BASH, str(HERMES_DASHBOARD_SH)],
        env=_hermetic_env(tmp_path, HERMES_ENV_FILE=str(env_file)),
        capture_output=True, text=True,
    )
    assert out.returncode != 0
    assert "not found" in out.stderr


LIBEXEC_ACL = "/usr/local/libexec/founder-radar/hermes-acl.sh"
LIBEXEC_ROLLBACK = "/usr/local/libexec/founder-radar/rollback.sh"
LIBEXEC_GUARD = "/usr/local/libexec/founder-radar/rollback-guard.sh"
ALLOWED_SUDO = {"$LIBEXEC/hermes-acl.sh", "$LIBEXEC/rollback.sh"}


def test_root_only_runs_scripts_the_service_user_cannot_edit():
    """`radar` owns /opt/founder-radar/app. A sudoers rule or a `+` (run as
    root) ExecStartPre that names a file in it is a one-line path from radar to
    root: edit the script, trigger the rule. Everything root is asked to run on
    radar's behalf must be the root-owned copy that install.sh puts under
    /usr/local/libexec — a parent radar cannot rename things in."""
    installer = INSTALL_SH.read_text()
    assert 'LIBEXEC="${LIBEXEC:-/usr/local/libexec/founder-radar}"' in installer
    assert 'install -o root -g root -m 755 "$HERE/hermes-acl.sh" "$LIBEXEC/hermes-acl.sh"' in installer
    assert 'install -o root -g root -m 755 "$HERE/rollback.sh" "$LIBEXEC/rollback.sh"' in installer
    assert 'install -o root -g root -m 755 "$HERE/rollback-guard.sh" "$LIBEXEC/rollback-guard.sh"' in installer

    sudoers_lines = [ln for ln in installer.splitlines() if "NOPASSWD" in ln]
    assert sudoers_lines, "install.sh must own the sudoers rule"
    for line in sudoers_lines:
        assert "$APP_DIR" not in line and "$HERE" not in line and "/app/" not in line
        # Either a literal $LIBEXEC/… path or the loop variable that expands to one.
        assert "$LIBEXEC/" in line or "$script" in line, line
    for token in ALLOWED_SUDO:
        assert token in installer, token
    assert "visudo -cf" in installer, "a broken sudoers file locks out sudo"
    # Root must run the installed copy, never the checkout's.
    assert 'bash "$HERE/hermes-acl.sh"' not in installer
    assert "rollback-guard.conf" in installer
    assert "ExecStart=$LIBEXEC/rollback-guard.sh" in installer

    scan = (DEPLOY_DIR / "founder-radar.service").read_text()
    pre = [ln for ln in scan.splitlines() if ln.startswith("ExecStartPre=+")]
    assert pre == [f"ExecStartPre=+{LIBEXEC_ACL}"]

    for unit in DEPLOY_DIR.glob("*.service"):
        for line in unit.read_text().splitlines():
            if line.startswith(("ExecStartPre=+", "ExecStart=+", "ExecStartPost=+")):
                assert "/opt/founder-radar/app" not in line, (unit.name, line)
            if line.startswith("ExecStart=") and "rollback" in line:
                assert LIBEXEC_GUARD.split("/")[-1] in line or "$LIBEXEC/rollback-guard.sh" in installer


def test_the_runtime_looks_for_the_same_root_owned_copy():
    from radar.qa.publish import TRUSTED_ACL_SCRIPT

    assert str(TRUSTED_ACL_SCRIPT) == LIBEXEC_ACL


def test_gateway_is_healed_before_every_restart():
    """A gateway that dies on an unreadable auth.json and restarts into the same
    error is how this box crash-looped. Heal before each (re)start; `-+` means
    a failed heal never blocks the start, and runs as root although the unit
    is User=<operator>."""
    installer = INSTALL_SH.read_text()
    assert "hermes-gateway.service.d/founder-radar-acl.conf" in installer
    assert 'ExecStartPre=-+$LIBEXEC/hermes-acl.sh' in installer


def test_hermes_acl_script_never_follows_a_planted_symlink():
    """The script runs as root while radar can write in the operator's home."""
    text = (DEPLOY_DIR / "hermes-acl.sh").read_text()
    assert 'if [[ -L "$H" || -L "$HOME_DIR" ]]' in text
    assert "setfacl -R -P" in text and "setfacl -R -m" not in text
    assert "chown -h" in text and "chown \"$HERMES_USER" not in text


def test_hermes_acl_script_keeps_radar_out_of_the_operators_login_files():
    """radar is the web-facing service account and the operator has full sudo.
    The old script gave radar rwx on the operator's home directory (plus default
    ACLs inherited by every new file), which is enough to replace
    ~/.ssh/authorized_keys and log in as the operator."""
    text = (DEPLOY_DIR / "hermes-acl.sh").read_text()
    assert 'setfacl -m "u:${APP_USER}:rwx" "$HOME_DIR"' not in text
    assert 'setfacl -m "u:${APP_USER}:--x" "$HOME_DIR"' in text      # traverse only
    assert 'setfacl -k "$HOME_DIR"' in text                          # no inherited ACL
    for login in (".ssh", ".bashrc", ".profile"):
        assert login in text.split("for login in", 1)[1].split("; do", 1)[0]
    assert "setfacl -R -P -b" in text                                # strips existing ACLs
    assert 'chmod 700 "$HOME_DIR/.ssh"' in text


def test_failing_jobs_alert_through_the_template_unit():
    """The auto-deploy, the backup and the daily scan can each stay broken for
    days with nobody told. They must all name the alert template, the template
    must be installed, and the heartbeat must not (it is already an alert)."""
    template = DEPLOY_DIR / "founder-radar-alert@.service"
    assert template.is_file()
    text = template.read_text()
    assert "radar.notify.alert %i" in text
    assert "User=radar" in text          # never root: it only talks to Telegram
    for name in ("founder-radar.service", "founder-radar-update.service",
                 "founder-radar-backup.service"):
        unit = (DEPLOY_DIR / name).read_text()
        assert "OnFailure=founder-radar-alert@%n.service" in unit, name
    assert "OnFailure" not in (DEPLOY_DIR / "founder-radar-heartbeat.service").read_text()
    assert "founder-radar-alert@.service" in INSTALL_SH.read_text()


def test_deploy_ships_main_without_a_manual_click():
    """Client-issues plan I23/J26 — a green main must reach the VPS.

    GitHub Actions secrets were never filled, so the Actions Deploy job
    failed closed and the box kept old code. Auto-ship is on the VPS:
    a systemd timer runs update-from-main.sh, which fast-forwards main
    and reinstalls. GitHub remains optional and must not go red when
    those secrets are empty.
    """
    script = UPDATE_SCRIPT.read_text()
    assert UPDATE_SCRIPT.is_file()
    assert os.access(UPDATE_SCRIPT, os.X_OK), "update-from-main.sh is not executable"
    assert "merge --ff-only origin/main" in script
    assert "deploy/install.sh" in script
    assert "rescore" in script and "--all" in script
    assert "flock" in script
    assert "SSHPASS" not in script
    assert "BEGIN OPENSSH" not in script

    timer = UPDATE_TIMER.read_text()
    assert "OnBootSec=" in timer
    assert "OnUnitInactiveSec=" in timer
    assert "WantedBy=timers.target" in timer

    service = UPDATE_SERVICE.read_text()
    assert "User=root" in service
    assert "update-from-main.sh" in service
    assert "EnvironmentFile=" not in service, \
        "the update unit must not load .env (secrets would enter the journal)"

    installer = INSTALL_SH.read_text()
    assert "founder-radar-update.timer" in installer
    assert "founder-radar-update.service" in installer
    assert "enable --now founder-radar-update.timer" in installer
    assert "chmod 755" in installer and "update-from-main.sh" in installer
    assert "references/today-check.md" in installer
    assert "founder-radar-telegram" in installer
    assert "plugins enable" in installer
    assert "retire-v1-scout.sh" in installer
    assert "uk-founder-radar" in installer
    assert 'cat "$HERE/Caddyfile.hermes"' not in installer
    assert "leaving existing /etc/caddy/Caddyfile in place" not in installer
    # pip as radar from /root dies on an editable path hook. Pin the fix.
    assert 'cd "$APP_DIR"' in installer
    assert 'chown -R root:root "$VENV"' in installer
    # bcrypt `$2y$` in .env is `$2` under bash `set -u` and used to abort
    # install.sh after the timer was enabled. Presence-check the keys
    # without sourcing the file.
    assert '. "$ENV_FILE"' not in installer
    assert "web_hash_set" in installer

    script = UPDATE_SCRIPT.read_text()
    assert "repair-fund-criteria" in script
    assert "rescore" in script and "--all" in script
    assert "hermes_dashboard_expected" not in script
    assert "Frontend not built" not in script
    assert "not serving UI" not in script

    workflow = DEPLOY_WORKFLOW.read_text()
    assert "configured=false" in workflow
    assert "update-from-main.sh" in workflow
    assert "::error::Required secret" not in workflow
    assert "exit 1" not in workflow.split("Skip when")[1].split("- name: Deploy")[0], \
        "missing GitHub secrets must skip, not fail the Actions tab"
    assert "workflow_dispatch:" in workflow
    assert "inputs.rescore_all" in workflow


def test_update_from_main_fast_forwards_and_skips_when_current(root_safe_tmp):
    tmp_path = root_safe_tmp
    """The timer's job, against a local origin: no-op when HEAD matches,
    fast-forward when main moves. Dry-run so we do not invoke install.sh."""
    if shutil.which("git") is None:
        pytest.skip("git is not available")

    origin = tmp_path / "origin.git"
    checkout = tmp_path / "app"
    root = tmp_path / "root"
    (root / "logs").mkdir(parents=True)
    env = {
        **os.environ,
        "ROOT": str(root),
        "APP_DIR": str(checkout),
        "RADAR_UPDATE_ALLOW_NONROOT": "1",
        "RADAR_UPDATE_DRY_RUN": "1",
        "RADAR_UPDATE_LOCK": str(tmp_path / "update.lock"),
        "RADAR_UPDATE_LOG": str(root / "logs" / "update.log"),
        "GIT_AUTHOR_NAME": "radar-test",
        "GIT_AUTHOR_EMAIL": "radar-test@example.test",
        "GIT_COMMITTER_NAME": "radar-test",
        "GIT_COMMITTER_EMAIL": "radar-test@example.test",
    }

    def git(cwd, *args):
        return subprocess.run(["git", *args], cwd=cwd, env=env,
                              capture_output=True, text=True, check=True)

    git(tmp_path, "init", "--bare", "-b", "main", str(origin))
    work = tmp_path / "seed"
    git(tmp_path, "clone", str(origin), str(work))
    (work / "README").write_text("one\n")
    git(work, "add", "README")
    git(work, "commit", "-m", "one")
    git(work, "push", "origin", "main")
    git(tmp_path, "clone", str(origin), str(checkout))

    first = subprocess.run(["bash", str(UPDATE_SCRIPT)], env=env,
                           capture_output=True, text=True)
    assert first.returncode == 0, first.stdout + first.stderr
    log = (root / "logs" / "update.log").read_text()
    assert "nothing to do" in first.stdout + first.stderr + log

    head_before = git(checkout, "rev-parse", "HEAD").stdout.strip()
    (work / "README").write_text("two\n")
    git(work, "add", "README")
    git(work, "commit", "-m", "two")
    git(work, "push", "origin", "main")
    origin_head = git(work, "rev-parse", "HEAD").stdout.strip()
    assert origin_head != head_before

    second = subprocess.run(["bash", str(UPDATE_SCRIPT)], env=env,
                            capture_output=True, text=True)
    assert second.returncode == 0, second.stdout + second.stderr
    head_after = git(checkout, "rev-parse", "HEAD").stdout.strip()
    assert head_after == origin_head
    assert "dry-run" in second.stdout + second.stderr + (
        root / "logs" / "update.log").read_text()


def test_hermes_acl_never_grants_access_to_root_code(tmp_path):
    tools = tmp_path / "bin"
    tools.mkdir()
    home = tmp_path / "operator"
    (home / ".hermes" / "installs" / "test-install").mkdir(parents=True)
    (home / ".hermes" / "installs" / "test-install" / "facts.json").write_text("{}")
    for directory in ("backups/config", "state", "sessions", "memories", "shared", "tools"):
        (home / ".hermes" / directory).mkdir(parents=True)
    for filename in ("state.db", "state.db-wal", "state.db-shm", ".env"):
        (home / ".hermes" / filename).write_text("runtime state")
    root = tmp_path / "install"
    for name in ("app", "venv", "data", "logs", "backups"):
        (root / name).mkdir(parents=True)
    calls = tmp_path / "acl-calls"
    bodies = {
        "id": "echo 0",
        "getent": 'printf "operator:x:1000:1000::%s:/bin/sh\\n" "$TEST_OPERATOR_HOME"',
        "setfacl": 'printf "%s\\n" "$*" >> "$TEST_ACL_CALLS"',
        "find": "exit 0",
        "chown": "exit 0",
        "chmod": "exit 0",
    }
    for name, body in bodies.items():
        tool = tools / name
        tool.write_text("#!/bin/sh\n" + body + "\n")
        tool.chmod(0o755)
    env = _hermetic_env(tmp_path, PATH=str(tools) + ":/usr/bin:/bin", ROOT=str(root),
                        HERMES_USER="operator", TEST_OPERATOR_HOME=str(home),
                        TEST_ACL_CALLS=str(calls))
    result = subprocess.run([_BASH, str(DEPLOY_DIR / "hermes-acl.sh")],
                            env=env, capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    recorded = calls.read_text()
    assert str(root / "app") not in recorded
    assert str(root / "venv") not in recorded
    assert str(root / "data") in recorded
    assert str(home / ".hermes") in recorded

    assert str(home / ".hermes" / "installs") in recorded
    for path in ("backups", "state", "sessions", "memories", "shared",
                 "state.db", "state.db-wal", "state.db-shm"):
        assert str(home / ".hermes" / path) in recorded
    installed_tools = str(home / ".hermes" / "tools")
    assert "-R -P -m u:radar:r-X " + installed_tools in recorded
    assert "u:radar:rwx " + installed_tools not in recorded
    assert "-m u:radar:r-- " + str(home / ".hermes" / ".env") in recorded
    assert "u:radar:rwx " + str(home / ".hermes" / ".env") not in recorded


@pytest.mark.parametrize('state', ['activating', 'active', 'reloading', 'deactivating', 'unknown'])
def test_updater_does_not_fetch_or_install_while_oneshot_scan_is_busy(root_safe_tmp, state):
    tmp_path = root_safe_tmp
    tools = tmp_path / 'bin'
    tools.mkdir()
    app = tmp_path / 'app'
    (app / '.git').mkdir(parents=True)
    marker = tmp_path / 'git-called'
    # The real oneshot unit is "activating" while its Python process runs.
    # The old is-active query would return 3 and incorrectly allow the update.
    bodies = {
        'systemctl': 'if [ "$1" = show ]; then echo "$TEST_SCAN_STATE"; exit 0; fi; exit 3',
        'git': 'touch "$TEST_GIT_MARKER"; exit 90',
    }
    for name, body in bodies.items():
        path = tools / name
        path.write_text('#!/bin/sh\n' + body + '\n')
        path.chmod(0o755)
    env = dict(os.environ, PATH=str(tools) + ':' + os.environ['PATH'],
               ROOT=str(tmp_path), APP_DIR=str(app), RADAR_UPDATE_ALLOW_NONROOT='1',
               RADAR_UPDATE_DRY_RUN='0', RADAR_UPDATE_LOCK=str(tmp_path / 'update.lock'),
               RADAR_UPDATE_LOG=str(tmp_path / 'update.log'), TEST_SCAN_STATE=state,
               TEST_GIT_MARKER=str(marker))
    result = subprocess.run(['bash', str(UPDATE_SCRIPT)], env=env, capture_output=True, text=True)
    assert result.returncode == (1 if state == 'unknown' else 0), result.stderr
    assert not marker.exists(), 'a busy or unreadable scan must stop before fetching code'
    assert ('postponing update' if state == 'unknown' else 'daily scan is running') in result.stdout


def test_install_migrates_before_starting_any_service_or_timer():
    installer = INSTALL_SH.read_text()
    migration = installer.index('"$VENV/bin/founder-radar" db migrate')
    for start in ('systemctl enable --now founder-radar.timer',
                  'systemctl enable --now founder-radar-update.timer',
                  'systemctl enable --now founder-radar-web.service',
                  'systemctl restart founder-radar-web.service'):
        assert migration < installer.index(start), start


def test_install_maintenance_suppresses_service_starts(tmp_path):
    installer = INSTALL_SH.read_text()
    assert "# BEGIN maintenance service control" in installer
    wrapper = installer.split("# BEGIN maintenance service control")[1].split("# END maintenance service control")[0]
    commands = tmp_path / "systemctl-calls"
    tool = tmp_path / "systemctl"
    tool.write_text('#!/bin/sh\nprintf "%s\\n" "$*" >> "$TEST_CALLS"\n')
    tool.chmod(0o755)
    payload = wrapper + "\nsystemctl enable --now founder-radar.timer\nsystemctl restart founder-radar-web.service\nsystemctl --user restart hermes-gateway.service\nsystemctl daemon-reload\n"
    result = subprocess.run([_BASH, "-c", payload],
                            env=_hermetic_env(tmp_path, INSTALL_MAINTENANCE="1", TEST_CALLS=str(commands)),
                            capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    assert commands.read_text().splitlines() == ["daemon-reload"]
    assert 'if [ "${INSTALL_MAINTENANCE:-0}" = 1 ]; then return 0; fi' in installer


def _system_packages_block() -> str:
    installer = INSTALL_SH.read_text()
    return installer.split("# BEGIN system packages")[1].split("# END system packages")[0]


@pytest.mark.parametrize("installed,expect_apt", [
    ("python3 python3-venv git sqlite3 logrotate acl", False),
    ("python3 git sqlite3 logrotate acl", True),
])
def test_install_touches_apt_only_for_missing_packages(tmp_path, installed, expect_apt):
    """10 Oct 2026: Caddy's apt repo answered 402, `apt-get update` exited 100 and
    the deploy stopped although nothing needed installing."""
    calls = tmp_path / "apt-calls"
    tools = {
        "dpkg-query": 'for p in $TEST_INSTALLED; do [ "$p" = "$3" ] && { printf "install ok installed"; exit 0; }; done; exit 1',
        # A broken third-party repository: update fails, install still works.
        "apt-get": 'printf "%s\\n" "$*" >> "$TEST_CALLS"; [ "$1" = update ] && exit 100; exit 0',
        "grep": 'exec /usr/bin/grep "$@"',
    }
    for name, body in tools.items():
        tool = tmp_path / name
        tool.write_text("#!/bin/sh\n" + body + "\n")
        tool.chmod(0o755)
    script = "set -euo pipefail\nsay() { printf '%s\\n' \"$*\"; }\n" + _system_packages_block()
    result = subprocess.run([_BASH, "-c", script], capture_output=True, text=True,
                            env=_hermetic_env(tmp_path, TEST_INSTALLED=installed, TEST_CALLS=str(calls)))
    assert result.returncode == 0, result.stdout + result.stderr
    recorded = calls.read_text().splitlines() if calls.exists() else []
    if expect_apt:
        assert recorded[0] == "update -qq"
        assert recorded[1].split() == ["install", "-y", "-qq", "python3-venv"]
        assert "apt-get update reported errors" in result.stdout
    else:
        assert recorded == []


def _unprivileged_preexec():
    """update-from-main.sh refuses world-writable roots when run as root; the
    tests below exercise it as an unprivileged user instead."""
    if os.geteuid() != 0:
        return None
    def demote():
        os.setgid(65534)
        os.setuid(65534)
    return demote


def _world_accessible(path):
    """Let uid nobody traverse and write under a pytest tmp dir."""
    path = Path(path)
    os.chmod(path, 0o777)
    for d in path.parents:
        if d == d.parent:
            break
        if d.stat().st_mode & 0o005 == 0o005:
            continue
        try:
            os.chmod(d, 0o755)
        except PermissionError:
            break


def _world_readable(path):
    """chmod a+rX a root-created fixture tree so uid nobody can read it. Under a
    restrictive umask (some earlier tests set 077) mkdir/write_text produce
    700/600 paths the demoted git/update subprocesses cannot stat."""
    for p in Path(path).rglob("*"):
        p.chmod(p.stat().st_mode | (0o755 if p.is_dir() else 0o644))


def test_updater_finishes_an_install_that_failed(tmp_path):
    """A failed install.sh used to leave HEAD moved, and every later cycle said
    "nothing to do": the deploy was half done and nothing said so again."""
    if shutil.which("git") is None:
        pytest.skip("git is not available")
    _world_accessible(tmp_path)
    demote = _unprivileged_preexec()
    tools = tmp_path / "bin"
    tools.mkdir()
    rescores = tmp_path / "cli-calls"
    for name, body in {
        "systemctl": 'case "$1" in show) echo inactive ;; esac; exit 0',
    }.items():
        (tools / name).write_text("#!/bin/sh\n" + body + "\n")
        (tools / name).chmod(0o755)
    root = tmp_path / "root"
    (root / "venv" / "bin").mkdir(parents=True)
    cli = root / "venv" / "bin" / "founder-radar"
    cli.write_text(
        '#!/bin/sh\nprintf "%s\\n" "$*" >> "$TEST_CLI_CALLS"\n'
        'case "$*" in *today-qa*) printf \'%s\\n\' '
        '\'{"aborted": false, "incomplete": false, "uncovered": false, '
        '"skipped": false, "rules_only": false}\' ;; *) echo "{}" ;; esac\n')
    cli.chmod(0o755)
    py = root / "venv" / "bin" / "python"
    py.write_text('#!/bin/sh\nexec /usr/bin/python3 "$@"\n')
    py.chmod(0o755)
    origin, checkout, work = tmp_path / "origin.git", tmp_path / "app", tmp_path / "seed"
    pending = tmp_path / "state" / "pending"
    env = {
        **os.environ,
        "PATH": f"{tools}:{os.environ['PATH']}",
        "ROOT": str(root), "APP_DIR": str(checkout),
        "RADAR_UPDATE_ALLOW_NONROOT": "1", "RADAR_UPDATE_DRY_RUN": "0",
        "RADAR_UPDATE_LOCK": str(tmp_path / "update.lock"),
        "RADAR_UPDATE_LOG": str(tmp_path / "update.log"),
        "RADAR_UPDATE_PENDING": str(pending),
        "RADAR_UPDATE_QA_PENDING": str(tmp_path / "state" / "qa-pending"),
        "TEST_INSTALL_OK": str(tmp_path / "install-ok"), "TEST_CLI_CALLS": str(rescores),
        "GIT_AUTHOR_NAME": "radar-test", "GIT_AUTHOR_EMAIL": "radar-test@example.test",
        "GIT_COMMITTER_NAME": "radar-test", "GIT_COMMITTER_EMAIL": "radar-test@example.test",
        "HOME": str(tmp_path),
    }

    def git(cwd, *args):
        return subprocess.run(["git", *args], cwd=cwd, env=env, capture_output=True,
                              text=True, check=True, preexec_fn=demote)

    script = tmp_path / "update-from-main.sh"
    script.write_text(UPDATE_SCRIPT.read_text())
    script.chmod(0o755)

    def update():
        return subprocess.run(["bash", str(script)], env=env, capture_output=True,
                              text=True, preexec_fn=demote)

    git(tmp_path, "init", "--bare", "-b", "main", str(origin))
    git(tmp_path, "clone", str(origin), str(work))
    (work / "deploy").mkdir()
    (work / "deploy" / "install.sh").write_text('[ -f "$TEST_INSTALL_OK" ] || exit 7\n')
    _world_readable(tmp_path)
    git(work, "add", "deploy/install.sh")
    git(work, "commit", "-m", "one")
    git(work, "push", "origin", "main")
    git(tmp_path, "clone", str(origin), str(checkout))
    (work / "README").write_text("two\n")
    _world_readable(tmp_path)
    git(work, "add", "README")
    git(work, "commit", "-m", "two")
    git(work, "push", "origin", "main")
    target = git(work, "rev-parse", "HEAD").stdout.strip()
    _world_readable(tmp_path)

    failed = update()                                  # install.sh exits 7
    assert failed.returncode != 0
    assert pending.read_text().strip() == target

    (tmp_path / "install-ok").touch()                  # the outage clears
    finished = update()
    assert finished.returncode == 0, finished.stdout + finished.stderr
    assert "did not finish — finishing it" in finished.stdout
    assert "rescore --all" in rescores.read_text()
    assert not pending.exists()

    assert "nothing to do" in update().stdout


def test_updater_retries_pending_today_qa_without_rescore(tmp_path):
    """A post-rescore Today QA that did not finish leaves QA_PENDING; the next
    cycle must re-run only the QA check — no install.sh, no rescore."""
    if shutil.which("git") is None:
        pytest.skip("git is not available")
    _world_accessible(tmp_path)
    demote = _unprivileged_preexec()
    tools = tmp_path / "bin"
    tools.mkdir()
    (tools / "systemctl").write_text(
        '#!/bin/sh\ncase "$1" in show) echo inactive ;; esac; exit 0\n')
    (tools / "systemctl").chmod(0o755)
    root = tmp_path / "root"
    (root / "venv" / "bin").mkdir(parents=True)
    qa_state = tmp_path / "qa-state"
    cli = root / "venv" / "bin" / "founder-radar"
    cli.write_text(
        '#!/bin/sh\nprintf "%s\\n" "$*" >> "$TEST_CLI_CALLS"\n'
        'case "$*" in *today-qa*)\n'
        '  if [ -f "$TEST_QA_STATE" ]; then\n'
        '    printf \'%s\\n\' \'{"aborted": false, "incomplete": false, '
        '"uncovered": false, "skipped": false, "rules_only": false}\'\n'
        '  else\n'
        '    printf \'%s\\n\' \'{"aborted": false, "incomplete": true, '
        '"uncovered": false, "skipped": false, "rules_only": false}\'\n'
        '  fi ;; *) echo "{}" ;; esac\n')
    cli.chmod(0o755)
    (root / "venv" / "bin" / "python").write_text(
        '#!/bin/sh\nexec /usr/bin/python3 "$@"\n')
    (root / "venv" / "bin" / "python").chmod(0o755)
    origin, checkout, work = tmp_path / "origin.git", tmp_path / "app", tmp_path / "seed"
    pending = tmp_path / "state" / "pending"
    qa_pending = tmp_path / "state" / "qa-pending"
    env = {
        **os.environ,
        "PATH": f"{tools}:{os.environ['PATH']}",
        "ROOT": str(root), "APP_DIR": str(checkout),
        "RADAR_UPDATE_ALLOW_NONROOT": "1", "RADAR_UPDATE_DRY_RUN": "0",
        "RADAR_UPDATE_LOCK": str(tmp_path / "update.lock"),
        "RADAR_UPDATE_LOG": str(tmp_path / "update.log"),
        "RADAR_UPDATE_PENDING": str(pending),
        "RADAR_UPDATE_QA_PENDING": str(qa_pending),
        "TEST_QA_STATE": str(qa_state),
        "TEST_CLI_CALLS": str(tmp_path / "cli-calls"),
        "GIT_AUTHOR_NAME": "radar-test", "GIT_AUTHOR_EMAIL": "radar-test@example.test",
        "GIT_COMMITTER_NAME": "radar-test", "GIT_COMMITTER_EMAIL": "radar-test@example.test",
        "HOME": str(tmp_path),
    }

    def git(cwd, *args):
        return subprocess.run(["git", *args], cwd=cwd, env=env, capture_output=True,
                              text=True, check=True, preexec_fn=demote)

    script = tmp_path / "update-from-main.sh"
    script.write_text(UPDATE_SCRIPT.read_text())
    script.chmod(0o755)

    def update():
        return subprocess.run(["bash", str(script)], env=env, capture_output=True,
                              text=True, preexec_fn=demote)

    git(tmp_path, "init", "--bare", "-b", "main", str(origin))
    git(tmp_path, "clone", str(origin), str(work))
    (work / "deploy").mkdir()
    install_marker = tmp_path / "install-ran"
    (work / "deploy" / "install.sh").write_text(f'touch "{install_marker}"\n')
    _world_readable(tmp_path)
    git(work, "add", "deploy/install.sh")
    git(work, "commit", "-m", "one")
    git(work, "push", "origin", "main")
    git(tmp_path, "clone", str(origin), str(checkout))

    # A rescore already ran in an earlier cycle; its Today QA never finished.
    qa_pending.parent.mkdir(parents=True)
    qa_pending.write_text(git(checkout, "rev-parse", "HEAD").stdout.strip() + "\n")
    qa_pending.chmod(0o644)
    qa_pending.parent.chmod(0o777)
    _world_readable(tmp_path)

    failed = update()                                  # today-qa still incomplete
    assert failed.returncode != 0
    assert "retrying pending Today QA without rescore" in failed.stdout
    assert qa_pending.exists()
    calls = (tmp_path / "cli-calls").read_text()
    assert "rescore" not in calls
    assert not install_marker.exists()

    qa_state.touch()                                   # the QA backlog clears
    finished = update()
    assert finished.returncode == 0, finished.stdout + finished.stderr
    assert not qa_pending.exists()
    assert not pending.exists()
    calls = (tmp_path / "cli-calls").read_text()
    assert "rescore" not in calls
    assert "today-qa" in calls
    assert not install_marker.exists()

    assert "nothing to do" in update().stdout
