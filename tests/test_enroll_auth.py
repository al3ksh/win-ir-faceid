"""Adding a face needs a fresh Windows password check, enforced by the service."""

from __future__ import annotations

import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

import engine.ipc_server as ipc
import engine.service_client as sc
from engine.ipc_server import ClientIdentity, EnrollGrants, NamedPipeServer, handle_request
from engine.store import ProfileStore

ALICE = ClientIdentity(sid="S-1-5-21-1-1-1-1001", username="alice", domain="PC")
BOB = ClientIdentity(sid="S-1-5-21-1-1-1-1002", username="bob", domain="PC")
EMB = [0.1, 0.2, 0.3]


@pytest.fixture
def store(tmp_path: Path) -> ProfileStore:
    return ProfileStore(tmp_path / "p.enc", local_machine=False)


def _enroll(store, grants, client=ALICE, **fields):
    msg = {"cmd": "profile_enroll", "embeddings": [EMB], **fields}
    return handle_request(msg, store, client=client, grants=grants)


def _password(store, grants, password="pw", client=ALICE):
    msg = {"cmd": "profile_set_password", "password": password, "domain": "."}
    return handle_request(msg, store, client=client, grants=grants)


def _answer(monkeypatch, value) -> None:
    monkeypatch.setattr(ipc, "_validate_logon_password", lambda *_a: value)


def test_no_face_without_a_confirmed_password(store) -> None:
    grants = EnrollGrants()
    for fields in ({}, {"grant": None}, {"grant": 5}, {"grant": "guess"}, {"append": False}):
        assert _enroll(store, grants, **fields)["reason"] == "auth_required"
    assert _enroll(store, None, grant="x")["reason"] == "auth_required"
    assert store.get_user("alice") is None


def test_password_check_allows_exactly_one_enrollment(store) -> None:
    grants = EnrollGrants()
    token = _password(store, grants)["enroll_grant"]
    # A refused request does not use the permission up.
    assert _enroll(store, grants, grant=token, embeddings=[])["reason"] == "bad_request"
    assert _enroll(store, grants, grant=token)["status"] == "ok"
    assert _enroll(store, grants, grant=token)["reason"] == "auth_required"
    assert len(store.get_user("alice").embeddings) == 1


def test_wrong_password_gives_no_permission_and_keeps_the_old_one(store, monkeypatch) -> None:
    grants = EnrollGrants()
    store.set_credentials("alice", "real")
    _answer(monkeypatch, "invalid_password")
    reply = _password(store, grants, "guess")
    assert reply == {"status": "failed", "reason": "invalid_password"}
    assert store.get_user("alice").resolve_password() == "real"


def test_permission_is_bound_to_the_account_and_expires(store) -> None:
    grants = EnrollGrants()
    token = _password(store, grants)["enroll_grant"]
    assert _enroll(store, grants, client=BOB, grant=token)["reason"] == "auth_required"

    expired = EnrollGrants(ttl_s=0.0)
    token = _password(store, expired)["enroll_grant"]
    assert _enroll(store, expired, grant=token)["reason"] == "auth_required"


def test_uncheckable_password_must_match_the_stored_one(store, monkeypatch) -> None:
    grants = EnrollGrants()
    _answer(monkeypatch, ipc.PASSWORD_UNVERIFIED)
    assert "enroll_grant" in _password(store, grants, "first")  # nothing stored yet
    assert "enroll_grant" in _password(store, grants, "first")
    assert "enroll_grant" not in _password(store, grants, "other")


def test_password_check_retries_interactively_and_compares_the_account(monkeypatch) -> None:
    import pywintypes

    monkeypatch.undo()  # drop the autouse stub so the real check runs
    types = []

    def _logon(_user, _domain, _password, logon_type, _provider):
        types.append(logon_type)
        if logon_type == ipc.win32con.LOGON32_LOGON_NETWORK:
            raise pywintypes.error(1385, "LogonUser", "x")
        return SimpleNamespace(Close=lambda: None)

    monkeypatch.setattr(ipc.win32security, "LogonUser", _logon)
    monkeypatch.setattr(ipc.win32security, "GetTokenInformation", lambda *_a: ("sid", 0))
    monkeypatch.setattr(ipc.win32security, "ConvertSidToStringSid", lambda _s: ALICE.sid)
    assert ipc._validate_logon_password("alice", ".", "p", ALICE.sid) is None
    assert len(types) == 2
    assert ipc._validate_logon_password("alice", ".", "p", BOB.sid) == "wrong_account"


def test_client_and_server_over_a_real_pipe(store) -> None:
    """Runs as the current Windows user; the stubbed check accepts any password."""
    name = rf"\\.\pipe\WinIRFaceID-test-{threading.get_ident()}"
    server = NamedPipeServer(name, store=store, verifier=lambda **_k: {})
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    client = sc.ServiceProfileClient(name, require_system_server=False)
    me = client.owner_username
    try:
        assert client.can_enroll() is False
        with pytest.raises(sc.ServiceRequestError, match="auth_required"):
            client.upsert_embeddings(me, [EMB])
        client.set_credentials(me, "pw")
        assert client.can_enroll(120.0) is True
        assert len(client.upsert_embeddings(me, [EMB]).embeddings) == 1
        assert client.can_enroll() is False
    finally:
        server.stop()
        thread.join(timeout=5)
        server.close()


def test_gui_asks_for_the_password_before_the_camera_starts(tmp_path: Path, monkeypatch) -> None:
    from engine.gui_app import WinIRFaceIDController

    class _Store:
        allowed = False

        def can_enroll(self, _margin: float) -> bool:
            return self.allowed

        def list_users(self) -> list:
            return []

        def get_user(self, _name: str):
            return None

    backend = _Store()
    ctrl = WinIRFaceIDController(
        store=backend, models_dir=tmp_path, camera_discoverer=lambda: [], auto_start_server=False,
        service_status_provider=lambda: "running",
    )
    started = []
    monkeypatch.setattr(ctrl, "_ensure_recognizer_loaded", lambda: True)
    monkeypatch.setattr(ctrl, "_require_ir_camera", lambda _what: None)
    monkeypatch.setattr(
        ctrl, "_start_camera_worker", lambda: started.append(1) or (False, "stub")
    )
    res = ctrl.start_enroll("alice")
    assert res["ok"] is False and res["auth_required"] is True
    assert started == []
    backend.allowed = True
    assert "auth_required" not in ctrl.start_enroll("alice")
    assert started == [1]
