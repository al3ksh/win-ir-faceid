"""Outdated passwords, per-scan cancelling, profile backup and hung cameras."""

from __future__ import annotations

import asyncio
import threading
import time
import uuid
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import pytest

from engine import ir_camera, store as store_module
from engine.ipc_server import (
    ClientIdentity,
    IRFaceVerifier,
    NamedPipeServer,
    ScanCancels,
    handle_request,
)
from engine.lockout import BiometricLockout
from engine.service_client import ServiceProfileClient
from engine.store import ProfileStore, ServiceConfig, save_service_config

ALICE = ClientIdentity(sid="S-1-5-21-1", username="Alice", domain="PC")
EMB = [[0.1, 0.2, 0.3]]


@pytest.fixture
def store(tmp_path: Path) -> ProfileStore:
    s = ProfileStore(tmp_path / "profiles.enc", local_machine=False, use_tpm=False)
    s.upsert_embeddings("Alice", EMB)
    s.set_credentials("Alice", "old-pw")
    return s


class CountingVerifier:
    def __init__(self) -> None:
        self.calls = 0

    def verify(self, username: str = "", timeout_ms: int = 0, cancel_event: Any = None) -> dict[str, Any]:
        self.calls += 1
        return {"status": "matched", "username": username, "password": "old-pw"}


# ---- outdated password ---------------------------------------------------------------


def test_rejected_password_stops_scans_until_a_new_one_is_saved(store: ProfileStore) -> None:
    verifier = CountingVerifier()
    verify = {"cmd": "verify", "username": "ALICE"}
    assert handle_request({"cmd": "password_rejected", "username": "alice"}, store) == {"status": "ok"}

    assert handle_request(verify, store, verifier) == {"status": "failed", "reason": "password_rejected"}
    assert verifier.calls == 0
    # Survives a service restart.
    reopened = ProfileStore(store.path, local_machine=False, use_tpm=False)
    assert reopened.get_user("Alice").password_rejected is True

    profile = handle_request({"cmd": "profile_get"}, store, client=ALICE)["profile"]
    assert profile["password_rejected"] is True

    store.set_credentials("Alice", "new-pw")
    assert handle_request(verify, store, verifier)["status"] == "matched"


def test_rejected_password_is_skipped_by_scans_without_a_username(store: ProfileStore) -> None:
    store.upsert_embeddings("Bob", EMB)
    store.mark_password_rejected("Alice")
    assert [u.username for u in IRFaceVerifier(store)._get_candidates("")] == ["Bob"]


def test_password_rejected_command_is_validated(store: ProfileStore) -> None:
    cmd = {"cmd": "password_rejected", "username": "Alice"}
    assert handle_request(cmd, store, client=ALICE)["reason"] == "forbidden"
    assert store.get_user("Alice").password_rejected is False
    for bad in (None, "", "  ", 5):
        assert handle_request({**cmd, "username": bad}, store)["reason"] == "bad_request"
    assert handle_request({**cmd, "username": "Nobody"}, store)["reason"] == "not_found"
    store.upsert_embeddings("NoPw", EMB)
    assert handle_request({**cmd, "username": "NoPw"}, store)["reason"] == "not_found"


# ---- lockout status ------------------------------------------------------------------


def test_lockout_status_reports_only_the_callers_account(store: ProfileStore, tmp_path: Path) -> None:
    config = tmp_path / "cfg.json"
    save_service_config(ServiceConfig(max_failed_attempts=3), config)
    lockout = BiometricLockout(tmp_path / "lockout.json")
    lockout.record_failure("alice", 3)
    for _ in range(3):
        lockout.record_failure("Bob", 3)

    def ask(client: ClientIdentity | None) -> dict[str, Any]:
        return handle_request(
            {"cmd": "lockout_status"}, store, client=client, config_path=config, lockout=lockout
        )

    expected = {
        "status": "ok",
        "locked": False,
        "failed_attempts": 1,
        "max_failed_attempts": 3,
        "failed_scans": None,
    }
    assert ask(ALICE) == expected
    assert ask(ClientIdentity(sid="S-1-5-21-2", username="Bob", domain="PC"))["locked"] is True
    assert ask(None)["reason"] == "forbidden"

    save_service_config(ServiceConfig(max_failed_attempts=0), config)
    lockout.record_failure("Alice", 1)
    assert ask(ALICE) == {**expected, "failed_attempts": 0, "max_failed_attempts": 0}


# ---- cancelling one scan -------------------------------------------------------------


def test_scan_cancels_stop_only_the_named_scan() -> None:
    cancels = ScanCancels()
    a, b = cancels.begin("a"), cancels.begin("b")
    cancels.set_running(a)
    cancels.cancel("b")
    assert (a.is_set(), b.is_set()) == (False, True)
    cancels.cancel("")  # older tile without IDs: the scan using the camera
    assert a.is_set()

    cancels.cancel("late")  # overtook its verify request
    assert cancels.begin("late").is_set()
    assert not cancels.begin("late").is_set()

    c = cancels.begin("c")
    cancels.close()
    assert c.is_set() and cancels.begin("d").is_set()


def _send(server: NamedPipeServer, payload: dict[str, Any]) -> dict[str, Any]:
    """Raw client that returns failures too."""
    client = ServiceProfileClient(server.pipe_name, require_system_server=False)
    with patch("engine.service_client.ServiceRequestError", side_effect=lambda r: RuntimeError(r)):
        try:
            return client._request(payload)
        except RuntimeError as exc:
            return {"status": "failed", "reason": str(exc)}


def test_pipe_cancel_leaves_the_other_tiles_scan_alone(store: ProfileStore, tmp_path: Path) -> None:
    started = threading.Event()
    seen: list[str] = []

    class SlowVerifier:
        def verify(self, username: str = "", timeout_ms: int = 0, cancel_event: Any = None) -> dict[str, Any]:
            seen.append(username)
            started.set()
            reason = "cancelled" if cancel_event.wait(5) else "timeout"
            return {"status": "failed", "reason": reason}

    server = NamedPipeServer(
        rf"\\.\pipe\WinIRFaceID_test_{uuid.uuid4().hex}",
        store=store,
        verifier=SlowVerifier(),
        config_path=tmp_path / "cfg.json",
    )
    threading.Thread(target=server.serve_forever, daemon=True).start()
    results: dict[str, dict[str, Any]] = {}

    def scan(name: str) -> threading.Thread:
        def _run() -> None:
            results[name] = _send(server, {"cmd": "verify", "username": name, "scan_id": f"id-{name}"})

        thread = threading.Thread(target=_run, daemon=True)
        thread.start()
        return thread

    try:
        time.sleep(0.2)
        first = scan("first")
        assert started.wait(3)
        queued = scan("queued")
        time.sleep(0.2)
        assert _send(server, {"cmd": "cancel", "scan_id": "id-queued"}) == {"status": "ok"}
        time.sleep(0.2)
        assert first.is_alive() and "first" not in results

        assert _send(server, {"cmd": "cancel", "scan_id": "id-first"}) == {"status": "ok"}
        first.join(3)
        queued.join(3)
        cancelled = {"status": "failed", "reason": "cancelled"}
        assert results == {"first": cancelled, "queued": cancelled}
        assert seen == ["first"]  # the queued scan never turned the camera on
    finally:
        server.close()


# ---- profile backup ------------------------------------------------------------------


@pytest.mark.parametrize("damage", [b"", b"\x00" * 400, b"garbage"])
def test_damaged_store_is_read_and_repaired_from_its_backup(store: ProfileStore, damage: bytes) -> None:
    good = store.path.read_bytes()
    store.path.write_bytes(damage)
    assert store.get_user("Alice").password == "old-pw"

    store.sync_backup()
    assert store.path.read_bytes() == good


def test_damaged_store_without_backup_still_reports_the_error(store: ProfileStore) -> None:
    store.backup_path.unlink()
    store.path.write_bytes(b"garbage")
    with pytest.raises(OSError):
        store.list_users()
    store.sync_backup()  # must not raise: the service still has to start
    assert store.path.read_bytes() == b"garbage"


def test_backup_never_keeps_deleted_or_outdated_data(store: ProfileStore) -> None:
    store.delete_user("Alice")
    store.path.write_bytes(b"garbage")
    assert store.list_users() == []


def test_failed_backup_write_drops_the_old_backup(store: ProfileStore) -> None:
    real = store_module._atomic_write_bytes

    def flaky(path: Path, data: bytes) -> None:
        if path == store.backup_path:
            raise OSError("disk full")
        real(path, data)

    with patch.object(store_module, "_atomic_write_bytes", flaky):
        store.delete_user("Alice")
    assert not store.backup_path.exists()
    assert store.list_users() == []


def test_sync_backup_creates_missing_backup_and_ignores_missing_store(store: ProfileStore, tmp_path: Path) -> None:
    store.backup_path.unlink()
    store.sync_backup()
    assert store.backup_path.read_bytes() == store.path.read_bytes()

    empty = ProfileStore(tmp_path / "none.enc", local_machine=False, use_tpm=False)
    empty.sync_backup()
    assert not empty.path.exists() and not empty.backup_path.exists()


def test_deleted_store_file_is_not_brought_back(store: ProfileStore) -> None:
    store.path.unlink()
    store.sync_backup()
    assert store.list_users() == []


# ---- hung camera ---------------------------------------------------------------------


def test_camera_call_times_out_and_the_loop_stays_usable() -> None:
    with pytest.raises(ir_camera.CameraHungError):
        ir_camera._run_coro_sync(asyncio.sleep(30), timeout=0.1)
    loop = ir_camera._get_winrt_loop()
    assert ir_camera._run_coro_sync(asyncio.sleep(0, "ok")) == "ok"
    assert ir_camera._get_winrt_loop() is loop


def test_blocked_camera_thread_is_replaced() -> None:
    release = threading.Event()

    async def _block() -> None:
        release.wait(10)

    stuck = ir_camera._get_winrt_loop()
    try:
        with pytest.raises(ir_camera.CameraHungError):
            ir_camera._run_coro_sync(_block(), timeout=0.1)
        assert ir_camera._get_winrt_loop() is not stuck
        assert ir_camera._run_coro_sync(asyncio.sleep(0, "ok")) == "ok"
    finally:
        release.set()
        stuck.call_soon_threadsafe(stuck.stop)


def test_verifier_reports_a_hung_camera_search(store: ProfileStore) -> None:
    hangs: list[bool] = []

    def discover() -> list[Any]:
        raise ir_camera.CameraHungError("no answer")

    verifier = IRFaceVerifier(
        store,
        recognizer=SimpleNamespace(),
        camera_discoverer=discover,
        on_camera_hang=lambda: hangs.append(True),
    )
    assert verifier.verify("Alice") == {"status": "failed", "reason": "camera_error"}
    assert hangs == [True]


@pytest.mark.parametrize("released_late, expected", [(True, 0), (False, 1)])
def test_camera_held_after_a_scan_counts_as_hung_only_after_the_grace_period(
    store: ProfileStore, released_late: bool, expected: int
) -> None:
    hung = threading.Event()
    checked = threading.Event()

    class Worker:
        error = None

        def __init__(self, **_kw: Any) -> None: ...
        def start(self) -> None: ...
        def stop(self) -> None: ...
        def get_ir_pair(self) -> None: ...

        def wait_stopped(self, timeout: float) -> bool:
            if timeout == 0:
                return False
            checked.set()
            return released_late

    camera = SimpleNamespace(is_ir=True, is_virtual=False, group=None, source_id="s")
    verifier = IRFaceVerifier(
        store,
        recognizer=SimpleNamespace(),
        camera_discoverer=lambda: [camera],
        worker_factory=Worker,
        on_camera_hang=hung.set,
    )
    assert verifier.verify("Alice", timeout_ms=30)["reason"] == "timeout"
    assert checked.wait(2)
    assert hung.wait(0.3) is bool(expected)


# ---- stuck pipe clients --------------------------------------------------------------


def test_silent_and_unread_clients_are_disconnected(store: ProfileStore) -> None:
    import pywintypes
    import win32file
    import win32pipe

    pipe = rf"\\.\pipe\WinIRFaceID_test_{uuid.uuid4().hex}"

    def connect() -> Any:
        win32pipe.WaitNamedPipe(pipe, 2000)
        return win32file.CreateFile(
            pipe,
            win32file.GENERIC_READ | win32file.GENERIC_WRITE,
            0,
            None,
            win32file.OPEN_EXISTING,
            0,
            None,
        )

    with patch("engine.ipc_server.CLIENT_IO_TIMEOUT_S", 0.3):
        server = NamedPipeServer(pipe, store=store, verifier=CountingVerifier())
        accept = threading.Thread(target=server.serve_forever, daemon=True)
        accept.start()
        try:
            time.sleep(0.2)
            silent = connect()
            time.sleep(0.05)
            unread = connect()
            win32file.WriteFile(unread, b'{"cmd": "ping"}\n')
            time.sleep(1.0)
            for handle in (silent, unread):
                with pytest.raises(pywintypes.error):
                    win32file.WriteFile(handle, b"x")
                win32file.CloseHandle(handle)

            # A client that is slow to read, but within the limit, still gets its reply.
            slow = connect()
            win32file.WriteFile(slow, b'{"cmd": "ping"}\n')
            time.sleep(0.15)
            assert b'"ok"' in win32file.ReadFile(slow, 4096)[1]
            win32file.CloseHandle(slow)
        finally:
            server.close()
            accept.join(2)
