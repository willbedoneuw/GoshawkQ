"""
LoginFlow: the TDLib authorization state machine.

It follows the *real* states the Telegram server returns and reports each one,
line by line, into the owner's chat. Its special job is to push toward an SMS
delivery of the login code, using only official means:

  * complete every prerequisite the server asks for (email, email code, ...),
  * inspect the code_info the server returns (current type + next type + timeout),
  * if SMS is the CURRENT type -> ask the owner for the SMS code,
  * if SMS is only the NEXT type -> wait the server's official timeout, then
    issue ONE official resendAuthenticationCode and re-inspect,
  * if the server requires Firebase attestation (Firebase Android/iOS) -> report
    it honestly as blocked, because a raw server client cannot pass Play
    Integrity / attestation,
  * if SMS is neither current nor next -> report SMS_NOT_OFFERED with the list
    of types that WERE offered.

It never spams resend, never opens a second live connection, and never logs the
actual codes/password.

Reference (Telegram/TDLib official docs):
  authenticationCodeTypeSms / authenticationCodeTypeSmsWord / ...SmsPhrase,
  authenticationCodeTypeFirebaseAndroid / ...FirebaseIos,
  https://core.telegram.org/tdlib/docs/  (content reviewed and paraphrased)
"""

from __future__ import annotations

import threading
import time
from typing import Optional

from config import Config
from reporter import Reporter
from session_store import SessionStore
from tdjson import TDJson


# --- code type buckets -------------------------------------------------------
SMS_TYPES = {
    "authenticationCodeTypeSms",
    "authenticationCodeTypeSmsWord",
    "authenticationCodeTypeSmsPhrase",
}
FIREBASE_TYPES = {
    "authenticationCodeTypeFirebaseAndroid",
    "authenticationCodeTypeFirebaseIos",
}

# --- final outcome codes -----------------------------------------------------
OUT_LOGIN_READY = "LOGIN_READY"
OUT_SMS_NOW = "SMS_AVAILABLE_NOW"
OUT_SMS_AFTER_RESEND = "SMS_AVAILABLE_AFTER_RESEND"
OUT_SMS_NOT_OFFERED = "SMS_NOT_OFFERED"
OUT_CLIENT_BLOCKED = "CLIENT_REQUIREMENT_BLOCKED"
OUT_EMAIL_FAILED = "EMAIL_STEP_FAILED"
OUT_2FA_FAILED = "TWO_FACTOR_FAILED"
OUT_RATE_LIMITED = "RATE_LIMITED"
OUT_NETWORK = "NETWORK_FAILURE"
OUT_NUMBER_REJECTED = "NUMBER_REJECTED"
OUT_SESSION_RESTORE_FAILED = "SESSION_RESTORE_FAILED"
OUT_CANCELLED = "CANCELLED"
OUT_ERROR = "ERROR"


class LoginFlow:
    """Drives one login attempt for one phone number on one TDLib client."""

    def __init__(
        self,
        td: TDJson,
        config: Config,
        store: SessionStore,
        reporter: Reporter,
        account_id: str,
        phone: str,
    ) -> None:
        self._td = td
        self._cfg = config
        self._store = store
        self._rep = reporter
        self._account_id = account_id
        self._phone = phone

        self._client_id: Optional[int] = None
        self._lock = threading.RLock()

        # What owner input we are currently waiting for (None or one of:
        # 'phone', 'email', 'email_code', 'code', 'password').
        self.pending: Optional[str] = None
        # Guard: setTdlibParameters must be sent exactly once. TDLib emits the
        # first authorization state both as an update AND as the reply to our
        # getAuthorizationState kick, so the same state can arrive twice.
        self._params_sent = False
        # Whether SMS was ever the current code type in this attempt.
        self._sms_seen = False
        # Whether we already spent our single official resend.
        self._resend_used = False
        self._last_offered_types: list[str] = []
        self._sms_reached_via_resend = False

        self.finished = threading.Event()
        self.outcome: Optional[str] = None
        self.outcome_detail: str = ""
        self._tdlib_user_id: Optional[int] = None

    # -- lifecycle ----------------------------------------------------------

    def start(self) -> None:
        self._client_id = self._td.create_client_id()
        self._td.register_handler(self._client_id, self._on_update)
        self._rep.event("CLIENT", f"TDLib client created (id={self._client_id})")
        # Kick the client so it emits its first authorization state.
        self._send({"@type": "getAuthorizationState"})

    def cancel(self) -> None:
        with self._lock:
            if self.finished.is_set():
                return
            self._finish(OUT_CANCELLED, "cancelled by owner")

    def close(self) -> None:
        """Close the underlying TDLib client (without logging out).

        This must be called before a restore test so we never keep two live
        connections to the same session at once.
        """
        with self._lock:
            if self._client_id is None:
                return
            try:
                self._td.send(self._client_id, {"@type": "close"})
            except Exception:  # noqa: BLE001
                pass
            self._td.unregister_handler(self._client_id)
            self._client_id = None

    @property
    def account_id(self) -> str:
        return self._account_id

    @property
    def phone(self) -> str:
        return self._phone

    # -- owner input --------------------------------------------------------

    def provide_input(self, text: str) -> bool:
        """Feed owner-provided text into the flow for the pending step.

        Returns True if the input was consumed, False if nothing was pending.
        The caller (bot) is responsible for deleting the owner's message so the
        secret does not linger in chat history.
        """
        with self._lock:
            want = self.pending
            if want is None:
                return False
            self.pending = None
            value = text.strip()

            if want == "phone":
                self._phone = value
                self._rep.request_sent("setAuthenticationPhoneNumber")
                self._send({
                    "@type": "setAuthenticationPhoneNumber",
                    "phone_number": value,
                    "settings": {
                        "@type": "phoneNumberAuthenticationSettings",
                        "allow_flash_call": False,
                        "allow_missed_call": False,
                        "is_current_phone_number": False,
                        # We explicitly do NOT provide Firebase / SafetyNet
                        # tokens; we want to observe what the server offers.
                        "allow_sms_retriever_api": False,
                    },
                })
            elif want == "email":
                self._rep.request_sent("setAuthenticationEmailAddress")
                self._send({"@type": "setAuthenticationEmailAddress", "email_address": value})
            elif want == "email_code":
                self._rep.request_sent("checkAuthenticationEmailCode")
                self._send({
                    "@type": "checkAuthenticationEmailCode",
                    "code": {"@type": "emailAddressAuthenticationCode", "code": value},
                })
            elif want == "code":
                self._rep.request_sent("checkAuthenticationCode")
                self._send({"@type": "checkAuthenticationCode", "code": value})
            elif want == "password":
                self._rep.request_sent("checkAuthenticationPassword")
                self._send({"@type": "checkAuthenticationPassword", "password": value})
            else:
                return False
            return True

    def resend_now(self) -> None:
        """Manual override: issue an official resend on demand."""
        with self._lock:
            self._do_resend(reason="manual owner request")

    # -- update handling (runs in the tdjson receiver thread) ---------------

    def _on_update(self, update: dict) -> None:
        with self._lock:
            utype = update.get("@type")

            if utype == "updateAuthorizationState":
                self._handle_auth_state(update.get("authorization_state", {}))
            elif utype and utype.startswith("authorizationState"):
                self._handle_auth_state(update)
            elif utype == "updateConnectionState":
                state = update.get("state", {}).get("@type", "?")
                self._rep.connection_state(state)
            elif utype == "user" and update.get("@extra") == "getme":
                uid = update.get("id")
                if isinstance(uid, int):
                    self.note_user_id(uid)
                    try:
                        self._store.write_meta(
                            self._account_id, self._phone, uid, status="ready"
                        )
                    except Exception:  # noqa: BLE001
                        pass
            elif utype == "error":
                self._handle_error(update)
            # Everything else from this minimal client is ignored on purpose.

    def _handle_auth_state(self, state: dict) -> None:
        stype = state.get("@type", "?")
        self._rep.auth_state(stype)

        if stype == "authorizationStateWaitTdlibParameters":
            if self._params_sent:
                self._rep.line("ignoring duplicate WaitTdlibParameters (params already sent)")
                return
            self._params_sent = True
            self._send_tdlib_parameters()
        elif stype == "authorizationStateWaitEncryptionKey":
            # Older TDLib builds still emit this; send an empty key.
            self._rep.request_sent("checkDatabaseEncryptionKey")
            self._send({"@type": "checkDatabaseEncryptionKey", "encryption_key": ""})
        elif stype == "authorizationStateWaitPhoneNumber":
            self._ask("phone", "Send the phone number to log in (e.g. +989123456789).")
        elif stype == "authorizationStateWaitEmailAddress":
            self._ask("email", "The server requires a login email. Send the email address.")
        elif stype == "authorizationStateWaitEmailCode":
            info = state.get("code_info", {})
            self._rep.raw(state)
            self._ask("email_code", "Enter the code sent to the email address.")
            _ = info
        elif stype == "authorizationStateWaitCode":
            self._handle_wait_code(state)
        elif stype == "authorizationStateWaitPassword":
            hint = state.get("password_hint") or ""
            extra = f" Hint: {hint}" if hint else ""
            self._ask("password", f"This account has 2FA. Send the two-step password.{extra}")
        elif stype == "authorizationStateWaitRegistration":
            self._finish(OUT_NUMBER_REJECTED, "number has no account (would require sign-up)")
        elif stype == "authorizationStateReady":
            self._on_ready()
        elif stype in ("authorizationStateLoggingOut", "authorizationStateClosing"):
            self._rep.line(f"state: {stype}")
        elif stype == "authorizationStateClosed":
            self._rep.line("state: authorizationStateClosed")

    def _handle_wait_code(self, state: dict) -> None:
        info = state.get("code_info", {})
        current = info.get("type", {}).get("@type", "?")
        next_type = info.get("next_type", {}).get("@type", "") if info.get("next_type") else ""
        length = info.get("type", {}).get("length", "?")
        timeout = info.get("timeout", 0)
        self._last_offered_types = [t for t in (current, next_type) if t]

        self._rep.raw(state)
        self._rep.code_info(current, next_type, length, timeout)

        if current in SMS_TYPES:
            # SMS is being delivered right now.
            self._sms_seen = True
            if self._resend_used:
                self._sms_reached_via_resend = True
            self._rep.event("SMS", "server is delivering the code by SMS — waiting for it.")
            self._ask("code", "Enter the code you received by SMS.")
            return

        if current in FIREBASE_TYPES:
            # A raw server client cannot satisfy Firebase attestation.
            self._rep.event(
                "FIREBASE",
                "Server demands Firebase attestation (Play Integrity / iOS). "
                "A raw TDLib client cannot pass this, so SMS via this path is blocked.",
            )
            # Still let the owner try the code in case a Firebase SMS arrives,
            # but classify the situation for the final report.
            self.outcome_detail = f"current={current}"
            self._ask("code", "If any code arrives, enter it. Otherwise use /cancel.")
            return

        # Current type is something else (Telegram message, call, ...).
        if next_type in SMS_TYPES and not self._resend_used:
            wait = int(timeout or 0)
            if wait <= 0 or wait > self._cfg.MAX_RESEND_WAIT:
                wait = min(max(wait, 5), self._cfg.MAX_RESEND_WAIT)
            self._rep.event(
                "SMS NEXT",
                f"SMS is offered as the NEXT method. Waiting the server's "
                f"{wait}s timeout, then issuing one official resend to reach SMS.",
            )
            # Meanwhile the owner can still enter the current-method code if it
            # arrives; but we also schedule the resend.
            self._ask("code", "If the current code arrives you may enter it; "
                              "otherwise I will request SMS automatically.")
            self._schedule_resend(wait)
            return

        # SMS is neither current nor next.
        self._rep.event(
            "NO SMS PATH",
            "SMS is not the current method and not offered as next. "
            f"Offered types: {', '.join(self._last_offered_types) or 'none'}.",
        )
        self._ask("code", "Enter the code for the current method, or /cancel.")

    # -- resend scheduling --------------------------------------------------

    def _schedule_resend(self, wait_seconds: int) -> None:
        def _worker() -> None:
            time.sleep(wait_seconds)
            with self._lock:
                if self.finished.is_set():
                    return
                # If SMS already became the current type meanwhile, do nothing.
                if self._sms_seen or self._resend_used:
                    return
                self._do_resend(reason=f"scheduled after {wait_seconds}s timeout")

        threading.Thread(target=_worker, name="resend-timer", daemon=True).start()

    def _do_resend(self, reason: str) -> None:
        if self._resend_used:
            self._rep.line("resend skipped (already used the single official resend)")
            return
        self._resend_used = True
        self._rep.event("RESEND", f"issuing resendAuthenticationCode ({reason}).")
        self._rep.request_sent("resendAuthenticationCode")
        self._send({"@type": "resendAuthenticationCode"})

    # -- ready / finish -----------------------------------------------------

    def _on_ready(self) -> None:
        self._rep.event("READY", "authorizationStateReady — login succeeded.")
        self._store.write_meta(self._account_id, self._phone, self._tdlib_user_id, status="ready")
        self._rep.request_sent("getMe")
        self._send({"@type": "getMe", "@extra": "getme"})
        if self._sms_seen:
            code = OUT_SMS_AFTER_RESEND if self._sms_reached_via_resend else OUT_SMS_NOW
            self._rep.event("NOTE", f"code path used: {code}")
        self._finish(OUT_LOGIN_READY, "session stored; run a restore test to confirm persistence.")

    def _handle_error(self, update: dict) -> None:
        code = update.get("code")
        message = update.get("message", "")
        extra = update.get("@extra", "")
        self._rep.server_error(code, message, context=str(extra) if extra else "")
        self._rep.raw(update)

        msg_upper = str(message).upper()

        # Wrong / expired login code -> let the owner retry the same step.
        if "PHONE_CODE_INVALID" in msg_upper or "PHONE_CODE_EMPTY" in msg_upper:
            self._ask("code", "That code was invalid. Enter the code again.")
            return
        if "PHONE_CODE_EXPIRED" in msg_upper:
            self._ask("code", "The code expired. A new one may be needed — enter the latest code or /cancel.")
            return
        if "EMAIL_CODE_INVALID" in msg_upper or "CODE_INVALID" in msg_upper:
            self._ask("email_code", "The email code was invalid. Enter it again.")
            return
        if "PASSWORD_HASH_INVALID" in msg_upper or "PASSWORD_INVALID" in msg_upper:
            self._ask("password", "The two-step password was wrong. Enter it again.")
            return

        # Terminal-ish classifications.
        if "FLOOD" in msg_upper or "TOO_MANY" in msg_upper:
            self._finish(OUT_RATE_LIMITED, f"{code}: {message}")
            return
        if "PHONE_NUMBER_INVALID" in msg_upper:
            self._finish(OUT_NUMBER_REJECTED, f"{code}: {message}")
            return
        if "PHONE_NUMBER_BANNED" in msg_upper or "PHONE_NUMBER_OCCUPIED" in msg_upper:
            self._finish(OUT_NUMBER_REJECTED, f"{code}: {message}")
            return
        if "API_ID_INVALID" in msg_upper or "API_ID_PUBLISHED_FLOOD" in msg_upper:
            self._finish(OUT_ERROR, f"{code}: {message} (check API_ID/API_HASH)")
            return
        # Otherwise: report but stay alive; the owner can /cancel.

    def _finish(self, outcome: str, detail: str = "") -> None:
        if self.finished.is_set():
            return
        self.outcome = outcome
        self.outcome_detail = detail or self.outcome_detail
        self._rep.outcome(outcome, self.outcome_detail)
        # Persist a status hint for non-ready endings too (non-sensitive).
        try:
            status = "ready" if outcome == OUT_LOGIN_READY else outcome.lower()
            self._store.write_meta(self._account_id, self._phone, self._tdlib_user_id, status=status)
        except Exception:  # noqa: BLE001
            pass
        self.finished.set()

    # -- helpers ------------------------------------------------------------

    def _ask(self, what: str, prompt: str) -> None:
        self.pending = what
        self._rep.prompt(prompt)

    def _send(self, request: dict) -> None:
        if self._client_id is None:
            return
        self._td.send(self._client_id, request)

    def _send_tdlib_parameters(self) -> None:
        tdlib_dir = self._store.tdlib_dir(self._account_id)
        self._rep.request_sent("setTdlibParameters")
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

    # -- getMe response capture --------------------------------------------

    def note_user_id(self, user_id: int) -> None:
        self._tdlib_user_id = user_id
