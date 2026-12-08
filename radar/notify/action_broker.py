"""Typed, peer-authenticated Radar actions with durable at-most-once attempts."""

from __future__ import annotations

import argparse
from contextlib import contextmanager
from dataclasses import dataclass
import fcntl
import hashlib
import json
import os
import re
from pathlib import Path
import selectors
import signal
import socket
import socketserver
import sqlite3
import stat
import struct
import subprocess
import time
import unicodedata
from typing import Callable, Sequence

MAX_REQUEST = 8192
MAX_OUTPUT = 65536
MAX_RESPONSE = MAX_OUTPUT * 6 + 4096
FUNDS = {"northstar", "dsw", "outward", "anticus"}
VERDICTS = {"worth contacting", "not for me", "unsure"}
UNCERTAIN = {"status": "uncertain", "message": "This request may have run or may still be running. Check Radar before submitting a new action; it will not be replayed automatically."}


@dataclass(frozen=True)
class BrokerPolicy:
    bridge_uid: int
    owner_id: int
    bot_id: int
    allow_mutations: bool = False

    def __post_init__(self):
        if (any(type(value) is not int or value <= 0 for value in (self.bridge_uid, self.owner_id, self.bot_id))
                or type(self.allow_mutations) is not bool):
            raise ValueError("Explicit non-root bridge identity and positive Telegram identities are required")


@dataclass(frozen=True)
class CliResult:
    returncode: int
    stdout: str


def _company(value) -> str:
    if (not isinstance(value, str) or not value.strip() or len(value) > 240
            or value.lstrip().startswith("-")
            or any(unicodedata.category(c) in {"Cc", "Cf", "Cs", "Zl", "Zp"} for c in value)):
        raise ValueError("Invalid company")
    return value.strip()


def compile_action(action: dict) -> list[str]:
    if not isinstance(action, dict):
        raise ValueError("Action must be an object")
    name = action.get("name")
    if name in ("today", "status") and set(action) == {"name"}:
        return [name]
    if set(action) == {"name"}:
        readonly = {"week": ["digest", "--week"], "focus_status": ["focus"],
                    "schedule": ["rotation"], "help": [], "sheet": []}
        if isinstance(name, str) and name in readonly:
            return readonly[name]
        if name == "clearfocus":
            return ["focus", "--clear", "--note", "Telegram"]
        if name == "clearrotation":
            return ["rotation", "--clear", "--note", "Telegram"]
    if name == "fund" and set(action) == {"name", "fund"}:
        if not isinstance(action["fund"], str) or action["fund"] not in FUNDS:
            raise ValueError("Invalid fund")
        return ["fund", action["fund"]]
    if name == "focus" and set(action) == {"name", "fund", "days"}:
        from radar.focus import MAX_DAYS

        if (not isinstance(action["fund"], str) or action["fund"] not in FUNDS
                or type(action["days"]) is not int or not 1 <= action["days"] <= MAX_DAYS):
            raise ValueError("Invalid focus")
        return ["focus", action["fund"], "--days", str(action["days"]), "--note", "Telegram"]
    if name == "rotation" and set(action) == {"name", "slots"}:
        slots = action["slots"]
        if (not isinstance(slots, list) or not 1 <= len(slots) <= 7
                or any(not isinstance(slot, str) or not re.fullmatch(
                    r"(?:mon|tue|wed|thu|fri|sat|sun)=(?:northstar|dsw|outward|anticus|all|none|off)", slot)
                       for slot in slots)
                or len({slot.split("=", 1)[0] for slot in slots}) != len(slots)):
            raise ValueError("Invalid rotation")
        return ["rotation", *slots, "--note", "Telegram"]
    if name == "search" and set(action) <= {"name", "fund"}:
        argv = ["search", "--background", "--send"]
        if "fund" in action:
            if not isinstance(action["fund"], str) or action["fund"] not in FUNDS:
                raise ValueError("Invalid fund")
            argv += ["--fund", action["fund"]]
        return argv
    if name == "why" and set(action) == {"name", "company"}:
        return ["show", "--", _company(action["company"])]
    if name == "decide" and set(action) == {"name", "company", "verdict"}:
        if not isinstance(action["verdict"], str) or action["verdict"] not in VERDICTS:
            raise ValueError("Invalid verdict")
        return ["decide", "--verdict", action["verdict"], "--", _company(action["company"])]
    raise ValueError("Unknown action or fields")


def _owner_requested(action: dict, text: str) -> bool:
    try:
        return _matches_owner_text(action, text)
    except Exception:
        return False


def _matches_owner_text(action: dict, text: str) -> bool:
    from radar.notify.telegram_gateway import decision_intent, plan

    if action["name"] == "decide":
        intent = decision_intent(text)
        return bool(intent and intent[0] == action["verdict"]
                    and intent[1].casefold() == _company(action["company"]).casefold())
    kind, payload = plan(text)
    return kind == "argv" and payload == compile_action(action)


def run_cli(argv: Sequence[str], *, timeout: float = 60, output_limit: int = MAX_OUTPUT) -> CliResult:
    proc = subprocess.Popen(list(argv), stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                            stderr=subprocess.DEVNULL, start_new_session=True)
    try:
        deadline = time.monotonic() + timeout
        chunks = []
        size = 0
        with selectors.DefaultSelector() as selector:
            selector.register(proc.stdout, selectors.EVENT_READ)
            while selector.get_map():
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError("Radar command timed out")
                for key, _ in selector.select(min(remaining, .1)):
                    chunk = os.read(key.fd, 4096)
                    if not chunk:
                        selector.unregister(key.fileobj)
                        continue
                    size += len(chunk)
                    if size > output_limit:
                        raise RuntimeError("Radar output limit exceeded")
                    chunks.append(chunk)
        while os.waitid(os.P_PID, proc.pid, os.WEXITED | os.WNOHANG | os.WNOWAIT) is None:
            if time.monotonic() >= deadline:
                raise TimeoutError("Radar command timed out")
            time.sleep(.01)
        stdout = b"".join(chunks).decode("utf-8", errors="replace")
    finally:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass
        proc.wait()
        if proc.stdout is not None:
            proc.stdout.close()
    return CliResult(proc.returncode, stdout)


def read_frame(conn: socket.socket, limit: int, timeout: float) -> bytes:
    deadline = time.monotonic() + timeout
    data = bytearray()
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("Frame read timed out")
        conn.settimeout(remaining)
        chunk = conn.recv(min(4096, limit + 1 - len(data)))
        if not chunk:
            raise ValueError("Incomplete frame")
        newline = chunk.find(b"\n")
        data += chunk if newline < 0 else chunk[:newline + 1]
        if len(data) > limit:
            raise ValueError("Frame too large")
        if newline >= 0:
            return bytes(data)


def _bounded_message(text: str) -> str:
    text = text[:MAX_OUTPUT]
    while len(json.dumps(text)) > MAX_RESPONSE - 4096:
        text = text[:len(text) // 2]
    return text


def _private_parent(path: Path) -> None:
    parent = path.parent
    try:
        metadata = parent.lstat()
    except OSError:
        raise ValueError("Journal requires a private, service-owned directory") from None
    if (not path.is_absolute() or parent.resolve() != parent or not stat.S_ISDIR(metadata.st_mode)
            or metadata.st_uid != os.geteuid() or stat.S_IMODE(metadata.st_mode) != 0o700):
        raise ValueError("Journal requires a private, service-owned directory")


class ActionBroker:
    def __init__(self, policy: BrokerPolicy, journal: Path, cli: Sequence[str],
                 *, runner: Callable[[Sequence[str]], CliResult] = run_cli):
        self.policy, self.journal, self.cli, self.runner = policy, Path(journal), tuple(cli), runner
        if len(self.cli) != 1 or not os.path.isabs(self.cli[0]):
            raise ValueError("One absolute Radar executable is required")
        _private_parent(self.journal)
        try:
            fd = os.open(self.journal, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
        except OSError:
            raise ValueError("Journal cannot be safely opened") from None
        try:
            metadata = os.fstat(fd)
            if (not stat.S_ISREG(metadata.st_mode) or metadata.st_uid != os.geteuid()
                    or stat.S_IMODE(metadata.st_mode) != 0o600):
                raise ValueError("Journal must be a private, service-owned regular file")
        finally:
            os.close(fd)
        with self._connect() as conn:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("CREATE TABLE IF NOT EXISTS action_request (request_key TEXT PRIMARY KEY, fingerprint TEXT NOT NULL, result TEXT)")

    @contextmanager
    def _connect(self):
        conn = sqlite3.connect(self.journal, timeout=5)
        try:
            conn.execute("PRAGMA synchronous=FULL")
            with conn:
                yield conn
        finally:
            conn.close()

    def handle(self, uid: int, request: dict) -> dict:
        if uid != self.policy.bridge_uid:
            return {"status": "denied", "message": "Not authorized"}
        required = {"version", "bot_id", "update_id", "user_id", "chat_id", "action", "source_text", "forwarded"}
        if (not isinstance(request, dict) or set(request) != required
                or any(type(request[key]) is not int for key in required - {"action", "source_text", "forwarded"})
                or not isinstance(request["source_text"], str) or len(request["source_text"]) > 4096
                or type(request["forwarded"]) is not bool
                or request["version"] != 1 or request["update_id"] < 0):
            return {"status": "invalid", "message": "Invalid request"}
        if (request["user_id"] != self.policy.owner_id or request["chat_id"] != self.policy.owner_id
                or request["bot_id"] != self.policy.bot_id):
            return {"status": "denied", "message": "Not authorized"}
        try:
            argv = compile_action(request["action"])
        except (ValueError, TypeError):
            return {"status": "invalid", "message": "Invalid action"}
        if request["forwarded"]:
            return {"status": "denied", "message": "Forwarded content cannot authorize actions"}
        if request["action"]["name"] in {"decide", "search", "focus", "clearfocus", "rotation", "clearrotation"}:
            if not self.policy.allow_mutations:
                return {"status": "disabled", "message": "Mutations and searches are disabled in this broker profile"}
            if not _owner_requested(request["action"], request["source_text"]):
                return {"status": "denied", "message": "An explicit matching owner command is required"}
        fingerprint = hashlib.sha256(json.dumps({"action": request["action"], "argv": argv},
                                               ensure_ascii=True, sort_keys=True).encode()).hexdigest()
        request_key = f"{self.policy.bot_id}:{request['update_id']}"
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT fingerprint, result FROM action_request WHERE request_key=?", (request_key,)).fetchone()
            if row:
                if row[0] != fingerprint:
                    return {"status": "conflict", "message": "This update already belongs to a different action"}
                return json.loads(row[1]) if row[1] is not None else dict(UNCERTAIN)
            conn.execute("INSERT INTO action_request VALUES (?, ?, NULL)", (request_key, fingerprint))
        result = dict(UNCERTAIN)
        try:
            if argv:
                completed = self.runner([*self.cli, *argv])
            else:
                from radar.notify.telegram_gateway import plan

                kind, message = plan(f"/{request['action']['name']}")
                if kind != "text" or not isinstance(message, str):
                    raise ValueError("Invalid informational response")
                completed = CliResult(0, message)
            if completed.returncode == 0:
                result = {"status": "done", "message": _bounded_message(completed.stdout.strip()) or "Completed"}
        except Exception:
            pass
        try:
            with self._connect() as conn:
                conn.execute("UPDATE action_request SET result=? WHERE request_key=?", (json.dumps(result), request_key))
        except sqlite3.Error:
            return dict(UNCERTAIN)
        return result


def peer_uid(conn: socket.socket) -> int:
    return struct.unpack("3i", conn.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i")))[1]


def handle_connection(conn: socket.socket, broker: ActionBroker) -> None:
    conn.settimeout(2)
    try:
        uid = peer_uid(conn)
        if uid != broker.policy.bridge_uid:
            result = {"status": "denied", "message": "Not authorized"}
        else:
            raw = read_frame(conn, MAX_REQUEST, 2)
            result = broker.handle(uid, json.loads(raw))
    except (ValueError, OSError, sqlite3.Error, RecursionError):
        result = {"status": "invalid", "message": "Request could not be processed"}
    except Exception:
        result = dict(UNCERTAIN)
    try:
        conn.settimeout(10)
        conn.sendall(json.dumps(result).encode() + b"\n")
    except OSError:
        pass


def _acquire_instance_lock(path: Path) -> int:
    """One broker per socket directory, held for the broker's whole lifetime.

    The returned descriptor must stay open until shutdown; losing it loses
    the singleton guarantee. Fail closed on anything unsafe: a symlink, a
    non-regular or foreign-owned file, a permissive mode, or a lock already
    held by a live broker. A live broker is never disturbed — the caller
    must exit rather than clean up its socket.
    """
    try:
        fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    except OSError:
        raise ValueError("Instance lock cannot be safely opened") from None
    try:
        metadata = os.fstat(fd)
        if (not stat.S_ISREG(metadata.st_mode) or metadata.st_uid != os.geteuid()):
            raise ValueError("Instance lock must be a service-owned regular file")
        if stat.S_IMODE(metadata.st_mode) != 0o600:
            raise ValueError("Instance lock must be private (mode 0600)")
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise ValueError("Another broker instance already holds this socket lock") from None
    except BaseException:
        os.close(fd)
        raise
    return fd


def _clear_stale_socket(path: Path) -> None:
    """Remove a leftover socket file only while holding the instance lock."""
    try:
        existing = path.lstat()
    except FileNotFoundError:
        return
    if not stat.S_ISSOCK(existing.st_mode) or existing.st_uid != os.geteuid():
        raise ValueError("Socket path is occupied by something other than a stale broker socket")
    path.unlink()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--socket", type=Path, required=True)
    parser.add_argument("--journal", type=Path, required=True)
    parser.add_argument("--bridge-uid", type=int, required=True)
    parser.add_argument("--bridge-gid", type=int, required=True)
    parser.add_argument("--owner-id", type=int, required=True)
    parser.add_argument("--bot-id", type=int, required=True)
    parser.add_argument("--radar-bin", default="/usr/local/bin/founder-radar")
    parser.add_argument("--allow-mutations", action="store_true")
    args = parser.parse_args()
    if os.geteuid() == 0:
        parser.error("The broker must run as the Radar service user, not root")
    if args.bridge_uid == os.geteuid() or args.bridge_gid <= 0:
        parser.error("The bridge must use a separate non-root identity and a positive group ID")
    parent = args.socket.parent
    metadata = parent.lstat()
    if (not args.socket.is_absolute() or parent.resolve() != parent
            or metadata.st_uid != os.geteuid() or metadata.st_gid != args.bridge_gid
            or stat.S_IMODE(metadata.st_mode) != 0o710):
        parser.error("Socket directory must be service-owned, bridge-group-owned, mode 0710")
    try:
        lock_fd = _acquire_instance_lock(args.socket.with_name(args.socket.name + ".lock"))
    except ValueError as exc:
        parser.error(str(exc))
    policy = BrokerPolicy(args.bridge_uid, args.owner_id, args.bot_id, args.allow_mutations)
    broker = ActionBroker(policy, args.journal, (args.radar_bin,))

    class Handler(socketserver.BaseRequestHandler):
        def handle(self):
            handle_connection(self.request, broker)

    try:
        _clear_stale_socket(args.socket)
    except ValueError as exc:
        parser.error(str(exc))
    os.umask(0o077)
    with socketserver.UnixStreamServer(str(args.socket), Handler) as server:
        try:
            os.chown(args.socket, -1, args.bridge_gid)
            os.chmod(args.socket, 0o660)
            server.serve_forever(poll_interval=.25)
        finally:
            args.socket.unlink(missing_ok=True)
            os.close(lock_fd)


if __name__ == "__main__":
    main()
