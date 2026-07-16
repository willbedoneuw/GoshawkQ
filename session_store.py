"""
Session storage for GoshawkQ.

A TDLib "session" is not a string like Telethon's StringSession: it is the
encrypted TDLib database directory. We therefore keep, per account:

    data/accounts/<account_id>/
        tdlib/        <- TDLib's own database + keys (the real session)
        meta.json     <- non-sensitive metadata only

The metadata file NEVER contains the code, password, api_hash, encryption key,
auth key, or the full phone number. Only safe descriptive fields are stored.
"""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Optional

from reporter import mask_phone


class SessionStore:
    def __init__(self, root: Path) -> None:
        self._root = root
        self._root.mkdir(parents=True, exist_ok=True)

    def account_dir(self, account_id: str) -> Path:
        d = self._root / account_id
        (d / "tdlib").mkdir(parents=True, exist_ok=True)
        return d

    def tdlib_dir(self, account_id: str) -> Path:
        return self.account_dir(account_id) / "tdlib"

    def meta_path(self, account_id: str) -> Path:
        return self.account_dir(account_id) / "meta.json"

    def write_meta(
        self,
        account_id: str,
        phone: str,
        tdlib_user_id: Optional[int],
        status: str,
    ) -> None:
        path = self.meta_path(account_id)
        existing: dict = {}
        if path.is_file():
            try:
                existing = json.loads(path.read_text(encoding="utf-8"))
            except ValueError:
                existing = {}

        now = int(time.time())
        meta = {
            "account_id": account_id,
            "masked_phone": mask_phone(phone),
            "tdlib_user_id": tdlib_user_id,
            "database_directory": str(self.tdlib_dir(account_id)),
            "status": status,
            "created_at": existing.get("created_at", now),
            "updated_at": now,
        }
        if status == "ready":
            meta["last_ready_at"] = now
        elif "last_ready_at" in existing:
            meta["last_ready_at"] = existing["last_ready_at"]

        path.write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")

    def read_meta(self, account_id: str) -> Optional[dict]:
        path = self.meta_path(account_id)
        if not path.is_file():
            return None
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except ValueError:
            return None

    def list_accounts(self) -> list[str]:
        if not self._root.is_dir():
            return []
        return sorted(p.name for p in self._root.iterdir() if p.is_dir())

    def exists(self, account_id: str) -> bool:
        return self.meta_path(account_id).is_file()
