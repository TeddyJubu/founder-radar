"""Device auth tests use real anonymous pipes, never a real CLI or model."""

import json
import os
import subprocess
import threading
import time

import pytest

from radar.admin import codex_auth as auth


@pytest.fixture
def setup(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir(mode=0o700)
    binary = tmp_path / "codex"
    binary.write_text("")
    binary.chmod(0o700)
    env = {"RADAR_CODEX_AUTH_ENABLED": "1", "CODEX_HOME": str(home),
           "CODEX_BIN": str(binary), "LLM_PROVIDER": "anthropic", "RADAR_AGENT_PROVIDER": "hermes"}
    uid = os.geteuid()
    now = [1000.0]
    monkeypatch.setattr(auth.os, "killpg", lambda *args: None)
    real_open = os.open

    def service_open(path, *args, **kwargs):
        fd = real_open(path, *args, **kwargs)
        if uid == 0 and str(path).endswith(".device-auth.lock"):
            os.fchown(fd, 1, 1)
        return fd

    monkeypatch.setattr(auth.os, "open", service_open)
    managers = []

    def make(**kwargs):
        kwargs.setdefault("activate", lambda: None)
        manager = auth.CodexAuthManager(env=env, geteuid=lambda: uid or 1,
                                       clock=lambda: now[0], monotonic=lambda: now[0], **kwargs)
        if uid == 0:
            os.chown(home, 1, 1)
        managers.append(manager)
        return manager

    yield make, env, now
    for manager in managers:
        manager.cancel()
        wait(manager, lambda v: manager._status not in auth._ACTIVE)


class PipeProc:
    def __init__(self):
        read, self.write = os.pipe()
        self.stdout = os.fdopen(read, "rb", buffering=0)
        self.pid = 987654
        self.rc = None
        self.waited = False
        self.block_cleanup = None

    def emit(self, text):
        os.write(self.write, text)

    def poll(self):
        return self.rc

    def wait(self, timeout=None):
        if self.block_cleanup:
            self.block_cleanup.wait(2)
        self.waited = True
        return self.rc or 0

    def close(self):
        os.close(self.write)


def wait(manager, predicate, timeout=3):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        view = manager.status()
        if predicate(view):
            return view
        time.sleep(0.005)
    pytest.fail(f"State did not settle: {manager.status()}")


def test_gates_and_cached_status(setup):
    make, env, _ = setup
    manager = make(popen_factory=lambda *a, **k: pytest.fail("spawn"))
    assert manager.status()["status"] == "disconnected"
    for key, value in [("RADAR_CODEX_AUTH_ENABLED", "0"), ("CODEX_BIN", "relative")]:
        old = env[key]
        env[key] = value
        assert manager.connect()["status"] == "unavailable"
        env[key] = old
    manager._uid = lambda: 0
    assert manager.status()["status"] == "unavailable"
    json.dumps(manager.status())


def test_home_symlink_and_mode(setup, tmp_path):
    make, env, _ = setup
    manager = make()
    home = env["CODEX_HOME"]
    link = tmp_path / "link"
    link.symlink_to(home)
    env["CODEX_HOME"] = str(link)
    assert manager.status()["status"] == "unavailable"
    env["CODEX_HOME"] = home
    os.chmod(home, 0o755)
    assert manager.status()["status"] == "unavailable"


def test_pipe_partial_no_newline_and_hard_read_cap(setup):
    make, _, now = setup
    manager = make()
    proc = PipeProc()
    try:
        proc.emit(b"x")
        before = time.monotonic()
        assert manager._read_bounded(proc.stdout, now[0] + 10) == "x"
        assert time.monotonic() - before < 0.2
        proc.emit(b"a" * 4096)
        assert len(manager._read_bounded(proc.stdout, now[0] + 10)) == auth._READ_CAP
        now[0] += 20
        assert manager._read_bounded(proc.stdout, now[0] - 1) == ""
    finally:
        proc.stdout.close()
        proc.close()


@pytest.mark.parametrize("code", ["ABCD-1234", "ABCD-12345", "AB123-CD456"])
def test_login_parse_expiry_and_filtered_environment(setup, code):
    make, env, now = setup
    env["OPENAI_API_KEY"] = "SECRET"
    proc = PipeProc()
    seen = {}

    def popen(argv, **kw):
        seen.update(argv=argv, **kw)
        return proc

    manager = make(popen_factory=popen)
    try:
        manager.connect()
        proc.emit(("\x1b[32mhttps://auth.openai.com/codex/device\x1b[0m " + code).encode())
        view = wait(manager, lambda v: v["status"] == "pending")
        assert view["user_code"] == code
        assert view["verification_uri"] == auth._URL
        assert view["expires_at"] == 1900.0
        assert seen["argv"][-3:] == [env["CODEX_BIN"], "login", "--device-auth"]
        assert "SECRET" not in json.dumps(seen["env"])
        assert seen["stderr"] == subprocess.DEVNULL
        now[0] += 901
        view = wait(manager, lambda v: v["status"] == "expired")
        assert "user_code" not in view
        assert proc.waited
    finally:
        proc.close()


def test_cancel_cleanup_blocks_reconnect_without_locking_status(setup):
    make, _, now = setup
    proc = PipeProc()
    proc.block_cleanup = threading.Event()
    calls = []

    def popen(*args, **kwargs):
        calls.append(True)
        return proc

    manager = make(popen_factory=popen)
    try:
        manager.connect()
        proc.emit((auth._URL + " ABCD-1234").encode())
        wait(manager, lambda v: v["status"] == "pending")
        before = time.monotonic()
        manager.cancel()
        assert time.monotonic() - before < 0.1
        now[0] += 10
        manager.connect()
        manager.check()
        manager.test()
        assert len(calls) == 1
        assert manager.status()["status"] == "starting"
        proc.block_cleanup.set()
        wait(manager, lambda v: v["status"] == "disconnected")
        fd = manager._take_login_lock()
        manager._release_login_lock(fd)
    finally:
        proc.block_cleanup.set()
        proc.close()


def test_lock_only_cooperating_managers(setup):
    make, _, _ = setup
    manager = make()
    fd = manager._take_login_lock()
    try:
        other = make(popen_factory=lambda *a, **k: pytest.fail("spawn"))
        other.connect()
        wait(other, lambda v: v["status"] == "error")
    finally:
        manager._release_login_lock(fd)


def test_single_check_worker_and_no_overlapping_operations(setup):
    make, _, now = setup
    entered, finish = threading.Event(), threading.Event()
    calls = []

    def run(*args, **kwargs):
        calls.append(kwargs)
        entered.set()
        finish.wait(2)
        return subprocess.CompletedProcess([], 1)

    manager = make(run=run, inference=lambda *a: pytest.fail("inference"))
    manager._connection_test = "passed"
    manager.check()
    assert entered.wait(1)
    for _ in range(5):
        now[0] += 10
        manager.check()
        manager.connect()
        manager.test()
        assert manager.status()["connection_test"] == "untested"
    assert len(calls) == 1
    assert calls[0]["timeout"] == 20
    assert calls[0]["stderr"] == subprocess.DEVNULL
    finish.set()
    wait(manager, lambda v: v["status"] == "disconnected")
    assert not hasattr(manager, "_workers")


def test_inference_cooldown_from_completion_and_no_get_test(setup, monkeypatch):
    make, _, now = setup
    seen = []

    class Runner:
        def __init__(self, **kw):
            assert kw["timeout"] == 45

        def run(self, prompt, **kw):
            assert kw["allow_tools"] is False
            assert kw["schema"]["additionalProperties"] is False
            seen.append(True)
            return '{"ok": true}'

    monkeypatch.setattr(auth, "CodexRunner", Runner)
    manager = make()
    manager.status()
    assert not seen
    manager.test()
    wait(manager, lambda v: v["connection_test"] == "passed" and v["status"] == "connected")
    now[0] += 29
    manager.test()
    assert len(seen) == 1
    now[0] += 2
    manager.test()
    wait(manager, lambda v: len(seen) == 2 and v["connection_test"] == "passed" and v["status"] == "connected")
    manager._run = lambda *a, **kw: subprocess.CompletedProcess([], 1)
    manager.check()
    wait(manager, lambda v: v["status"] == "disconnected")
    assert manager.status()["connection_test"] == "untested"


def test_errors_sanitized(setup):
    make, _, _ = setup

    def fail(*args):
        raise RuntimeError("SECRET")

    manager = make(inference=fail)
    manager.test()
    view = wait(manager, lambda v: v["connection_test"] == "failed")
    assert "SECRET" not in json.dumps(view)


def test_provider_display_uses_actual_backend_defaults(setup):
    make, env, _ = setup
    env.pop("LLM_PROVIDER")
    env.pop("RADAR_AGENT_PROVIDER")
    assert make().status()["providers"] == {"extraction": "anthropic", "qa": "hermes"}


def test_cancel_during_spawn_cannot_publish_pending(setup):
    make, _, _ = setup
    entered, release = threading.Event(), threading.Event()
    proc = PipeProc()

    def popen(*args, **kw):
        assert kw["pass_fds"]
        entered.set()
        release.wait(2)
        return proc

    manager = make(popen_factory=popen)
    try:
        manager.connect()
        assert entered.wait(1)
        manager.cancel()
        proc.emit((auth._URL + " ABCD-1234").encode())
        release.set()
        view = wait(manager, lambda v: v["status"] == "disconnected")
        assert "user_code" not in view
        assert proc.waited
    finally:
        release.set()
        proc.close()


def test_wall_clock_jump_does_not_expire_login(setup):
    make, _, now = setup
    proc = PipeProc()
    manager = make(popen_factory=lambda *a, **kw: proc)
    wall = [100.0]
    manager._clock = lambda: wall[0]
    try:
        manager.connect()
        proc.emit((auth._URL + " ABCD-1234").encode())
        view = wait(manager, lambda v: v["status"] == "pending")
        assert view["expires_at"] == 1000.0
        wall[0] += 100000
        time.sleep(0.15)
        assert manager.status()["status"] == "pending"
        now[0] += 901
        wait(manager, lambda v: v["status"] == "expired")
    finally:
        proc.close()


def test_singleton():
    assert auth.get_manager() is auth.get_manager()
