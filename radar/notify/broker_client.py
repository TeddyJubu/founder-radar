"""Bridge-side client: trusted Telegram context is separate from model tool args."""

from dataclasses import dataclass
import json
from pathlib import Path
import socket

from radar.notify.action_broker import MAX_REQUEST, MAX_RESPONSE, UNCERTAIN, compile_action, peer_uid, read_frame

_FORWARD_KEYS = ("forward_origin", "forward_from", "forward_from_chat", "forward_date",
                 "forward_sender_name", "forward_signature", "is_automatic_forward", "via_bot")
_STATUSES = {"done", "denied", "disabled", "invalid", "conflict", "uncertain"}


@dataclass(frozen=True)
class TelegramContext:
    bot_id: int
    update_id: int
    user_id: int
    chat_id: int
    source_text: str
    forwarded: bool

    def __post_init__(self):
        if (any(type(value) is not int for value in (self.bot_id, self.update_id, self.user_id, self.chat_id))
                or self.bot_id <= 0 or self.update_id < 0 or self.user_id <= 0 or self.chat_id != self.user_id
                or type(self.source_text) is not str or len(self.source_text) > 4096
                or type(self.forwarded) is not bool):
            raise ValueError("Only an authenticated private text update can authorize actions")

    @classmethod
    def from_update(cls, bot_id: int, update: dict):
        try:
            message = update["message"]
            sender, chat = message["from"], message["chat"]
            ids = (bot_id, update["update_id"], sender["id"], chat["id"])
            if (any(type(value) is not int for value in ids) or bot_id <= 0 or update["update_id"] < 0
                    or sender.get("is_bot") is not False or chat.get("type") != "private"
                    or sender["id"] != chat["id"] or sender["id"] <= 0
                    or not isinstance(message.get("text"), str) or len(message["text"]) > 4096):
                raise ValueError("Only an authenticated private text update can authorize actions")
            forwarded = any(key in message for key in _FORWARD_KEYS)
            return cls(bot_id, update["update_id"], sender["id"], chat["id"], str(message["text"]), forwarded)
        except (KeyError, TypeError, AttributeError):
            raise ValueError("Only an authenticated private text update can authorize actions") from None


class BrokerClient:
    def __init__(self, path: Path, broker_uid: int, *, timeout: float = 65):
        if (not isinstance(path, Path) or not path.is_absolute() or type(broker_uid) is not int or broker_uid <= 0
                or type(timeout) not in (int, float) or not 0 < timeout <= 300):
            raise ValueError("Absolute socket path and non-root broker identity are required")
        self.path, self.broker_uid, self.timeout = path, broker_uid, timeout

    def request(self, context: TelegramContext, action: dict) -> dict:
        if type(context) is not TelegramContext:
            raise ValueError("A trusted Telegram context is required")
        compile_action(action)
        payload = {"version": 1, "bot_id": context.bot_id, "update_id": context.update_id,
                   "user_id": context.user_id, "chat_id": context.chat_id,
                   "source_text": context.source_text, "forwarded": context.forwarded, "action": action}
        raw = json.dumps(payload).encode() + b"\n"
        if len(raw) > MAX_REQUEST:
            raise ValueError("Action request exceeds size limit")
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as conn:
                conn.settimeout(self.timeout)
                conn.connect(str(self.path))
                if peer_uid(conn) != self.broker_uid:
                    return dict(UNCERTAIN)
                conn.sendall(raw)
                result = json.loads(read_frame(conn, MAX_RESPONSE, self.timeout))
            if (not isinstance(result, dict) or set(result) != {"status", "message"}
                    or not isinstance(result["status"], str) or result["status"] not in _STATUSES
                    or not isinstance(result["message"], str)):
                return dict(UNCERTAIN)
            return result
        except (OSError, ValueError, UnicodeError, TypeError, RecursionError):
            return dict(UNCERTAIN)
