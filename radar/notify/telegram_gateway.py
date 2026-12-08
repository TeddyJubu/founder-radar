"""Standalone Telegram polling gateway — no Hermes required.

`python -m radar.notify.telegram_gateway` long-polls the Bot API and answers
with the same deterministic behaviour the Hermes plugin enforces:

- search ("search now", /run) lands on the Today dashboard via
  `founder-radar search --background --send`, never a company list in chat;
- keep / reject / unsure run `founder-radar decide` so Today, Kept and the
  sheet all see the same verdict — nothing is decided chat-only;
- anything else that is not a known command or intent gets HELP_TEXT back,
  never an agent shell.

Two locks, both fail closed: `TELEGRAM_ALLOWED_USERS` (same variable the rest
of the system uses) must name the sender, and the chat must also match —
`TELEGRAM_ALLOWED_CHATS` when set, otherwise `TELEGRAM_CHAT_ID` when set.
The bot token lives in `TELEGRAM_BOT_TOKEN`, is kept out of every log line
(httpx/httpcore are pinned to WARNING because their INFO request logs embed
the token in the URL), and the only network calls in this module are
`getUpdates`/`sendMessage` — both injectable, so tests never touch Telegram.

This process deliberately reuses the deterministic pieces: `route()` for
slash commands, `search_intent` for natural language, and
`telegram_intercept.wrap_as_radar`/`radar_bin` for the subprocess argv.
It owns no database and no decision logic of its own.

Delivery is at-least-once: the update offset is persisted after each handled
update, but there is no durable action journal, so a crash between the CLI
side effect and the offset write can replay an update after restart.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import re
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterable, Sequence

from radar.notify.search_intent import classify, focus_days, fund_from, slash_rewrite
from radar.notify.telegram import (
    HELP_TEXT,
    SHEET_URL_TEMPLATE,
    split_message,
)
from radar.notify.telegram_intercept import radar_bin, wrap_as_radar

log = logging.getLogger(__name__)

TELEGRAM_API = "https://api.telegram.org"
POLL_TIMEOUT_S = 30
REQUEST_TIMEOUT_S = 45
SEND_TIMEOUT_S = 20
CLI_TIMEOUT_S = 90
RETRY_DELAY_S = 5.0
MAX_RETRY_DELAY_S = 60.0

FUND_KEYS = ("northstar", "dsw", "outward", "anticus")


def _quiet_transport_logs() -> None:
    for name in ("httpx", "httpcore"):
        logging.getLogger(name).setLevel(logging.WARNING)


def _id_set(raw: str) -> set[str]:
    return {part for part in (raw or "").replace(",", " ").split() if part}


@dataclass(frozen=True)
class Settings:
    """Everything the gateway needs, read once from the environment."""

    token: str = field(repr=False)
    allowed_users: frozenset[str] = frozenset()
    allowed_chats: frozenset[str] = frozenset()
    radar_argv: tuple[str, ...] = ()
    state_file: Path = Path("telegram-gateway.offset")
    cli_timeout_s: float = CLI_TIMEOUT_S
    poll_timeout_s: int = POLL_TIMEOUT_S
    base_url: str = TELEGRAM_API

    @classmethod
    def from_env(cls, env: dict[str, str] | None = None) -> "Settings":
        env = os.environ if env is None else env
        token = (env.get("TELEGRAM_BOT_TOKEN") or "").strip()
        if not token:
            raise SystemExit("TELEGRAM_BOT_TOKEN is not set")
        users = _id_set(env.get("TELEGRAM_ALLOWED_USERS", ""))
        if not users:
            raise SystemExit("TELEGRAM_ALLOWED_USERS is empty — refusing to start")
        chats = _id_set(env.get("TELEGRAM_ALLOWED_CHATS", ""))
        if not chats:
            chats = _id_set(env.get("TELEGRAM_CHAT_ID", ""))
        state = (env.get("RADAR_TELEGRAM_STATE") or "").strip()
        if state:
            state_file = Path(state).expanduser()
        else:
            from radar.notify.telegram_intercept import lock_path

            state_file = lock_path().with_name("telegram-gateway.offset")
        return cls(
            token=token,
            allowed_users=frozenset(users),
            allowed_chats=frozenset(chats),
            radar_argv=tuple(wrap_as_radar([radar_bin()])),
            state_file=state_file,
            cli_timeout_s=float(env.get("RADAR_CLI_TIMEOUT_S") or CLI_TIMEOUT_S),
            poll_timeout_s=int(env.get("RADAR_POLL_TIMEOUT_S") or POLL_TIMEOUT_S),
            base_url=(env.get("TELEGRAM_API_BASE") or TELEGRAM_API).rstrip("/"),
        )


class BotClient:
    """Thin getUpdates/sendMessage wrapper. The token is never logged."""

    def __init__(self, settings: Settings, *, timeout: float = REQUEST_TIMEOUT_S,
                 http=None) -> None:
        _quiet_transport_logs()
        if http is None:
            import httpx

            http = httpx.Client(timeout=timeout)
        self._settings = settings
        self._http = http

    def _url(self, method: str) -> str:
        return f"{self._settings.base_url}/bot{self._settings.token}/{method}"

    def get_updates(self, offset: int, timeout_s: int) -> list[dict[str, Any]]:
        try:
            response = self._http.get(
                self._url("getUpdates"),
                params={"offset": offset, "timeout": timeout_s,
                        "allowed_updates": '["message"]'},
                timeout=timeout_s + 15,
            )
            response.raise_for_status()
            payload = response.json()
        except Exception as exc:
            raise RuntimeError(
                f"getUpdates failed: {type(exc).__name__}") from None
        if not payload.get("ok"):
            raise RuntimeError(f"getUpdates not ok: {payload.get('error_code')}")
        return list(payload.get("result") or [])

    def send(self, chat_id: int | str, text: str) -> bool:
        ok = True
        for chunk in split_message(text):
            try:
                response = self._http.post(
                    self._url("sendMessage"),
                    json={"chat_id": chat_id, "text": chunk,
                          "disable_web_page_preview": True},
                    timeout=SEND_TIMEOUT_S,
                )
            except Exception as exc:
                log.warning("sendMessage failed: %s", type(exc).__name__)
                ok = False
                continue
            if response.status_code >= 400:
                log.warning("sendMessage returned %s", response.status_code)
                ok = False
        return ok

    def close(self) -> None:
        self._http.close()


def load_offset(path: Path) -> int:
    """Durable getUpdates offset — survives a restart without re-reading chat."""
    try:
        return int(json.loads(path.read_text(encoding="utf-8"))["offset"])
    except (OSError, ValueError, KeyError, TypeError):
        return 0


def save_offset(path: Path, offset: int) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(path.suffix + ".tmp")
        tmp.write_text(json.dumps({"offset": offset}), encoding="utf-8")
        tmp.replace(path)
    except OSError:
        log.warning("could not persist Telegram offset to %s", path)


Runner = Callable[[Sequence[str]], str]


def cli_runner(settings: Settings) -> Runner:
    """`founder-radar <args>` via the configured argv prefix. Bounded, no shell."""

    def run(args: Sequence[str]) -> str:
        argv = [*settings.radar_argv, *args]
        try:
            completed = subprocess.run(
                argv, capture_output=True, text=True,
                timeout=settings.cli_timeout_s, check=False,
            )
        except subprocess.TimeoutExpired:
            log.warning("founder-radar %s timed out", args[:1])
            return "That command took too long — try again in a minute."
        except OSError as exc:
            log.warning("founder-radar %s failed to start: %s", args[:1], type(exc).__name__)
            return "Could not run founder-radar on this box."
        out = (completed.stdout or "").strip()
        if completed.returncode != 0 and not out:
            err = ((completed.stderr or "").strip().splitlines() or [""])[-1]
            log.warning("founder-radar %s exited %s: %s",
                        args[:1], completed.returncode, err[:200])
            return f"founder-radar {args[0]} failed — check `founder-radar doctor`."
        return out or "(no output)"

    return run


_VERDICT_ALIASES = {
    "keep": "worth contacting",
    "worth contacting": "worth contacting",
    "contact": "worth contacting",
    "reject": "not for me",
    "not for me": "not for me",
    "no": "not for me",
    "unsure": "unsure",
    "unsure about": "unsure",
    "maybe": "unsure",
}

_DECISION_SLASH = re.compile(r"^/(keep|reject|unsure|decide)\b(?:@\S+)?\s*(.*)$", re.I | re.S)
_DECISION_LEAD = re.compile(
    r"^(not for me|worth contacting|reject|keep|unsure(?: about)?|maybe)"
    r"\b[\s:,-]*(.+)$",
    re.I | re.S,
)
_TRAILING_VERDICT = re.compile(
    r"^(?P<name>.+?)\s+(?P<verdict>worth contacting|not for me|unsure|keep|reject|maybe)$",
    re.I | re.S,
)


def _clean_name(text: str) -> str:
    name = (text or "").strip().strip('"').strip("'").strip()
    name = re.sub(r"[\s.!?\"']+$", "", name).strip()
    return name


def decision_intent(text: str) -> tuple[str, str] | None:
    """Map keep/reject/unsure phrasing to ``(verdict, company name)``.

    Returns ``(verdict, "")`` when the sender clearly wants to decide but
    named no company — the caller asks "which one?" rather than guessing.
    None means this text is not a decision at all.
    """
    raw = (text or "").strip()
    if not raw:
        return None
    match = _DECISION_SLASH.match(raw)
    if match:
        verb, rest = match.group(1).lower(), match.group(2).strip()
        if verb == "decide":
            tail = _TRAILING_VERDICT.match(rest)
            if tail:
                return _VERDICT_ALIASES[tail.group("verdict").lower()], _clean_name(tail.group("name"))
            lead = _DECISION_LEAD.match(rest)
            if lead:
                return _VERDICT_ALIASES[lead.group(1).lower()], _clean_name(lead.group(2))
            return "", _clean_name(rest)
        return _VERDICT_ALIASES[verb], _clean_name(rest)
    match = _DECISION_LEAD.match(raw)
    if match:
        return _VERDICT_ALIASES[match.group(1).lower()], _clean_name(match.group(2))
    return None


def _focus_argv(kind: str, text: str) -> list[str]:
    """Deterministic argv for focus/clearfocus/rotation intents."""
    raw_words = (text or "").strip().split()
    if raw_words and raw_words[0].startswith("/"):
        args = raw_words[1:]
    else:
        command = slash_rewrite(text) or ""
        args = command.split(maxsplit=1)[1].split() if " " in command else []
    if kind == "focus":
        fund = next((a for a in args if a in FUND_KEYS), fund_from(text) or "")
        if not fund:
            return []
        days = next((a for a in args if a.isdigit()), str(focus_days(text)))
        return ["focus", fund, "--days", days, "--note", "Telegram"]
    if kind == "clearfocus":
        return ["focus", "--clear", "--note", "Telegram"]
    if not args or args[0].lower() in {"clear", "none", "off"}:
        return ["rotation", "--clear", "--note", "Telegram"] if args else ["rotation"]
    return ["rotation", *args, "--note", "Telegram"]


def _focus_missing() -> str:
    return "Which fund? /focus outward 7 (northstar · dsw · outward · anticus)"


def plan(text: str) -> tuple[str, list[str] | str]:
    """Deterministic plan for one message: ``("argv", [...])`` or ``("text", str)``.

    Nothing outside this vocabulary executes. Unknown natural language plans
    a HELP_TEXT reply, which is what keeps the gateway away from any agent
    shell behaviour.
    """
    raw = (text or "").strip()
    if not raw:
        return "text", HELP_TEXT

    decision = decision_intent(raw)
    if decision is not None:
        verdict, name = decision
        if not verdict or not name:
            return "text", (
                'Which company? e.g. /keep "Acme Ltd" or "not for me Acme Ltd".'
                if not name else
                "Keep, reject or unsure? e.g. /decide Acme reject."
            )
        return "argv", ["decide", name, "--verdict", verdict]

    words = raw.split()
    command = words[0].lower().split("@", 1)[0] if words else ""
    argument = " ".join(words[1:]).strip()

    if command in {"/help", "/start"}:
        return "text", HELP_TEXT
    if command == "/sheet":
        sheet_id = os.environ.get("RADAR_SHEET_ID") or os.environ.get("SHEET_ID", "")
        return "text", (SHEET_URL_TEMPLATE.format(sheet_id=sheet_id)
                        if sheet_id else "No spreadsheet configured (set RADAR_SHEET_ID).")
    if command in {"/run", "/search"}:
        argv = ["search", "--background", "--send"]
        key = argument.lower()
        if key in FUND_KEYS:
            argv += ["--fund", key]
        return "argv", argv
    if command == "/today":
        return "argv", ["today"]
    if command == "/status":
        return "argv", ["status"]
    if command == "/week":
        return "argv", ["digest", "--week"]
    if command == "/fund":
        if argument.lower() not in FUND_KEYS:
            return "text", ("Which fund? /fund northstar "
                            "(northstar · dsw · outward · anticus)")
        return "argv", ["fund", argument.lower()]
    if command == "/why":
        if not argument:
            return "text", "Which company? /why Acme Ltd"
        return "argv", ["show", argument]
    if command == "/focus":
        argv = _focus_argv("focus", raw)
        return ("argv", argv) if argv else ("text", _focus_missing())
    if command in {"/clearfocus", "/unfocus"}:
        return "argv", ["focus", "--clear", "--note", "Telegram"]
    if command in {"/schedule", "/rotation"}:
        return "argv", _focus_argv("rotation", raw)

    kind = classify(raw)
    if kind == "today":
        return "argv", ["today"]
    if kind == "search":
        argv = ["search", "--background", "--send"]
        fund = fund_from(raw)
        if fund:
            argv += ["--fund", fund]
        return "argv", argv
    if kind in {"focus", "clearfocus", "rotation"}:
        argv = _focus_argv(kind, raw)
        return ("argv", argv) if argv else ("text", _focus_missing())

    return "text", f"Unknown command {command or '(empty)'}.\n\n{HELP_TEXT}"


@dataclass
class Incoming:
    update_id: int
    chat_id: int
    user_id: int
    text: str


def parse_update(update: dict[str, Any]) -> Incoming | None:
    """The only shape this gateway answers: a plain text message."""
    try:
        message = update["message"]
        text = message["text"]
        chat_id = message["chat"]["id"]
        user_id = message["from"]["id"]
        return Incoming(int(update["update_id"]), chat_id, user_id, str(text))
    except (KeyError, TypeError, ValueError):
        return None


def authorized(msg: Incoming, settings: Settings) -> bool:
    """User must be allow-listed; a configured chat list narrows further."""
    if str(msg.user_id) not in settings.allowed_users:
        log.warning("rejected Telegram update from unlisted user %s", msg.user_id)
        return False
    if settings.allowed_chats and str(msg.chat_id) not in settings.allowed_chats:
        log.warning("rejected Telegram update from unlisted chat %s", msg.chat_id)
        return False
    return True


def reply_for(msg: Incoming, settings: Settings, runner: Runner) -> str:
    if not authorized(msg, settings):
        return "Not authorised."
    kind, payload = plan(msg.text)
    if kind == "text":
        return str(payload)
    return runner(payload)


def process_updates(
    updates: Iterable[dict[str, Any]],
    settings: Settings,
    send: Callable[[int | str, str], bool],
    runner: Runner,
) -> int:
    """Answer one batch. Returns the next getUpdates offset.

    Update IDs already covered by the persisted offset are skipped so a
    redelivered batch cannot replay a search or a decision. The offset is
    saved after each handled update, narrowing the replay window to a crash
    mid-update; it is not exactly-once delivery.
    """
    offset = load_offset(settings.state_file)
    for update in updates:
        try:
            update_id = int(update.get("update_id", 0))
        except (TypeError, ValueError):
            continue
        if update_id < offset:
            continue
        msg = parse_update(update)
        if msg is not None:
            try:
                reply = reply_for(msg, settings, runner)
            except Exception:
                log.exception("failed to handle update %s", update_id)
                reply = "Something broke handling that — try again."
            offset = max(offset, update_id + 1)
            save_offset(settings.state_file, offset)
            if reply:
                try:
                    send(msg.chat_id, reply)
                except Exception:
                    log.warning("reply for update %s could not be delivered", update_id)
        else:
            offset = max(offset, update_id + 1)
            save_offset(settings.state_file, offset)
    return offset


def run_once(settings: Settings, client: BotClient, runner: Runner) -> int:
    """One getUpdates batch — the shape tests and `--once` use."""
    offset = load_offset(settings.state_file)
    updates = client.get_updates(offset=offset, timeout_s=0)
    return process_updates(updates, settings, client.send, runner)


def serve(
    settings: Settings,
    *,
    client: BotClient | None = None,
    runner: Runner | None = None,
    max_iterations: int | None = None,
    sleep: Callable[[float], None] = time.sleep,
) -> None:
    """Long-poll forever (or `max_iterations` batches). Bounded backoff."""
    client = client or BotClient(settings)
    runner = runner or cli_runner(settings)
    offset = load_offset(settings.state_file)
    delay = RETRY_DELAY_S
    iterations = 0
    while max_iterations is None or iterations < max_iterations:
        iterations += 1
        try:
            updates = client.get_updates(offset=offset, timeout_s=settings.poll_timeout_s)
        except Exception as exc:
            log.warning("getUpdates failed: %s — retrying in %.0fs",
                        type(exc).__name__, delay)
            sleep(delay)
            delay = min(delay * 2, MAX_RETRY_DELAY_S)
            continue
        delay = RETRY_DELAY_S
        offset = process_updates(updates, settings, client.send, runner)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="telegram-gateway",
        description="Poll Telegram and answer with founder-radar CLI results.",
    )
    parser.add_argument("--once", action="store_true",
                        help="process one pending batch and exit")
    args = parser.parse_args(argv)
    _quiet_transport_logs()
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    settings = Settings.from_env()
    if args.once:
        client = BotClient(settings)
        try:
            run_once(settings, client, cli_runner(settings))
        finally:
            client.close()
        return 0
    serve(settings)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
