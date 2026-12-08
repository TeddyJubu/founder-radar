"""Persistent selection shared by web requests, CLI runs, and systemd jobs."""

import json
import os
from pathlib import Path
import stat
import tempfile
from typing import Mapping


DEFAULT_HOME = "/var/lib/founder-radar-codex"
DEFAULT_BINARY = "/usr/local/bin/founder-radar-codex"


class ProviderStateError(RuntimeError):
    pass


def state_path(env: Mapping[str, str] | None = None) -> Path:
    env = os.environ if env is None else env
    return Path(env.get("RADAR_PROVIDER_STATE") or str(Path(env.get("CODEX_HOME") or DEFAULT_HOME) / "providers.json"))


def selection(env: Mapping[str, str] | None = None) -> dict | None:
    path = state_path(env)
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise ProviderStateError("Provider selection cannot be read") from exc
    try:
        with os.fdopen(fd, "r", encoding="utf-8") as stream:
            if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                raise ProviderStateError("Invalid provider selection")
            raw = stream.read(4097)
        data = json.loads(raw) if len(raw) <= 4096 else None
        if data != {"version": 1, "provider": "codex"}:
            raise ProviderStateError("Invalid provider selection")
        return data
    except (OSError, ValueError, UnicodeError) as exc:
        raise ProviderStateError("Invalid provider selection") from exc


def selected_provider(kind: str, env: Mapping[str, str] | None = None) -> str:
    env = os.environ if env is None else env
    if kind not in {"extraction", "qa"}:
        raise ValueError("Unknown provider role")
    if selection(env) is not None:
        return "codex"
    key, default = ("LLM_PROVIDER", "anthropic") if kind == "extraction" else ("RADAR_AGENT_PROVIDER", "hermes")
    return (env.get(key) or default).strip().lower()


def activate_codex(env: Mapping[str, str] | None = None) -> None:
    path = state_path(env)
    parent = path.parent
    metadata = parent.lstat()
    if (not parent.is_absolute() or parent.resolve() != parent or parent.is_symlink()
            or metadata.st_uid != os.geteuid() or stat.S_IMODE(metadata.st_mode) != 0o700):
        raise ProviderStateError("Provider state requires a private service-owned directory")
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=parent, delete=False) as stream:
            temporary = Path(stream.name)
            json.dump({"version": 1, "provider": "codex"}, stream)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        temporary = None
    except OSError as exc:
        raise ProviderStateError("Could not activate Codex; provider selection was not changed") from exc
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
