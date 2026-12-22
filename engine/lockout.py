"""Persistent Face ID lockout after too many failed scans (phone-style).

After ``max_failed_attempts`` failed face scans for an account the WinIRFaceID service
refuses every further ``verify`` request for it until that account's Windows session is
unlocked with another method: PIN, fingerprint, or password. The state lives in
``data/biometric_lockout.json`` (SYSTEM/Administrators only), so it survives service
restarts and reboots.

A scan in which a face was detected counts as a failure. A scan without a face counts
only if the user started it by hand and the camera delivered frames, so an empty chair or
a dead camera never locks anyone out.
"""

from __future__ import annotations

import ctypes
import ctypes.wintypes as wintypes
import json
import logging
import threading
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from engine.store import _atomic_write_bytes, harden_file_acl

logger = logging.getLogger(__name__)

LOCKED_OUT_REASON = "locked_out"


def get_default_lockout_path() -> Path:
    """Return the default ``<repo>/data/biometric_lockout.json`` file path."""
    return Path(__file__).resolve().parent.parent / "data" / "biometric_lockout.json"


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def _user_key(username: str) -> str:
    """Normalize an account name; ``""`` is the global entry that applies to everyone."""
    return (username or "").strip().casefold()


@dataclass
class _Entry:
    failed_attempts: int = 0
    locked: bool = False
    locked_at: str | None = None

    @property
    def empty(self) -> bool:
        return self.failed_attempts == 0 and not self.locked


def _parse_entry(raw: Any) -> _Entry:
    if not isinstance(raw, dict):
        raise ValueError("lockout entry is not an object")
    attempts = raw.get("failed_attempts")
    if isinstance(attempts, bool) or not isinstance(attempts, int) or attempts < 0:
        raise ValueError("invalid failed_attempts")
    locked = raw.get("locked")
    if not isinstance(locked, bool):
        raise ValueError("invalid locked flag")
    locked_at = raw.get("locked_at")
    return _Entry(attempts, locked, str(locked_at) if locked_at else None)


def _parse_state(raw: Any) -> dict[str, _Entry]:
    if not isinstance(raw, dict):
        raise ValueError("lockout state is not an object")
    if "version" not in raw and "users" not in raw:
        # Version 1 had one counter for the whole machine: keep applying it to everyone.
        entry = _parse_entry(raw)
        return {} if entry.empty else {"": entry}
    version = raw.get("version")
    users = raw.get("users")
    if isinstance(version, bool) or version != 2 or not isinstance(users, dict):
        raise ValueError("unsupported lockout state")
    entries: dict[str, _Entry] = {}
    for name, value in users.items():
        entry = _parse_entry(value)
        if entry.empty:
            continue
        other = entries.get(_user_key(name))
        if other is not None:
            entry = _Entry(
                max(entry.failed_attempts, other.failed_attempts),
                entry.locked or other.locked,
                entry.locked_at or other.locked_at,
            )
        entries[_user_key(name)] = entry
    return entries


class BiometricLockout:
    """Thread-safe per-account failed-scan counters and lock flags persisted to disk.

    The global entry (key ``""``) applies to every account. It holds scans without a
    username, a state file from the machine-wide format, and the fail-closed lock.
    """

    def __init__(self, path: Path | str | None = None) -> None:
        self.path = Path(path) if path is not None else get_default_lockout_path()
        self._lock = threading.Lock()
        self._users: dict[str, _Entry] = {}
        self._load()

    def _load(self) -> None:
        if not self.path.is_file():
            return
        try:
            self._users = _parse_state(json.loads(self.path.read_text(encoding="utf-8")))
        except (OSError, ValueError, TypeError) as exc:
            # Fail closed: a damaged state file must not silently re-enable Face ID.
            # Unlocking Windows with PIN / fingerprint / password clears it again.
            logger.warning("Unreadable lockout state '%s' (%s); treating Face ID as locked.", self.path, exc)
            self._users = {"": _Entry(locked=True, locked_at=_utc_now_iso())}

    def _save_locked(self) -> None:
        self._users = {name: e for name, e in self._users.items() if not e.empty}
        payload = {
            "version": 2,
            "users": {name: asdict(e) for name, e in self._users.items()},
        }
        try:
            _atomic_write_bytes(
                self.path,
                (json.dumps(payload, indent=2, ensure_ascii=True) + "\n").encode("utf-8"),
            )
            harden_file_acl(self.path)
        except OSError as exc:
            logger.error("Failed to persist lockout state '%s': %s", self.path, exc)

    def _entries_locked(self, key: str) -> list[_Entry]:
        """The stored entries that apply to *key*: its own and the global one."""
        return [self._users[k] for k in dict.fromkeys((key, "")) if k in self._users]

    def status(self, username: str) -> dict[str, Any]:
        with self._lock:
            entries = self._entries_locked(_user_key(username))
            return {
                "locked": any(e.locked for e in entries),
                "failed_attempts": sum(e.failed_attempts for e in entries),
                "locked_at": next((e.locked_at for e in entries if e.locked_at), None),
            }

    def is_locked(self, username: str) -> bool:
        with self._lock:
            return any(e.locked for e in self._entries_locked(_user_key(username)))

    def any_locked(self) -> bool:
        with self._lock:
            return any(e.locked for e in self._users.values())

    def record_failure(self, username: str, max_attempts: int) -> bool:
        """Count one failed scan. Returns True when Face ID is (now) locked for *username*."""
        key = _user_key(username)
        with self._lock:
            if max_attempts <= 0:
                return any(e.locked for e in self._entries_locked(key))
            own = self._users.setdefault(key, _Entry())
            own.failed_attempts += 1
            entries = self._entries_locked(key)
            total = sum(e.failed_attempts for e in entries)
            locked = any(e.locked for e in entries)
            if total >= max_attempts and not locked:
                own.locked = locked = True
                own.locked_at = _utc_now_iso()
                logger.warning(
                    "Face ID locked for '%s' after %d failed scan(s); another sign-in method is required.",
                    username,
                    total,
                )
            self._save_locked()
            return locked

    def record_success(self, username: str) -> None:
        """A face match resets the failed-scan counter, never a lock."""
        with self._lock:
            entries = self._entries_locked(_user_key(username))
            previous_attempts = sum(e.failed_attempts for e in entries)
            if previous_attempts == 0:
                return
            for entry in entries:
                entry.failed_attempts = 0
            self._save_locked()
        logger.info(
            "Failed-scan counter for '%s' reset from %d (face matched).", username, previous_attempts
        )

    def reset(self, username: str, reason: str = "") -> None:
        """Clear the counter and the lock (Windows was unlocked with another method)."""
        key = _user_key(username)
        with self._lock:
            entries = self._entries_locked(key)
            if not entries:
                return
            was_locked = any(e.locked for e in entries)
            previous_attempts = sum(e.failed_attempts for e in entries)
            self._users.pop(key, None)
            self._users.pop("", None)
            self._save_locked()
        if was_locked:
            logger.info("Face ID lockout cleared for '%s' (%s).", username, reason or "reset")
        else:
            logger.info(
                "Failed-scan counter for '%s' reset from %d (%s).",
                username,
                previous_attempts,
                reason or "reset",
            )


# ---- Windows session unlock detection --------------------------------------------------

_WTS_CURRENT_SERVER_HANDLE = 0
_WTS_ACTIVE = 0
_WTS_DISCONNECTED = 4
_WTS_SESSION_INFO_EX = 25
_WTS_SESSIONSTATE_UNLOCK = 1
# WTSINFOEXW = { DWORD Level; union { WTSINFOEX_LEVEL1_W } } and LEVEL1 holds LARGE_INTEGERs,
# so it starts 8-byte aligned at offset 8: SessionId (+0), SessionState (+4),
# SessionFlags (+8), WinStationName[33] (+12), UserName[21] (+78).
_INFOEX_LEVEL1_OFFSET = 8
_INFOEX_FLAGS_OFFSET = _INFOEX_LEVEL1_OFFSET + 8
_INFOEX_USERNAME_OFFSET = _INFOEX_LEVEL1_OFFSET + 12 + 33 * 2
_INFOEX_USERNAME_CHARS = 21


class _WTS_SESSION_INFOW(ctypes.Structure):
    _fields_ = [
        ("SessionId", wintypes.DWORD),
        ("pWinStationName", wintypes.LPWSTR),
        ("State", ctypes.c_int),
    ]


def list_user_sessions() -> dict[int, tuple[str, bool]]:
    """Map session ID -> (username, unlocked), for every session with a signed-in user.

    Disconnected sessions (fast user switching) are reported as locked: getting back
    into one requires authenticating again, exactly like unlocking a locked desktop.
    """
    wtsapi = ctypes.WinDLL("wtsapi32")
    p_info = ctypes.POINTER(_WTS_SESSION_INFOW)()
    count = wintypes.DWORD(0)
    if not wtsapi.WTSEnumerateSessionsW(
        wintypes.HANDLE(_WTS_CURRENT_SERVER_HANDLE), 0, 1, ctypes.byref(p_info), ctypes.byref(count)
    ):
        raise ctypes.WinError()
    sessions: dict[int, tuple[str, bool]] = {}
    try:
        for i in range(count.value):
            info = p_info[i]
            if info.State not in (_WTS_ACTIVE, _WTS_DISCONNECTED):
                continue
            buf = ctypes.c_void_p()
            size = wintypes.DWORD(0)
            if not wtsapi.WTSQuerySessionInformationW(
                wintypes.HANDLE(_WTS_CURRENT_SERVER_HANDLE),
                wintypes.DWORD(info.SessionId),
                _WTS_SESSION_INFO_EX,
                ctypes.byref(buf),
                ctypes.byref(size),
            ):
                continue
            try:
                if not buf.value or size.value < _INFOEX_USERNAME_OFFSET + 2:
                    continue
                flags = ctypes.c_long.from_address(buf.value + _INFOEX_FLAGS_OFFSET).value
                username = ctypes.wstring_at(buf.value + _INFOEX_USERNAME_OFFSET, _INFOEX_USERNAME_CHARS)
                username = username.split("\x00", 1)[0]
                if username:
                    sessions[int(info.SessionId)] = (
                        username,
                        info.State == _WTS_ACTIVE and flags == _WTS_SESSIONSTATE_UNLOCK,
                    )
            finally:
                wtsapi.WTSFreeMemory(buf)
    finally:
        wtsapi.WTSFreeMemory(p_info)
    return sessions


class SessionUnlockWatcher:
    """Clears a user's lockout when their session seen *locked* by this watcher is unlocked.

    While Face ID is locked, the WinIRFaceID tile cannot sign anyone in, so unlocking a
    locked desktop proves the user authenticated with PIN, fingerprint, or password.

    New sessions that appear already unlocked never count: after a reboot Windows may
    sign the user in by itself (Automatic Restart Sign-On, "use my sign-in info after a
    restart") and only then lock the desktop, which proves nothing about who is there.
    """

    def __init__(
        self,
        lockout: BiometricLockout,
        *,
        poll_interval: float = 1.5,
        session_lister: Callable[[], dict[int, tuple[str, bool]]] | None = None,
        on_unlock: Callable[[str], None] | None = None,
    ) -> None:
        self._lockout = lockout
        self._on_unlock = on_unlock
        self._poll_interval = poll_interval
        self._lister = session_lister or list_user_sessions
        self._seen_locked: dict[int, str] = {}  # session ID -> username when seen locked
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def poll_once(self) -> None:
        try:
            current = self._lister()
        except OSError as exc:
            logger.debug("Session enumeration failed: %s", exc)
            return
        unlocked_again: list[str] = []
        for session_id, (username, unlocked) in current.items():
            if not unlocked:
                self._seen_locked[session_id] = _user_key(username)
            # A session ID that now belongs to someone else is a new session.
            elif self._seen_locked.pop(session_id, None) == _user_key(username):
                unlocked_again.append(username)
        # Forget signed-out sessions: a reused session ID must be seen locked again.
        for session_id in set(self._seen_locked) - set(current):
            del self._seen_locked[session_id]
        for username in unlocked_again:
            self._lockout.reset(username, "Windows session unlocked")
            if self._on_unlock is not None:
                try:
                    self._on_unlock(username)
                except Exception as exc:  # the watcher must keep clearing lockouts
                    logger.warning("Session unlock callback failed: %s", exc)

    def _run(self) -> None:
        while not self._stop.is_set():
            self.poll_once()
            self._stop.wait(self._poll_interval)

    def start(self) -> None:
        if self._thread is not None:
            return
        self._thread = threading.Thread(target=self._run, name="WinIRFaceID-SessionWatch", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=3)
            self._thread = None
