"""
Control bot for GoshawkQ.

A normal Telegram Bot API bot (long polling, standard library only) that ONLY
talks to the configured owner. It orchestrates one login attempt at a time and
feeds the owner's replies (phone / email / codes / password) into the active
LoginFlow, deleting each sensitive message right after it is consumed.

Commands (owner only):
    /start            show help and current state
    /login            begin a new login attempt (the bot then asks for the phone)
    /cancel           cancel the active attempt
    /status           show what the bot is currently waiting for
    /resend           issue one official resendAuthenticationCode now
    /accounts         list stored session ids
    /restore <id>     reopen a stored session and confirm it still reaches Ready
"""

from __future__ import annotations

import threading
import time
import uuid

from config import Config
from login_flow import LoginFlow, OUT_LOGIN_READY
from reporter import Reporter
from restore_flow import RestoreFlow
from session_store import SessionStore
from tdjson import TDJson
from telegram_bot_api import BotAPI, BotAPIError


HELP = (
    "🛰 <b>GoshawkQ</b> — TDLib login tester\n\n"
    "This is a test tool: it logs a Telegram account in through raw TDLib and "
    "reports every server step here, line by line, while trying to reach the "
    "SMS code path.\n\n"
    "<b>Commands</b>\n"
    "/login — start a new login (I'll ask for the phone)\n"
    "/cancel — cancel the current attempt\n"
    "/status — what am I waiting for right now\n"
    "/resend — request one official code resend now\n"
    "/accounts — list stored sessions\n"
    "/restore &lt;id&gt; — reopen a stored session and verify it persists\n\n"
    "Codes and passwords you send are used once and then deleted from the chat."
)


class ControlBot:
    def __init__(self, config: Config, td: TDJson, store: SessionStore) -> None:
        self._cfg = config
        self._td = td
        self._store = store
        self._api = BotAPI(config.BOT_TOKEN)
        self._owner = config.OWNER_ID

        self._flow: LoginFlow | None = None
        self._flow_lock = threading.Lock()
        self._offset = 0
        self._running = False

    # -- lifecycle ----------------------------------------------------------

    def run(self) -> None:
        me = self._api.get_me()
        self._running = True
        self._api.send_message(
            self._owner,
            f"✅ GoshawkQ online as @{me.get('username','?')}.\n" + HELP,
        )
        while self._running:
            try:
                updates = self._api.get_updates(self._offset, timeout=50)
            except BotAPIError:
                time.sleep(3)
                continue
            for upd in updates:
                self._offset = upd["update_id"] + 1
                self._handle_update(upd)

    # -- update handling ----------------------------------------------------

    def _handle_update(self, upd: dict) -> None:
        message = upd.get("message")
        if not message:
            return
        chat_id = message.get("chat", {}).get("id")
        from_id = message.get("from", {}).get("id")
        text = message.get("text", "")
        message_id = message.get("message_id")

        # Hard owner gate: ignore everyone else entirely.
        if from_id != self._owner or chat_id != self._owner:
            return
        if not text:
            return

        if text.startswith("/"):
            self._handle_command(text, message_id)
            return

        # Non-command text: if a flow is waiting for input, consume it.
        with self._flow_lock:
            flow = self._flow
        if flow is not None and flow.pending is not None:
            consumed = flow.provide_input(text)
            if consumed:
                # Delete the message so codes/passwords do not linger.
                if message_id is not None:
                    self._api.delete_message(self._owner, message_id)
                return

        self._api.send_message(self._owner, "I'm not waiting for input. Use /login or /status.")

    def _handle_command(self, text: str, message_id: int | None) -> None:
        parts = text.split()
        cmd = parts[0].split("@")[0].lower()
        args = parts[1:]

        if cmd == "/start" or cmd == "/help":
            self._api.send_message(self._owner, HELP)
        elif cmd == "/login":
            self._cmd_login()
        elif cmd == "/cancel":
            self._cmd_cancel()
        elif cmd == "/status":
            self._cmd_status()
        elif cmd == "/resend":
            self._cmd_resend()
        elif cmd == "/accounts":
            self._cmd_accounts()
        elif cmd == "/restore":
            self._cmd_restore(args)
        else:
            self._api.send_message(self._owner, "Unknown command. /start for help.")

    # -- commands -----------------------------------------------------------

    def _cmd_login(self) -> None:
        with self._flow_lock:
            if self._flow is not None and not self._flow.finished.is_set():
                self._api.send_message(
                    self._owner, "An attempt is already running. Use /cancel first."
                )
                return
            account_id = "acc_" + uuid.uuid4().hex[:10]
            reporter = Reporter(self._api, self._owner, account_id)
            flow = LoginFlow(
                td=self._td,
                config=self._cfg,
                store=self._store,
                reporter=reporter,
                account_id=account_id,
                phone="",
            )
            self._flow = flow
        try:
            flow.start()
        except Exception as exc:  # noqa: BLE001
            self._api.send_message(self._owner, f"Failed to start login: {exc}")

    def _cmd_cancel(self) -> None:
        with self._flow_lock:
            flow = self._flow
        if flow is None or flow.finished.is_set():
            self._api.send_message(self._owner, "Nothing to cancel.")
            return
        flow.cancel()
        flow.close()
        self._api.send_message(self._owner, "Attempt cancelled and client closed.")

    def _cmd_status(self) -> None:
        with self._flow_lock:
            flow = self._flow
        if flow is None:
            self._api.send_message(self._owner, "No attempt yet. Use /login.")
            return
        if flow.finished.is_set():
            self._api.send_message(
                self._owner,
                f"Last attempt finished: <code>{flow.outcome}</code>\n"
                f"Session id: <code>{flow.account_id}</code>\n"
                f"(If it succeeded, verify with /restore {flow.account_id})",
            )
            return
        waiting = flow.pending or "server (no input needed right now)"
        self._api.send_message(self._owner, f"Waiting for: <code>{waiting}</code>")

    def _cmd_resend(self) -> None:
        with self._flow_lock:
            flow = self._flow
        if flow is None or flow.finished.is_set():
            self._api.send_message(self._owner, "No active attempt.")
            return
        flow.resend_now()

    def _cmd_accounts(self) -> None:
        ids = self._store.list_accounts()
        if not ids:
            self._api.send_message(self._owner, "No stored sessions yet.")
            return
        lines = []
        for aid in ids:
            meta = self._store.read_meta(aid) or {}
            lines.append(
                f"<code>{aid}</code> — {meta.get('masked_phone','?')} "
                f"[{meta.get('status','?')}]"
            )
        self._api.send_message(self._owner, "Stored sessions:\n" + "\n".join(lines))

    def _cmd_restore(self, args: list[str]) -> None:
        if not args:
            self._api.send_message(self._owner, "Usage: /restore &lt;account_id&gt; (see /accounts).")
            return
        account_id = args[0]
        if not self._store.exists(account_id):
            self._api.send_message(self._owner, f"No stored session '{account_id}'.")
            return

        # Make sure no live login client is still attached to this session.
        with self._flow_lock:
            flow = self._flow
        if flow is not None and flow.account_id == account_id and not flow.finished.is_set():
            self._api.send_message(self._owner, "That session's login is still active. /cancel first.")
            return
        if flow is not None and flow.account_id == account_id:
            flow.close()
            time.sleep(1.0)

        reporter = Reporter(self._api, self._owner, account_id)
        restore = RestoreFlow(self._td, self._cfg, self._store, reporter, account_id)
        # Run in a worker so long polling keeps flowing.
        threading.Thread(target=restore.run, name="restore", daemon=True).start()
