"""
Reporter: pushes detailed, line-by-line progress into the owner's private
chat with the control bot.

Design goals (explicitly requested):
  * EVERYTHING the server does during login is shown in the bot, line by line.
  * Every TDLib auth-state transition, every code-type detail, every resend,
    and every raw server error (code + message) is forwarded.
  * BUT secrets are never shown or logged: phone numbers are masked and the
    actual SMS code / email code / 2FA password / encryption keys / api_hash
    are never included in any report.

The reporter keeps a single "status" message per attempt that it edits with a
running transcript, and ALSO sends important events (errors, code types, final
outcome) as their own standalone messages so nothing scrolls out of view.
"""

from __future__ import annotations

import json
import time
from typing import Any

from telegram_bot_api import BotAPI


# Keys whose values must never appear in a report, at any nesting level.
_SENSITIVE_KEYS = {
    "code",
    "password",
    "api_hash",
    "database_encryption_key",
    "new_encryption_key",
    "phone_number",  # reported separately, masked
    "email_address",
    "hash",
    "phone_code_hash",
    "recovery_code",
    "token",
    "safety_net_token",
    "play_integrity_token",
}


def mask_phone(phone: str) -> str:
    """+989123456789 -> +98******6789 (keep country hint + last 4)."""
    digits = "".join(ch for ch in phone if ch.isdigit())
    if len(digits) <= 6:
        return "+" + "*" * len(digits)
    keep_front = digits[:2]
    keep_back = digits[-4:]
    stars = "*" * (len(digits) - 6)
    return f"+{keep_front}{stars}{keep_back}"


def sanitize(obj: Any) -> Any:
    """Recursively strip secret values from a TDLib object for safe display."""
    if isinstance(obj, dict):
        clean: dict = {}
        for key, value in obj.items():
            if key in _SENSITIVE_KEYS:
                clean[key] = "<hidden>"
            else:
                clean[key] = sanitize(value)
        return clean
    if isinstance(obj, list):
        return [sanitize(v) for v in obj]
    return obj


def _esc(text: str) -> str:
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


class Reporter:
    def __init__(self, bot: BotAPI, owner_id: int, attempt_id: str) -> None:
        self._bot = bot
        self._owner = owner_id
        self._attempt = attempt_id
        self._lines: list[str] = []
        self._status_message_id: int | None = None
        self._started = time.monotonic()

    def _elapsed(self) -> str:
        return f"{time.monotonic() - self._started:5.1f}s"

    # -- the running transcript --------------------------------------------

    def line(self, text: str) -> None:
        """Append one line to the live transcript and refresh the status card."""
        stamp = self._elapsed()
        self._lines.append(f"<code>{stamp}</code> {_esc(text)}")
        # Keep the card from growing without bound; the standalone messages
        # below preserve the full history anyway.
        visible = self._lines[-25:]
        header = f"🛰 <b>Login attempt</b> <code>{self._attempt}</code>"
        body = header + "\n" + "\n".join(visible)
        if self._status_message_id is None:
            try:
                msg = self._bot.send_message(self._owner, body)
                self._status_message_id = msg["message_id"]
            except Exception:  # noqa: BLE001
                pass
        else:
            self._bot.edit_message_text(self._owner, self._status_message_id, body)

    # -- standalone, always-visible events ---------------------------------

    def event(self, title: str, text: str = "") -> None:
        self.line(f"{title} {text}".rstrip())
        block = f"▫️ <b>{_esc(title)}</b>"
        if text:
            block += f"\n{_esc(text)}"
        self._send(block)

    def step(self, name: str) -> None:
        self.event("STEP", name)

    def request_sent(self, td_type: str) -> None:
        """Report an outgoing request by TYPE only (never its payload)."""
        self.line(f"→ sent request: {td_type}")

    def auth_state(self, state_type: str) -> None:
        self.event("AUTH STATE", state_type)

    def connection_state(self, state_type: str) -> None:
        self.line(f"~ connection: {state_type}")

    def code_info(self, current: str, next_type: str, length: Any, timeout: Any) -> None:
        text = (
            f"current : {current}\n"
            f"next    : {next_type or '—'}\n"
            f"length  : {length}\n"
            f"timeout : {timeout}s"
        )
        self.event("CODE INFO", text)

    def raw(self, obj: dict) -> None:
        """Forward a sanitized raw TDLib object (used for errors and key states)."""
        safe = sanitize(obj)
        pretty = json.dumps(safe, ensure_ascii=False, indent=2)
        if len(pretty) > 3500:
            pretty = pretty[:3500] + "\n… (truncated)"
        self.line(f"raw: {safe.get('@type', '?')}")
        self._send(f"🧾 <b>RAW</b>\n<pre>{_esc(pretty)}</pre>")

    def server_error(self, code: Any, message: str, context: str = "") -> None:
        head = f"❌ <b>SERVER ERROR</b>"
        if context:
            head += f" ({_esc(context)})"
        body = f"{head}\ncode: <code>{_esc(str(code))}</code>\nmessage: <code>{_esc(str(message))}</code>"
        self.line(f"ERROR {code}: {message}" + (f" @{context}" if context else ""))
        self._send(body)

    def outcome(self, code: str, detail: str = "") -> None:
        body = f"🏁 <b>OUTCOME:</b> <code>{_esc(code)}</code>"
        if detail:
            body += f"\n{_esc(detail)}"
        self.line(f"OUTCOME {code} {detail}".rstrip())
        self._send(body)

    def prompt(self, text: str) -> None:
        """Ask the owner for an input (phone/email/code/password)."""
        self._send(f"✍️ {_esc(text)}")

    # -- low level ----------------------------------------------------------

    def _send(self, text: str) -> None:
        try:
            self._bot.send_message(self._owner, text)
        except Exception:  # noqa: BLE001
            pass
