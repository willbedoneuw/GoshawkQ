"""
RestoreFlow: verify that a stored TDLib session really persists.

This is the second half of the test. After a successful login we close the
client, then reopen a fresh TDLib client pointed at the SAME database
directory and check whether it reaches `authorizationStateReady` WITHOUT being
asked for a phone number or code again.

Rules honoured:
  * We never call logOut (that would invalidate the saved session on purpose).
  * We never open two live connections to the same session at once — the caller
    guarantees the login client is already closed before a restore runs.
"""

from __future__ import annotations

import threading
import time
from typing import Optional

from config import Config
from reporter import Reporter
from session_store import SessionStore
from tdjson import TDJson


class RestoreFlow:
    def __init__(
        self,
        td: TDJson,
        config: Config,
        store: SessionStore,
        reporter: Reporter,
        account_id: str,
    ) -> None:
        self._td = td
        self._cfg = config
        self._store = store
        self._rep = reporter
        self._account_id = account_id
        self._client_id: Optional[int] = None
        self._lock = threading.RLock()

        self.finished = threading.Event()
        self.success = False
        self.detail = ""
        self._params_sent = False

    def run(self) -> bool:
        """Blocking: returns True if the session restored to Ready in time."""
        if not self._store.exists(self._account_id):
            self._rep.event("RESTORE", f"no stored session for '{self._account_id}'.")
            return False

        self._client_id = self._td.create_client_id()
        self._td.register_handler(self._client_id, self._on_update)
        self._rep.event("RESTORE", f"reopening session '{self._account_id}' (id={self._client_id}).")
        self._send({"@type": "getAuthorizationState"})

        ok = self.finished.wait(timeout=self._cfg.RESTORE_TIMEOUT)
        if not ok:
            self._rep.outcome("SESSION_RESTORE_FAILED", "timed out waiting for Ready.")
            self._cleanup()
            return False

        if self.success:
            self._rep.outcome("LOGIN_READY", "session restored without re-login. ✅")
        else:
            self._rep.outcome("SESSION_RESTORE_FAILED", self.detail or "did not reach Ready.")
        self._cleanup()
        return self.success

    def _on_update(self, update: dict) -> None:
        with self._lock:
            utype = update.get("@type")
            if utype == "updateAuthorizationState":
                self._handle_state(update.get("authorization_state", {}))
            elif utype and utype.startswith("authorizationState"):
                self._handle_state(update)
            elif utype == "updateConnectionState":
                self._rep.connection_state(update.get("state", {}).get("@type", "?"))
            elif utype == "error":
                self._rep.server_error(update.get("code"), update.get("message", ""), "restore")

    def _handle_state(self, state: dict) -> None:
        stype = state.get("@type", "?")
        self._rep.auth_state(stype)

        if stype == "authorizationStateWaitTdlibParameters":
            if self._params_sent:
                return
            self._params_sent = True
            self._send_parameters()
        elif stype == "authorizationStateWaitEncryptionKey":
            self._send({"@type": "checkDatabaseEncryptionKey", "encryption_key": ""})
        elif stype == "authorizationStateReady":
            self.success = True
            self.finished.set()
        elif stype in (
            "authorizationStateWaitPhoneNumber",
            "authorizationStateWaitCode",
            "authorizationStateWaitPassword",
            "authorizationStateWaitEmailAddress",
            "authorizationStateWaitEmailCode",
        ):
            # Being asked to authenticate again means the session did NOT persist.
            self.detail = f"session not persisted (server asked for {stype})."
            self.success = False
            self.finished.set()

    def _cleanup(self) -> None:
        if self._client_id is not None:
            # Close the client cleanly; do NOT log out.
            try:
                self._send({"@type": "close"})
            except Exception:  # noqa: BLE001
                pass
            time.sleep(0.5)
            self._td.unregister_handler(self._client_id)
            self._client_id = None

    def _send(self, request: dict) -> None:
        if self._client_id is not None:
            self._td.send(self._client_id, request)

    def _send_parameters(self) -> None:
        tdlib_dir = self._store.tdlib_dir(self._account_id)
        self._send({
            "@type": "setTdlibParameters",
            "use_test_dc": False,
            "database_directory": str(tdlib_dir),
            "files_directory": str(tdlib_dir / "files"),
            "database_encryption_key": "",
            "use_file_database": True,
            "use_chat_info_database": False,
            "use_message_database": False,
            "use_secret_chats": False,
            "api_id": self._cfg.API_ID,
            "api_hash": self._cfg.API_HASH,
            "system_language_code": "en",
            "device_model": self._cfg.DEVICE_MODEL,
            "system_version": "Linux",
            "application_version": self._cfg.APP_VERSION,
        })
