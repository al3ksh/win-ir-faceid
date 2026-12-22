"""History of failed face scans and their photos."""

from __future__ import annotations

import base64
from pathlib import Path
from typing import Any
from unittest.mock import patch

import cv2
import numpy as np
import pytest

from engine import attempts as attempts_module
from engine.attempts import MAX_ATTEMPTS_PER_USER, AttemptLog, encode_photo
from engine.ipc_server import ClientIdentity, handle_request
from engine.lockout import BiometricLockout, SessionUnlockWatcher
from engine.store import ProfileStore, ServiceConfig, load_service_config, save_service_config

ALICE = ClientIdentity(sid="S-1-5-21-1", username="Alice", domain="PC")
BOB = ClientIdentity(sid="S-1-5-21-2", username="Bob", domain="PC")
FRAME = np.full((480, 640, 3), 90, dtype=np.uint8)


@pytest.fixture
def log(tmp_path: Path) -> AttemptLog:
    return AttemptLog(tmp_path / "failed_scans.enc", local_machine=False)


@pytest.fixture
def store(tmp_path: Path) -> ProfileStore:
    s = ProfileStore(tmp_path / "profiles.enc", local_machine=False, use_tpm=False)
    s.upsert_embeddings("Alice", [[0.1, 0.2]], sid=ALICE.sid)
    return s


class FakeVerifier:
    def __init__(self, reason: str = "timeout", face: bool = True, status: str = "failed") -> None:
        self.result = {"status": status, "reason": reason, "face_detected": face, "frames_seen": True}
        self.frame = FRAME if face else None

    def verify(self, **_kwargs: Any) -> dict[str, Any]:
        return dict(self.result, username="Alice")

    def take_face_frame(self) -> Any:
        frame, self.frame = self.frame, None
        return frame


def _scan(
    store: ProfileStore, log: AttemptLog, cfg: Path, verifier: FakeVerifier, **msg: Any
) -> dict[str, Any]:
    return handle_request(
        {"cmd": "verify", "username": "Alice", **msg}, store, verifier, config_path=cfg, attempts=log,
        lockout=BiometricLockout(cfg.with_name("lockout.json")),
    )


@pytest.mark.parametrize("photos", [False, True])
@pytest.mark.parametrize("limit", [0, 5])
def test_failed_scan_is_recorded_and_the_photo_only_if_enabled(
    store: ProfileStore, log: AttemptLog, tmp_path: Path, photos: bool, limit: int
) -> None:
    cfg = tmp_path / "cfg.json"
    save_service_config(ServiceConfig(max_failed_attempts=limit, save_failed_photos=photos), cfg)
    resp = _scan(store, log, cfg, FakeVerifier())
    assert resp["status"] == "failed" and "photo" not in resp

    (entry,) = log.view("alice", ALICE.sid)
    assert entry["kind"] == "not_recognized" and entry["new"] is True
    if photos:
        img = cv2.imdecode(np.frombuffer(base64.b64decode(entry["photo"]), np.uint8), cv2.IMREAD_COLOR)
        assert img.shape == (360, 480, 3)
    else:
        assert entry["photo"] is None


def test_only_real_attempts_are_recorded(store: ProfileStore, log: AttemptLog, tmp_path: Path) -> None:
    cfg = tmp_path / "cfg.json"
    _scan(store, log, cfg, FakeVerifier(face=False))  # empty chair
    _scan(store, log, cfg, FakeVerifier("camera_error"))
    _scan(store, log, cfg, FakeVerifier(status="matched"))
    assert log.summary("Alice", ALICE.sid) == {"total": 0, "new": 0, "last_at": None}
    _scan(store, log, cfg, FakeVerifier(face=False), manual=True)
    _scan(store, log, cfg, FakeVerifier("cancelled"))
    assert [e["kind"] for e in log.view("Alice", ALICE.sid)] == ["cancelled", "no_face"]


def test_history_problems_never_break_a_scan(store: ProfileStore, log: AttemptLog, tmp_path: Path) -> None:
    with patch.object(log, "record", side_effect=OSError("disk full")):
        assert _scan(store, log, tmp_path / "cfg.json", FakeVerifier())["reason"] == "timeout"


def test_history_survives_a_sign_in_and_a_restart(log: AttemptLog, tmp_path: Path) -> None:
    lockout = BiometricLockout(tmp_path / "lockout.json")
    sessions = {1: ("Alice", False)}
    watcher = SessionUnlockWatcher(
        lockout, session_lister=lambda: dict(sessions), on_unlock=log.forget_own_cancelled
    )
    with patch.object(attempts_module.time, "time", return_value=1_000.0):
        log.record("Alice", "cancelled")
    log.record("Alice", "not_recognized")
    log.record("Alice", "cancelled")
    log.record("Bob", "cancelled")
    watcher.poll_once()
    sessions[1] = ("Alice", True)
    watcher.poll_once()
    # Only the scan its owner cut short just now is dropped.
    reopened = AttemptLog(log.path, local_machine=False)
    assert [e["kind"] for e in reopened.view("Alice", "")] == ["not_recognized", "cancelled"]
    assert reopened.summary("Bob", "")["total"] == 1


def test_each_account_sees_and_clears_only_its_own(
    store: ProfileStore, log: AttemptLog, tmp_path: Path
) -> None:
    log.record("Alice", "not_recognized", sid=ALICE.sid, photo=encode_photo(FRAME))
    log.record("Bob", "not_recognized", sid=BOB.sid)

    def ask(cmd: str, client: ClientIdentity | None) -> dict[str, Any]:
        return handle_request(
            {"cmd": cmd}, store, client=client, attempts=log, config_path=tmp_path / "cfg.json"
        )

    assert ask("failed_scans_view", None)["reason"] == "forbidden"
    assert ask("lockout_status", ALICE)["failed_scans"]["new"] == 1
    assert len(ask("failed_scans_view", ALICE)["failed_scans"]) == 1
    seen = ask("lockout_status", ALICE)["failed_scans"]
    assert (seen["total"], seen["new"]) == (1, 0)
    # Same account name, different person.
    impostor = ClientIdentity(sid="S-1-5-21-9", username="Alice", domain="PC")
    assert ask("failed_scans_view", impostor)["failed_scans"] == []
    ask("failed_scans_clear", impostor)
    assert log.summary("Alice", ALICE.sid)["total"] == 1

    ask("failed_scans_clear", ALICE)
    assert log.summary("Alice", ALICE.sid)["total"] == 0
    assert log.summary("Bob", BOB.sid)["total"] == 1

    log.record("Alice", "not_recognized", sid=ALICE.sid)
    ask("profile_delete", ALICE)
    assert log.summary("Alice", ALICE.sid)["total"] == 0


def test_history_is_encrypted_bounded_and_survives_damage(log: AttemptLog) -> None:
    for _ in range(MAX_ATTEMPTS_PER_USER + 3):
        log.record("Alice", "not_recognized")
    assert log.summary("Alice", "")["total"] == MAX_ATTEMPTS_PER_USER
    assert b"not_recognized" not in log.path.read_bytes()

    log.path.write_bytes(b"garbage")
    assert log.view("Alice", "") == []
    log.record("Alice", "no_face")
    assert log.summary("Alice", "")["total"] == 1
    log.clear("Alice", "")
    assert not log.path.exists()


def test_photo_setting_is_off_by_default_and_admin_only(store: ProfileStore, tmp_path: Path) -> None:
    cfg = tmp_path / "cfg.json"
    assert load_service_config(cfg).save_failed_photos is False
    cfg.write_text('{"save_failed_photos": "yes"}', encoding="utf-8")
    assert load_service_config(cfg).save_failed_photos is False

    msg = {"cmd": "config_set", "save_failed_photos": True}
    assert handle_request(msg, store, client=ALICE, config_path=cfg)["reason"] == "forbidden"
    admin = ClientIdentity(sid=ALICE.sid, username="Alice", domain="PC", is_admin_member=True)
    assert handle_request(msg, store, client=admin, config_path=cfg)["config"]["save_failed_photos"] is True
    assert handle_request({**msg, "save_failed_photos": 1}, store, client=admin, config_path=cfg)["reason"] == "bad_request"
