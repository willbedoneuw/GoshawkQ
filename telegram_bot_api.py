"""
Minimal Telegram Bot API client built on the standard library only.

This drives the *control bot* (the one the owner talks to). It intentionally
avoids any framework so the only runtime dependency of the whole project is
libtdjson, which the friend already has.

Only the handful of methods we need are implemented: getMe, getUpdates
(long polling), sendMessage, editMessageText, deleteMessage.
"""

from __future__ import annotations

import json
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Optional


class BotAPIError(RuntimeError):
    pass


class BotAPI:
    def __init__(self, token: str, timeout: int = 60) -> None:
        self._base = f"https://api.telegram.org/bot{token}"
        self._timeout = timeout

    def _call(self, method: str, params: Optional[dict] = None, timeout: Optional[int] = None) -> Any:
        url = f"{self._base}/{method}"
        data = urllib.parse.urlencode(params or {}).encode("utf-8")
        req = urllib.request.Request(url, data=data, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=timeout or self._timeout) as resp:
                body = json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            # Telegram returns a JSON body even on 4xx; surface its description.
            try:
                body = json.loads(exc.read().decode("utf-8"))
                raise BotAPIError(f"{method} failed: {body.get('description', exc)}") from exc
            except (ValueError, UnicodeDecodeError):
                raise BotAPIError(f"{method} failed: HTTP {exc.code}") from exc
        except (urllib.error.URLError, TimeoutError) as exc:
            raise BotAPIError(f"{method} network error: {exc}") from exc

        if not body.get("ok"):
            raise BotAPIError(f"{method} rejected: {body.get('description')}")
        return body["result"]

    # -- methods we use -----------------------------------------------------

    def get_me(self) -> dict:
        return self._call("getMe")

    def get_updates(self, offset: int, timeout: int = 50) -> list:
        # Long-poll: allow the socket a little longer than the server timeout.
        return self._call(
            "getUpdates",
            {"offset": offset, "timeout": timeout, "allowed_updates": json.dumps(["message"])},
            timeout=timeout + 15,
        )

    def send_message(self, chat_id: int, text: str, disable_preview: bool = True) -> dict:
        return self._call(
            "sendMessage",
            {
                "chat_id": chat_id,
                "text": text,
                "parse_mode": "HTML",
                "disable_web_page_preview": "true" if disable_preview else "false",
            },
        )

    def edit_message_text(self, chat_id: int, message_id: int, text: str) -> Optional[dict]:
        try:
            return self._call(
                "editMessageText",
                {
                    "chat_id": chat_id,
                    "message_id": message_id,
                    "text": text,
                    "parse_mode": "HTML",
                    "disable_web_page_preview": "true",
                },
            )
        except BotAPIError:
            # Editing can fail if the content is identical or the message is
            # too old; that is never fatal for a status line.
            return None

    def delete_message(self, chat_id: int, message_id: int) -> bool:
        try:
            self._call("deleteMessage", {"chat_id": chat_id, "message_id": message_id})
            return True
        except BotAPIError:
            return False
