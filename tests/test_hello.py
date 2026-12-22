"""Windows Hello confirmation: the service trusts only a signature over its own challenge."""

from __future__ import annotations

import base64
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

import engine.ipc_server as ipc
import engine.service_client as sc
from engine.hello import HelloError, challenge_message, parse_public_key, verify_signature
from engine.ipc_server import ClientIdentity, EnrollGrants, NamedPipeServer, handle_request
from engine.store import ProfileStore

ALICE = ClientIdentity(sid="S-1-5-21-1-1-1-1001", username="alice", domain="PC")
BOB = ClientIdentity(sid="S-1-5-21-1-1-1-1002", username="bob", domain="PC")
EMB = [0.1, 0.2, 0.3]


class CngKey:
    """A real Windows CNG key, so the checks are tested against Windows' own signatures."""

    def __init__(self, bits: int = 2048) -> None:
        import clr
        import System

        clr.AddReference("System.Core")
        from System.Security import Cryptography as crypto

        self._crypto, self._system = crypto, System
        self._rsa = crypto.RSACng(bits)
        blob = self._rsa.Key.Export(crypto.CngKeyBlobFormat.GenericPublicBlob)
        self.public = base64.b64encode(bytes(bytearray(blob))).decode()

    def sign(self, message: bytes) -> str:
        c = self._crypto
        data = self._system.Array[self._system.Byte](message)
        raw = self._rsa.SignData(data, c.HashAlgorithmName.SHA256, c.RSASignaturePadding.Pkcs1)
        return base64.b64encode(bytes(bytearray(raw))).decode()


@pytest.fixture(scope="module")
def key() -> CngKey:
    return CngKey()


@pytest.fixture
def store(tmp_path: Path) -> ProfileStore:
    s = ProfileStore(tmp_path / "p.enc", local_machine=False)
    s.set_credentials("alice", "pw", sid=ALICE.sid)
    return s


def _ask(store, grants, cmd, client=ALICE, **fields):
    return handle_request({"cmd": cmd, **fields}, store, client=client, grants=grants)


def _registered(store, key) -> EnrollGrants:
    grants = EnrollGrants()
    reply = _ask(store, grants, "hello_register", public_key=key.public, grant=grants.issue(ALICE.sid))
    assert reply["status"] == "ok" and reply["profile"]["has_hello"] is True
    grants.revoke(ALICE.sid)
    return grants


def test_signature_check_matches_windows(key) -> None:
    sig = key.sign(b"hello")
    assert verify_signature(key.public, b"hello", sig) is True
    assert verify_signature(key.public, b"hellp", sig) is False
    assert verify_signature(CngKey().public, b"hello", sig) is False
    broken = bytearray(base64.b64decode(sig))
    broken[-1] ^= 1
    assert verify_signature(key.public, b"hello", base64.b64encode(broken).decode()) is False
    for junk in (None, 5, "", "???", base64.b64encode(b"\x00" * 256).decode(), "A" * 5000):
        assert verify_signature(key.public, b"hello", junk) is False
        assert verify_signature(junk, b"hello", sig) is False


def test_weak_keys_are_refused(key) -> None:
    assert parse_public_key(CngKey(1024).public) is None
    blob = bytearray(base64.b64decode(key.public))
    assert blob[24:27] == b"\x01\x00\x01"
    blob[24:27] = b"\x00\x00\x01"  # exponent 1 would accept forged signatures
    assert parse_public_key(base64.b64encode(blob).decode()) is None


def test_registering_a_key_needs_a_confirmed_password(store, key) -> None:
    grants = EnrollGrants()
    for grant in (None, "guess", grants.issue(BOB.sid)):
        reply = _ask(store, grants, "hello_register", public_key=key.public, grant=grant)
        assert reply["reason"] == "auth_required"
    bad = _ask(store, grants, "hello_register", public_key="AAAA", grant=grants.issue(ALICE.sid))
    assert bad["reason"] == "bad_request"
    assert _ask(store, grants, "hello_challenge")["reason"] == "hello_not_set"
    assert not store.get_user("alice").hello_key


def test_signed_challenge_allows_one_enrollment_and_cannot_be_replayed(store, key) -> None:
    grants = _registered(store, key)
    ch = _ask(store, grants, "hello_challenge")
    sig = key.sign(challenge_message(ALICE.sid, ch["challenge"]))
    token = _ask(store, grants, "hello_confirm", signature=sig)["enroll_grant"]
    assert _ask(store, grants, "hello_confirm", signature=sig)["reason"] == "hello_failed"
    assert _ask(store, grants, "profile_enroll", embeddings=[EMB], grant=token)["status"] == "ok"
    again = _ask(store, grants, "profile_enroll", embeddings=[EMB], grant=token)
    assert again["reason"] == "auth_required"
    # The key survives later profile changes and goes away with the profile.
    store.set_credentials("alice", "new")
    assert store.get_user("alice").hello_key == key.public
    store.delete_user("alice")
    assert _ask(store, grants, "hello_challenge")["reason"] == "hello_not_set"


def test_wrong_answers_use_the_challenge_up(store, key, monkeypatch) -> None:
    grants = _registered(store, key)
    ch = _ask(store, grants, "hello_challenge")["challenge"]
    good = key.sign(challenge_message(ALICE.sid, ch))
    wrong_account = key.sign(challenge_message(BOB.sid, ch))
    assert _ask(store, grants, "hello_confirm", signature=wrong_account)["reason"] == "hello_failed"
    assert _ask(store, grants, "hello_confirm", signature=good)["reason"] == "hello_failed"

    monkeypatch.setattr(ipc, "HELLO_CHALLENGE_TTL_S", 0.0)
    ch = _ask(store, grants, "hello_challenge")["challenge"]
    late = key.sign(challenge_message(ALICE.sid, ch))
    assert _ask(store, grants, "hello_confirm", signature=late)["reason"] == "hello_failed"


def test_full_flow_over_a_real_pipe(tmp_path: Path, key) -> None:
    name = rf"\\.\pipe\WinIRFaceID-hello-{threading.get_ident()}"
    server = NamedPipeServer(
        name, store=ProfileStore(tmp_path / "p.enc", local_machine=False), verifier=lambda **_k: {}
    )
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    client = sc.ServiceProfileClient(name, require_system_server=False)
    me = client.owner_username
    try:
        with pytest.raises(sc.ServiceRequestError, match="auth_required"):
            client.register_hello(me, lambda: pytest.fail("prompt shown without a password"))
        client.set_credentials(me, "pw")
        client.register_hello(me, lambda: key.public)
        client.upsert_embeddings(me, [EMB])
        assert client.get_user(me).hello_key
        assert client.can_enroll() is False
        client.confirm_with_hello(me, key.sign)
        assert client.can_enroll(120.0) is True
        assert len(client.upsert_embeddings(me, [EMB]).embeddings) == 2
    finally:
        server.stop()
        thread.join(timeout=5)
        server.close()


def test_gui_reports_hello_state_and_cancel(tmp_path: Path) -> None:
    from engine.gui_app import WinIRFaceIDController

    profile = SimpleNamespace(hello_key="")

    def _cancelled(_user, _sign):
        raise HelloError("hello_cancelled")

    backend = SimpleNamespace(
        list_users=lambda: [], get_user=lambda _n: profile, confirm_with_hello=_cancelled
    )
    ctrl = WinIRFaceIDController(
        store=backend, models_dir=tmp_path, camera_discoverer=lambda: [], auto_start_server=False,
        service_status_provider=lambda: "running",
    )
    ctrl._hello = SimpleNamespace(is_available=lambda: True, sign=None)
    assert ctrl._hello_state("alice") == "available"
    profile.hello_key = "registered"
    assert ctrl._hello_state("alice") == "ready"
    ctrl._hello.is_available = lambda: False
    assert ctrl._hello_state("alice") == "none"
    res = ctrl.confirm_with_hello("alice")
    assert res["ok"] is False and res["reason"] == "hello_cancelled" and "cancelled" in res["error"]
