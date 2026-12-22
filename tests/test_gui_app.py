"""Unit tests for the WinIRFaceID WebView2 desktop icon, HTTP assets, and Win32 icon helpers."""

from __future__ import annotations

import hashlib
import io
import json
import sys
import time
import urllib.error
import urllib.request
import zipfile
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import numpy as np
import pytest
from PIL import Image

_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from engine import REPO_URL, __version__  # noqa: E402
from engine.gui_app import (  # noqa: E402
    _ENROLL_TARGET,
    _MAX_EMBEDDINGS_PER_USER,
    WinIRFaceIDController,
    _JsApiBridge,
    _destroy_hicon,
    _get_window_hwnd,
    _load_hicon,
    _resolve_window_icon_path,
    _select_preferred_rgb_camera,
    check_github_latest_release,
    classify_error,
    compose_rgb_ir_split_frame,
    estimate_head_pose,
    evaluate_enroll_pose,
    evaluate_enroll_position,
    get_disk_encryption_status,
    is_newer_version,
    parse_semver,
)
from engine.recognizer import FaceDetection  # noqa: E402
from engine.store import ProfileStore, ServiceConfig, save_service_config  # noqa: E402
from engine.ui.generate_app_icon import ICON_SIZES, generate_app_icon  # noqa: E402
from engine.updater import (  # noqa: E402
    VerifiedUpdatePackage,
    download_and_verify_update,
    fetch_latest_release,
    is_allowed_release_url,
    launch_elevated_update,
    parse_sha256sums,
    safe_extract_zip,
)


def test_app_ico_exists_and_contains_multiresolution_sizes(tmp_path: Path) -> None:
    ico_path = _REPO_ROOT / "engine" / "ui" / "app.ico"
    assert ico_path.is_file()

    with Image.open(ico_path) as img:
        assert img.format == "ICO"
        sizes = set(img.info.get("sizes", set()))
        for required in (16, 24, 32, 48, 64, 128, 256):
            assert (required, required) in sizes

    # Verify generator produces a valid multi-size ICO into a fresh path as well
    out_ico = generate_app_icon(tmp_path / "generated.ico")
    assert out_ico.is_file()
    with Image.open(out_ico) as gen_img:
        assert gen_img.format == "ICO"
        assert set(gen_img.info.get("sizes", set())) == {(s, s) for s in ICON_SIZES}


def test_local_http_server_serves_app_ico_and_favicon(tmp_path: Path) -> None:
    cfg_path = tmp_path / "service_config.json"
    save_service_config(ServiceConfig(), cfg_path)
    store = ProfileStore(tmp_path / "profiles.enc")

    ctrl = WinIRFaceIDController(
        store=store,
        config_path=cfg_path,
        models_dir=tmp_path / "models",
        camera_discoverer=lambda: [],
        service_status_provider=lambda: "not_installed",
    )
    try:
        base = ctrl.ui_url.rstrip("/")
        expected_bytes = (_REPO_ROOT / "engine" / "ui" / "app.ico").read_bytes()

        for route in ("/app.ico", "/favicon.ico"):
            with urllib.request.urlopen(f"{base}{route}", timeout=3.0) as resp:
                assert resp.status == 200
                ctype = resp.headers.get("Content-Type", "")
                assert ctype.split(";")[0].strip().lower() == "image/x-icon"
                assert resp.read() == expected_bytes

        with urllib.request.urlopen(f"{base}/index.html", timeout=3.0) as resp:
            assert resp.status == 200
            html = resp.read().decode("utf-8")
            assert 'href="/app.ico"' in html
    finally:
        ctrl.shutdown()


def test_resolve_and_load_hicon_on_windows() -> None:
    resolved = _resolve_window_icon_path()
    assert resolved is not None
    assert Path(resolved).resolve() == (_REPO_ROOT / "engine" / "ui" / "app.ico").resolve()

    if sys.platform != "win32":
        pytest.skip("Win32 LoadImageW / DestroyIcon only run on Windows")

    for size in (16, 32):
        hicon = _load_hicon(resolved, size, size)
        assert hicon is not None and hicon > 0
        assert _destroy_hicon(hicon) is True


def test_get_window_hwnd_extracts_int64_and_handles_missing() -> None:
    class _HandleObj:
        def ToInt64(self) -> int:  # noqa: N802
            return 0x123456789ABC

    win = SimpleNamespace(native=SimpleNamespace(Handle=_HandleObj()))
    assert _get_window_hwnd(win) == 0x123456789ABC
    assert _get_window_hwnd(SimpleNamespace(native=None)) == 0
    assert _get_window_hwnd(None) == 0


@dataclass
class _DummyPair:
    bright_bgr: np.ndarray
    dark_bgr: np.ndarray
    diff_bgr: np.ndarray
    bright_mean: float
    dark_mean: float
    illuminator_active: bool
    timestamp: float


def _make_active_ir_pair(timestamp: float) -> _DummyPair:
    h_img, w_img = 360, 640
    x, y, w, h = 220, 90, 160, 180
    bright = np.full((h_img, w_img, 3), 5, dtype=np.uint8)
    yy, xx = np.mgrid[0:h, 0:w].astype(np.float32)
    nx = (xx - (w - 1) / 2.0) / max(w / 2.0, 1.0)
    ny = (yy - (h - 1) / 2.0) / max(h / 2.0, 1.0)
    r2 = np.clip(0.5 * (nx * nx + ny * ny), 0.0, 1.0)
    shading = 1.0 - 0.70 * r2
    face_b = np.clip(25.0 + (200.0 - 25.0) * shading, 0, 255).astype(np.uint8)
    bright[y : y + h, x : x + w] = face_b[:, :, None]

    dark = np.full((h_img, w_img, 3), 5, dtype=np.uint8)
    dark[y : y + h, x : x + w] = 25
    diff = np.clip(bright.astype(np.int16) - dark.astype(np.int16), 0, 255).astype(np.uint8)
    return _DummyPair(
        bright_bgr=bright,
        dark_bgr=dark,
        diff_bgr=diff,
        bright_mean=float(np.mean(bright)),
        dark_mean=float(np.mean(dark)),
        illuminator_active=True,
        timestamp=timestamp,
    )


def _make_det_with_pose(yaw_offset: float = 0.0, pitch_offset: float = 0.0) -> FaceDetection:
    bbox = (220, 90, 160, 180)
    landmarks = np.array(
        [
            (270.0, 150.0),
            (330.0, 150.0),
            (300.0 + yaw_offset * 60.0, 185.0 + pitch_offset * 75.0),
            (275.0, 225.0),
            (325.0, 225.0),
        ],
        dtype=np.float32,
    )
    raw = np.zeros(15, dtype=np.float32)
    raw[0:4] = bbox
    raw[4:14] = landmarks.reshape(-1)
    raw[14] = 0.95
    return FaceDetection(bbox=bbox, score=0.95, landmarks=landmarks, raw_row=raw)


def _make_det() -> FaceDetection:
    return _make_det_with_pose(0.0, 0.0)


def test_start_enroll_append_adds_appearance_and_enforces_cap(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("engine.gui_app._ENROLL_MIN_INTERVAL", 0.0)

    store = ProfileStore(tmp_path / "profiles.enc")
    initial_vecs = []
    for i in range(8):
        vec = np.zeros(128, dtype=np.float32)
        vec[i] = 1.0
        initial_vecs.append(vec)
    store.upsert_embeddings("Alice", initial_vecs, domain=".")

    cfg_path = tmp_path / "service_config.json"
    save_service_config(ServiceConfig(), cfg_path)

    models_dir = tmp_path / "models"
    models_dir.mkdir()
    (models_dir / "face_detection_yunet_2023mar.onnx").write_bytes(b"y" * 2048)
    (models_dir / "face_recognition_sface_2021dec.onnx").write_bytes(b"s" * 2048)

    cam_ir = MagicMock(group="g1", source_id="s1", label="IR Cam", is_ir=True, is_virtual=False)
    created_workers: list[MagicMock] = []
    ts_counter = [10.0]

    def _make_worker(**_kw: object) -> MagicMock:
        w = MagicMock()
        w.error = None

        def _next_pair() -> _DummyPair:
            ts_counter[0] += 1.0
            return _make_active_ir_pair(ts_counter[0])

        w.get_ir_pair.side_effect = _next_pair
        w.get_frame.return_value = _make_active_ir_pair(0.0).diff_bgr
        created_workers.append(w)
        return w

    new_vec = np.zeros(128, dtype=np.float32)
    new_vec[64] = 1.0
    mock_rec = MagicMock()
    mock_rec.detect_largest.return_value = _make_det()
    mock_rec.extract_embedding.return_value = new_vec

    ctrl = WinIRFaceIDController(
        store=store,
        config_path=cfg_path,
        models_dir=models_dir,
        camera_discoverer=lambda: [cam_ir],
        worker_factory=_make_worker,
        recognizer_factory=lambda: mock_rec,
        service_status_provider=lambda: "not_installed",
        auto_start_server=False,
    )
    bridge = _JsApiBridge(ctrl)

    try:
        res = bridge.start_enroll("Alice", True)
        assert res["ok"] is True
        assert res["state"]["enroll"]["append"] is True
        assert len(created_workers) == 1

        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            st = ctrl.get_state()
            if st["mode"] == "standby" and st["enroll"]["completed_user"] == "Alice":
                break
            time.sleep(0.02)

        final_st = ctrl.get_state()
        assert final_st["mode"] == "standby"
        assert final_st["camera_active"] is False
        assert final_st["enroll"]["completed_user"] == "Alice"
        assert final_st["enroll"]["completed_append"] is True

        prof = store.get_user("Alice")
        assert prof is not None
        assert len(prof.embeddings) == 8 + _ENROLL_TARGET
        assert prof.embeddings[0][0] == pytest.approx(1.0)
        assert prof.embeddings[8][64] == pytest.approx(1.0)

        # Fill up to _MAX_EMBEDDINGS_PER_USER and verify append=True blocks without starting camera
        extra_needed = _MAX_EMBEDDINGS_PER_USER - len(prof.embeddings)
        store.upsert_embeddings("Alice", [new_vec] * extra_needed, append=True)
        prof_full = store.get_user("Alice")
        assert prof_full is not None
        assert len(prof_full.embeddings) == _MAX_EMBEDDINGS_PER_USER

        worker_count_before = len(created_workers)
        cap_res = bridge.start_enroll("Alice", True)
        assert cap_res["ok"] is False
        assert f"Maximum appearances reached ({_MAX_EMBEDDINGS_PER_USER} samples)" in cap_res["error"]
        assert len(created_workers) == worker_count_before
        assert ctrl.get_state()["mode"] == "standby"
    finally:
        ctrl.shutdown()


def test_classify_error_mappings() -> None:
    assert classify_error(None) is None
    assert classify_error("") is None
    assert classify_error("   ") is None

    samples = [
        ("No IR camera detected.", "no_ir_camera", "No infrared camera detected"),
        ("No camera detected on this system.", "no_ir_camera", "No infrared camera detected"),
        ("Active IR camera is required for enrollment.", "no_ir_camera", "No infrared camera detected"),
        ("WinRT HRESULT 0x80070005: Access is denied.", "camera_privacy_denied", "Camera access blocked by Windows"),
        ("Camera privacy setting disabled", "camera_privacy_denied", "Camera access blocked by Windows"),
        ("Failed to open stream (0xC00D3704)", "camera_in_use", "IR camera is in use"),
        ("Sensor is already open in exclusive mode", "camera_in_use", "IR camera is in use"),
        ("IOCTL_KS_PROPERTY failed for FACEAUTH illuminator", "illuminator_error", "IR illuminator did not respond"),
        ("Face models are not downloaded yet.", "models_error", "Face recognition models unavailable"),
        ("Failed loading ONNX weights", "models_error", "Face recognition models unavailable"),
        ("Unexpected USB disconnect timeout", "sensor_error", "IR sensor error"),
    ]

    for raw, expected_code, expected_title in samples:
        info = classify_error(raw)
        assert info is not None
        assert info["code"] == expected_code
        assert info["title"] == expected_title
        assert isinstance(info["causes"], list) and len(info["causes"]) >= 2
        assert info["detail"] == raw


def test_rescan_cameras_updates_has_ir_and_clears_error(tmp_path: Path) -> None:
    cfg_path = tmp_path / "service_config.json"
    save_service_config(ServiceConfig(), cfg_path)
    store = ProfileStore(tmp_path / "profiles.enc")

    cam_rgb = MagicMock(group="g0", source_id="s0", label="RGB Cam", is_ir=False, is_virtual=False)
    cam_ir = MagicMock(group="g1", source_id="s1", label="IR Cam", is_ir=True, is_virtual=False)
    discovered = [[cam_rgb]]

    ctrl = WinIRFaceIDController(
        store=store,
        config_path=cfg_path,
        models_dir=tmp_path / "models",
        camera_discoverer=lambda: list(discovered[0]),
        service_status_provider=lambda: "not_installed",
        auto_start_server=False,
    )
    bridge = _JsApiBridge(ctrl)

    try:
        boot0 = bridge.get_bootstrap()
        assert boot0["has_ir_camera"] is False
        assert len(boot0["cameras"]) == 1

        # Trigger an IR-required failure via preview/enroll without models/IR
        fail_res = bridge.toggle_live_test()
        assert fail_res["ok"] is False
        assert fail_res["error_info"]["code"] == "models_error"
        assert ctrl.get_state()["error_info"]["code"] == "models_error"

        # Clear error returns cleanly to standby
        cleared = bridge.clear_error()
        assert cleared["ok"] is True
        assert cleared["state"]["error"] is None
        assert cleared["state"]["error_info"] is None

        # Simulate user enabling / plugging in IR sensor and rescanning
        fail_again = bridge.toggle_live_test()
        assert fail_again["ok"] is False
        assert ctrl.get_state()["error_info"] is not None

        discovered[0] = [cam_rgb, cam_ir]
        rescan = bridge.rescan_cameras()
        assert rescan["ok"] is True
        assert rescan["has_ir_camera"] is True
        assert rescan["selected_camera"] == 1
        assert [c["label"] for c in rescan["cameras"]] == ["RGB Cam", "IR Cam"]
        assert rescan["state"]["error"] is None
        assert rescan["state"]["error_info"] is None
        assert bridge.get_bootstrap()["has_ir_camera"] is True
    finally:
        ctrl.shutdown()


def test_worker_error_in_processing_loop_stops_camera_with_error_info(tmp_path: Path) -> None:
    cfg_path = tmp_path / "service_config.json"
    save_service_config(ServiceConfig(), cfg_path)
    store = ProfileStore(tmp_path / "profiles.enc")
    cam_ir = MagicMock(group="g1", source_id="s1", label="IR Cam", is_ir=True, is_virtual=False)

    created_workers: list[MagicMock] = []

    def _make_worker(**_kw: object) -> MagicMock:
        w = MagicMock()
        w.error = "WinRT error 0xC00D3704: camera in use by another app"
        w.get_ir_pair.return_value = None
        w.get_frame.return_value = None
        created_workers.append(w)
        return w

    ctrl = WinIRFaceIDController(
        store=store,
        config_path=cfg_path,
        models_dir=tmp_path / "models",
        camera_discoverer=lambda: [cam_ir],
        worker_factory=_make_worker,
        service_status_provider=lambda: "not_installed",
        auto_start_server=False,
    )
    bridge = _JsApiBridge(ctrl)

    try:
        res = bridge.toggle_preview()
        assert res["ok"] is True
        assert len(created_workers) == 1

        deadline = time.monotonic() + 3.0
        st = ctrl.get_state()
        while time.monotonic() < deadline:
            st = ctrl.get_state()
            if st["mode"] == "standby" and st["error_info"] is not None:
                break
            time.sleep(0.02)

        assert st["mode"] == "standby"
        assert st["camera_active"] is False
        assert st["error"] == "WinRT error 0xC00D3704: camera in use by another app"
        assert st["error_info"] is not None
        assert st["error_info"]["code"] == "camera_in_use"
        assert st["error_info"]["title"] == "IR camera is in use"
        created_workers[0].stop.assert_called_once()
    finally:
        ctrl.shutdown()


def test_parse_semver_and_is_newer_version() -> None:
    assert parse_semver("0.1.0") == (0, 1, 0)
    assert parse_semver("v0.2.0") == (0, 2, 0)
    assert parse_semver("V1.2.3+build42") == (1, 2, 3)
    assert parse_semver("v1.0.0-rc1") == (1, 0, 0)
    assert parse_semver("  0.9.10-beta.2+sha  ") == (0, 9, 10)

    for invalid in ("", "   ", "abc", "1.2", "1.2.3.4", "v1.2.x", "vv0.1.0", None):
        assert parse_semver(invalid) is None  # type: ignore[arg-type]

    assert is_newer_version("v0.2.0", "0.1.0") is True
    assert is_newer_version("0.1.1", "0.1.0") is True
    assert is_newer_version("v1.0.0-rc1", "0.9.0") is True
    assert is_newer_version("0.1.0", "0.1.0") is False
    assert is_newer_version("v0.1.0", "0.2.0") is False
    assert is_newer_version("invalid", "0.1.0") is False
    assert is_newer_version("0.2.0", "invalid") is False


def test_open_external_url_allows_repo_and_rejects_arbitrary_urls(tmp_path: Path) -> None:
    cfg_path = tmp_path / "service_config.json"
    save_service_config(ServiceConfig(), cfg_path)
    store = ProfileStore(tmp_path / "profiles.enc")
    opened_urls: list[str] = []

    ctrl = WinIRFaceIDController(
        store=store,
        config_path=cfg_path,
        models_dir=tmp_path / "models",
        camera_discoverer=lambda: [],
        service_status_provider=lambda: "not_installed",
        url_opener=opened_urls.append,
        auto_start_server=False,
    )
    bridge = _JsApiBridge(ctrl)
    try:
        res_default = bridge.open_external_url()
        assert res_default["ok"] is True
        assert res_default["url"] == REPO_URL

        res_repo = bridge.open_external_url(REPO_URL)
        assert res_repo["ok"] is True
        assert res_repo["url"] == REPO_URL

        release_url = f"{REPO_URL}/releases/tag/v0.2.0"
        res_rel = bridge.open_external_url(release_url)
        assert res_rel["ok"] is True
        assert res_rel["url"] == release_url

        assert opened_urls == [REPO_URL, REPO_URL, release_url]

        for bad_url in (
            "https://evil.example",
            "https://github.com/al3ksh/win-ir-faceid-evil",
            "http://github.com/al3ksh/win-ir-faceid",
            "javascript:alert(1)",
        ):
            bad_res = bridge.open_external_url(bad_url)
            assert bad_res == {"ok": False, "error": "URL not allowed."}

        assert len(opened_urls) == 3
    finally:
        ctrl.shutdown()


def test_bootstrap_version_and_injected_check_for_updates(tmp_path: Path) -> None:
    cfg_path = tmp_path / "service_config.json"
    save_service_config(ServiceConfig(), cfg_path)
    store = ProfileStore(tmp_path / "profiles.enc")

    mock_payload = {
        "ok": True,
        "current_version": __version__,
        "latest_version": "0.2.0",
        "update_available": True,
        "release_url": f"{REPO_URL}/releases/tag/v0.2.0",
        "error": None,
    }
    checker = MagicMock(return_value=mock_payload)

    ctrl = WinIRFaceIDController(
        store=store,
        config_path=cfg_path,
        models_dir=tmp_path / "models",
        camera_discoverer=lambda: [],
        service_status_provider=lambda: "not_installed",
        update_checker=checker,
        auto_start_server=False,
    )
    bridge = _JsApiBridge(ctrl)
    try:
        boot = bridge.get_bootstrap()
        assert boot["version"] == __version__
        assert boot["repo_url"] == REPO_URL
        checker.assert_not_called()

        res = bridge.check_for_updates()
        assert res == mock_payload
        checker.assert_called_once()
    finally:
        ctrl.shutdown()


def test_check_github_latest_release_handles_200_404_and_network_errors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _FakeResp:
        def __init__(self, status: int, body: dict[str, object]) -> None:
            self.status = status
            self._raw = json.dumps(body).encode("utf-8")

        def read(self) -> bytes:
            return self._raw

        def __enter__(self) -> _FakeResp:
            return self

        def __exit__(self, *_args: object) -> None:
            return None

    # HTTP 200 with newer release and valid html_url
    monkeypatch.setattr(
        "engine.gui_app.urllib.request.urlopen",
        lambda req, timeout=4.0: _FakeResp(
            200,
            {
                "tag_name": "v0.2.0",
                "html_url": f"{REPO_URL}/releases/tag/v0.2.0",
            },
        ),
    )
    ok_res = check_github_latest_release(current_version="0.1.0")
    assert ok_res["ok"] is True
    assert ok_res["current_version"] == "0.1.0"
    assert ok_res["latest_version"] == "0.2.0"
    assert ok_res["update_available"] is True
    assert ok_res["release_url"] == f"{REPO_URL}/releases/tag/v0.2.0"
    assert ok_res["no_releases"] is False
    assert ok_res["error"] is None

    # HTTP 200 with untrusted html_url falls back to REPO_URL/releases
    monkeypatch.setattr(
        "engine.gui_app.urllib.request.urlopen",
        lambda req, timeout=4.0: _FakeResp(
            200,
            {
                "tag_name": "v0.1.0",
                "html_url": "https://evil.example/phish",
            },
        ),
    )
    same_res = check_github_latest_release(current_version="0.1.0")
    assert same_res["ok"] is True
    assert same_res["update_available"] is False
    assert same_res["release_url"] == f"{REPO_URL}/releases"

    # HTTP 404 returns no_releases
    def _raise_404(req: object, timeout: float = 4.0) -> object:
        raise urllib.error.HTTPError(str(req), 404, "Not Found", {}, io.BytesIO(b""))

    monkeypatch.setattr("engine.gui_app.urllib.request.urlopen", _raise_404)
    not_found = check_github_latest_release(current_version="0.1.0")
    assert not_found["ok"] is True
    assert not_found["current_version"] == "0.1.0"
    assert not_found["latest_version"] == "0.1.0"
    assert not_found["update_available"] is False
    assert not_found["release_url"] == f"{REPO_URL}/releases"
    assert not_found["no_releases"] is True
    assert not_found["error"] is None

    # Network error returns clean failure payload
    def _raise_net(req: object, timeout: float = 4.0) -> object:
        raise urllib.error.URLError("offline")

    monkeypatch.setattr("engine.gui_app.urllib.request.urlopen", _raise_net)
    err_res = check_github_latest_release(current_version="0.1.0")
    assert err_res["ok"] is False
    assert err_res["current_version"] == "0.1.0"
    assert err_res["latest_version"] == ""
    assert err_res["update_available"] is False
    assert err_res["release_url"] == f"{REPO_URL}/releases"
    assert err_res["error"] == "Unable to reach GitHub."


def test_get_disk_encryption_status_mappings_and_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = {"init": 0, "uninit": 0}
    prop_value: list[object] = [None]
    raise_on_dispatch = [False]
    namespace_none = [False]

    class _FakeSelf:
        def ExtendedProperty(self, name: str) -> object:  # noqa: N802
            assert name == "System.Volume.BitLockerProtection"
            return prop_value[0]

    class _FakeNamespace:
        Self = _FakeSelf()

    class _FakeShell:
        def NameSpace(self, drive: str) -> object:  # noqa: N802
            assert drive == "C:\\"
            if namespace_none[0]:
                return None
            return _FakeNamespace()

    fake_pythoncom = SimpleNamespace(
        CoInitialize=lambda: calls.__setitem__("init", calls["init"] + 1),
        CoUninitialize=lambda: calls.__setitem__("uninit", calls["uninit"] + 1),
    )

    def _fake_dispatch(prog_id: str) -> object:
        assert prog_id == "Shell.Application"
        if raise_on_dispatch[0]:
            raise RuntimeError("COM failure")
        return _FakeShell()

    fake_win32com_client = SimpleNamespace(Dispatch=_fake_dispatch)
    fake_win32com = SimpleNamespace(client=fake_win32com_client)
    monkeypatch.setitem(sys.modules, "pythoncom", fake_pythoncom)
    monkeypatch.setitem(sys.modules, "win32com", fake_win32com)
    monkeypatch.setitem(sys.modules, "win32com.client", fake_win32com_client)

    for code in (1, 3, 6):
        prop_value[0] = code
        assert get_disk_encryption_status() == {
            "status": "encrypted",
            "code": code,
            "detail": "protected",
        }

    for code in (2, 4):
        prop_value[0] = code
        assert get_disk_encryption_status() == {
            "status": "unencrypted",
            "code": code,
            "detail": "off",
        }

    prop_value[0] = 5
    assert get_disk_encryption_status() == {
        "status": "unencrypted",
        "code": 5,
        "detail": "suspended",
    }

    for code in (7, 8):
        prop_value[0] = code
        assert get_disk_encryption_status() == {
            "status": "unencrypted",
            "code": code,
            "detail": "waiting_activation",
        }

    for bad_val in (None, 0, 99, True, "bad", 1.5):
        prop_value[0] = bad_val
        assert get_disk_encryption_status() == {
            "status": "unknown",
            "code": None,
            "detail": "unknown",
        }

    namespace_none[0] = True
    assert get_disk_encryption_status() == {
        "status": "unknown",
        "code": None,
        "detail": "unknown",
    }
    namespace_none[0] = False

    raise_on_dispatch[0] = True
    assert get_disk_encryption_status() == {
        "status": "unknown",
        "code": None,
        "detail": "unknown",
    }
    assert calls["init"] == calls["uninit"] and calls["init"] > 0


def test_bootstrap_disk_encryption_and_open_settings(tmp_path: Path) -> None:
    cfg_path = tmp_path / "service_config.json"
    save_service_config(ServiceConfig(), cfg_path)
    store = ProfileStore(tmp_path / "profiles.enc")
    opened_uris: list[str] = []

    fake_status = {"status": "unencrypted", "code": 2, "detail": "off"}
    ctrl = WinIRFaceIDController(
        store=store,
        config_path=cfg_path,
        models_dir=tmp_path / "models",
        camera_discoverer=lambda: [],
        service_status_provider=lambda: "not_installed",
        disk_encryption_provider=lambda: fake_status,
        settings_opener=opened_uris.append,
        auto_start_server=False,
    )
    bridge = _JsApiBridge(ctrl)
    try:
        boot = bridge.get_bootstrap()
        assert boot["disk_encryption"] == fake_status

        res = bridge.open_disk_encryption_settings()
        assert res == {"ok": True, "uri": "ms-settings:deviceencryption", "error": None}
        assert opened_uris == ["ms-settings:deviceencryption"]
    finally:
        ctrl.shutdown()


def test_enroll_state_exposes_just_captured_pause_beat(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("engine.gui_app._ENROLL_MIN_INTERVAL", 0.06)
    monkeypatch.setattr("engine.gui_app._ENROLL_CAPTURE_PAUSE", 0.18)

    store = ProfileStore(tmp_path / "profiles.enc")
    cfg_path = tmp_path / "service_config.json"
    save_service_config(ServiceConfig(), cfg_path)

    models_dir = tmp_path / "models"
    models_dir.mkdir()
    (models_dir / "face_detection_yunet_2023mar.onnx").write_bytes(b"y" * 2048)
    (models_dir / "face_recognition_sface_2021dec.onnx").write_bytes(b"s" * 2048)

    cam_ir = MagicMock(group="g1", source_id="s1", label="IR Cam", is_ir=True, is_virtual=False)
    ts_counter = [1.0]

    def _make_worker(**_kw: object) -> MagicMock:
        w = MagicMock()
        w.error = None

        def _next_pair() -> _DummyPair:
            ts_counter[0] += 1.0
            return _make_active_ir_pair(ts_counter[0])

        w.get_ir_pair.side_effect = _next_pair
        w.get_frame.return_value = _make_active_ir_pair(0.0).diff_bgr
        return w

    pose_dets = [
        _make_det_with_pose(0.0, 0.0),   # center
        _make_det_with_pose(0.18, 0.0),  # left
        _make_det_with_pose(-0.18, 0.0), # right
        _make_det_with_pose(0.0, 0.0),   # relax
        _make_det_with_pose(0.0, -0.12), # up
        _make_det_with_pose(0.0, 0.12),  # down
        _make_det_with_pose(0.0, 0.0),   # center
    ]
    ctrl_ref: list[WinIRFaceIDController | None] = [None]
    vec = np.zeros(128, dtype=np.float32)
    vec[0] = 1.0
    mock_rec = MagicMock()
    mock_rec.detect_largest.side_effect = lambda _img: pose_dets[
        min(len(ctrl_ref[0]._enroll_embeddings) if ctrl_ref[0] is not None else 0, len(pose_dets) - 1)
    ]
    mock_rec.extract_embedding.return_value = vec

    ctrl = WinIRFaceIDController(
        store=store,
        config_path=cfg_path,
        models_dir=models_dir,
        camera_discoverer=lambda: [cam_ir],
        worker_factory=_make_worker,
        recognizer_factory=lambda: mock_rec,
        service_status_provider=lambda: "not_installed",
        disk_encryption_provider=lambda: {"status": "encrypted", "code": 1, "detail": "protected"},
        auto_start_server=False,
    )
    ctrl_ref[0] = ctrl
    bridge = _JsApiBridge(ctrl)
    try:
        assert ctrl.get_state()["enroll"]["just_captured"] is False
        res = bridge.start_enroll("Bob", False)
        assert res["ok"] is True
        assert res["state"]["enroll"]["just_captured"] is False

        saw_just_captured = False
        saw_post_pause_resume = False
        deadline = time.monotonic() + 6.0
        while time.monotonic() < deadline:
            st = ctrl.get_state()
            enr = st["enroll"]
            if st["mode"] == "enroll":
                if enr.get("just_captured") is True and enr["count"] >= 1:
                    saw_just_captured = True
                elif saw_just_captured and enr.get("just_captured") is False:
                    saw_post_pause_resume = True
            if st["mode"] == "standby" and enr["completed_user"] == "Bob":
                break
            time.sleep(0.015)

        final_st = ctrl.get_state()
        assert final_st["mode"] == "standby"
        assert final_st["enroll"]["completed_user"] == "Bob"
        assert final_st["enroll"]["just_captured"] is False
        assert saw_just_captured is True
        assert saw_post_pause_resume is True
    finally:
        ctrl.shutdown()


def test_parse_sha256sums_and_is_allowed_release_url() -> None:
    h1 = "A" * 64
    h2 = "0123456789abcdef" * 4
    manifest = (
        f"# comment\n"
        f"{h1}  WinIRFaceID-Update-v0.3.0-win64.zip\n"
        f"{h2} *./SHA256SUMS.txt\n"
        f"not-a-hash  broken.zip\n\n"
    )
    parsed = parse_sha256sums(manifest)
    assert parsed == {
        "WinIRFaceID-Update-v0.3.0-win64.zip": "a" * 64,
        "SHA256SUMS.txt": h2,
    }

    assert is_allowed_release_url(f"{REPO_URL}/releases/download/v0.3.0/WinIRFaceID-Update-v0.3.0-win64.zip") is True
    assert is_allowed_release_url("https://objects.githubusercontent.com/github-production-release-asset/foo") is True
    assert is_allowed_release_url("https://release-assets.githubusercontent.com/github-production-release-asset/bar") is True

    for bad in (
        "",
        "http://github.com/al3ksh/win-ir-faceid/releases",
        "https://github.com/al3ksh/win-ir-faceid-evil/releases",
        "https://github.com/other/repo/releases",
        "https://user@github.com/al3ksh/win-ir-faceid/releases",
        "https://github.com:8443/al3ksh/win-ir-faceid/releases",
        "https://evil.example/objects.githubusercontent.com/a.zip",
        "javascript:alert(1)",
    ):
        assert is_allowed_release_url(bad) is False


def test_safe_extract_zip_valid_and_rejects_traversal_and_symlinks(tmp_path: Path) -> None:
    good_zip = tmp_path / "good.zip"
    with zipfile.ZipFile(good_zip, "w") as zf:
        zf.writestr("engine/__init__.py", "__version__ = '0.3.0'\n")
        zf.writestr("scripts/apply_update.ps1", "Write-Host 'ok'\n")

    dest_good = tmp_path / "out_good"
    safe_extract_zip(good_zip, dest_good)
    assert (dest_good / "engine" / "__init__.py").is_file()
    assert (dest_good / "scripts" / "apply_update.ps1").is_file()

    for bad_name in ("../evil.txt", "..\\evil.txt", "/abs/evil.txt", "C:\\evil.txt", "sub/../../evil.txt"):
        bad_zip = tmp_path / "bad.zip"
        with zipfile.ZipFile(bad_zip, "w") as zf:
            zf.writestr(bad_name, "pwned")
        with pytest.raises(ValueError):
            safe_extract_zip(bad_zip, tmp_path / "out_bad")
        assert not (tmp_path / "evil.txt").exists()

    symlink_zip = tmp_path / "symlink.zip"
    with zipfile.ZipFile(symlink_zip, "w") as zf:
        info = zipfile.ZipInfo("link.txt")
        info.external_attr = (0o120777 << 16)
        zf.writestr(info, "/etc/passwd")
    with pytest.raises(ValueError, match="symlink"):
        safe_extract_zip(symlink_zip, tmp_path / "out_sym")


def test_download_and_verify_update_passes_and_deletes_on_tampered_hash(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    payload_zip = tmp_path / "source.zip"
    with zipfile.ZipFile(payload_zip, "w") as zf:
        zf.writestr("engine/__init__.py", '__version__ = "0.3.0"\n')
        zf.writestr("scripts/apply_update.ps1", "exit 0\n")
    zip_bytes = payload_zip.read_bytes()
    valid_hash = hashlib.sha256(zip_bytes).hexdigest()

    zip_name = "WinIRFaceID-Update-v0.3.0-win64.zip"
    zip_url = f"{REPO_URL}/releases/download/v0.3.0/{zip_name}"
    sums_url = f"{REPO_URL}/releases/download/v0.3.0/SHA256SUMS.txt"

    class _FakeStreamResp:
        def __init__(self, data: bytes) -> None:
            self._bio = io.BytesIO(data)
            self.headers = {"Content-Length": str(len(data))}

        def read(self, n: int = -1) -> bytes:
            return self._bio.read(n)

        def __enter__(self) -> _FakeStreamResp:
            return self

        def __exit__(self, *_args: object) -> None:
            return None

    sums_body = [f"{valid_hash}  {zip_name}\n".encode("utf-8")]

    def _fake_urlopen(req: urllib.request.Request, timeout: float = 20.0) -> _FakeStreamResp:
        url = req.full_url
        if url == sums_url:
            return _FakeStreamResp(sums_body[0])
        if url == zip_url:
            return _FakeStreamResp(zip_bytes)
        raise AssertionError(f"Unexpected URL: {url}")

    monkeypatch.setattr("engine.updater.urllib.request.urlopen", _fake_urlopen)

    progress_events: list[tuple[int, int | None]] = []
    work_ok = tmp_path / "work_ok"
    pkg = download_and_verify_update(
        zip_url,
        sums_url,
        zip_name,
        work_ok,
        progress_cb=lambda d, t: progress_events.append((d, t)),
    )
    assert isinstance(pkg, VerifiedUpdatePackage)
    assert pkg.zip_path == work_ok / zip_name
    assert pkg.zip_path.is_file()
    assert pkg.sha256 == valid_hash
    assert pkg.zip_name == zip_name
    assert not (work_ok / "extracted").exists()
    assert progress_events and progress_events[-1] == (len(zip_bytes), len(zip_bytes))

    # Tampered SHA-256 must fail AND delete the downloaded zip
    sums_body[0] = f"{'0' * 64}  {zip_name}\n".encode("utf-8")
    work_bad = tmp_path / "work_bad"
    with pytest.raises(ValueError, match="SHA-256 verification failed"):
        download_and_verify_update(zip_url, sums_url, zip_name, work_bad)
    assert not (work_bad / zip_name).exists()
    assert not (work_bad / "extracted").exists()


def test_fetch_latest_release_parses_delta_assets_and_git_flag(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    zip_name = "WinIRFaceID-Update-v0.3.0-win64.zip"
    zip_url = f"{REPO_URL}/releases/download/v0.3.0/{zip_name}"
    sums_url = f"{REPO_URL}/releases/download/v0.3.0/SHA256SUMS.txt"
    long_notes = "  Release highlights\r\n" + ("x" * 2500)

    class _FakeResp:
        status = 200

        def read(self) -> bytes:
            return json.dumps(
                {
                    "tag_name": "v0.3.0",
                    "html_url": f"{REPO_URL}/releases/tag/v0.3.0",
                    "body": long_notes,
                    "assets": [
                        {"name": "WinIRFaceID-Setup-v0.3.0-x64.exe", "browser_download_url": f"{REPO_URL}/releases/download/v0.3.0/setup.exe", "size": 120_000_000},
                        {"name": zip_name, "browser_download_url": zip_url, "size": 348_160},
                        {"name": "SHA256SUMS.txt", "browser_download_url": sums_url, "size": 256},
                    ],
                }
            ).encode("utf-8")

        def __enter__(self) -> _FakeResp:
            return self

        def __exit__(self, *_args: object) -> None:
            return None

    monkeypatch.setattr("engine.updater.urllib.request.urlopen", lambda req, timeout=4.0: _FakeResp())

    install_dir = tmp_path / "installed_app"
    install_dir.mkdir()
    res_install = fetch_latest_release(current_version="0.2.3", app_root=install_dir)
    assert res_install["ok"] is True
    assert res_install["update_available"] is True
    assert res_install["update_asset"] == {"name": zip_name, "url": zip_url, "size": 348_160}
    assert res_install["checksums_url"] == sums_url
    assert res_install["is_git_checkout"] is False
    assert res_install["can_auto_update"] is True
    assert len(res_install["release_notes"]) <= 2000
    assert res_install["release_notes"].startswith("Release highlights")

    git_dir = tmp_path / "git_repo"
    (git_dir / ".git").mkdir(parents=True)
    res_git = fetch_latest_release(current_version="0.2.3", app_root=git_dir)
    assert res_git["is_git_checkout"] is True
    assert res_git["can_auto_update"] is False


def test_git_checkout_guard_and_controller_install_update(tmp_path: Path) -> None:
    cleanup_dir = tmp_path / "cleanup"
    cleanup_dir.mkdir()
    # Even if an attacker plants a script inside cleanup_dir / %TEMP%, it must never be executed.
    (cleanup_dir / "scripts").mkdir()
    (cleanup_dir / "scripts" / "apply_update.ps1").write_text("evil\n", encoding="utf-8")

    zip_path = cleanup_dir / "WinIRFaceID-Update-v0.3.0-win64.zip"
    with zipfile.ZipFile(zip_path, "w") as zf:
        zf.writestr("engine/__init__.py", '__version__ = "0.3.0"\n')
    valid_sha = hashlib.sha256(zip_path.read_bytes()).hexdigest().upper()

    git_target = tmp_path / "dev_repo"
    (git_target / ".git").mkdir(parents=True)
    (git_target / "scripts").mkdir(parents=True)
    (git_target / "scripts" / "apply_update.ps1").write_text("exit 0\n", encoding="utf-8")
    called_shell: list[tuple[object, ...]] = []
    guard_res = launch_elevated_update(
        zip_path,
        valid_sha,
        git_target,
        cleanup_dir,
        1234,
        shell_execute=lambda *args: called_shell.append(args) or 42,
    )
    assert guard_res["ok"] is False
    assert "git checkout" in str(guard_res["error"]).lower()
    assert called_shell == []

    # Valid installed target executes target_dir/scripts/apply_update.ps1 with -ZipPath & -ExpectedSha256
    prod_target = tmp_path / "prod_install"
    (prod_target / "scripts").mkdir(parents=True)
    installed_apply = prod_target / "scripts" / "apply_update.ps1"
    installed_apply.write_text("exit 0\n", encoding="utf-8")

    # Rejects invalid SHA-256 strings
    for bad_sha in ("", "abc", "z" * 64, f"{'a' * 63}!", f" {'a' * 64}"):
        bad_sha_res = launch_elevated_update(
            zip_path,
            bad_sha,
            prod_target,
            cleanup_dir,
            1234,
            shell_execute=lambda *args: called_shell.append(args) or 42,
        )
        assert bad_sha_res["ok"] is False
        assert "sha-256" in str(bad_sha_res["error"]).lower()
    assert called_shell == []

    # Rejects missing installed scripts/apply_update.ps1
    missing_script_target = tmp_path / "missing_script_install"
    missing_script_target.mkdir()
    missing_res = launch_elevated_update(
        zip_path,
        valid_sha,
        missing_script_target,
        cleanup_dir,
        1234,
        shell_execute=lambda *args: called_shell.append(args) or 42,
    )
    assert missing_res["ok"] is False
    assert "apply_update.ps1" in str(missing_res["error"])
    assert called_shell == []

    # Launches installed apply_update.ps1 (not cleanup_dir), passes -ZipPath & -ExpectedSha256, no -RelaunchGui / -SourceDir
    launch_ok = launch_elevated_update(
        zip_path,
        valid_sha,
        prod_target,
        cleanup_dir,
        4321,
        shell_execute=lambda *args: called_shell.append(args) or 42,
    )
    assert launch_ok["ok"] is True
    assert len(called_shell) == 1
    _hwnd, verb, exe, params, _workdir, show = called_shell[0]
    assert verb == "runas"
    assert exe == "powershell.exe"
    assert show == 0
    assert "-NonInteractive" in str(params)
    assert f'-File "{installed_apply}"' in str(params)
    assert str(cleanup_dir / "scripts" / "apply_update.ps1") not in str(params)
    assert f'-ZipPath "{zip_path}"' in str(params)
    assert f"-ExpectedSha256 {valid_sha.lower()}" in str(params)
    assert f'-TargetDir "{prod_target}"' in str(params)
    assert "-WaitPid 4321" in str(params)
    assert f'-CleanupDir "{cleanup_dir}"' in str(params)
    assert "-RelaunchGui" not in str(params)
    assert "-SourceDir" not in str(params)

    # Controller refuses install_update inside a git checkout
    cfg_path = tmp_path / "service_config.json"
    save_service_config(ServiceConfig(), cfg_path)
    store = ProfileStore(tmp_path / "profiles.enc")
    dl_mock = MagicMock()
    launch_mock = MagicMock()
    ctrl_git = WinIRFaceIDController(
        store=store,
        config_path=cfg_path,
        models_dir=tmp_path / "models",
        app_root=git_target,
        camera_discoverer=lambda: [],
        service_status_provider=lambda: "not_installed",
        update_checker=lambda: {
            "ok": True,
            "current_version": "0.2.3",
            "latest_version": "0.3.0",
            "update_available": True,
            "release_url": f"{REPO_URL}/releases/tag/v0.3.0",
            "release_notes": "Notes",
            "update_asset": {"name": "WinIRFaceID-Update-v0.3.0-win64.zip", "url": f"{REPO_URL}/releases/download/v0.3.0/WinIRFaceID-Update-v0.3.0-win64.zip", "size": 340000},
            "checksums_url": f"{REPO_URL}/releases/download/v0.3.0/SHA256SUMS.txt",
            "can_auto_update": True,
            "is_git_checkout": False,
            "no_releases": False,
            "error": None,
        },
        update_downloader=dl_mock,
        update_launcher=launch_mock,
        auto_start_server=False,
    )
    try:
        refused = ctrl_git.install_update()
        assert refused["ok"] is False
        assert "git checkout" in refused["error"].lower()
        dl_mock.assert_not_called()
        launch_mock.assert_not_called()
    finally:
        ctrl_git.shutdown()

    # Non-git install dir succeeds, passes VerifiedUpdatePackage fields, and schedules close_callback
    pkg = VerifiedUpdatePackage(
        zip_path=zip_path,
        sha256=valid_sha.lower(),
        zip_name="WinIRFaceID-Update-v0.3.0-win64.zip",
    )
    launcher_calls: list[tuple[object, ...]] = []
    closed_event = []
    ctrl_prod = WinIRFaceIDController(
        store=store,
        config_path=cfg_path,
        models_dir=tmp_path / "models",
        app_root=prod_target,
        camera_discoverer=lambda: [],
        service_status_provider=lambda: "not_installed",
        update_checker=lambda: {
            "ok": True,
            "current_version": "0.2.3",
            "latest_version": "0.3.0",
            "update_available": True,
            "release_url": f"{REPO_URL}/releases/tag/v0.3.0",
            "release_notes": "Notes",
            "update_asset": {"name": "WinIRFaceID-Update-v0.3.0-win64.zip", "url": f"{REPO_URL}/releases/download/v0.3.0/WinIRFaceID-Update-v0.3.0-win64.zip", "size": 340000},
            "checksums_url": f"{REPO_URL}/releases/download/v0.3.0/SHA256SUMS.txt",
            "can_auto_update": True,
            "is_git_checkout": False,
            "no_releases": False,
            "error": None,
        },
        update_downloader=lambda *_a, **_kw: pkg,
        update_launcher=lambda *args, **_kw: launcher_calls.append(args) or {"ok": True, "code": 42, "error": None},
        auto_start_server=False,
    )
    bridge = _JsApiBridge(ctrl_prod)
    try:
        ctrl_prod.set_close_callback(lambda: closed_event.append(True))
        start_res = bridge.install_update()
        assert start_res["ok"] is True
        assert start_res["started"] is True

        deadline = time.monotonic() + 4.0
        while time.monotonic() < deadline:
            if closed_event and ctrl_prod.get_state()["update"]["ready_to_close"] is True:
                break
            time.sleep(0.02)

        upd_st = ctrl_prod.get_state()["update"]
        assert upd_st["active"] is False
        assert upd_st["ready_to_close"] is True
        assert upd_st["error"] is None
        assert closed_event == [True]
        assert len(launcher_calls) == 1
        assert launcher_calls[0][0] == zip_path
        assert launcher_calls[0][1] == valid_sha.lower()
        assert launcher_calls[0][2] == prod_target
    finally:
        ctrl_prod.shutdown()


def test_apply_update_ps1_syntax_valid() -> None:
    if sys.platform != "win32":
        pytest.skip("PowerShell syntax parser only runs on Windows")

    import shutil
    import subprocess

    ps_exe = shutil.which("powershell.exe") or shutil.which("pwsh")
    if not ps_exe:
        pytest.skip("PowerShell executable not available")

    script_path = _REPO_ROOT / "scripts" / "apply_update.ps1"
    ps_cmd = (
        "$errs = $null; $tokens = $null; "
        f"[void][System.Management.Automation.Language.Parser]::ParseFile('{script_path}', [ref]$tokens, [ref]$errs); "
        "if ($errs.Count -gt 0) { $errs | ForEach-Object { Write-Error $_.ToString() }; exit 1 }"
    )
    proc = subprocess.run([ps_exe, "-NoProfile", "-Command", ps_cmd], capture_output=True, text=True, check=False)
    assert proc.returncode == 0, f"PowerShell syntax errors: {proc.stderr}\n{proc.stdout}"


def test_controller_rename_look(tmp_path: Path) -> None:
    store = ProfileStore(tmp_path / "profiles.enc", local_machine=False)
    vec = np.zeros(128, dtype=np.float32)
    vec[0] = 1.0
    store.upsert_embeddings("Alice", [vec] * 2, append=False)
    prof = store.upsert_embeddings("Alice", [vec] * 2, append=True)
    look_id = prof.looks[1]["id"]

    cfg_path = tmp_path / "service_config.json"
    save_service_config(ServiceConfig(), cfg_path)
    ctrl = WinIRFaceIDController(
        store=store,
        config_path=cfg_path,
        models_dir=tmp_path / "models",
        camera_discoverer=lambda: [],
        service_status_provider=lambda: "not_installed",
        auto_start_server=False,
    )
    bridge = _JsApiBridge(ctrl)
    try:
        res = bridge.rename_look("Alice", look_id, "Glasses")
        assert res["ok"] is True
        assert res["error"] is None
        alice_prof = next(p for p in res["profiles"] if p["username"] == "Alice")
        assert alice_prof["looks"][1]["label"] == "Glasses"

        empty_res = bridge.rename_look("Alice", look_id, "   ")
        assert empty_res["ok"] is False
        assert "1 to 32" in empty_res["error"]

        long_res = bridge.rename_look("Alice", look_id, "x" * 33)
        assert long_res["ok"] is False

        missing_res = bridge.rename_look("Alice", "nonexistent", "Desk")
        assert missing_res["ok"] is False
    finally:
        ctrl.shutdown()


def test_evaluate_enroll_position_all_states() -> None:
    assert evaluate_enroll_position(None, liveness_passed=False) == {
        "ok": False,
        "code": "no_face",
        "hint": "Center your face in the frame",
    }
    assert evaluate_enroll_position(
        [0.35, 0.25, 0.30, 0.48],
        liveness_passed=False,
        liveness_reason="overexposed_ae_settling",
    ) == {
        "ok": False,
        "code": "ae_settling",
        "hint": "Settling IR exposure...",
    }
    assert evaluate_enroll_position([0.38, 0.35, 0.20, 0.24], liveness_passed=True) == {
        "ok": False,
        "code": "too_far",
        "hint": "Move closer",
    }
    assert evaluate_enroll_position(
        [0.38, 0.30, 0.24, 0.32],
        liveness_passed=False,
        liveness_reason="face_too_small",
    ) == {
        "ok": False,
        "code": "too_far",
        "hint": "Move closer",
    }
    assert evaluate_enroll_position([0.25, 0.10, 0.50, 0.78], liveness_passed=True) == {
        "ok": False,
        "code": "too_close",
        "hint": "Move slightly back",
    }
    # Raw cx > 0.64 sits on user's left in mirrored preview -> move right
    assert evaluate_enroll_position([0.55, 0.25, 0.25, 0.45], liveness_passed=True) == {
        "ok": False,
        "code": "move_right",
        "hint": "Move slightly right",
    }
    # Raw cx < 0.36 sits on user's right in mirrored preview -> move left
    assert evaluate_enroll_position([0.10, 0.25, 0.25, 0.45], liveness_passed=True) == {
        "ok": False,
        "code": "move_left",
        "hint": "Move slightly left",
    }
    assert evaluate_enroll_position([0.35, 0.02, 0.30, 0.40], liveness_passed=True) == {
        "ok": False,
        "code": "move_down",
        "hint": "Move slightly down",
    }
    assert evaluate_enroll_position([0.35, 0.52, 0.30, 0.40], liveness_passed=True) == {
        "ok": False,
        "code": "move_up",
        "hint": "Move slightly up",
    }
    assert evaluate_enroll_position(
        [0.35, 0.25, 0.30, 0.48],
        liveness_passed=False,
        liveness_reason="low_ir_delta",
    ) == {
        "ok": False,
        "code": "low_ir_delta",
        "hint": "Look directly at the IR sensor",
    }
    assert evaluate_enroll_position([0.35, 0.25, 0.30, 0.48], liveness_passed=True) == {
        "ok": True,
        "code": "ok",
        "hint": "",
    }


def test_select_preferred_rgb_camera_and_compose_split_frame() -> None:
    cam_ir = SimpleNamespace(source_id="ir0", is_ir=True, is_virtual=False)
    cam_virt_rgb = SimpleNamespace(source_id="rgb_v", is_ir=False, is_virtual=True)
    cam_real_rgb = SimpleNamespace(source_id="rgb_r", is_ir=False, is_virtual=False)

    assert _select_preferred_rgb_camera([cam_ir, cam_virt_rgb, cam_real_rgb]) is cam_real_rgb
    assert _select_preferred_rgb_camera([cam_ir, cam_virt_rgb]) is cam_virt_rgb
    assert (
        _select_preferred_rgb_camera(
            [cam_ir, cam_real_rgb],
            exclude_source_id="rgb_r",
        )
        is None
    )
    assert _select_preferred_rgb_camera([cam_ir]) is None

    # 2D grayscale IR frame (tall/portrait-ish) + 16:9 BGR RGB frame
    # Solid distinct values let us verify raw-left=IR and raw-right=RGB and zero black bars.
    ir_gray = np.full((480, 480), 210, dtype=np.uint8)
    rgb_bgr = np.zeros((720, 1280, 3), dtype=np.uint8)
    rgb_bgr[:, :] = (30, 120, 220)  # BGR

    composed = compose_rgb_ir_split_frame(rgb_bgr, ir_gray)
    assert composed.shape == (360, 640, 3)
    assert composed.dtype == np.uint8

    # Raw left half ([:, :320]) holds IR so CSS scaleX(-1) places IR on screen-right
    left_half = composed[:, :320]
    assert np.all(left_half == 210)

    # Raw right half ([:, 320:]) holds RGB so CSS scaleX(-1) places RGB on screen-left
    right_half = composed[:, 320:]
    assert np.all(right_half[:, :, 0] == 30)
    assert np.all(right_half[:, :, 1] == 120)
    assert np.all(right_half[:, :, 2] == 220)


def test_compose_rgb_ir_split_frame_preserves_center_and_aspect() -> None:
    # Wide 2:1 RGB frame (200x400) with a bright center stripe and black outer edges;
    # cover-crop to 320x360 crops the left/right edges while keeping the center intact.
    rgb = np.zeros((200, 400, 3), dtype=np.uint8)
    rgb[:, 140:260] = (40, 180, 90)
    ir = np.full((100, 300), 150, dtype=np.uint8)

    composed = compose_rgb_ir_split_frame(rgb, ir)
    assert composed.shape == (360, 640, 3)
    assert np.all(composed[:, :320] == 150)
    # Center of right half must carry the centered RGB stripe without black letterbox bars
    assert int(composed[180, 480, 1]) > 150


def test_toggle_preview_dual_workers_split_and_stop(tmp_path: Path) -> None:
    cfg_path = tmp_path / "service_config.json"
    save_service_config(ServiceConfig(), cfg_path)
    store = ProfileStore(tmp_path / "profiles.enc")

    cam_ir = MagicMock(group="g_ir", source_id="s_ir", label="IR Cam", is_ir=True, is_virtual=False)
    cam_rgb = MagicMock(group="g_rgb", source_id="s_rgb", label="RGB Cam", is_ir=False, is_virtual=False)

    ir_pair = _make_active_ir_pair(100.0)
    rgb_frame = np.zeros((480, 640, 3), dtype=np.uint8)
    rgb_frame[:, :] = (20, 90, 210)

    created: list[dict[str, Any]] = []

    def _make_worker(*, group: Any, source_id: str, is_ir: bool, ir_led_enabled: bool) -> MagicMock:
        w = MagicMock()
        w.error = None
        if is_ir:
            w.get_ir_pair.return_value = ir_pair
            w.get_frame.return_value = ir_pair.diff_bgr
        else:
            w.get_ir_pair.return_value = None
            w.get_frame.return_value = rgb_frame
        created.append(
            {
                "worker": w,
                "group": group,
                "source_id": source_id,
                "is_ir": is_ir,
                "ir_led_enabled": ir_led_enabled,
            }
        )
        return w

    mock_rec = MagicMock()
    mock_rec.detect_largest.return_value = _make_det()

    ctrl = WinIRFaceIDController(
        store=store,
        config_path=cfg_path,
        models_dir=tmp_path / "models",
        camera_discoverer=lambda: [cam_ir, cam_rgb],
        worker_factory=_make_worker,
        recognizer_factory=lambda: mock_rec,
        service_status_provider=lambda: "not_installed",
        auto_start_server=False,
    )
    ctrl._models_ready = lambda: True  # type: ignore[method-assign]
    bridge = _JsApiBridge(ctrl)

    try:
        res = bridge.toggle_preview()
        assert res["ok"] is True
        assert len(created) == 2

        ir_call, rgb_call = created
        assert ir_call["source_id"] == "s_ir"
        assert ir_call["is_ir"] is True
        assert ir_call["ir_led_enabled"] is True
        assert rgb_call["source_id"] == "s_rgb"
        assert rgb_call["is_ir"] is False
        assert rgb_call["ir_led_enabled"] is False
        ir_call["worker"].start.assert_called_once()
        rgb_call["worker"].start.assert_called_once()

        deadline = time.monotonic() + 3.0
        st = ctrl.get_state()
        while time.monotonic() < deadline:
            st = ctrl.get_state()
            if st.get("preview_split") is True and ctrl._latest_jpeg is not None:
                break
            time.sleep(0.02)

        assert st["mode"] == "preview"
        assert st["camera_active"] is True
        assert st["preview_split"] is True
        assert st["bbox_norm"] is not None
        assert st["liveness"]["delta"] > 0.0

        # Verify published JPEG is 640x360 with IR on raw-left and RGB on raw-right
        jpeg_bytes = ctrl._latest_jpeg
        assert jpeg_bytes is not None
        with Image.open(io.BytesIO(jpeg_bytes)) as img:
            assert img.size == (640, 360)
            arr = np.asarray(img)
            # Raw right half came from rgb_bgr=(20, 90, 210) -> RGB=(210, 90, 20)
            right_center = arr[180, 480]
            assert int(right_center[0]) > 180
            assert int(right_center[2]) < 50

        # Stopping preview stops both workers and resets preview_split
        stop_res = bridge.toggle_preview()
        assert stop_res["ok"] is True
        assert stop_res["state"]["mode"] == "standby"
        assert stop_res["state"]["preview_split"] is False
        ir_call["worker"].stop.assert_called_once()
        rgb_call["worker"].stop.assert_called_once()
    finally:
        ctrl.shutdown()


def test_toggle_preview_falls_back_gracefully_when_rgb_fails_or_absent(tmp_path: Path) -> None:
    cfg_path = tmp_path / "service_config.json"
    save_service_config(ServiceConfig(), cfg_path)
    store = ProfileStore(tmp_path / "profiles.enc")

    cam_ir = MagicMock(group="g_ir", source_id="s_ir", label="IR Cam", is_ir=True, is_virtual=False)
    cam_rgb = MagicMock(group="g_rgb", source_id="s_rgb", label="RGB Cam", is_ir=False, is_virtual=False)

    ir_pair = _make_active_ir_pair(200.0)
    ir_workers: list[MagicMock] = []

    def _make_worker_rgb_fails(*, group: Any, source_id: str, is_ir: bool, ir_led_enabled: bool) -> MagicMock:
        w = MagicMock()
        w.error = None
        if is_ir:
            w.get_ir_pair.return_value = ir_pair
            w.get_frame.return_value = ir_pair.diff_bgr
            ir_workers.append(w)
        else:
            w.start.side_effect = RuntimeError("RGB camera busy")
        return w

    ctrl = WinIRFaceIDController(
        store=store,
        config_path=cfg_path,
        models_dir=tmp_path / "models",
        camera_discoverer=lambda: [cam_ir, cam_rgb],
        worker_factory=_make_worker_rgb_fails,
        service_status_provider=lambda: "not_installed",
        auto_start_server=False,
    )
    bridge = _JsApiBridge(ctrl)

    try:
        res = bridge.toggle_preview()
        assert res["ok"] is True

        deadline = time.monotonic() + 3.0
        st = ctrl.get_state()
        while time.monotonic() < deadline:
            st = ctrl.get_state()
            if st["mode"] == "preview" and ctrl._latest_jpeg is not None:
                break
            time.sleep(0.02)

        assert st["mode"] == "preview"
        assert st["camera_active"] is True
        assert st["preview_split"] is False
        assert st["error"] is None

        cancel_res = bridge.cancel_action()
        assert cancel_res["ok"] is True
        assert cancel_res["state"]["mode"] == "standby"
        assert cancel_res["state"]["preview_split"] is False
        ir_workers[0].stop.assert_called_once()
    finally:
        ctrl.shutdown()


def test_toggle_preview_falls_back_when_rgb_absent_or_runtime_error(tmp_path: Path) -> None:
    cfg_path = tmp_path / "service_config.json"
    save_service_config(ServiceConfig(), cfg_path)
    store = ProfileStore(tmp_path / "profiles.enc")

    cam_ir = MagicMock(group="g_ir", source_id="s_ir", label="IR Cam", is_ir=True, is_virtual=False)
    cam_rgb = MagicMock(group="g_rgb", source_id="s_rgb", label="RGB Cam", is_ir=False, is_virtual=False)
    ir_pair = _make_active_ir_pair(300.0)

    # Case 1: Only IR camera exists (no RGB camera) -> single IR preview
    workers_ir_only: list[MagicMock] = []

    def _make_ir_only(*, group: Any, source_id: str, is_ir: bool, ir_led_enabled: bool) -> MagicMock:
        w = MagicMock()
        w.error = None
        w.get_ir_pair.return_value = ir_pair
        w.get_frame.return_value = ir_pair.diff_bgr
        workers_ir_only.append(w)
        return w

    ctrl1 = WinIRFaceIDController(
        store=store,
        config_path=cfg_path,
        models_dir=tmp_path / "models",
        camera_discoverer=lambda: [cam_ir],
        worker_factory=_make_ir_only,
        service_status_provider=lambda: "not_installed",
        auto_start_server=False,
    )
    try:
        assert ctrl1.toggle_preview()["ok"] is True
        assert len(workers_ir_only) == 1
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline and ctrl1._latest_jpeg is None:
            time.sleep(0.02)
        st1 = ctrl1.get_state()
        assert st1["mode"] == "preview"
        assert st1["preview_split"] is False
    finally:
        ctrl1.shutdown()

    # Case 2: RGB worker reports runtime error -> falls back cleanly to single IR
    rgb_workers: list[MagicMock] = []

    def _make_rgb_runtime_error(*, group: Any, source_id: str, is_ir: bool, ir_led_enabled: bool) -> MagicMock:
        w = MagicMock()
        if is_ir:
            w.error = None
            w.get_ir_pair.return_value = ir_pair
            w.get_frame.return_value = ir_pair.diff_bgr
        else:
            w.error = "RGB stream lost"
            w.get_frame.return_value = None
            rgb_workers.append(w)
        return w

    ctrl2 = WinIRFaceIDController(
        store=store,
        config_path=cfg_path,
        models_dir=tmp_path / "models",
        camera_discoverer=lambda: [cam_ir, cam_rgb],
        worker_factory=_make_rgb_runtime_error,
        service_status_provider=lambda: "not_installed",
        auto_start_server=False,
    )
    try:
        assert ctrl2.toggle_preview()["ok"] is True
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline and ctrl2._latest_jpeg is None:
            time.sleep(0.02)
        st2 = ctrl2.get_state()
        assert st2["mode"] == "preview"
        assert st2["camera_active"] is True
        assert st2["preview_split"] is False
        assert st2["error"] is None
        assert len(rgb_workers) == 1
        rgb_workers[0].stop.assert_called_once()
    finally:
        ctrl2.shutdown()


def test_estimate_head_pose_and_evaluate_enroll_pose() -> None:
    assert estimate_head_pose(None) is None
    assert estimate_head_pose(SimpleNamespace(landmarks=None)) is None
    assert estimate_head_pose(SimpleNamespace(landmarks=np.zeros((3, 2), dtype=np.float32))) is None
    # Zero eye distance -> None
    zero_eyes = FaceDetection(
        bbox=(100, 100, 100, 100),
        score=0.9,
        landmarks=np.array([(200, 150), (200, 150), (200, 180), (185, 210), (215, 210)], dtype=np.float32),
        raw_row=np.zeros(15, dtype=np.float32),
    )
    assert estimate_head_pose(zero_eyes) is None

    center_pose = estimate_head_pose(_make_det_with_pose(0.0, 0.0))
    assert center_pose == (0.0, 0.4667)

    left_pose = estimate_head_pose(_make_det_with_pose(0.18, 0.0))
    right_pose = estimate_head_pose(_make_det_with_pose(-0.18, 0.0))
    up_pose = estimate_head_pose(_make_det_with_pose(0.0, -0.10))
    down_pose = estimate_head_pose(_make_det_with_pose(0.0, 0.10))
    assert left_pose is not None and left_pose[0] > 0.15
    assert right_pose is not None and right_pose[0] < -0.15
    assert up_pose is not None and up_pose[1] < center_pose[1] - 0.08
    assert down_pose is not None and down_pose[1] > center_pose[1] + 0.08

    # Missing pose_angles falls back gracefully to ok
    assert evaluate_enroll_pose("left", None) == {"ok": True, "code": "ok", "hint": ""}

    # Center & relax
    assert evaluate_enroll_pose("center", (0.05, 0.52)) == {"ok": True, "code": "ok", "hint": ""}
    assert evaluate_enroll_pose("relax", (0.05, 0.52)) == {"ok": True, "code": "ok", "hint": ""}
    assert evaluate_enroll_pose("center", (0.20, 0.52)) == {
        "ok": False,
        "code": "look_center",
        "hint": "Look straight at the camera",
    }
    assert evaluate_enroll_pose("center", (0.20, 0.52), relaxed=True) == {
        "ok": True,
        "code": "ok",
        "hint": "",
    }

    # Left (user turns toward +yaw)
    assert evaluate_enroll_pose("left", (-0.10, 0.52)) == {
        "ok": False,
        "code": "wrong_way_left",
        "hint": "Turn the other way (left)",
    }
    assert evaluate_enroll_pose("left", (0.04, 0.52)) == {
        "ok": False,
        "code": "turn_left",
        "hint": "Turn your head slightly left",
    }
    assert evaluate_enroll_pose("left", (0.12, 0.52)) == {"ok": True, "code": "ok", "hint": ""}
    assert evaluate_enroll_pose("left", (0.06, 0.52), relaxed=True) == {
        "ok": True,
        "code": "ok",
        "hint": "",
    }

    # Right (user turns toward -yaw)
    assert evaluate_enroll_pose("right", (0.10, 0.52)) == {
        "ok": False,
        "code": "wrong_way_right",
        "hint": "Turn the other way (right)",
    }
    assert evaluate_enroll_pose("right", (-0.04, 0.52)) == {
        "ok": False,
        "code": "turn_right",
        "hint": "Turn your head slightly right",
    }
    assert evaluate_enroll_pose("right", (-0.12, 0.52)) == {"ok": True, "code": "ok", "hint": ""}
    assert evaluate_enroll_pose("right", (-0.06, 0.52), relaxed=True) == {
        "ok": True,
        "code": "ok",
        "hint": "",
    }

    # Up (chin up -> lower pitch)
    assert evaluate_enroll_pose("up", (0.0, 0.58)) == {
        "ok": False,
        "code": "wrong_way_up",
        "hint": "Tilt chin up, not down",
    }
    assert evaluate_enroll_pose("up", (0.0, 0.50)) == {
        "ok": False,
        "code": "tilt_up",
        "hint": "Tilt your chin slightly up",
    }
    assert evaluate_enroll_pose("up", (0.0, 0.44)) == {"ok": True, "code": "ok", "hint": ""}
    assert evaluate_enroll_pose("up", (0.0, 0.48), relaxed=True) == {
        "ok": True,
        "code": "ok",
        "hint": "",
    }

    # Down (chin down -> higher pitch)
    assert evaluate_enroll_pose("down", (0.0, 0.45)) == {
        "ok": False,
        "code": "wrong_way_down",
        "hint": "Tilt chin down, not up",
    }
    assert evaluate_enroll_pose("down", (0.0, 0.55)) == {
        "ok": False,
        "code": "tilt_down",
        "hint": "Tilt your chin slightly down",
    }
    assert evaluate_enroll_pose("down", (0.0, 0.60)) == {"ok": True, "code": "ok", "hint": ""}
    assert evaluate_enroll_pose("down", (0.0, 0.56), relaxed=True) == {
        "ok": True,
        "code": "ok",
        "hint": "",
    }

    # Personalized baseline shifts relative thresholds
    assert evaluate_enroll_pose("up", (0.0, 0.49), baseline=(0.0, 0.57)) == {
        "ok": True,
        "code": "ok",
        "hint": "",
    }
    assert evaluate_enroll_pose("unknown_pose", (0.9, 0.9)) == {
        "ok": True,
        "code": "ok",
        "hint": "",
    }


def test_enroll_pose_gating_waits_calibrates_and_relaxes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("engine.gui_app._ENROLL_MIN_INTERVAL", 0.08)
    monkeypatch.setattr("engine.gui_app._ENROLL_CAPTURE_PAUSE", 0.02)
    monkeypatch.setattr("engine.gui_app._ENROLL_POSE_RELAX_SEC", 0.25)

    store = ProfileStore(tmp_path / "profiles.enc")
    cfg_path = tmp_path / "service_config.json"
    save_service_config(ServiceConfig(), cfg_path)

    models_dir = tmp_path / "models"
    models_dir.mkdir()
    (models_dir / "face_detection_yunet_2023mar.onnx").write_bytes(b"y" * 2048)
    (models_dir / "face_recognition_sface_2021dec.onnx").write_bytes(b"s" * 2048)

    cam_ir = MagicMock(group="g1", source_id="s1", label="IR Cam", is_ir=True, is_virtual=False)
    ts_counter = [1.0]

    def _make_worker(**_kw: object) -> MagicMock:
        w = MagicMock()
        w.error = None

        def _next_pair() -> _DummyPair:
            ts_counter[0] += 1.0
            return _make_active_ir_pair(ts_counter[0])

        w.get_ir_pair.side_effect = _next_pair
        w.get_frame.return_value = _make_active_ir_pair(0.0).diff_bgr
        return w

    # Start with a slightly tilted natural center baseline (yaw=+0.02, pitch_offset=+0.02).
    current_det = [_make_det_with_pose(0.02, 0.02)]
    vec = np.zeros(128, dtype=np.float32)
    vec[0] = 1.0
    mock_rec = MagicMock()
    mock_rec.detect_largest.side_effect = lambda _img: current_det[0]
    mock_rec.extract_embedding.return_value = vec

    ctrl = WinIRFaceIDController(
        store=store,
        config_path=cfg_path,
        models_dir=models_dir,
        camera_discoverer=lambda: [cam_ir],
        worker_factory=_make_worker,
        recognizer_factory=lambda: mock_rec,
        service_status_provider=lambda: "not_installed",
        disk_encryption_provider=lambda: {"status": "encrypted", "code": 1, "detail": "protected"},
        auto_start_server=False,
    )
    try:
        res = ctrl.start_enroll("Alice")
        assert res["ok"] is True

        # Wait for Step 0 (center) capture -> baseline calibrated, now at Step 1 (left).
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline:
            st = ctrl.get_state()
            if st["enroll"]["count"] >= 1 and not st["enroll"]["just_captured"]:
                break
            time.sleep(0.015)
        assert ctrl.get_state()["enroll"]["count"] == 1
        assert ctrl._enroll_baseline_set is True
        assert ctrl._enroll_baseline_pose[0] == pytest.approx(0.02, abs=1e-4)

        # User turns the WRONG way (right) on Step 1 (left): must stay at count=1 and warn.
        current_det[0] = _make_det_with_pose(-0.15, 0.02)
        deadline = time.monotonic() + 2.0
        saw_wrong_way = False
        while time.monotonic() < deadline:
            st = ctrl.get_state()
            enr = st["enroll"]
            if enr["position_code"] == "wrong_way_left":
                saw_wrong_way = True
                assert enr["pose_ok"] is False
                assert enr["face_ok"] is False
                assert enr["position_hint"] == "Turn the other way (left)"
                break
            time.sleep(0.015)
        assert saw_wrong_way is True
        assert ctrl.get_state()["enroll"]["count"] == 1

        # User turns LEFT: Step 1 captures smoothly and advances to Step 2 (right).
        current_det[0] = _make_det_with_pose(0.20, 0.02)
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline:
            st = ctrl.get_state()
            if st["enroll"]["count"] >= 2 and not st["enroll"]["just_captured"]:
                break
            time.sleep(0.015)
        assert ctrl.get_state()["enroll"]["count"] == 2

        # On Step 2 (right), provide only a subtle right turn (-0.06 vs baseline +0.02 -> dyaw=-0.08? Use -0.04 -> dyaw=-0.06):
        # Strictly requires 0.10 initially, then relaxes to 0.05 after _ENROLL_POSE_RELAX_SEC=0.25s.
        current_det[0] = _make_det_with_pose(-0.04, 0.02)
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline:
            if ctrl.get_state()["enroll"]["count"] >= 3:
                break
            time.sleep(0.015)
        assert ctrl.get_state()["enroll"]["count"] >= 3
    finally:
        ctrl.shutdown()


class _FlakyConfigStore:
    """Service-backed store whose service is unreachable until ``online`` is set."""

    def __init__(self) -> None:
        self.online = False
        self.fail_save = False
        self.saved: list = []

    def list_users(self) -> list:
        return []

    def load_config(self):
        from engine.store import ServiceConfig

        if not self.online:
            raise OSError("pipe unavailable")
        return ServiceConfig(threshold=0.75, require_motion=True, max_failed_attempts=1)

    def save_config(self, cfg):
        if self.fail_save:
            raise OSError("pipe unavailable")
        self.saved.append(cfg)
        return cfg


def test_update_config_never_overwrites_settings_that_were_not_loaded() -> None:
    from engine.gui_app import WinIRFaceIDController

    store = _FlakyConfigStore()
    ctrl = WinIRFaceIDController(store=store)
    assert ctrl.get_bootstrap()["config_loaded"] is False
    assert ctrl.update_config(0.65, False, False, 5)["ok"] is False

    store.online = True
    res = ctrl.update_config(0.65, False, False, 5)
    assert res["ok"] is False
    assert store.saved == []
    assert res["config"]["max_failed_attempts"] == 1

    assert ctrl.get_bootstrap()["config_loaded"] is True
    assert ctrl.update_config(0.75, True, False, 2)["ok"] is True
    assert store.saved[0].max_failed_attempts == 2


def test_update_config_failed_save_returns_settings_in_force() -> None:
    from engine.gui_app import WinIRFaceIDController

    store = _FlakyConfigStore()
    store.online = True
    store.fail_save = True
    ctrl = WinIRFaceIDController(store=store)
    res = ctrl.update_config(0.75, True, False, 0)
    assert res["ok"] is False
    assert res["error"]
    assert res["config"]["max_failed_attempts"] == 1


def _status_ctrl(tmp_path: Path, store: Any = None, **kwargs: Any) -> WinIRFaceIDController:
    app_root = tmp_path / "install"
    app_root.mkdir(exist_ok=True)
    kwargs.setdefault("update_marker_path", tmp_path / "marker" / "update_pending.json")
    return WinIRFaceIDController(
        store=store if store is not None else _FlakyConfigStore(),
        app_root=app_root,
        models_dir=tmp_path / "models",
        camera_discoverer=lambda: [],
        service_status_provider=lambda: "running",
        disk_encryption_provider=lambda: {"status": "unknown", "code": None, "detail": ""},
        auto_start_server=False,
        **kwargs,
    )


def test_password_rejected_reaches_the_ui(tmp_path: Path) -> None:
    from engine.service_client import _profile_from_remote

    base = {"username": "u", "domain": ".", "has_password": True}
    assert _profile_from_remote(base).password_rejected is False
    rejected = _profile_from_remote({**base, "password_rejected": True})
    assert rejected.password_rejected is True

    class _Store(_FlakyConfigStore):
        def list_users(self) -> list:
            old = SimpleNamespace(
                username="old", domain=".", embeddings=[], has_password=True,
                created_at="", updated_at="", looks=[],
            )
            return [rejected, old]

    profiles = _status_ctrl(tmp_path, _Store()).get_bootstrap()["profiles"]
    assert [p["password_rejected"] for p in profiles] == [True, False]


def test_service_client_lockout_status_command(monkeypatch: pytest.MonkeyPatch) -> None:
    from engine.service_client import ServiceProfileClient

    sent: list[dict] = []
    client = ServiceProfileClient(r"\\.\pipe\unused")
    monkeypatch.setattr(client, "_request", lambda payload: sent.append(payload) or {"status": "ok"})
    assert client.lockout_status() == {"status": "ok"}
    assert sent == [{"cmd": "lockout_status"}]


def test_bootstrap_lockout_is_best_effort(tmp_path: Path) -> None:
    from engine.service_client import ServiceRequestError

    reply = {"status": "ok", "locked": True, "failed_attempts": 5, "max_failed_attempts": 5}
    calls: list[int] = []

    class _Store(_FlakyConfigStore):
        error: Exception | None = None

        def lockout_status(self) -> dict:
            calls.append(1)
            if self.error:
                raise self.error
            return reply

    store = _Store()
    ctrl = _status_ctrl(tmp_path, store)
    # Unreachable service: not even asked.
    assert ctrl.get_bootstrap()["lockout"] is None
    assert calls == []

    store.online = True
    assert ctrl.get_bootstrap()["lockout"] == {
        "failed_scans": None,
        "locked": True,
        "failed_attempts": 5,
        "max_failed_attempts": 5,
    }
    for error in (ServiceRequestError("bad_request"), OSError("pipe")):
        store.error = error
        assert ctrl.get_bootstrap()["lockout"] is None

    # A store without the method.
    plain = _FlakyConfigStore()
    plain.online = True
    assert _status_ctrl(tmp_path, plain).get_bootstrap()["lockout"] is None


@pytest.mark.parametrize("launched", [True, False])
def test_install_update_writes_marker_only_after_hand_off(tmp_path: Path, launched: bool) -> None:
    marker = tmp_path / "marker" / "update_pending.json"
    package = tmp_path / "update.zip"
    package.write_bytes(b"zip")
    ctrl = _status_ctrl(
        tmp_path,
        update_checker=lambda: {
            "ok": True,
            "update_available": True,
            "latest_version": "99.0.0",
            "can_auto_update": True,
            "update_asset": {"name": "u.zip", "url": f"{REPO_URL}/u.zip"},
            "checksums_url": f"{REPO_URL}/SHA256SUMS.txt",
        },
        update_downloader=lambda *_a, **_kw: (package, "a" * 64),
        update_launcher=lambda *_a: {"ok": launched, "error": None if launched else "cancelled"},
    )
    before = time.time()
    assert ctrl.install_update()["started"] is True
    deadline = time.monotonic() + 4.0
    while time.monotonic() < deadline and ctrl.get_state()["update"]["active"]:
        time.sleep(0.02)

    assert ctrl.get_state()["update"]["ready_to_close"] is launched
    assert marker.exists() is launched
    if launched:
        data = json.loads(marker.read_text(encoding="utf-8"))
        assert data["target_version"] == "99.0.0"
        assert before <= data["started_at"] <= time.time()


def _failure_after(
    tmp_path: Path,
    result: Any = None,
    *,
    version: str = "99.0.0",
    age: float = 30.0,
    marker_text: str | None = None,
) -> tuple[Any, Path]:
    ctrl = _status_ctrl(tmp_path)
    marker = tmp_path / "marker" / "update_pending.json"
    marker.parent.mkdir(exist_ok=True)
    started_at = time.time() - age
    if marker_text is None:
        marker_text = json.dumps({"target_version": version, "started_at": started_at})
    marker.write_text(marker_text, encoding="utf-8")
    if isinstance(result, dict):
        result = dict(result)
        result["finished_at"] = int(started_at) + result.get("finished_at", 10)
        result = json.dumps(result)
    if result is not None:
        (tmp_path / "install" / "update_result.json").write_text(result, encoding="utf-8")
    return ctrl.get_bootstrap()["update_failure"], marker


def test_update_failure_without_marker(tmp_path: Path) -> None:
    assert _status_ctrl(tmp_path).get_bootstrap()["update_failure"] is None


@pytest.mark.parametrize("version", [__version__, "0.0.1"])
def test_update_failure_cleared_once_version_is_reached(tmp_path: Path, version: str) -> None:
    failure, marker = _failure_after(tmp_path, {"ok": False, "error": "x"}, version=version)
    assert failure is None
    assert not marker.exists()


@pytest.mark.parametrize(
    "text",
    ["", "not json", "[]", "{}", '{"target_version": "junk", "started_at": 1}',
     '{"target_version": "99.0.0", "started_at": "soon"}'],
)
def test_update_failure_deletes_malformed_marker(tmp_path: Path, text: str) -> None:
    failure, marker = _failure_after(tmp_path, marker_text=text)
    assert failure is None
    assert not marker.exists()


@pytest.mark.parametrize(
    ("rolled_back", "suffix"), [(True, " The previous version was restored."), (False, "")]
)
def test_update_failure_reports_the_error(tmp_path: Path, rolled_back: bool, suffix: str) -> None:
    failure, marker = _failure_after(
        tmp_path,
        {"ok": False, "error": "sc.exe start\r\nfailed", "rolled_back": rolled_back},
        version="v99.0.0",
    )
    assert failure == {"version": "99.0.0", "message": f"sc.exe start failed.{suffix}"}
    assert marker.exists()


def test_update_failure_trims_long_errors(tmp_path: Path) -> None:
    failure, _ = _failure_after(tmp_path, {"ok": False, "error": "x" * 1000})
    assert len(failure["message"]) <= 201


def test_update_failure_tolerates_clock_slack_and_bom(tmp_path: Path) -> None:
    started = time.time() - 30
    body = json.dumps({"ok": False, "error": "Boom.", "finished_at": int(started) - 1})
    failure, _ = _failure_after(tmp_path, "\ufeff" + body)
    assert failure["message"] == "Boom."


def test_update_failure_generic_when_ok_but_still_old(tmp_path: Path) -> None:
    failure, _ = _failure_after(tmp_path, {"ok": True, "error": ""})
    assert failure == {"version": "99.0.0", "message": "The update did not finish."}


@pytest.mark.parametrize(
    "result",
    [
        None,
        "not json",
        "[]",
        '{"ok": "no", "finished_at": 9999999999}',
        '{"ok": false, "error": "x"}',
        {"ok": False, "error": "stale", "finished_at": -100},
    ],
)
def test_update_failure_without_fresh_result(tmp_path: Path, result: Any) -> None:
    failure, marker = _failure_after(tmp_path, result, age=30)
    assert failure is None
    assert marker.exists()

    failure, _ = _failure_after(tmp_path, result, age=600)
    assert failure == {"version": "99.0.0", "message": "The update did not finish."}


def test_dismiss_update_failure_deletes_marker(tmp_path: Path) -> None:
    failure, marker = _failure_after(tmp_path, {"ok": False, "error": "x"})
    assert failure is not None
    bridge = _JsApiBridge(_status_ctrl(tmp_path))
    assert bridge.dismiss_update_failure() == {"ok": True}
    assert not marker.exists()
    assert bridge.dismiss_update_failure() == {"ok": True}
    assert bridge.get_bootstrap()["update_failure"] is None


def test_default_update_marker_path_is_per_user(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from engine.gui_app import _default_update_marker_path

    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    expected = tmp_path / "WinIRFaceID" / "update_pending.json"
    assert _default_update_marker_path() == expected


def test_failed_scan_photos_setting_and_history_reach_the_service(tmp_path: Path) -> None:
    from engine.service_client import ServiceUnavailableError

    scans = [{"at": "2026-12-22T13:00:00+00:00", "kind": "not_recognized", "new": True, "photo": "AAAA"}]

    class _Store(_FlakyConfigStore):
        cleared = 0

        def view_failed_scans(self) -> list[dict]:
            if self.cleared:
                raise ServiceUnavailableError("gone")
            return scans

        def clear_failed_scans(self) -> None:
            self.cleared += 1

    store = _Store()
    store.online = True
    ctrl = _status_ctrl(tmp_path, store)
    assert ctrl.get_bootstrap()["config"]["save_failed_photos"] is False
    assert ctrl.update_config(0.7, False, False, 3, True)["config"]["save_failed_photos"] is True
    # Other callers that do not know the setting must not turn it off.
    assert ctrl.update_config(0.7, False, False)["config"]["save_failed_photos"] is True

    assert ctrl.view_failed_scans() == {"ok": True, "failed_scans": scans}
    assert ctrl.clear_failed_scans() == {"ok": True}
    assert store.cleared == 1
    assert ctrl.view_failed_scans()["ok"] is False
