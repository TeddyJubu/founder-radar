"""Rendered-page fetching via CloakBrowser (stealth Chromium) — opt-in only.

The crawler's default posture is an honest User-Agent plus robots.txt, and
that stays the default. Some sites refuse every non-browser client
(Cloudflare-style bot checks, JS-required pages); for those, a source can be
marked `use_browser` — in the Control room next to `ignore_robots`, or column
L on the Sources tab — and its feed URL is then rendered in a real browser
instead of fetched over HTTP. Like `ignore_robots` it is an explicit operator
decision per source, never a silent fallback, and the run log makes it plain
which sources go through a browser.

Needs the `cloakbrowser` package (deploy/requirements.lock) plus a license
key — the free tier covers one session, which is all a sequential morning
run uses:

    CLOAKBROWSER_CACHE_DIR    binary + key live here; services run with a
                              read-only home, so point it under data/
    CLOAKBROWSER_LICENSE_KEY  in .env, or <cache>/license.key after the
                              one-time email claim
"""

from __future__ import annotations

import logging
import os
import threading
from pathlib import Path
from typing import Any

log = logging.getLogger(__name__)

_lock = threading.Lock()
_state = threading.local()

LICENSE_KEY_ENV = "CLOAKBROWSER_LICENSE_KEY"
CACHE_DIR_ENV = "CLOAKBROWSER_CACHE_DIR"
DEFAULT_CACHE_DIR_NAME = ".cloakbrowser"


class BrowserUnavailable(RuntimeError):
    """CloakBrowser is not installed or could not launch — never silent."""


def installed() -> bool:
    """True when the package can be imported. Launch is only tried on use."""
    try:
        import cloakbrowser  # noqa: F401
    except ImportError:
        return False
    return True


def license_configured() -> bool:
    """True when a license key *exists* — the value itself is never read or logged.

    Mirrors cloakbrowser's own resolution order: the
    `CLOAKBROWSER_LICENSE_KEY` env var, then `license.key` inside
    `CLOAKBROWSER_CACHE_DIR` (default `~/.cloakbrowser`). Existence and a
    non-zero size are all that is checked; no file content is opened.
    """
    if os.environ.get(LICENSE_KEY_ENV, "").strip():
        return True
    cache = Path(os.environ.get(CACHE_DIR_ENV) or Path.home() / DEFAULT_CACHE_DIR_NAME)
    try:
        key_file = cache / "license.key"
        return key_file.is_file() and key_file.stat().st_size > 0
    except OSError:
        return False


def capability() -> dict[str, Any]:
    """Can "Use browser" actually run on this install?

    The Control room shows this to the operator: a missing package or a
    missing license key must disable the toggle rather than recommend a
    fetching path that can only fail. `reason` is a short, secret-free
    explanation for the first thing that is missing.
    """
    if not installed():
        return {"available": False, "installed": False, "license": False,
                "reason": "the cloakbrowser package is not installed"}
    if not license_configured():
        return {"available": False, "installed": True, "license": False,
                "reason": "no CloakBrowser license key is configured "
                          f"({LICENSE_KEY_ENV} or license.key)"}
    return {"available": True, "installed": True, "license": True, "reason": None}


def available() -> bool:
    """True when the package can be imported. Launch is only tried on use."""
    return installed()


def _ensure() -> Any:
    browser = getattr(_state, "browser", None)
    if browser is None:
        try:
            from cloakbrowser import launch
        except ImportError as exc:
            raise BrowserUnavailable(
                "cloakbrowser is not installed — this source needs the "
                "browser extra; run without it or untick Use browser"
            ) from exc
        browser = launch()
        _state.browser = browser
    return browser


def _reset() -> None:
    browser = getattr(_state, "browser", None)
    _state.browser = None
    try:
        if browser is not None:
            browser.close()
    except Exception:  # noqa: BLE001 - a dead browser must not wedge the reset
        pass


def render(url: str, *, timeout_ms: int = 30_000, settle_ms: int = 1500) -> str:
    """Return the URL's rendered HTML. The browser launches on first use.

    One shared browser per thread, one page at a time: playwright's sync API
    is bound to the thread that created it, so the browser is thread-local
    and a lock serialises calls. A crashed browser is relaunched once; the
    second failure escapes — a source set to `use_browser` must fail loudly,
    not fall back to an HTTP fetch the site has already refused.
    """
    with _lock:
        for attempt in (0, 1):
            page = None
            try:
                page = _ensure().new_page()
                page.goto(url, timeout=timeout_ms, wait_until="domcontentloaded")
                if settle_ms > 0:
                    page.wait_for_timeout(settle_ms)
                return page.content()
            except Exception:  # noqa: BLE001 - retry once on a fresh browser
                _reset()
                if attempt:
                    raise
            finally:
                try:
                    if page is not None:
                        page.close()
                except Exception:  # noqa: BLE001
                    pass
    raise BrowserUnavailable(f"could not render {url}")


def close() -> None:
    """Drop the shared browser. For tests and shutdown — it relaunches on use."""
    with _lock:
        _reset()
