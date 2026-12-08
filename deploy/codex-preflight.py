import os
from pathlib import Path
import stat
import sys


CODEX_HOME = Path("/var/lib/founder-radar-codex")


def trusted_cli(value: str) -> None:
    path = Path(value)
    if not value or not path.is_absolute() or not path.is_file() or not os.access(path, os.X_OK):
        raise ValueError("CODEX_BIN must name an explicit absolute executable")
    for candidate in (path, path.resolve(strict=True)):
        for entry in (candidate, *candidate.parents):
            metadata = entry.stat()
            if metadata.st_uid != 0 or metadata.st_mode & (stat.S_IWGRP | stat.S_IWOTH):
                raise ValueError("CODEX_BIN and its resolved parents must be root-owned and not group/world writable")


def writable_home(value: str) -> None:
    path = Path(value)
    if path != CODEX_HOME or path.resolve() != CODEX_HOME or not path.is_dir():
        raise ValueError("CODEX_HOME must be /var/lib/founder-radar-codex, not a linked or shared auth directory")
    metadata = path.stat()
    if metadata.st_uid != os.geteuid() or stat.S_IMODE(metadata.st_mode) != 0o700:
        raise ValueError("CODEX_HOME must be service-owned with mode 0700")
    if not os.access(path, os.W_OK | os.X_OK):
        raise ValueError("CODEX_HOME must be writable by the service")


def main() -> int:
    from radar.agents.providers import selected_provider

    try:
        if not any(selected_provider(kind) == "codex" for kind in ("qa", "extraction")):
            return 0
        trusted_cli(os.environ.get("CODEX_BIN", ""))
        writable_home(os.environ.get("CODEX_HOME", str(CODEX_HOME)))
    except (ValueError, OSError, RuntimeError) as exc:
        print(f"Codex deployment preflight failed: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
