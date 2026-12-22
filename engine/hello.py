"""Windows Hello (PIN / fingerprint) as proof that the account owner is at the PC.

The app signs a one-time challenge from the service with a key that Windows releases only
after a Hello prompt. The service checks the signature itself, so it never has to trust the
app's word that the prompt succeeded.

The verification half has no Windows dependencies; the Hello half runs in the user's session
and reaches WinRT through pythonnet, which pywebview already brings along.
"""

from __future__ import annotations

import base64
import binascii
import ctypes
import hashlib
import hmac
import logging
import os
import struct
from ctypes import wintypes
from typing import Any

logger = logging.getLogger(__name__)

KEY_NAME = "WinIRFaceID-add-face"
PROMPT_TIMEOUT_S = 100.0
MAX_KEY_CHARS = 1024
MAX_SIGNATURE_CHARS = 1024

_MESSAGE_PREFIX = b"WinIRFaceID add face v1"
_SHA256_DIGEST_INFO = bytes.fromhex("3031300d060960864801650304020105000420")
_RSA_PUBLIC_MAGIC = 0x31415352  # "RSA1"


def challenge_message(sid: str, challenge: str) -> bytes:
    """Bytes to sign: bound to this purpose, one account and one challenge."""
    return b"\0".join((_MESSAGE_PREFIX, sid.encode("utf-8"), challenge.encode("utf-8")))


# ---- service side --------------------------------------------------------------------


def _b64(text: Any, limit: int) -> bytes | None:
    if not isinstance(text, str) or not text or len(text) > limit:
        return None
    try:
        return base64.b64decode(text, validate=True)
    except (binascii.Error, ValueError):
        return None


def parse_public_key(text: Any) -> tuple[int, int] | None:
    """Return ``(modulus, exponent)`` of a base64 BCRYPT_RSAPUBLIC_BLOB, or ``None``."""
    blob = _b64(text, MAX_KEY_CHARS)
    if blob is None or len(blob) < 24:
        return None
    magic, bits, exp_len, mod_len, prime1, prime2 = struct.unpack_from("<6I", blob)
    if magic != _RSA_PUBLIC_MAGIC or prime1 or prime2 or len(blob) != 24 + exp_len + mod_len:
        return None
    exponent = int.from_bytes(blob[24:24 + exp_len], "big")
    modulus = int.from_bytes(blob[24 + exp_len:], "big")
    if exponent != 65537 or not 2048 <= bits <= 4096 or modulus.bit_length() != bits:
        return None
    return modulus, exponent


def verify_signature(public_key: Any, message: bytes, signature: Any) -> bool:
    """Check an RSASSA-PKCS1-v1_5 / SHA-256 signature by comparing the whole padded block."""
    key = parse_public_key(public_key)
    raw = _b64(signature, MAX_SIGNATURE_CHARS)
    if key is None or raw is None:
        return False
    modulus, exponent = key
    size = (modulus.bit_length() + 7) // 8
    value = int.from_bytes(raw, "big")
    if len(raw) != size or value >= modulus:
        return False
    tail = _SHA256_DIGEST_INFO + hashlib.sha256(message).digest()
    expected = b"\x00\x01" + b"\xff" * (size - len(tail) - 3) + b"\x00" + tail
    return hmac.compare_digest(pow(value, exponent, modulus).to_bytes(size, "big"), expected)


# ---- app side ------------------------------------------------------------------------


class HelloError(Exception):
    """Windows Hello did not confirm the user. ``reason`` is a stable code."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


_STATUS_REASONS = {
    2: "hello_key_missing",
    3: "hello_cancelled",
    4: "hello_cancelled",  # the user chose the password instead
    6: "hello_locked",
}
_BCRYPT_PUBLIC_KEY = 2
_REPLACE_EXISTING = 0


class WindowsHello:
    """Thin wrapper around WinRT ``KeyCredentialManager``. Calls block; use a worker thread."""

    def __init__(self) -> None:
        self._manager: Any = None

    def _load(self) -> None:
        if self._manager is not None:
            return
        import clr
        import System

        clr.AddReference("System.Runtime.WindowsRuntime")
        self._system = System
        assembly = (
            "System.Runtime.WindowsRuntime, Version=4.0.0.0, Culture=neutral, "
            "PublicKeyToken=b77a5c561934e089"
        )
        extensions = System.Type.GetType(f"System.WindowsRuntimeSystemExtensions, {assembly}", True)
        self._as_task = next(
            m
            for m in extensions.GetMethods()
            if m.Name == "AsTask"
            and m.IsGenericMethod
            and len(m.GetParameters()) == 1
            and m.GetParameters()[0].ParameterType.Name == "IAsyncOperation`1"
        )
        self._buffers = System.Type.GetType(
            "System.Runtime.InteropServices.WindowsRuntime.WindowsRuntimeBufferExtensions, " + assembly,
            True,
        )
        self._manager = self._winrt("Windows.Security.Credentials.KeyCredentialManager")

    def _winrt(self, name: str) -> Any:
        return self._system.Type.GetType(f"{name}, Windows, ContentType=WindowsRuntime", True)

    def _invoke(self, owner: Any, target: Any, name: str, *args: Any) -> Any:
        """Call the overload of *name* that takes exactly these arguments."""
        types = self._system.Array[self._system.Type]([t for t, _a in args])
        method = owner.GetMethod(name, types)
        if method is None:
            raise HelloError("hello_unavailable")
        return method.Invoke(target, self._system.Array[self._system.Object]([a for _t, a in args]))

    def _wait(self, operation: Any, result_type: Any, timeout_s: float) -> Any:
        task = self._as_task.MakeGenericMethod(
            self._system.Array[self._system.Type]([result_type])
        ).Invoke(None, self._system.Array[self._system.Object]([operation]))
        if not task.Wait(int(timeout_s * 1000)):
            raise HelloError("hello_cancelled")
        return task.GetType().GetProperty("Result").GetValue(task)

    def _string(self, value: str) -> tuple[Any, Any]:
        return self._system.Type.GetType("System.String"), value

    def _enum(self, name: str, value: int) -> tuple[Any, Any]:
        enum_type = self._winrt(name)
        return enum_type, self._system.Enum.ToObject(enum_type, value)

    def _own_window(self) -> tuple[Any, Any] | None:
        """This app's window as a WindowId, so the prompt opens on top of it."""
        user32 = ctypes.windll.user32
        user32.GetForegroundWindow.restype = wintypes.HWND
        hwnd = user32.GetForegroundWindow()
        pid = wintypes.DWORD()
        user32.GetWindowThreadProcessId(wintypes.HWND(hwnd), ctypes.byref(pid))
        if not hwnd or pid.value != os.getpid():
            return None
        window_type = self._system.Type.GetType("Windows.UI.WindowId, Windows, ContentType=WindowsRuntime")
        if window_type is None:
            return None
        window = self._system.Activator.CreateInstance(window_type)
        window_type.GetField("Value").SetValue(window, self._system.UInt64(int(hwnd)))
        return window_type, window

    def _request(self, owner: Any, target: Any, name: str, window_name: str, *args: Any) -> Any:
        """Start a prompting call, parented to the app window where Windows supports it."""
        window = self._own_window()
        if window is not None:
            if any(m.Name == window_name for m in owner.GetMethods()):
                return self._invoke(owner, target, window_name, window, *args)
        return self._invoke(owner, target, name, *args)

    def _checked(self, result: Any, result_type: Any) -> Any:
        status = int(self._system.Convert.ToInt32(result_type.GetProperty("Status").GetValue(result)))
        if status != 0:
            raise HelloError(_STATUS_REASONS.get(status, "hello_failed"))
        return result

    def is_available(self) -> bool:
        """True if Hello is set up for this user. Never shows a prompt."""
        try:
            self._load()
            operation = self._invoke(self._manager, None, "IsSupportedAsync")
            return bool(self._wait(operation, self._system.Type.GetType("System.Boolean"), 5.0))
        except Exception as exc:  # noqa: BLE001
            logger.info("Windows Hello is not available: %s", exc)
            return False

    def create_key(self) -> str:
        """Create (or replace) the app's key after a Hello prompt; returns its public half."""
        return self._guard(self._create_key)

    def sign(self, message: bytes) -> str:
        """Sign *message* after a Hello prompt."""
        return self._guard(self._sign, message)

    def _guard(self, func: Any, *args: Any) -> str:
        try:
            self._load()
            return func(*args)
        except HelloError:
            raise
        except Exception as exc:  # noqa: BLE001
            logger.warning("Windows Hello call failed: %s", exc)
            raise HelloError("hello_failed") from exc

    def _create_key(self) -> str:
        operation = self._request(
            self._manager, None, "RequestCreateAsync", "RequestCreateForWindowAsync",
            self._string(KEY_NAME),
            self._enum("Windows.Security.Credentials.KeyCredentialCreationOption", _REPLACE_EXISTING),
        )
        credential = self._credential(operation, PROMPT_TIMEOUT_S)
        kind = self._enum(
            "Windows.Security.Cryptography.Core.CryptographicPublicKeyBlobType", _BCRYPT_PUBLIC_KEY
        )
        credential_type = self._winrt("Windows.Security.Credentials.KeyCredential")
        return self._to_base64(self._invoke(credential_type, credential, "RetrievePublicKey", kind))

    def _sign(self, message: bytes) -> str:
        operation = self._invoke(self._manager, None, "OpenAsync", self._string(KEY_NAME))
        credential = self._credential(operation, 10.0)
        credential_type = self._winrt("Windows.Security.Credentials.KeyCredential")
        data = self._system.Array[self._system.Byte](message)
        as_buffer = (self._winrt("Windows.Storage.Streams.IBuffer"), self._buffer(data))
        operation = self._request(
            credential_type, credential, "RequestSignAsync", "RequestSignForWindowAsync", as_buffer
        )
        result_type = self._winrt("Windows.Security.Credentials.KeyCredentialOperationResult")
        result = self._checked(self._wait(operation, result_type, PROMPT_TIMEOUT_S), result_type)
        return self._to_base64(result_type.GetProperty("Result").GetValue(result))

    def _credential(self, operation: Any, timeout_s: float) -> Any:
        result_type = self._winrt("Windows.Security.Credentials.KeyCredentialRetrievalResult")
        result = self._checked(self._wait(operation, result_type, timeout_s), result_type)
        return result_type.GetProperty("Credential").GetValue(result)

    def _buffer(self, data: Any) -> Any:
        byte_array = self._system.Type.GetType("System.Byte[]")
        return self._invoke(self._buffers, None, "AsBuffer", (byte_array, data))

    def _to_base64(self, buffer: Any) -> str:
        raw = self._invoke(
            self._buffers, None, "ToArray", (self._winrt("Windows.Storage.Streams.IBuffer"), buffer)
        )
        return base64.b64encode(bytes(bytearray(raw))).decode("ascii")
