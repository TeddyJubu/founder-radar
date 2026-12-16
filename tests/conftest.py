"""Shared fixtures. The suite runs offline, with no credentials, in seconds.

Two guarantees are enforced here rather than by convention:

* **No network.** `socket.socket` is replaced for the whole session, so a
  forgotten real call fails loudly instead of making the suite slow and flaky.
* **No cache misses.** `offline_llm` hard-fails when an article has no recorded
  response, so nobody can accidentally add a fixture that only passes with an
  API key in the environment.
"""

from __future__ import annotations

import json
import socket
import sys
from pathlib import Path

import pytest

FIXTURES = Path(__file__).parent / "fixtures"


class NetworkBlocked(RuntimeError):
    pass


@pytest.fixture(scope="session", autouse=True)
def _no_network():
    """Block real sockets for the entire session. Loopback stays open so an
    in-process test server (if one is ever needed) still works."""
    real_socket = socket.socket

    class GuardedSocket(real_socket):
        def connect(self, address):  # type: ignore[override]
            host = address[0] if isinstance(address, tuple) else str(address)
            if host not in {"127.0.0.1", "::1", "localhost"}:
                raise NetworkBlocked(f"network access attempted: {address}")
            return super().connect(address)

        def connect_ex(self, address):  # type: ignore[override]
            host = address[0] if isinstance(address, tuple) else str(address)
            if host not in {"127.0.0.1", "::1", "localhost"}:
                raise NetworkBlocked(f"network access attempted: {address}")
            return super().connect_ex(address)

    socket.socket = GuardedSocket  # type: ignore[misc]
    try:
        yield
    finally:
        socket.socket = real_socket  # type: ignore[misc]


@pytest.fixture(scope="session", autouse=True)
def _pin_golden_extractor():
    """Golden llm-cache keys are hashes of the *builtin* extractor's text.

    Without this the suite's result would depend on which extras the machine
    has: CI (`.[dev]`, no trafilatura) computes builtin keys, a dev box with
    the `extract` extra computes trafilatura keys, and one of them always
    misses the committed cache. Pinning makes the keys environment-
    independent. See `tests/fixtures/_golden_extractor.py`.
    """
    sys.path.insert(0, str(FIXTURES))
    from _golden_extractor import pin_builtin_extractor

    pin_builtin_extractor()
    yield


@pytest.fixture(autouse=True)
def _isolate_provider_selection(monkeypatch, tmp_path):
    monkeypatch.setenv("RADAR_PROVIDER_STATE", str(tmp_path / "providers.json"))


@pytest.fixture(autouse=True)
def _block_admin_qa_worker(request, monkeypatch):
    if "admin_qa_worker_allowed" in request.fixturenames:
        yield
        return
    from radar.admin import settings

    def blocked(path):
        raise AssertionError("admin Today QA worker attempted outside its lifecycle tests")

    monkeypatch.setattr(settings, "_start_qa_worker", blocked)
    yield


@pytest.fixture
def db():
    """A migrated in-memory database. Fast enough to use per-test."""
    from radar.store.db import Db

    conn = Db(":memory:")
    conn.migrate()
    yield conn
    conn.close()


@pytest.fixture
def config():
    """The seeded default configuration — four funds, eleven vehicles."""
    from radar.config.defaults import default_config

    return default_config()


@pytest.fixture
def companies_house_on(monkeypatch):
    """Turn Companies House discovery on for registry Today / QA path tests.

    Default config leaves ``companies_house`` disabled so registry-only cards
    stay off Today; tests that exercise the CH-on venture-signal path opt in.
    """
    from radar import selection

    real = selection.source_enabled

    def _enabled(config, key, *, default=False):
        if key == "companies_house":
            return True
        return real(config, key, default=default)

    monkeypatch.setattr(selection, "source_enabled", _enabled)


@pytest.fixture
def fixtures_dir() -> Path:
    return FIXTURES


def _load_json(path: Path):
    return json.loads(path.read_text()) if path.is_file() else {}


@pytest.fixture
def offline_llm():
    """An `LLMClient` that replays `tests/fixtures/llm_cache` and nothing else.

    A cache miss is a test failure, not a network call. Re-record with
    `REFRESH_LLM=1 pytest`, which is the only path that talks to a provider.
    """
    from radar.extract.llm import ReplayLLM

    return ReplayLLM(FIXTURES / "llm_cache")
