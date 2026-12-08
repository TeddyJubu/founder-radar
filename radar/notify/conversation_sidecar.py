"""Narrow inference sidecar for the restricted founder-radar Telegram bridge.

Reads one JSON line {"text": ...} on stdin, runs it through the existing
audited CodexRunner with allow_tools=False (no shell/file/MCP/web tools,
read-only sandbox, approvals never, ephemeral session, empty workspace),
and prints one JSON line {"reply": ...} on stdout.

The sidecar has no access to the action broker, the Radar database, the
Sheet, or any Telegram context — it is conversation-only and performs no
Radar action. All failures collapse to a non-zero exit; the bridge maps
that to its generic "conversation unavailable" reply, so nothing here can
surface stderr to the owner.
"""

from __future__ import annotations

import json
import os
import sys

_MAX_INPUT = 4096
_MAX_REPLY = 12000


def _bootstrap_repo() -> None:
    root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    if root not in sys.path:
        sys.path.insert(0, root)


def converse(text: str, timeout: float = 120) -> str:
    _bootstrap_repo()
    from radar.agents.codex import CodexRunner

    reply = CodexRunner(timeout=timeout).run(text, allow_tools=False)
    return reply[:_MAX_REPLY]


def main(stdin=None, stdout=None) -> int:
    stdin = stdin or sys.stdin
    stdout = stdout or sys.stdout
    try:
        raw = stdin.buffer.read(_MAX_INPUT + 1) if hasattr(stdin, "buffer") else stdin.read(_MAX_INPUT + 1)
        if isinstance(raw, str):
            raw = raw.encode()
        request = json.loads(raw)
        text = request["text"]
        if (len(raw) > _MAX_INPUT or not isinstance(request, dict) or set(request) != {"text"}
                or not isinstance(text, str) or not text.strip()):
            return 2
        reply = converse(text)
        stdout.write(json.dumps({"reply": reply}) + "\n")
        stdout.flush()
        return 0
    except Exception:
        return 1


if __name__ == "__main__":
    sys.exit(main())
