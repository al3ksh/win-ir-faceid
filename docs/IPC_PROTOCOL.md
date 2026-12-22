# WinIRFaceID IPC Protocol Specification

The thin C++ Windows Credential Provider DLL communicates with the background IR Face ID Engine over a local Windows Named Pipe.

- **Pipe Name:** `\\.\pipe\WinIRFaceID`
- **Framing:** Newline-delimited UTF-8 JSON (`\n`-terminated, max 64 KB per message).
- **Security:** When deployed as a Windows Service, the pipe DACL restricts access to `LocalSystem` (which hosts `LogonUI.exe`) and `Administrators`. For local user-mode testing, the current user SID is permitted.

The server disconnects a client that takes longer than 5 seconds to send its request or to read the reply and close. The time a scan takes does not count.

## Commands (Client → Server)

### 1. Ping
```json
{"cmd": "ping"}
```
Response:
```json
{"status": "ok", "version": "0.1.0", "enrolled_users": ["Alice"]}
```

### 2. Verify
Starts the IR camera and hardware IR LED illuminator (`KSPROPERTY_CAMERACONTROL_EXTENDED_FACEAUTH_MODE`), captures active-illumination frames (`IR - Ambient`), runs liveness and SFace cosine similarity matching, and immediately shuts off the IR LED upon match or timeout.
```json
{"cmd": "verify", "username": "", "timeout_ms": 8000, "manual": false, "scan_id": "1234-5678-1"}
```
- `username`: optional Windows username filter (empty string matches any enrolled user).
- `timeout_ms`: verification timeout in milliseconds (default `8000`).
- `manual`: optional, `true` when the user pressed the retry button.
- `scan_id`: optional, up to 64 characters; names this scan for `cancel`.

Responses:
- Match succeeded:
```json
{"status": "matched", "username": "Alice", "domain": ".", "password": "<secret-or-empty>", "score": 0.68, "liveness_delta": 42.5}
```
- Match failed / timed out:
```json
{"status": "failed", "reason": "timeout"}
```
Possible `reason` values: `"timeout"`, `"no_enrolled_faces"`, `"camera_error"`, `"cancelled"`, `"bad_request"`, `"credential_error"`, `"locked_out"` (too many failed scans), `"password_rejected"` (Windows refused the stored password; a new one must be saved in the app).

### 3. Cancel
```json
{"cmd": "cancel", "scan_id": "1234-5678-1"}
```
Stops only the scan with that `scan_id`, running or queued. Without `scan_id` it stops the scan that is using the camera.

Response:
```json
{"status": "ok"}
```

### 4. Password rejected
Sent by the credential provider (LocalSystem only) when Windows refuses the password it submitted. Scans for that account then fail with `"password_rejected"` until a new password is saved.
```json
{"cmd": "password_rejected", "username": "Alice"}
```
Response: `{"status": "ok"}`, or `"not_found"` if no password is stored.

### 5. Lockout status
Failed-scan state of the calling user.
```json
{"cmd": "lockout_status"}
```
Response:
```json
{"status": "ok", "locked": false, "failed_attempts": 2, "max_failed_attempts": 5, "failed_scans": {"total": 4, "new": 2, "last_at": "2026-12-22T13:40:00+00:00"}}
```

### 6. Failed-scan history
`failed_scans_view` returns the calling user's failed scans, newest first, and marks them as seen. `failed_scans_clear` deletes them.
```json
{"cmd": "failed_scans_view"}
```
Response:
```json
{"status": "ok", "failed_scans": [{"at": "2026-12-22T13:40:00+00:00", "kind": "not_recognized", "new": true, "photo": "<base64 JPEG or null>"}]}
```
`kind` is `"not_recognized"`, `"cancelled"` (a face was seen, then the scan was cut short) or `"no_face"` (manual retry without a face). `photo` is set only while `save_failed_photos` was on (`config_set`, administrators only).

### 7. Password and face enrollment
Adding a face needs a fresh check of the caller's Windows password. `profile_set_password` checks it with `LogonUser`, stores it and returns a one-time grant:
```json
{"cmd": "profile_set_password", "password": "<secret>", "domain": "."}
```
Response:
```json
{"status": "ok", "username": "Alice", "profile": {}, "enroll_grant": "<token>", "enroll_grant_ttl_s": 300.0}
```
`profile_enroll` must carry that token:
```json
{"cmd": "profile_enroll", "embeddings": [[0.1, 0.2]], "append": true, "grant": "<token>"}
```
A missing, expired, used or foreign token fails with `"auth_required"`. The grant is bound to the caller's SID, works for one saved enrollment and is lost when the service restarts. A password of another account fails with `"wrong_account"`. If Windows cannot check the password at all, a grant is issued only when it equals the stored password or none was stored yet.

### 8. Windows Hello confirmation
Gives the same grant without the password. The app first registers the public key of its Windows Hello key (`KeyCredentialManager`), which needs a valid grant and does not use it up:
```json
{"cmd": "hello_register", "public_key": "<base64 BCRYPT_RSAPUBLIC_BLOB, 2048-4096 bit>", "grant": "<token>"}
```
Later it asks for a challenge, signs it after the Hello prompt and sends the signature:
```json
{"cmd": "hello_challenge"}
{"status": "ok", "challenge": "<token>", "sid": "S-1-5-21-..."}
{"cmd": "hello_confirm", "signature": "<base64>"}
{"status": "ok", "enroll_grant": "<token>", "enroll_grant_ttl_s": 300.0}
```
The signature is RSASSA-PKCS1-v1_5 with SHA-256 over `WinIRFaceID add face v1`, the SID and the challenge, joined with zero bytes. A challenge lasts 2 minutes and every answer uses it up. Failures: `"hello_not_set"`, `"hello_failed"`.
