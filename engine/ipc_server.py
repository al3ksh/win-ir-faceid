"""Windows Named Pipe IPC server and protocol handler for WinIRFaceID."""

from __future__ import annotations

import json
import logging
import math
import secrets
import threading
import time
from collections import deque
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

import ntsecuritycon
import numpy as np
import pywintypes
import win32api
import win32con
import win32event
import win32file
import win32pipe
import win32security
import winerror

from engine import __version__
from engine.attempts import (
    KIND_CANCELLED,
    KIND_NO_FACE,
    KIND_NOT_RECOGNIZED,
    AttemptLog,
    encode_photo,
)
from engine.hello import challenge_message, parse_public_key, verify_signature
from engine.lockout import LOCKED_OUT_REASON, BiometricLockout
from engine.liveness import TemporalLivenessTracker, check_eyes_open_ir, check_ir_liveness
from engine.recognizer import DEFAULT_MATCH_THRESHOLD, FaceRecognizer, enhance_ir_bgr
from engine.store import (
    ProfileStore,
    ServiceConfig,
    UserProfile,
    clamp_max_failed_attempts,
    clamp_service_threshold,
    load_service_config,
    save_service_config,
)

logger = logging.getLogger(__name__)

PIPE_NAME = r"\\.\pipe\WinIRFaceID"
MAX_MESSAGE_BYTES = 65536
MAX_REQUEST_BYTES = 1024 * 1024
# Longest a client may take to send its request or to read the reply (scans are not limited by it).
CLIENT_IO_TIMEOUT_S = 5.0
DEFAULT_TIMEOUT_MS = 8000
DEFAULT_THRESHOLD = DEFAULT_MATCH_THRESHOLD
DEFAULT_REQUIRED_CONSECUTIVE = 2
MAX_EMBEDDINGS_PER_USER = 32
MAX_EMBEDDING_DIM = 2048
MAX_PASSWORD_CHARS = 256
MAX_SCAN_ID_CHARS = 64
# How long after a password check a face may be added.
ENROLL_GRANT_TTL_S = 300.0
# Time to answer the Windows Hello prompt.
HELLO_CHALLENGE_TTL_S = 120.0
PASSWORD_REJECTED_REASON = "password_rejected"
# Extra time a camera gets to shut down after a scan before it is considered hung.
CAMERA_RELEASE_GRACE_S = 15.0

FILE_FLAG_FIRST_PIPE_INSTANCE = 0x00080000
PIPE_REJECT_REMOTE_CLIENTS = 0x00000008

# Rights granted to ordinary interactive users on the pipe: read/write data, but NOT
# FILE_CREATE_PIPE_INSTANCE (== FILE_APPEND_DATA), so they cannot squat server instances.
PIPE_CLIENT_ACCESS = ntsecuritycon.FILE_GENERIC_READ | ntsecuritycon.FILE_WRITE_DATA

_SID_SYSTEM_STR = "S-1-5-18"


def _current_process_user_sid() -> Any:
    token = win32security.OpenProcessToken(win32api.GetCurrentProcess(), win32con.TOKEN_QUERY)
    try:
        return win32security.GetTokenInformation(token, win32security.TokenUser)[0]
    finally:
        win32api.CloseHandle(token)


def build_pipe_security_attributes(service_mode: bool = False) -> pywintypes.SECURITY_ATTRIBUTES:
    """Build the Named Pipe DACL.

    LocalSystem and Administrators get full control. Authenticated users may connect and
    exchange messages (the server authorizes each command against the caller's identity),
    but are never granted ``FILE_CREATE_PIPE_INSTANCE``. In developer (non-service) mode the
    current user additionally gets full control.
    """
    sd = win32security.SECURITY_DESCRIPTOR()
    acl = win32security.ACL()

    sid_system = win32security.CreateWellKnownSid(win32security.WinLocalSystemSid, None)
    sid_admins = win32security.CreateWellKnownSid(win32security.WinBuiltinAdministratorsSid, None)
    sid_auth_users = win32security.CreateWellKnownSid(win32security.WinAuthenticatedUserSid, None)

    acl.AddAccessAllowedAce(win32security.ACL_REVISION, ntsecuritycon.FILE_ALL_ACCESS, sid_system)
    acl.AddAccessAllowedAce(win32security.ACL_REVISION, ntsecuritycon.FILE_ALL_ACCESS, sid_admins)
    acl.AddAccessAllowedAce(win32security.ACL_REVISION, PIPE_CLIENT_ACCESS, sid_auth_users)

    if not service_mode:
        sid_user = _current_process_user_sid()
        acl.AddAccessAllowedAce(win32security.ACL_REVISION, ntsecuritycon.FILE_ALL_ACCESS, sid_user)

    sd.SetSecurityDescriptorDacl(1, acl, 0)
    sa = win32security.SECURITY_ATTRIBUTES()
    sa.SECURITY_DESCRIPTOR = sd
    sa.bInheritHandle = False
    return sa


def _select_camera(cameras: list[Any]) -> Any | None:
    """Pick the best IR camera descriptor (real IR first, then any IR; never RGB)."""
    if not cameras:
        return None
    for cam in cameras:
        if getattr(cam, "is_ir", False) and not getattr(cam, "is_virtual", False):
            return cam
    for cam in cameras:
        if getattr(cam, "is_ir", False):
            return cam
    return None


class IRFaceVerifier:
    """Executes an active-IR liveness + SFace verification session."""

    def __init__(
        self,
        store: ProfileStore,
        *,
        recognizer: FaceRecognizer | None = None,
        threshold: float = DEFAULT_THRESHOLD,
        required_consecutive: int = DEFAULT_REQUIRED_CONSECUTIVE,
        min_liveness_delta: float = 12.0,
        min_liveness_ratio: float = 1.30,
        require_motion: bool = False,
        require_open_eyes: bool = False,
        min_eye_open_score: float = 0.28,
        camera_discoverer: Callable[[], list[Any]] | None = None,
        worker_factory: Callable[..., Any] | None = None,
        on_camera_hang: Callable[[], None] | None = None,
    ) -> None:
        self.store = store
        self._recognizer = recognizer
        self.threshold = threshold
        self.required_consecutive = max(1, int(required_consecutive))
        self.min_liveness_delta = min_liveness_delta
        self.min_liveness_ratio = min_liveness_ratio
        self.require_motion = bool(require_motion)
        self.require_open_eyes = bool(require_open_eyes)
        self.min_eye_open_score = float(min_eye_open_score)
        self._camera_discoverer = camera_discoverer
        self._worker_factory = worker_factory
        self._on_camera_hang = on_camera_hang
        self._recognizer_lock = threading.Lock()
        self._face_frame: tuple[float, np.ndarray] | None = None

    def take_face_frame(self) -> np.ndarray | None:
        """Hand over the clearest frame with a face from the last scan, and forget it."""
        best, self._face_frame = self._face_frame, None
        return best[1] if best is not None else None

    def _get_recognizer(self) -> FaceRecognizer:
        with self._recognizer_lock:
            if self._recognizer is None:
                self._recognizer = FaceRecognizer()
            return self._recognizer

    def warm_up(self) -> None:
        """Load the models and run one dummy inference so the first real scan is fast.

        OpenCV builds the YuNet / SFace graphs lazily on the first forward pass, which
        otherwise delays the first unlock after boot by a second or two. A scan that
        starts meanwhile simply waits for the lock.
        """
        started = time.monotonic()
        try:
            with self._recognizer_lock:
                if self._recognizer is None:
                    self._recognizer = FaceRecognizer()
                rec = self._recognizer
                blank = np.zeros((480, 640, 3), dtype=np.uint8)
                rec.detect_largest(blank)
                rec._recognizer.feature(np.zeros((112, 112, 3), dtype=np.uint8))
        except Exception as exc:  # warm-up is best effort; verify loads models on demand
            logger.warning("Model warm-up failed: %s", exc)
            return
        logger.info("Face models warmed up in %.1f s.", time.monotonic() - started)

    def _camera_hung(self, detail: str) -> None:
        logger.error("Camera is not responding (%s).", detail)
        if self._on_camera_hang is not None:
            self._on_camera_hang()

    def _watch_camera_release(self, worker: Any) -> None:
        """A camera that is still held long after its scan blocks every later scan."""
        wait_stopped = getattr(worker, "wait_stopped", None)
        if wait_stopped is None or wait_stopped(0):
            return

        def _wait() -> None:
            if not wait_stopped(CAMERA_RELEASE_GRACE_S):
                self._camera_hung("not released after a scan")

        threading.Thread(target=_wait, name="WinIRFaceID-CameraRelease", daemon=True).start()

    def _get_candidates(self, username: str) -> list[UserProfile]:
        clean = username.strip()
        if clean:
            user = self.store.get_user(clean)
            return [user] if (user is not None and user.embeddings) else []
        return [u for u in self.store.list_users() if u.embeddings and not u.password_rejected]

    def _create_worker(self) -> tuple[Any, bool]:
        if self._camera_discoverer is not None:
            cameras = self._camera_discoverer()
        else:
            from engine.ir_camera import discover_cameras

            cameras = discover_cameras()

        cam = _select_camera(cameras)
        if cam is None:
            raise RuntimeError("No camera available")

        is_ir = bool(getattr(cam, "is_ir", False))
        if self._worker_factory is not None:
            worker = self._worker_factory(
                group=cam.group,
                source_id=cam.source_id,
                is_ir=is_ir,
                ir_led_enabled=is_ir,
            )
        else:
            from engine.ir_camera import WinRTCameraWorker

            worker = WinRTCameraWorker(
                group=cam.group,
                source_id=cam.source_id,
                is_ir=is_ir,
                ir_led_enabled=is_ir,
            )
        return worker, is_ir

    def verify(
        self,
        username: str = "",
        timeout_ms: int = DEFAULT_TIMEOUT_MS,
        cancel_event: threading.Event | None = None,
    ) -> dict[str, Any]:
        """Run active IR verification and return a protocol response dictionary."""
        self._face_frame = None
        candidates = self._get_candidates(username)
        if not candidates:
            logger.info("Face scan requested for '%s', who has no enrolled face.", username)
            return {"status": "failed", "reason": "no_enrolled_faces"}

        from engine.ir_camera import CameraHungError

        try:
            recognizer = self._get_recognizer()
            worker, is_ir = self._create_worker()
        except CameraHungError as exc:
            self._camera_hung(str(exc))
            return {"status": "failed", "reason": "camera_error"}
        except Exception as exc:
            logger.error("Failed to initialize recognizer or camera: %s", exc)
            return {"status": "failed", "reason": "camera_error"}

        galleries: list[tuple[UserProfile, list[Any]]] = [
            (profile, profile.embedding_arrays()) for profile in candidates
        ]

        deadline = time.monotonic() + (max(1, int(timeout_ms)) / 1000.0)
        last_timestamp: float | None = None
        consecutive_user: str | None = None
        consecutive_count = 0
        motion_tracker = TemporalLivenessTracker() if self.require_motion else None
        # Both feed the lockout (see _apply_lockout): whether any face reached liveness /
        # matching, and whether the camera delivered any frame pair at all.
        face_detected = False
        frames_seen = False

        try:
            worker.start()

            while time.monotonic() < deadline:
                if cancel_event is not None and cancel_event.is_set():
                    return {
                        "status": "failed",
                        "reason": "cancelled",
                        "face_detected": face_detected,
                        "frames_seen": frames_seen,
                    }

                worker_err = getattr(worker, "error", None)
                if worker_err:
                    logger.error("Camera worker error: %s", worker_err)
                    return {"status": "failed", "reason": "camera_error"}

                if not is_ir:
                    # Non-IR fallback cameras cannot satisfy active IR liveness.
                    return {"status": "failed", "reason": "camera_error"}

                pair = worker.get_ir_pair()
                if pair is None:
                    time.sleep(0.02)
                    continue
                frames_seen = True

                if last_timestamp is not None and pair.timestamp == last_timestamp:
                    time.sleep(0.02)
                    continue
                last_timestamp = pair.timestamp

                eval_frame = pair.diff_bgr if pair.dark_bgr is not None else pair.bright_bgr
                det = recognizer.detect_largest(eval_frame)
                if det is None:
                    enhanced = enhance_ir_bgr(eval_frame)
                    det = recognizer.detect_largest(enhanced)
                    if det is not None:
                        eval_frame = enhanced
                    elif pair.bright_bgr is not None and eval_frame is not pair.bright_bgr:
                        det = recognizer.detect_largest(pair.bright_bgr)
                        if det is not None:
                            eval_frame = pair.bright_bgr
                        else:
                            enhanced_bright = enhance_ir_bgr(pair.bright_bgr)
                            det = recognizer.detect_largest(enhanced_bright)
                            if det is not None:
                                eval_frame = enhanced_bright

                if det is None:
                    consecutive_user = None
                    consecutive_count = 0
                    continue

                face_detected = True
                if self._face_frame is None or det.score > self._face_frame[0]:
                    self._face_frame = (det.score, pair.bright_bgr)
                liveness = check_ir_liveness(
                    pair,
                    det.bbox,
                    min_delta=self.min_liveness_delta,
                    min_ratio=self.min_liveness_ratio,
                )
                if not liveness.passed:
                    consecutive_user = None
                    consecutive_count = 0
                    continue

                motion_frame = pair.diff_bgr if pair.dark_bgr is not None else pair.bright_bgr
                if motion_tracker is not None:
                    motion_ok, _motion_reason = motion_tracker.update(
                        motion_frame,
                        det,
                        timestamp=pair.timestamp,
                    )
                    if not motion_ok:
                        consecutive_user = None
                        consecutive_count = 0
                        continue

                if self.require_open_eyes:
                    eye_res = check_eyes_open_ir(
                        motion_frame,
                        det,
                        min_open_score=self.min_eye_open_score,
                    )
                    if not eye_res.passed:
                        consecutive_user = None
                        consecutive_count = 0
                        continue

                emb = recognizer.extract_embedding(eval_frame, det)

                best_profile: UserProfile | None = None
                best_score = -1.0
                for profile, gallery in galleries:
                    _, score = recognizer.match_against(emb, gallery, threshold=self.threshold)
                    if score > best_score:
                        best_score = score
                        best_profile = profile

                if best_profile is not None and best_score >= self.threshold:
                    if consecutive_user == best_profile.username:
                        consecutive_count += 1
                    else:
                        consecutive_user = best_profile.username
                        consecutive_count = 1

                    if consecutive_count >= self.required_consecutive:
                        try:
                            password = best_profile.resolve_password()
                        except Exception as exc:
                            logger.error("Failed to unwrap stored password: %s", exc)
                            return {"status": "failed", "reason": "credential_error"}
                        return {
                            "status": "matched",
                            "username": best_profile.username,
                            "domain": best_profile.domain,
                            "password": password,
                            "score": round(float(best_score), 4),
                            "liveness_delta": round(float(liveness.delta), 2),
                        }
                else:
                    consecutive_user = None
                    consecutive_count = 0

            return {
                "status": "failed",
                "reason": "timeout",
                "face_detected": face_detected,
                "frames_seen": frames_seen,
            }
        except Exception as exc:
            logger.exception("Unexpected verification error: %s", exc)
            return {"status": "failed", "reason": "camera_error"}
        finally:
            try:
                worker.stop()
            except Exception as stop_exc:
                logger.warning("Error stopping camera worker: %s", stop_exc)
            self._watch_camera_release(worker)


@dataclass(frozen=True)
class ClientIdentity:
    """Windows identity of a connected pipe client, captured via impersonation."""

    sid: str
    username: str
    domain: str
    is_system: bool = False
    privileged: bool = False
    is_admin_member: bool = False


_SID_ADMINS_STR = "S-1-5-32-544"


def _token_is_admin_member(token: Any) -> bool:
    """True if the token lists BUILTIN\\Administrators (enabled or UAC deny-only)."""
    try:
        groups = win32security.GetTokenInformation(token, win32security.TokenGroups)
    except pywintypes.error:
        return False
    for sid, _attrs in groups:
        try:
            if win32security.ConvertSidToStringSid(sid) == _SID_ADMINS_STR:
                return True
        except pywintypes.error:
            continue
    return False


def identify_pipe_client(pipe_handle: Any, *, service_mode: bool) -> ClientIdentity | None:
    """Impersonate the pipe client briefly to learn who it is. Returns None on failure."""
    try:
        win32security.ImpersonateNamedPipeClient(pipe_handle)
    except Exception:
        return None
    try:
        token = win32security.OpenThreadToken(
            win32api.GetCurrentThread(), win32con.TOKEN_QUERY, True
        )
    except Exception:
        token = None
    finally:
        try:
            win32security.RevertToSelf()
        except Exception:
            logger.critical("RevertToSelf failed; terminating to avoid running as client")
            raise SystemExit(1)
    if token is None:
        return None
    try:
        sid = win32security.GetTokenInformation(token, win32security.TokenUser)[0]
        sid_str = win32security.ConvertSidToStringSid(sid)
        is_admin_member = _token_is_admin_member(token)
    except Exception:
        return None
    finally:
        try:
            win32api.CloseHandle(token)
        except Exception:
            pass

    try:
        username, domain, _type = win32security.LookupAccountSid(None, sid)
    except Exception:
        username, domain = "", ""

    is_system = sid_str == _SID_SYSTEM_STR
    privileged = is_system
    if not service_mode and not privileged:
        try:
            privileged = sid_str == win32security.ConvertSidToStringSid(_current_process_user_sid())
        except Exception:
            privileged = False
    return ClientIdentity(
        sid=sid_str,
        username=str(username or ""),
        domain=str(domain or ""),
        is_system=is_system,
        privileged=privileged,
        is_admin_member=is_admin_member or is_system,
    )


def _fail(reason: str) -> dict[str, Any]:
    return {"status": "failed", "reason": reason}


def _public_profile(profile: UserProfile | None) -> dict[str, Any] | None:
    """Profile view safe to hand to its owner: never includes the password."""
    if profile is None:
        return None
    return {
        "username": profile.username,
        "domain": profile.domain,
        "embeddings": profile.embeddings,
        "has_password": profile.has_password,
        "password_rejected": profile.password_rejected,
        "has_hello": bool(profile.hello_key),
        "created_at": profile.created_at,
        "updated_at": profile.updated_at,
        "looks": [dict(look) for look in profile.looks],
    }


def _validate_embeddings(raw: Any) -> list[list[float]] | None:
    if not isinstance(raw, list) or not (1 <= len(raw) <= MAX_EMBEDDINGS_PER_USER):
        return None
    out: list[list[float]] = []
    dim: int | None = None
    for row in raw:
        if not isinstance(row, list) or not (1 <= len(row) <= MAX_EMBEDDING_DIM):
            return None
        if dim is None:
            dim = len(row)
        elif len(row) != dim:
            return None
        vals: list[float] = []
        for v in row:
            if isinstance(v, bool) or not isinstance(v, (int, float)):
                return None
            fv = float(v)
            if not math.isfinite(fv):
                return None
            vals.append(fv)
        out.append(vals)
    return out


def _config_to_dict(cfg: ServiceConfig) -> dict[str, Any]:
    return {
        "threshold": float(cfg.threshold),
        "require_motion": bool(cfg.require_motion),
        "require_open_eyes": bool(cfg.require_open_eyes),
        "max_failed_attempts": int(cfg.max_failed_attempts),
        "save_failed_photos": bool(cfg.save_failed_photos),
    }


class EnrollGrants:
    """One-time permissions to add a face, issued after a Windows password or Hello check.

    Without this, anyone at an unlocked session could add their own face and keep access
    to the account.
    """

    def __init__(self, ttl_s: float = ENROLL_GRANT_TTL_S) -> None:
        self.ttl_s = ttl_s
        self._lock = threading.Lock()
        self._grants: dict[str, tuple[str, float]] = {}
        self._challenges: dict[str, tuple[str, float]] = {}

    def issue(self, sid: str) -> str:
        """Create a grant for *sid*, replacing any earlier one."""
        token = secrets.token_urlsafe(32)
        with self._lock:
            self._grants[sid] = (token, time.monotonic() + self.ttl_s)
        return token

    def is_valid(self, sid: str, token: Any) -> bool:
        if not sid or not isinstance(token, str):
            return False
        with self._lock:
            grant = self._grants.get(sid)
        if grant is None or time.monotonic() >= grant[1]:
            return False
        return secrets.compare_digest(grant[0].encode(), token.encode("utf-8", "replace"))

    def revoke(self, sid: str) -> None:
        with self._lock:
            self._grants.pop(sid, None)

    def new_challenge(self, sid: str) -> str:
        """Start a Windows Hello confirmation for *sid*, replacing any earlier one."""
        challenge = secrets.token_urlsafe(32)
        with self._lock:
            self._challenges[sid] = (challenge, time.monotonic() + HELLO_CHALLENGE_TTL_S)
        return challenge

    def take_challenge(self, sid: str) -> str | None:
        """Hand over the open challenge once; every answer uses it up."""
        with self._lock:
            entry = self._challenges.pop(sid, None)
        return entry[0] if entry is not None and time.monotonic() < entry[1] else None

    def reply_fields(self, sid: str) -> dict[str, Any]:
        return {"enroll_grant": self.issue(sid), "enroll_grant_ttl_s": self.ttl_s}


_MANAGEMENT_COMMANDS = frozenset(
    {
        "profile_get",
        "profile_enroll",
        "profile_set_password",
        "hello_register",
        "hello_challenge",
        "hello_confirm",
        "profile_delete",
        "profile_delete_look",
        "profile_rename_look",
        "config_get",
        "config_set",
        "lockout_status",
        "failed_scans_view",
        "failed_scans_clear",
    }
)


def _handle_management(
    cmd: str,
    msg: dict[str, Any],
    store: ProfileStore,
    verifier: Any | None,
    client: ClientIdentity,
    config_path: Path | str | None,
    store_lock: threading.Lock,
    lockout: BiometricLockout | None = None,
    attempts: AttemptLog | None = None,
    grants: EnrollGrants | None = None,
) -> dict[str, Any]:
    """Self-service commands. Every profile operation is bound to the caller's own account."""
    if cmd == "config_get":
        return {"status": "ok", "config": _config_to_dict(load_service_config(config_path))}

    if cmd == "config_set":
        # Global security settings: only members of BUILTIN\Administrators may change them.
        if not (client.privileged or client.is_admin_member):
            return _fail("forbidden")
        with store_lock:
            cfg = load_service_config(config_path)
            if "threshold" in msg:
                raw = msg["threshold"]
                if isinstance(raw, bool) or not isinstance(raw, (int, float)):
                    return _fail("bad_request")
                cfg.threshold = clamp_service_threshold(float(raw))
            for key in ("require_motion", "require_open_eyes", "save_failed_photos"):
                if key in msg:
                    if not isinstance(msg[key], bool):
                        return _fail("bad_request")
                    setattr(cfg, key, msg[key])
            if "max_failed_attempts" in msg:
                raw_limit = msg["max_failed_attempts"]
                if isinstance(raw_limit, bool) or not isinstance(raw_limit, int):
                    return _fail("bad_request")
                cfg.max_failed_attempts = clamp_max_failed_attempts(raw_limit)
            save_service_config(cfg, config_path)
        if verifier is not None:
            for attr in ("threshold", "require_motion", "require_open_eyes"):
                if hasattr(verifier, attr):
                    setattr(verifier, attr, getattr(cfg, attr))
        return {"status": "ok", "config": _config_to_dict(cfg)}

    username = client.username.strip()
    if not username or client.is_system:
        return _fail("forbidden")

    if cmd == "lockout_status":
        limit = load_service_config(config_path).max_failed_attempts
        state = lockout.status(username) if lockout is not None and limit > 0 else {}
        return {
            "status": "ok",
            "locked": bool(state.get("locked", False)),
            "failed_attempts": int(state.get("failed_attempts", 0)),
            "max_failed_attempts": int(limit),
            "failed_scans": attempts.summary(username, client.sid) if attempts is not None else None,
        }

    if cmd == "failed_scans_view":
        return {
            "status": "ok",
            "failed_scans": attempts.view(username, client.sid) if attempts is not None else [],
        }

    if cmd == "failed_scans_clear":
        if attempts is not None:
            attempts.clear(username, client.sid)
        return {"status": "ok"}

    with store_lock:
        existing = store.get_user(username)
        if existing is not None and existing.sid and existing.sid != client.sid:
            return _fail("forbidden")

        if cmd == "profile_get":
            return {"status": "ok", "username": username, "profile": _public_profile(existing)}

        if cmd == "profile_enroll":
            if grants is None or not grants.is_valid(client.sid, msg.get("grant")):
                return _fail("auth_required")
            embeddings = _validate_embeddings(msg.get("embeddings"))
            if embeddings is None:
                return _fail("bad_request")
            append = msg.get("append", True)
            if not isinstance(append, bool):
                return _fail("bad_request")
            current = len(existing.embeddings) if (existing is not None and append) else 0
            if current + len(embeddings) > MAX_EMBEDDINGS_PER_USER:
                return _fail("too_many_samples")
            if append and existing is not None and existing.embeddings:
                if len(existing.embeddings[0]) != len(embeddings[0]):
                    return _fail("bad_request")
            profile = store.upsert_embeddings(username, embeddings, append=append, sid=client.sid)
            grants.revoke(client.sid)
            logger.info("Face samples saved for %s (append=%s)", username, append)
            return {"status": "ok", "username": username, "profile": _public_profile(profile)}

        if cmd == "profile_set_password":
            password = msg.get("password")
            domain = msg.get("domain", ".")
            if not isinstance(password, str) or not password or len(password) > MAX_PASSWORD_CHARS:
                return _fail("bad_request")
            if not isinstance(domain, str) or len(domain) > 256:
                return _fail("bad_request")
            rejected = _validate_logon_password(username, domain or ".", password, client.sid)
            if rejected and rejected != PASSWORD_UNVERIFIED:
                return _fail(rejected)
            # "Could not check" is not proof of identity: then only the password that is
            # already stored (or the very first one) allows adding a face.
            may_enroll = not rejected or _matches_stored_password(existing, password)
            profile = store.set_credentials(username, password, domain=domain or ".", sid=client.sid)
            response = {"status": "ok", "username": username, "profile": _public_profile(profile)}
            if may_enroll and grants is not None and client.sid:
                response.update(grants.reply_fields(client.sid))
            return response

        if cmd == "hello_register":
            # Trusting a new key is as strong as adding a face, so it needs the same proof.
            if grants is None or not grants.is_valid(client.sid, msg.get("grant")):
                return _fail("auth_required")
            if existing is None or parse_public_key(msg.get("public_key")) is None:
                return _fail("bad_request")
            profile = store.set_hello_key(username, msg["public_key"])
            logger.info("Windows Hello confirmation turned on for %s", username)
            return {"status": "ok", "username": username, "profile": _public_profile(profile)}

        if cmd == "hello_challenge":
            if grants is None or not client.sid or existing is None or not existing.hello_key:
                return _fail("hello_not_set")
            return {"status": "ok", "challenge": grants.new_challenge(client.sid), "sid": client.sid}

        if cmd == "hello_confirm":
            challenge = grants.take_challenge(client.sid) if grants is not None else None
            if challenge is None or existing is None or not verify_signature(
                existing.hello_key, challenge_message(client.sid, challenge), msg.get("signature")
            ):
                logger.warning("Windows Hello confirmation refused for %s", username)
                return _fail("hello_failed")
            return {"status": "ok", **grants.reply_fields(client.sid)}

        if cmd == "profile_delete_look":
            look_id = msg.get("look_id")
            if not isinstance(look_id, str) or not look_id or len(look_id) > 64:
                return _fail("bad_request")
            if existing is None:
                return _fail("not_found")
            try:
                profile = store.delete_look(username, look_id)
            except KeyError:
                return _fail("not_found")
            except ValueError:
                return _fail("last_look")
            return {"status": "ok", "username": username, "profile": _public_profile(profile)}

        if cmd == "profile_rename_look":
            look_id = msg.get("look_id")
            label = msg.get("label")
            if (
                not isinstance(look_id, str)
                or not look_id
                or len(look_id) > 64
                or not isinstance(label, str)
            ):
                return _fail("bad_request")
            clean_label = label.strip()
            if not clean_label or len(clean_label) > 32:
                return _fail("bad_request")
            if existing is None:
                return _fail("not_found")
            try:
                profile = store.rename_look(username, look_id, clean_label)
            except KeyError:
                return _fail("not_found")
            except ValueError:
                return _fail("bad_request")
            return {"status": "ok", "username": username, "profile": _public_profile(profile)}

        if cmd == "profile_delete":
            removed = store.delete_user(username)
            if attempts is not None:
                attempts.clear(username, client.sid)
            return {"status": "ok", "username": username, "deleted": bool(removed)}

    return _fail("bad_request")


# LogonUser results that prove the password is wrong / unusable. Any other failure (for
# example a policy that denies network logons) means "could not verify" and is not
# treated as a bad password, so such machines are not locked out of the feature.
_LOGON_REJECT_REASONS = {
    winerror.ERROR_LOGON_FAILURE: "invalid_password",
    winerror.ERROR_ACCOUNT_LOCKED_OUT: "account_locked",
    winerror.ERROR_PASSWORD_EXPIRED: "password_expired",
    winerror.ERROR_PASSWORD_MUST_CHANGE: "password_expired",
    winerror.ERROR_ACCOUNT_DISABLED: "account_disabled",
}
PASSWORD_UNVERIFIED = "unverified"


def _validate_logon_password(
    username: str, domain: str, password: str, sid: str = ""
) -> str | None:
    """Check *password* with LogonUserW before storing it.

    Returns ``None`` only if Windows accepted the credentials (for the account *sid*, when
    given), ``PASSWORD_UNVERIFIED`` if they could not be checked, otherwise a failure
    reason. A wrong password stored here would only surface at the lock screen.
    """
    token = None
    # Some PCs deny network logons by policy; an interactive logon can still be checked there.
    for logon_type in (win32con.LOGON32_LOGON_NETWORK, win32con.LOGON32_LOGON_INTERACTIVE):
        try:
            token = win32security.LogonUser(
                username, domain or ".", password, logon_type, win32con.LOGON32_PROVIDER_DEFAULT
            )
            break
        except pywintypes.error as exc:
            reason = _LOGON_REJECT_REASONS.get(exc.winerror)
            if reason is not None:
                return reason
            logger.warning("Could not verify password for %s (error %s)", username, exc.winerror)
            if exc.winerror != winerror.ERROR_LOGON_TYPE_NOT_GRANTED:
                break
    if token is None:
        return PASSWORD_UNVERIFIED
    try:
        if sid:
            owner = win32security.GetTokenInformation(token, win32security.TokenUser)[0]
            if win32security.ConvertSidToStringSid(owner) != sid:
                return "wrong_account"
    finally:
        token.Close()
    return None


def _matches_stored_password(profile: UserProfile | None, password: str) -> bool:
    """True if *password* is the stored one, or if none is stored yet."""
    if profile is None or not profile.has_password:
        return True
    try:
        stored = profile.resolve_password()
    except Exception as exc:
        logger.warning("Could not read the stored password: %s", exc)
        return False
    return secrets.compare_digest(stored.encode("utf-8"), password.encode("utf-8"))


_DEFAULT_STORE_LOCK = threading.Lock()


def _apply_lockout(
    result: Any,
    lockout: BiometricLockout | None,
    max_attempts: int,
    username: str,
    manual: bool,
    on_failure: Callable[[str], None] | None = None,
) -> Any:
    """Update the failed-scan counter from a verify result and strip internal fields.

    ``on_failure`` is called with the kind of every failed scan that counts as an attempt,
    even while the lockout is turned off.
    """
    if not isinstance(result, dict):
        return result
    face_detected = bool(result.pop("face_detected", False))
    frames_seen = bool(result.pop("frames_seen", False))
    lockout_on = lockout is not None and max_attempts > 0
    status = result.get("status")
    reason = result.get("reason")
    if status == "matched":
        if not lockout_on:
            return result
        matched = str(result.get("username", ""))
        # A request without a username can match an account that is locked.
        if lockout.is_locked(matched):
            logger.info("Face scan matched '%s', who is locked out.", matched)
            return _fail(LOCKED_OUT_REASON)
        logger.info("Face scan matched '%s'.", matched)
        lockout.record_success(matched)
        return result
    if status != "failed":
        return result
    if reason not in ("timeout", "cancelled"):
        logger.info("Face scan failed (%s); not counted toward lockout.", reason)
        return result

    if face_detected:
        case = "face seen"
        kind = KIND_CANCELLED if reason == "cancelled" else KIND_NOT_RECOGNIZED
    elif reason == "timeout" and manual and frames_seen:
        case = "manual retry, no face seen"
        kind = KIND_NO_FACE
    else:
        if not frames_seen:
            why = "no camera frames"
        elif not manual:
            why = "automatic scan, no face seen"
        else:
            why = "cancelled, no face seen"
        logger.info("Face scan failed (%s, %s); not counted toward lockout.", reason, why)
        return result

    if on_failure is not None:
        on_failure(kind)
    if not lockout_on:
        return result
    locked = lockout.record_failure(username, max_attempts)
    logger.info(
        "Face scan failed for '%s' (%s, %s); failed scans %d/%d.",
        username,
        reason,
        case,
        lockout.status(username)["failed_attempts"],
        max_attempts,
    )
    if locked:
        # The scan that hits the limit already reports the lockout to the tile.
        return _fail(LOCKED_OUT_REASON)
    return result


def _record_attempt(
    attempts: AttemptLog, profile: UserProfile | None, username: str, kind: str, frame: Any
) -> None:
    """Add a failed scan to the history. Never lets a problem there affect the sign-in."""
    try:
        photo = encode_photo(frame) if frame is not None else None
    except Exception as exc:
        logger.warning("Could not encode the photo of a failed scan: %s", exc)
        photo = None
    try:
        attempts.record(username, kind, sid=profile.sid if profile is not None else "", photo=photo)
    except Exception as exc:
        logger.error("Could not save the failed scan to the history: %s", exc)


class ScanCancels:
    """Cancel flags of running and queued scans, so one tile never stops another's scan."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._scans: list[tuple[str, threading.Event]] = []
        self._running: threading.Event | None = None
        # Cancels that overtook their verify request on another connection.
        self._early: deque[str] = deque(maxlen=32)
        self._closed = False

    def begin(self, scan_id: str) -> threading.Event:
        event = threading.Event()
        with self._lock:
            if self._closed:
                event.set()
            elif scan_id and scan_id in self._early:
                self._early.remove(scan_id)
                event.set()
            self._scans.append((scan_id, event))
        return event

    def set_running(self, event: threading.Event | None) -> None:
        with self._lock:
            self._running = event

    def end(self, event: threading.Event) -> None:
        with self._lock:
            self._scans = [s for s in self._scans if s[1] is not event]

    def cancel(self, scan_id: str) -> None:
        """Cancel one scan; without an ID (older tile) the one using the camera."""
        with self._lock:
            if not scan_id:
                if self._running is not None:
                    self._running.set()
                return
            events = [event for sid, event in self._scans if sid == scan_id]
            for event in events:
                event.set()
            if not events:
                self._early.append(scan_id)

    def close(self) -> None:
        with self._lock:
            self._closed = True
            for _sid, event in self._scans:
                event.set()


def _scan_id(msg: dict[str, Any]) -> str:
    raw = msg.get("scan_id", "")
    return raw if isinstance(raw, str) and len(raw) <= MAX_SCAN_ID_CHARS else ""


def handle_request(
    msg: dict[str, Any],
    store: ProfileStore,
    verifier: Any | None = None,
    cancel_event: threading.Event | None = None,
    *,
    client: ClientIdentity | None = None,
    config_path: Path | str | None = None,
    store_lock: threading.Lock | None = None,
    lockout: BiometricLockout | None = None,
    cancels: ScanCancels | None = None,
    attempts: AttemptLog | None = None,
    grants: EnrollGrants | None = None,
) -> dict[str, Any]:
    """Handle one parsed IPC request dictionary and return a response dictionary.

    ``client`` is the authenticated pipe caller. ``None`` means a trusted in-process
    caller (unit tests, CLI); such callers are treated as privileged but cannot use the
    per-user management commands, which need a Windows identity to bind to.
    """
    if not isinstance(msg, dict):
        return _fail("bad_request")

    cmd = msg.get("cmd")
    if not isinstance(cmd, str):
        return _fail("bad_request")

    privileged = client is None or client.privileged

    if cmd == "ping":
        response: dict[str, Any] = {"status": "ok", "version": __version__}
        if privileged:
            response["enrolled_users"] = [u.username for u in store.list_users() if u.embeddings]
        return response

    if cmd == "cancel":
        if not privileged:
            return _fail("forbidden")
        if cancels is not None:
            cancels.cancel(_scan_id(msg))
        elif cancel_event is not None:
            cancel_event.set()
        return {"status": "ok"}

    if cmd == "password_rejected":
        # Sent by the tile when Windows refuses the password it submitted.
        if not privileged:
            return _fail("forbidden")
        username = msg.get("username")
        if not isinstance(username, str) or not username.strip():
            return _fail("bad_request")
        with store_lock or _DEFAULT_STORE_LOCK:
            known = store.mark_password_rejected(username)
        if not known:
            return _fail("not_found")
        logger.warning(
            "Windows refused the saved password of '%s'; Face ID is paused until a new one is saved.",
            username,
        )
        return {"status": "ok"}

    if cmd == "verify":
        # Only LocalSystem (the credential provider inside LogonUI) may receive passwords.
        if not privileged:
            return _fail("forbidden")
        username = msg.get("username", "")
        if username is None:
            username = ""
        if not isinstance(username, str):
            return _fail("bad_request")

        raw_timeout = msg.get("timeout_ms", DEFAULT_TIMEOUT_MS)
        if isinstance(raw_timeout, bool) or not isinstance(raw_timeout, (int, float)):
            return _fail("bad_request")
        timeout_ms = int(raw_timeout)
        if timeout_ms <= 0:
            return _fail("bad_request")
        timeout_ms = min(timeout_ms, 60000)

        # True only when the user pressed the tile's retry button.
        manual = msg.get("manual", False)
        if not isinstance(manual, bool):
            return _fail("bad_request")

        max_attempts = 0
        if lockout is not None:
            max_attempts = load_service_config(config_path).max_failed_attempts
            if max_attempts > 0 and lockout.is_locked(username):
                return _fail(LOCKED_OUT_REASON)

        # Submitting a refused password again could lock the Windows account.
        profile = store.get_user(username)
        if profile is not None and profile.password_rejected:
            return _fail(PASSWORD_REJECTED_REASON)

        active_verifier = verifier if verifier is not None else IRFaceVerifier(store)
        if hasattr(active_verifier, "verify"):
            result = active_verifier.verify(
                username=username,
                timeout_ms=timeout_ms,
                cancel_event=cancel_event,
            )
        elif callable(active_verifier):
            result = active_verifier(
                username=username,
                timeout_ms=timeout_ms,
                cancel_event=cancel_event,
            )
        else:
            return _fail("camera_error")
        take_frame = getattr(active_verifier, "take_face_frame", None)
        frame = take_frame() if callable(take_frame) else None

        def _on_failure(kind: str) -> None:
            if attempts is not None:
                keep = load_service_config(config_path).save_failed_photos
                _record_attempt(attempts, profile, username, kind, frame if keep else None)

        return _apply_lockout(result, lockout, max_attempts, username, manual, _on_failure)

    if cmd in _MANAGEMENT_COMMANDS:
        if client is None:
            return _fail("forbidden")
        try:
            return _handle_management(
                cmd,
                msg,
                store,
                verifier,
                client,
                config_path,
                store_lock or _DEFAULT_STORE_LOCK,
                lockout,
                attempts,
                grants,
            )
        except Exception as exc:
            logger.exception("Management command '%s' failed: %s", cmd, exc)
            return _fail("internal_error")

    return _fail("bad_request")


def handle_raw_message(
    raw: str | bytes,
    store: ProfileStore,
    verifier: Any | None = None,
    cancel_event: threading.Event | None = None,
    *,
    client: ClientIdentity | None = None,
    config_path: Path | str | None = None,
) -> dict[str, Any]:
    """Parse a raw UTF-8 JSON line and dispatch it through ``handle_request``."""
    try:
        text = raw.decode("utf-8") if isinstance(raw, (bytes, bytearray)) else raw
        parsed = json.loads(text)
    except (UnicodeDecodeError, json.JSONDecodeError):
        return _fail("bad_request")
    if not isinstance(parsed, dict):
        return _fail("bad_request")
    return handle_request(
        parsed, store=store, verifier=verifier, cancel_event=cancel_event,
        client=client, config_path=config_path,
    )


class NamedPipeServer:
    """Multi-client Windows Named Pipe IPC server on ``\\\\.\\pipe\\WinIRFaceID``."""

    def __init__(
        self,
        pipe_name: str = PIPE_NAME,
        *,
        store: ProfileStore | None = None,
        verifier: Any | None = None,
        service_mode: bool = False,
        config_path: Path | str | None = None,
        lockout: BiometricLockout | None = None,
        attempts: AttemptLog | None = None,
    ) -> None:
        self.pipe_name = pipe_name
        self.lockout = lockout
        self.attempts = attempts
        self.store = store if store is not None else ProfileStore(local_machine=service_mode)
        self.verifier = verifier if verifier is not None else IRFaceVerifier(self.store)
        self.service_mode = service_mode
        self.config_path = config_path

        self._stop_event = threading.Event()
        self._win_stop_event = win32event.CreateEvent(None, True, False, None)
        self._verify_lock = threading.Lock()
        self._store_lock = threading.Lock()
        self._cancels = ScanCancels()
        self._grants = EnrollGrants()
        self._sa = build_pipe_security_attributes(service_mode=service_mode)
        self._first_instance = True

    def stop(self) -> None:
        """Signal the server accept loop and any active verification to stop."""
        self._stop_event.set()
        self._cancels.close()
        win32event.SetEvent(self._win_stop_event)

    def close(self) -> None:
        """Release Win32 event handles."""
        self.stop()
        if self._win_stop_event:
            win32api.CloseHandle(self._win_stop_event)
            self._win_stop_event = None

    def _create_pipe_instance(self) -> Any:
        open_mode = win32pipe.PIPE_ACCESS_DUPLEX | win32file.FILE_FLAG_OVERLAPPED
        if self._first_instance:
            # Fail loudly if another process already owns this pipe name (squatting).
            open_mode |= FILE_FLAG_FIRST_PIPE_INSTANCE
        handle = win32pipe.CreateNamedPipe(
            self.pipe_name,
            open_mode,
            win32pipe.PIPE_TYPE_BYTE
            | win32pipe.PIPE_READMODE_BYTE
            | win32pipe.PIPE_WAIT
            | PIPE_REJECT_REMOTE_CLIENTS,
            win32pipe.PIPE_UNLIMITED_INSTANCES,
            MAX_MESSAGE_BYTES,
            MAX_MESSAGE_BYTES,
            0,
            self._sa,
        )
        self._first_instance = False
        return handle

    def _wait_io(self, pipe_handle: Any, ov: Any, deadline: float) -> bool:
        """Wait for pending I/O. False (and the I/O is cancelled) on shutdown or timeout."""
        remaining_ms = max(0, int((deadline - time.monotonic()) * 1000))
        wait_rc = win32event.WaitForMultipleObjects(
            [ov.hEvent, self._win_stop_event], False, remaining_ms
        )
        if wait_rc == win32event.WAIT_OBJECT_0:
            return True
        win32file.CancelIo(pipe_handle)
        try:
            # The kernel owns the buffer until the cancelled I/O has completed.
            win32file.GetOverlappedResult(pipe_handle, ov, True)
        except pywintypes.error:
            pass
        return False

    def _wait_until_client_closes(self, pipe_handle: Any) -> None:
        """Let the client read the reply before disconnecting, which would discard it.

        ``FlushFileBuffers`` would do the same, but blocks forever on a client that never reads.
        """
        deadline = time.monotonic() + CLIENT_IO_TIMEOUT_S
        io_event = win32event.CreateEvent(None, True, False, None)
        read_buf = win32file.AllocateReadBuffer(4096)
        try:
            while time.monotonic() < deadline:
                win32event.ResetEvent(io_event)
                ov = pywintypes.OVERLAPPED()
                ov.hEvent = io_event
                hr, _ = win32file.ReadFile(pipe_handle, read_buf, ov)
                if hr == winerror.ERROR_IO_PENDING and not self._wait_io(pipe_handle, ov, deadline):
                    return
                win32file.GetOverlappedResult(pipe_handle, ov, True)
        except pywintypes.error:
            return  # The client closed its end.
        finally:
            win32api.CloseHandle(io_event)

    def _overlapped_read_line(self, pipe_handle: Any) -> bytes | None:
        deadline = time.monotonic() + CLIENT_IO_TIMEOUT_S
        io_event = win32event.CreateEvent(None, True, False, None)
        read_buf = win32file.AllocateReadBuffer(4096)
        buf = bytearray()
        try:
            while len(buf) < MAX_REQUEST_BYTES:
                win32event.ResetEvent(io_event)
                ov = pywintypes.OVERLAPPED()
                ov.hEvent = io_event
                try:
                    hr, _ = win32file.ReadFile(pipe_handle, read_buf, ov)
                except pywintypes.error as exc:
                    if exc.winerror in (
                        winerror.ERROR_BROKEN_PIPE,
                        winerror.ERROR_PIPE_NOT_CONNECTED,
                    ):
                        break
                    raise

                if hr == winerror.ERROR_IO_PENDING and not self._wait_io(pipe_handle, ov, deadline):
                    return None
                try:
                    n_read = win32file.GetOverlappedResult(pipe_handle, ov, True)
                except pywintypes.error as exc:
                    if exc.winerror in (
                        winerror.ERROR_BROKEN_PIPE,
                        winerror.ERROR_PIPE_NOT_CONNECTED,
                    ):
                        break
                    raise

                if n_read <= 0:
                    break
                chunk = bytes(read_buf[:n_read])
                buf.extend(chunk)
                if b"\n" in chunk:
                    break
            return bytes(buf)
        finally:
            win32api.CloseHandle(io_event)

    def _overlapped_write_all(self, pipe_handle: Any, data: bytes) -> None:
        io_event = win32event.CreateEvent(None, True, False, None)
        try:
            ov = pywintypes.OVERLAPPED()
            ov.hEvent = io_event
            hr, _ = win32file.WriteFile(pipe_handle, data, ov)
            deadline = time.monotonic() + CLIENT_IO_TIMEOUT_S
            if hr == winerror.ERROR_IO_PENDING and not self._wait_io(pipe_handle, ov, deadline):
                return
            win32file.GetOverlappedResult(pipe_handle, ov, True)
        finally:
            win32api.CloseHandle(io_event)

    def _identify(self, pipe_handle: Any) -> ClientIdentity:
        try:
            ident = identify_pipe_client(pipe_handle, service_mode=self.service_mode)
        except SystemExit:
            raise
        except Exception:
            ident = None
        if ident is None:
            # Unknown caller: least privilege, no identity to bind management commands to.
            return ClientIdentity(sid="", username="", domain="")
        return ident

    def _run_verify(self, msg: dict[str, Any], kwargs: dict[str, Any]) -> dict[str, Any]:
        """Run one scan at a time; a scan cancelled while queued never uses the camera."""
        cancel_event = self._cancels.begin(_scan_id(msg))
        try:
            with self._verify_lock:
                if cancel_event.is_set():
                    return _fail("cancelled")
                self._cancels.set_running(cancel_event)
                try:
                    return handle_request(msg, cancel_event=cancel_event, **kwargs)
                finally:
                    self._cancels.set_running(None)
        finally:
            self._cancels.end(cancel_event)

    def _handle_client(self, pipe_handle: Any) -> None:
        try:
            raw_data = self._overlapped_read_line(pipe_handle)
            if raw_data is None:
                return

            line = raw_data.split(b"\n", 1)[0].strip()
            if not line:
                response = _fail("bad_request")
            else:
                try:
                    parsed = json.loads(line.decode("utf-8"))
                except (UnicodeDecodeError, json.JSONDecodeError):
                    parsed = None

                if not isinstance(parsed, dict):
                    response = _fail("bad_request")
                else:
                    client = self._identify(pipe_handle)
                    kwargs: dict[str, Any] = dict(
                        store=self.store,
                        verifier=self.verifier,
                        cancels=self._cancels,
                        client=client,
                        config_path=self.config_path,
                        store_lock=self._store_lock,
                        lockout=self.lockout,
                        attempts=self.attempts,
                        grants=self._grants,
                    )
                    if parsed.get("cmd") == "verify" and client.privileged:
                        response = self._run_verify(parsed, kwargs)
                    else:
                        response = handle_request(parsed, **kwargs)

            payload = (json.dumps(response, ensure_ascii=True) + "\n").encode("utf-8")
            self._overlapped_write_all(pipe_handle, payload)
            self._wait_until_client_closes(pipe_handle)
        except pywintypes.error as exc:
            if getattr(exc, "winerror", None) in (109, 232):
                logger.debug("Pipe client disconnected cleanly (winerror=%s)", exc.winerror)
            else:
                logger.exception("Pipe client error: %s", exc)
        except Exception as exc:
            logger.exception("Pipe client error: %s", exc)
        finally:
            try:
                win32pipe.DisconnectNamedPipe(pipe_handle)
            except Exception:
                pass
            try:
                win32file.CloseHandle(pipe_handle)
            except Exception:
                pass

    def _wait_for_connection(self, pipe_handle: Any) -> bool | None:
        """Wait for a client on ``pipe_handle``. True=connected, False=retry, None=stopping."""
        connect_event = win32event.CreateEvent(None, True, False, None)
        overlapped = pywintypes.OVERLAPPED()
        overlapped.hEvent = connect_event
        try:
            try:
                rc = win32pipe.ConnectNamedPipe(pipe_handle, overlapped)
            except pywintypes.error as exc:
                rc = exc.winerror

            if rc == 0 or rc == winerror.ERROR_PIPE_CONNECTED:
                return True
            if rc == winerror.ERROR_IO_PENDING:
                wait_rc = win32event.WaitForMultipleObjects(
                    [connect_event, self._win_stop_event],
                    False,
                    win32event.INFINITE,
                )
                if wait_rc == win32event.WAIT_OBJECT_0:
                    try:
                        win32pipe.GetOverlappedResult(pipe_handle, overlapped, True)
                    except pywintypes.error:
                        return False
                    return True
                win32file.CancelIo(pipe_handle)
                return None
            if rc == winerror.ERROR_NO_DATA:
                return False
            raise pywintypes.error(rc, "ConnectNamedPipe", "Failed to accept pipe client")
        finally:
            win32api.CloseHandle(connect_event)

    def serve_forever(self) -> None:
        """Accept Named Pipe connections until ``stop()`` is called.

        A listening instance always exists: the next instance is created *before* the
        connected one is handed to its worker thread, so there is no window in which
        another process could create a rogue instance under our pipe name.
        """
        logger.info("WinIRFaceID IPC server listening on %s", self.pipe_name)
        pipe_handle = self._create_pipe_instance()
        try:
            while not self._stop_event.is_set():
                state = self._wait_for_connection(pipe_handle)
                if state is None:
                    break
                if state is False:
                    try:
                        win32pipe.DisconnectNamedPipe(pipe_handle)
                    except pywintypes.error:
                        pass
                    continue

                connected_handle = pipe_handle
                try:
                    pipe_handle = self._create_pipe_instance()
                except Exception:
                    pipe_handle = None
                    self._handle_client(connected_handle)
                    raise
                threading.Thread(
                    target=self._handle_client,
                    args=(connected_handle,),
                    daemon=True,
                ).start()
        finally:
            if pipe_handle is not None:
                try:
                    win32file.CloseHandle(pipe_handle)
                except Exception:
                    pass
