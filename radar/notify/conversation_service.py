from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import socket
import socketserver
import stat
from typing import Callable

from radar.notify.action_broker import _acquire_instance_lock, _clear_stale_socket, peer_uid, read_frame
from radar.notify.conversation_sidecar import converse

MAX_REQUEST = 32768
MAX_RESPONSE = 131072
MAX_TEXT = 4096
MAX_REPLY = 12000


def parse_request(raw: bytes) -> str:
    if len(raw) > MAX_REQUEST:
        raise ValueError("Request too large")
    payload = json.loads(raw)
    if (not isinstance(payload, dict) or set(payload) != {"text"}
            or not isinstance(payload["text"], str) or not payload["text"].strip()
            or len(payload["text"]) > MAX_TEXT):
        raise ValueError("Invalid conversation request")
    return payload["text"]


def handle_connection(conn: socket.socket, bridge_uid: int, runner: Callable[[str], str] = converse) -> None:
    response = {"error": "Conversation unavailable"}
    try:
        if peer_uid(conn) == bridge_uid:
            text = parse_request(read_frame(conn, MAX_REQUEST, 3))
            reply = runner(text)
            if isinstance(reply, str) and reply.strip() and len(reply) <= MAX_REPLY:
                response = {"reply": reply}
    except Exception:
        pass
    try:
        conn.settimeout(5)
        conn.sendall(json.dumps(response, ensure_ascii=False).encode() + b"\n")
    except OSError:
        pass


def serve(path: Path, bridge_uid: int, bridge_gid: int, runner: Callable[[str], str] = converse) -> None:
    if (os.geteuid() == 0 or type(bridge_uid) is not int or bridge_uid <= 0
            or bridge_uid == os.geteuid() or type(bridge_gid) is not int or bridge_gid <= 0):
        raise ValueError("Conversation and bridge require separate non-root identities")
    parent = path.parent
    metadata = parent.lstat()
    if (not path.is_absolute() or parent.resolve() != parent or not stat.S_ISDIR(metadata.st_mode)
            or metadata.st_uid != os.geteuid() or metadata.st_gid != bridge_gid
            or stat.S_IMODE(metadata.st_mode) != 0o710):
        raise ValueError("Conversation socket requires a private service-owned bridge-group directory")
    lock_fd = _acquire_instance_lock(path.with_name(path.name + ".lock"))
    try:
        _clear_stale_socket(path)
        class Handler(socketserver.BaseRequestHandler):
            def handle(self):
                handle_connection(self.request, bridge_uid, runner)
        os.umask(0o077)
        with socketserver.UnixStreamServer(str(path), Handler) as server:
            try:
                os.chown(path, -1, bridge_gid)
                os.chmod(path, 0o660)
                server.serve_forever(poll_interval=.25)
            finally:
                path.unlink(missing_ok=True)
    finally:
        os.close(lock_fd)


def main() -> None:
    parser = argparse.ArgumentParser(description="Private conversation-only Codex service")
    parser.add_argument("--socket", type=Path, required=True)
    parser.add_argument("--bridge-uid", type=int, required=True)
    parser.add_argument("--bridge-gid", type=int, required=True)
    args = parser.parse_args()
    try:
        serve(args.socket, args.bridge_uid, args.bridge_gid)
    except (ValueError, OSError):
        parser.exit(1, "Conversation service could not start safely\n")


if __name__ == "__main__":
    main()
