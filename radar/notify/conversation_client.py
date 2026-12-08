from __future__ import annotations

import argparse
import json
from pathlib import Path
import socket
import struct
import sys
import time

MAX_REQUEST = 32768
MAX_RESPONSE = 131072


def request(path: Path, server_uid: int, text: str, timeout: float = 125) -> str:
    if (not isinstance(path, Path) or not path.is_absolute() or type(server_uid) is not int or server_uid <= 0
            or not isinstance(text, str) or not text.strip() or len(text) > 4096
            or isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or not 0 < timeout <= 125):
        raise ValueError("Invalid conversation connection")
    data = json.dumps({"text": text}, ensure_ascii=False).encode() + b"\n"
    if len(data) > MAX_REQUEST:
        raise ValueError("Request too large")
    deadline = time.monotonic() + timeout
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as conn:
        conn.settimeout(max(.001, deadline - time.monotonic()))
        conn.connect(str(path))
        uid = struct.unpack("3i", conn.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i")))[1]
        if uid != server_uid:
            raise ValueError("Unexpected conversation peer")
        conn.sendall(data)
        output = bytearray()
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("Conversation timed out")
            conn.settimeout(remaining)
            chunk = conn.recv(min(4096, MAX_RESPONSE + 1 - len(output)))
            if not chunk:
                raise ValueError("Incomplete conversation response")
            newline = chunk.find(b"\n")
            output += chunk if newline < 0 else chunk[:newline + 1]
            if len(output) > MAX_RESPONSE:
                raise ValueError("Conversation response too large")
            if newline >= 0:
                break
    payload = json.loads(output)
    if (not isinstance(payload, dict) or set(payload) != {"reply"} or not isinstance(payload["reply"], str)
            or not payload["reply"].strip() or len(payload["reply"]) > 12000):
        raise ValueError("Invalid conversation response")
    return payload["reply"]


def main() -> int:
    parser = argparse.ArgumentParser(description="Private conversation service client")
    parser.add_argument("--socket", type=Path, required=True)
    parser.add_argument("--uid", type=int, required=True)
    args = parser.parse_args()
    try:
        raw = sys.stdin.buffer.read(MAX_REQUEST + 1)
        if len(raw) > MAX_REQUEST:
            return 2
        payload = json.loads(raw)
        if not isinstance(payload, dict) or set(payload) != {"text"}:
            return 2
        reply = request(args.socket, args.uid, payload["text"])
        print(json.dumps({"reply": reply}, ensure_ascii=False))
        return 0
    except Exception:
        return 1


if __name__ == "__main__":
    sys.exit(main())
