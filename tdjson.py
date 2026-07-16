"""
Thin ctypes wrapper around libtdjson (TDLib's JSON interface).

This module does NOT know anything about the login flow. It only:
  * finds the shared library (libtdjson.so / .dylib / tdjson.dll),
  * exposes the modern multi-client JSON API
    (td_create_client_id / td_send / td_receive / td_execute),
  * runs a single background receiver thread that reads updates and
    dispatches them to per-client handlers.

The friend already built TDLib on the server, so at runtime we just need to
locate the resulting `libtdjson` file. If auto-discovery fails, the operator
can set TDJSON_PATH in the environment to point straight at it.
"""

from __future__ import annotations

import ctypes
import ctypes.util
import json
import os
import threading
from pathlib import Path
from typing import Callable, Optional


# Directories that commonly hold a locally built or packaged libtdjson.
_COMMON_DIRS = [
    "/usr/local/lib",
    "/usr/lib",
    "/usr/lib/x86_64-linux-gnu",
    "/usr/lib64",
    "/lib",
    "/opt/td/lib",
    "/opt/tdlib/lib",
    str(Path.home() / "td" / "build"),
    str(Path.home() / "tdlib" / "lib"),
    ".",
]

_COMMON_NAMES = [
    "libtdjson.so",
    "libtdjson.dylib",
    "tdjson.dll",
    "libtdjson.so.1.8.0",
]


class TDJsonError(RuntimeError):
    """Raised when libtdjson cannot be located or loaded."""


def find_library(explicit_path: str = "") -> str:
    """Return an absolute path to a usable libtdjson, or raise TDJsonError.

    Search order:
      1. explicit_path argument (from config / TDJSON_PATH env),
      2. the TDJSON_PATH environment variable,
      3. ctypes.util.find_library('tdjson') (uses the system loader),
      4. a scan of common install directories for common file names.
    """
    candidates: list[str] = []

    if explicit_path:
        candidates.append(explicit_path)

    env_path = os.environ.get("TDJSON_PATH", "").strip()
    if env_path:
        candidates.append(env_path)

    located = ctypes.util.find_library("tdjson")
    if located:
        candidates.append(located)

    for directory in _COMMON_DIRS:
        for name in _COMMON_NAMES:
            candidates.append(str(Path(directory) / name))

    tried: list[str] = []
    for cand in candidates:
        tried.append(cand)
        p = Path(cand)
        # find_library may return a bare soname resolvable by the loader.
        if p.is_file() or (os.sep not in cand and not cand.startswith(".")):
            try:
                ctypes.CDLL(cand)
                return cand
            except OSError:
                continue

    raise TDJsonError(
        "Could not locate libtdjson. Set TDJSON_PATH to the full path of "
        "libtdjson.so (e.g. /usr/local/lib/libtdjson.so). Tried: "
        + ", ".join(dict.fromkeys(tried))
    )


class TDJson:
    """Loads libtdjson and manages the send/receive lifecycle.

    A single background thread calls td_receive in a loop and forwards each
    incoming object to the handler registered for its "@client_id". Handlers
    run inside that receiver thread, so they must be quick and non-blocking.
    """

    def __init__(self, library_path: str, log_verbosity: int = 1) -> None:
        self._path = library_path
        try:
            self._lib = ctypes.CDLL(library_path)
        except OSError as exc:
            raise TDJsonError(f"Failed to load libtdjson at {library_path}: {exc}") from exc

        self._bind_symbols()
        # Lower TDLib's own noisy logging before anything else happens.
        self.execute({"@type": "setLogVerbosityLevel", "new_verbosity_level": int(log_verbosity)})

        self._handlers: dict[int, Callable[[dict], None]] = {}
        self._handlers_lock = threading.Lock()
        self._default_handler: Optional[Callable[[dict], None]] = None
        self._running = False
        self._thread: Optional[threading.Thread] = None

    # -- symbol binding -----------------------------------------------------

    def _bind_symbols(self) -> None:
        lib = self._lib

        self._td_create_client_id = lib.td_create_client_id
        self._td_create_client_id.restype = ctypes.c_int
        self._td_create_client_id.argtypes = []

        self._td_send = lib.td_send
        self._td_send.restype = None
        self._td_send.argtypes = [ctypes.c_int, ctypes.c_char_p]

        self._td_receive = lib.td_receive
        self._td_receive.restype = ctypes.c_char_p
        self._td_receive.argtypes = [ctypes.c_double]

        self._td_execute = lib.td_execute
        self._td_execute.restype = ctypes.c_char_p
        self._td_execute.argtypes = [ctypes.c_char_p]

    # -- public API ---------------------------------------------------------

    @property
    def library_path(self) -> str:
        return self._path

    def create_client_id(self) -> int:
        return int(self._td_create_client_id())

    def send(self, client_id: int, request: dict) -> None:
        payload = json.dumps(request).encode("utf-8")
        self._td_send(client_id, payload)

    def execute(self, request: dict) -> Optional[dict]:
        """Synchronous, client-independent request (e.g. setLogVerbosityLevel)."""
        payload = json.dumps(request).encode("utf-8")
        result = self._td_execute(payload)
        if not result:
            return None
        return json.loads(result.decode("utf-8"))

    def register_handler(self, client_id: int, handler: Callable[[dict], None]) -> None:
        with self._handlers_lock:
            self._handlers[client_id] = handler

    def unregister_handler(self, client_id: int) -> None:
        with self._handlers_lock:
            self._handlers.pop(client_id, None)

    def set_default_handler(self, handler: Callable[[dict], None]) -> None:
        self._default_handler = handler

    def start(self) -> None:
        if self._running:
            return
        self._running = True
        self._thread = threading.Thread(target=self._receive_loop, name="tdjson-receiver", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._running = False

    # -- internals ----------------------------------------------------------

    def _receive_loop(self) -> None:
        while self._running:
            raw = self._td_receive(1.0)
            if not raw:
                continue
            try:
                update = json.loads(raw.decode("utf-8"))
            except (ValueError, UnicodeDecodeError):
                continue

            client_id = update.get("@client_id")
            handler: Optional[Callable[[dict], None]] = None
            if client_id is not None:
                with self._handlers_lock:
                    handler = self._handlers.get(client_id)
            if handler is None:
                handler = self._default_handler
            if handler is None:
                continue
            try:
                handler(update)
            except Exception:  # noqa: BLE001 - never let a handler kill the loop
                # A failing handler must not stop us from receiving further
                # updates. The login flow does its own error reporting.
                continue
