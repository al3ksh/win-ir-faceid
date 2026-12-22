"""Encrypted history of failed face scans, optionally with an infrared photo.

Unlike the lockout counter, which every sign-in resets, this history stays until its owner
clears it, so they can see that somebody tried. It lives in ``data/failed_scans.enc``
(machine-scoped DPAPI, SYSTEM/Administrators only); each account only ever sees its own.
"""

from __future__ import annotations

import base64
import json
import logging
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import cv2
import numpy as np

from engine.store import _atomic_write_bytes, dpapi_protect, dpapi_unprotect, harden_file_acl

logger = logging.getLogger(__name__)

MAX_ATTEMPTS_PER_USER = 20
PHOTO_MAX_WIDTH = 480
PHOTO_JPEG_QUALITY = 80
# A scan cut short this soon before its account was unlocked was the owner using another method.
OWN_SIGN_IN_WINDOW_S = 20.0

KIND_NOT_RECOGNIZED = "not_recognized"
KIND_CANCELLED = "cancelled"
KIND_NO_FACE = "no_face"


def get_default_attempts_path() -> Path:
    """Return the default ``<repo>/data/failed_scans.enc`` file path."""
    return Path(__file__).resolve().parent.parent / "data" / "failed_scans.enc"


def encode_photo(frame: np.ndarray) -> bytes:
    """Shrink a camera frame and encode it as JPEG."""
    height, width = frame.shape[:2]
    if width > PHOTO_MAX_WIDTH:
        size = (PHOTO_MAX_WIDTH, max(1, round(height * PHOTO_MAX_WIDTH / width)))
        frame = cv2.resize(frame, size, interpolation=cv2.INTER_AREA)
    ok, buf = cv2.imencode(".jpg", frame, [cv2.IMWRITE_JPEG_QUALITY, PHOTO_JPEG_QUALITY])
    if not ok:
        raise ValueError("JPEG encoding failed")
    return buf.tobytes()


def _user_key(username: str) -> str:
    return (username or "").strip().casefold()


class AttemptLog:
    """Thread-safe history of the last failed scans of each account."""

    def __init__(self, path: Path | str | None = None, *, local_machine: bool = True) -> None:
        self.path = Path(path) if path is not None else get_default_attempts_path()
        self.local_machine = local_machine
        self._lock = threading.Lock()

    def _load(self) -> dict[str, list[dict[str, Any]]]:
        if not self.path.is_file():
            return {}
        try:
            users = json.loads(dpapi_unprotect(self.path.read_bytes()).decode("utf-8"))["users"]
            return {
                str(name): [e for e in entries if isinstance(e, dict)]
                for name, entries in users.items()
            }
        except (OSError, ValueError, TypeError, KeyError, AttributeError) as exc:
            logger.warning("Unreadable failed-scan history '%s' (%s); starting a new one.", self.path, exc)
            return {}

    def _save(self, users: dict[str, list[dict[str, Any]]]) -> None:
        users = {name: entries for name, entries in users.items() if entries}
        if not users:
            self.path.unlink(missing_ok=True)
            return
        raw = json.dumps({"version": 1, "users": users}, ensure_ascii=True).encode("utf-8")
        _atomic_write_bytes(self.path, dpapi_protect(raw, local_machine=self.local_machine))
        harden_file_acl(self.path)

    @staticmethod
    def _visible(entry: dict[str, Any], sid: str) -> bool:
        # An account name can be reused after its owner is gone; the SID cannot.
        return not entry.get("sid") or entry["sid"] == sid

    def record(self, username: str, kind: str, *, sid: str = "", photo: bytes | None = None) -> None:
        key = _user_key(username)
        if not key:
            return
        now = time.time()
        entry: dict[str, Any] = {
            "at": datetime.fromtimestamp(now, timezone.utc).isoformat(timespec="seconds"),
            "ts": now,
            "kind": kind,
            "sid": sid,
            "new": True,
        }
        if photo:
            entry["photo"] = base64.b64encode(photo).decode("ascii")
        with self._lock:
            users = self._load()
            users[key] = (users.get(key, []) + [entry])[-MAX_ATTEMPTS_PER_USER:]
            self._save(users)

    def forget_own_cancelled(self, username: str) -> None:
        """The account was just unlocked: drop the scan its owner cut short to get in."""
        key = _user_key(username)
        since = time.time() - OWN_SIGN_IN_WINDOW_S
        with self._lock:
            users = self._load()
            entries = users.get(key, [])
            kept = [
                e for e in entries
                if e.get("kind") != KIND_CANCELLED or float(e.get("ts") or 0) < since
            ]
            if len(kept) != len(entries):
                users[key] = kept
                self._save(users)

    def summary(self, username: str, sid: str) -> dict[str, Any]:
        with self._lock:
            entries = [e for e in self._load().get(_user_key(username), []) if self._visible(e, sid)]
        return {
            "total": len(entries),
            "new": sum(1 for e in entries if e.get("new")),
            "last_at": entries[-1].get("at") if entries else None,
        }

    def view(self, username: str, sid: str) -> list[dict[str, Any]]:
        """Return the caller's attempts, newest first, and mark them as seen."""
        with self._lock:
            users = self._load()
            entries = [e for e in users.get(_user_key(username), []) if self._visible(e, sid)]
            out = [
                {
                    "at": e.get("at"),
                    "kind": e.get("kind"),
                    "new": bool(e.get("new")),
                    "photo": e.get("photo"),
                }
                for e in reversed(entries)
            ]
            if any(e.pop("new", None) for e in entries):
                self._save(users)
        return out

    def clear(self, username: str, sid: str) -> None:
        key = _user_key(username)
        with self._lock:
            users = self._load()
            if key in users:
                users[key] = [e for e in users[key] if not self._visible(e, sid)]
                self._save(users)
