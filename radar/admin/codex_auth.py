"""Bounded device sign-in and explicit connection probes for the admin UI.

The flock coordinates cooperating managers only, not arbitrary terminal CLI
logins. No auth is copied, no raw CLI output is logged or exposed. A login
has an independent timeout supervisor which best-effort kills its session
process group even if the web process exits. SIGKILL of the whole service
cgroup remains the service manager's responsibility.
"""

from __future__ import annotations

import atexit
import fcntl
import json
import os
from pathlib import Path
import re
import select
import signal
import stat
import subprocess
import threading
import time
from typing import Any, Callable, Mapping

from radar.agents.codex import CodexRunner
from radar.agents.providers import activate_codex, selected_provider

_URL = "https://auth.openai.com/codex/device"
_CODE = re.compile(r"(?<![A-Z0-9-])([A-Z0-9]{4,8}-[A-Z0-9]{4,8})(?![A-Z0-9-])")
_ANSI = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")
_ACTIVE = {"starting", "pending", "checking", "testing", "cancelling"}
_MESSAGES = {
    "unavailable": "Codex device sign-in is not available on this service.",
    "disconnected": "Codex is not signed in.",
    "starting": "Starting Codex sign-in.",
    "pending": "Open the verification page and enter the code to sign in.",
    "connected": "Codex is signed in.",
    "checking": "Checking Codex sign-in status.",
    "testing": "Testing the Codex connection.",
    "error": "Codex operation failed. You can try again.",
    "expired": "The sign-in code expired. Start again for a new code.",
}
_SCHEMA = {"type": "object", "properties": {"ok": {"type": "boolean"}},
           "required": ["ok"], "additionalProperties": False}
_PROMPT = 'Return only the JSON object {"ok": true}.'
_READ_CAP = 1024
_BUFFER_CAP = 8192


class CodexAuthManager:
    """No request waits for a CLI/model operation; status never spawns.

    Process, inference, wall-clock and monotonic-clock seams are injectable.
    Injected runners must honor their timeout; production uses subprocess.
    """

    def __init__(self, *, env: Mapping[str, str] | None = None,
                 popen_factory: Callable[..., Any] | None = None,
                 run: Callable[..., Any] | None = None,
                 inference: Callable[..., str] | None = None,
                 activate: Callable[[], None] | None = None,
                 clock: Callable[[], float] | None = None,
                 monotonic: Callable[[], float] | None = None,
                 geteuid: Callable[[], int] | None = None) -> None:
        self._env = os.environ if env is None else env
        self._popen = popen_factory or subprocess.Popen
        self._run = run or subprocess.run
        self._inference = inference
        self._activate = activate or (lambda: activate_codex(self._env))
        self._clock = clock or time.time
        self._mono = monotonic or time.monotonic
        self._uid = geteuid or os.geteuid
        self._lock = threading.RLock()
        self._status = "disconnected"
        self._connection_test = "untested"
        self._activation_failed = False
        self._code = None
        self._expires = None
        self._proc = None
        self._generation = 0
        self._cooldowns: dict[str, float] = {}

    def _available(self) -> bool:
        try:
            binary = self._env.get("CODEX_BIN", "")
            home = Path(self._env.get("CODEX_HOME", ""))
            meta = home.lstat()
            return bool(
                self._env.get("RADAR_CODEX_AUTH_ENABLED") == "1"
                and self._uid() != 0 and os.path.isabs(binary)
                and os.path.isfile(binary) and os.access(binary, os.X_OK)
                and home.is_absolute() and str(home.resolve(strict=True)) == str(home)
                and stat.S_ISDIR(meta.st_mode) and not home.is_symlink()
                and stat.S_IMODE(meta.st_mode) == 0o700 and meta.st_uid == self._uid()
            )
        except (OSError, ValueError, RuntimeError):
            return False

    def _child_env(self) -> dict[str, str]:
        return {key: value for key, value in self._env.items()
                if key in {"PATH", "HOME", "USER", "LOGNAME", "LANG", "CODEX_HOME",
                           "SSL_CERT_FILE", "SSL_CERT_DIR"} or key.startswith("LC_")}

    def status(self) -> dict:
        with self._lock:
            state = self._status
            if state == "cancelling":
                state = "starting"
            if not self._available() and self._status not in _ACTIVE:
                state = "unavailable"
            providers = {kind: selected_provider(kind, self._env) for kind in ("extraction", "qa")}
            active = all(value == "codex" for value in providers.values())
            activation = "failed" if self._activation_failed else "active" if active else "inactive"
            message = _MESSAGES[state]
            if self._activation_failed:
                message = "Codex verification passed, but activation failed. Provider selection was not changed."
            elif state == "connected" and active:
                message = "Codex is active for extraction and Today QA."
            elif state == "disconnected" and active:
                message = "Codex is selected for extraction and Today QA. Refresh status to check the saved sign-in."
            elif state == "connected":
                message = "Codex is signed in. Connect or Test connection to verify and activate it."
            view = {"status": state, "message": message,
                    "expires_at": self._expires if state in {"starting", "pending"} else None,
                    "connection_test": self._connection_test,
                    "activation": activation, "providers": providers}
            if state == "pending":
                view.update(user_code=self._code, verification_uri=_URL)
            return view

    def _begin(self, action: str, state: str) -> bool:
        if self._status in _ACTIVE:
            return False
        if not self._available():
            self._status = "unavailable"
            return False
        if self._mono() < self._cooldowns.get(action, float("-inf")):
            return False
        self._cooldowns[action] = self._mono() + 3
        self._generation += 1
        self._status = state
        self._code = self._expires = None
        self._connection_test = "running" if action == "test" else "untested"
        self._activation_failed = False
        return True

    def _launch(self, action: str, state: str) -> dict:
        with self._lock:
            if self._begin(action, state):
                token = self._generation
                threading.Thread(target=self._work, args=(action, token), daemon=True).start()
        return self.status()

    def connect(self) -> dict:
        return self._launch("connect", "starting")

    def check(self) -> dict:
        return self._launch("check", "checking")

    def test(self) -> dict:
        return self._launch("test", "testing")

    def _take_login_lock(self) -> int:
        path = os.path.join(self._env["CODEX_HOME"], ".device-auth.lock")
        fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
        try:
            meta = os.fstat(fd)
            if not stat.S_ISREG(meta.st_mode) or meta.st_uid != self._uid():
                raise OSError("unsafe lock")
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return fd
        except Exception:
            os.close(fd)
            raise

    @staticmethod
    def _release_login_lock(fd: int) -> None:
        os.close(fd)

    @staticmethod
    def _terminate_proc(proc: Any) -> None:
        for sig in (signal.SIGTERM, signal.SIGKILL):
            try:
                os.killpg(proc.pid, sig)
            except ProcessLookupError:
                pass
            try:
                proc.wait(timeout=1)
                return
            except subprocess.TimeoutExpired:
                pass

    def _read_bounded(self, stream: Any, deadline: float) -> str:
        remaining = deadline - self._mono()
        if remaining <= 0:
            return ""
        fd = stream.fileno()
        os.set_blocking(fd, False)
        ready, _, _ = select.select([fd], [], [], min(0.1, remaining))
        if not ready:
            return ""
        try:
            return os.read(fd, _READ_CAP).decode("utf-8", errors="replace")
        except BlockingIOError:
            return ""

    def _login(self, token: int) -> str:
        fd = self._take_login_lock()
        proc = None
        try:
            home = self._env["CODEX_HOME"]
            proc = self._popen(
                ["/usr/bin/timeout", "--signal=TERM", "--kill-after=2s", "900s",
                 self._env["CODEX_BIN"], "login", "--device-auth"],
                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                env=self._child_env(), cwd=home, start_new_session=True, pass_fds=(fd,))
            deadline = self._mono() + 900
            with self._lock:
                self._proc = proc
                self._expires = float(self._clock() + 900)
            buf = ""
            while self._mono() < deadline:
                with self._lock:
                    if token != self._generation:
                        return "disconnected"
                chunk = self._read_bounded(proc.stdout, deadline)
                buf = (buf + chunk)[-_BUFFER_CAP:]
                text = _ANSI.sub("", buf)
                code = _CODE.search(text)
                if code and re.search(re.escape(_URL) + r"(?=[\s\x1b]|$)", text):
                    with self._lock:
                        if token == self._generation:
                            self._status, self._code = "pending", code[1]
                rc = proc.poll()
                if rc is not None:
                    proc.wait(timeout=1)
                    return "connected" if rc == 0 else "expired" if rc == 124 else "error"
            return "expired"
        finally:
            try:
                if proc is not None:
                    self._terminate_proc(proc)
                    if proc.stdout is not None:
                        proc.stdout.close()
            finally:
                self._release_login_lock(fd)

    def _verify_and_activate(self, token: int) -> str:
        with self._lock:
            if token != self._generation:
                return "disconnected"
            self._status = "testing"
            self._connection_test = "running"
            self._code = self._expires = None
        try:
            if self._inference:
                answer = self._inference(_PROMPT, _SCHEMA)
            else:
                answer = CodexRunner(timeout=45, binary=self._env["CODEX_BIN"]).run(
                    _PROMPT, schema=_SCHEMA, allow_tools=False)
            parsed = json.loads(answer)
            passed = isinstance(parsed, dict) and set(parsed) == {"ok"} and parsed["ok"] is True
        except Exception:
            passed = False
        with self._lock:
            self._cooldowns["test"] = self._mono() + 30
            if token != self._generation:
                return "disconnected"
            self._connection_test = "passed" if passed else "failed"
            if not passed:
                return "error"
            try:
                self._activate()
            except Exception:
                self._activation_failed = True
                return "error"
        return "connected"

    def _work(self, action: str, token: int) -> None:
        result = "error"
        try:
            if action == "connect":
                result = self._login(token)
                if result == "connected":
                    result = self._verify_and_activate(token)
            elif action == "check":
                done = self._run([self._env["CODEX_BIN"], "login", "status"],
                                 stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                 stderr=subprocess.DEVNULL, timeout=20, env=self._child_env(),
                                 cwd=self._env["CODEX_HOME"])
                result = "connected" if done.returncode == 0 else "disconnected"
            else:
                result = self._verify_and_activate(token)
        except Exception:
            result = "error"
        finally:
            with self._lock:
                if token == self._generation:
                    self._status = result
                    if result != "connected" and self._connection_test == "running":
                        self._connection_test = "failed"
                elif self._status == "cancelling":
                    self._status = "disconnected"
                self._proc = None
                self._code = self._expires = None

    def cancel(self) -> dict:
        with self._lock:
            if self._status in {"starting", "pending"}:
                self._generation += 1
                self._status = "cancelling"
                self._connection_test = "untested"
                self._code = self._expires = None
        return self.status()

    def close(self) -> None:
        self.cancel()


_manager: Any = None
_manager_lock = threading.Lock()


def get_manager():
    global _manager
    with _manager_lock:
        if _manager is None:
            path = os.environ.get("RADAR_CODEX_CONVERSATION_AUTH_SOCKET")
            if path:
                from radar.admin.codex_auth_control import AuthControlClient
                from radar.admin.codex_connections import CodexConnections

                remote = AuthControlClient(path, int(os.environ["RADAR_CODEX_CONVERSATION_AUTH_UID"]))
                _manager = CodexConnections(CodexAuthManager(activate=lambda: None), remote,
                    activate=lambda: activate_codex(os.environ),
                    providers=lambda: {kind: selected_provider(kind) for kind in ("extraction", "qa")})
            else:
                _manager = CodexAuthManager()
            atexit.register(_manager.close)
        return _manager
