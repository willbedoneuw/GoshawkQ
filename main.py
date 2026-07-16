"""
GoshawkQ entrypoint.

Wires everything together and starts the control bot:

    Config  ->  find libtdjson  ->  TDJson (start receiver thread)
            ->  SessionStore    ->  ControlBot.run()  (blocks on long polling)

Run with:  python main.py
Requires a .env (see .env.example) or the equivalent environment variables.
"""

from __future__ import annotations

import sys

from bot import ControlBot
from config import Config
from session_store import SessionStore
from tdjson import TDJson, TDJsonError, find_library


def main() -> int:
    try:
        cfg = Config()
    except RuntimeError as exc:
        print(f"[config] {exc}", file=sys.stderr)
        return 2

    cfg.ensure_dirs()

    try:
        lib_path = find_library(cfg.TDJSON_PATH)
    except TDJsonError as exc:
        print(f"[tdlib] {exc}", file=sys.stderr)
        return 3

    print(f"[tdlib] using libtdjson: {lib_path}")

    try:
        td = TDJson(lib_path, log_verbosity=cfg.TDLIB_VERBOSITY)
    except TDJsonError as exc:
        print(f"[tdlib] {exc}", file=sys.stderr)
        return 3

    td.start()
    store = SessionStore(cfg.SESSIONS_DIR)
    bot = ControlBot(cfg, td, store)

    print("[bot] starting control bot (long polling)…")
    try:
        bot.run()
    except KeyboardInterrupt:
        print("\n[bot] interrupted, shutting down.")
    finally:
        td.stop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
