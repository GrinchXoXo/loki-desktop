"""Loki backend (Oracle API) client: same endpoints and semantics as the Android app.

Ported from android-client commercial/CommercialApi.kt + CommercialLifecycle.kt:
- POST /v1/me                                  bootstrap (idempotent, call before start)
- GET  /v1/voices                              {"voices": [...]}
- GET  /v1/commercial/me                       plan / entitlement / usage
- POST /v1/commercial/sessions/start           200 assignment | 202 {"status":"warming"} | 503 wake failed
- POST /v1/commercial/sessions/{id}/activate   after the worker's session_started
- POST /v1/commercial/sessions/{id}/complete   always, with bounded retries
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Callable

from . import http
from .auth import FirebaseAuth
from .config import ClientConfig, device_hash

WAKE_BUDGET_S = 300  # same as Android since b9b81a3
DEFAULT_RETRY_AFTER_S = 5


class ApiError(RuntimeError):
    def __init__(self, message: str, status: int = 0, retryable: bool = False):
        super().__init__(message)
        self.status = status
        self.retryable = retryable


@dataclass
class Voice:
    id: str
    name: str
    description: str = ""
    owner_type: str = ""
    status: str = ""


@dataclass
class SessionGrant:
    session_id: str
    worker_id: str
    ws_url: str
    reference_audio_url: str = ""
    limit_ticket: str = ""
    remaining_seconds: int = 0
    unlimited: bool = False


@dataclass
class CompleteInfo:
    measured_duration_seconds: int = 0
    already_recorded: bool = False
    raw: dict = field(default_factory=dict)


_STATUS_TEXT = {
    401: "Your sign-in expired. Please sign in again.",
    403: "This account isn't allowed to do that.",
    404: "Session not found.",
    409: "Session already activated.",
    422: "Invalid session state.",
}


class LokiApi:
    def __init__(self, cfg: ClientConfig, auth: FirebaseAuth, client: str = "desktop"):
        self.cfg = cfg
        self.auth = auth
        self._device = device_hash()
        # Tells the server which Loki product made the call (desktop | obs), so
        # the admin console can split users, minutes and revenue by product.
        self.client = client

    def _call(self, method: str, path: str, body=None, timeout: float = 30.0, _retry_auth=True,
              raw: bytes | None = None, raw_type: str = ""):
        headers = {
            "Authorization": f"Bearer {self.auth.id_token()}",
            "X-Loki-Device": self._device,
            "X-Loki-Client": self.client,
        }
        if raw is not None:
            r = http.request(method, self.cfg.api + path.lstrip("/"), raw=raw, raw_type=raw_type,
                             headers=headers, timeout=timeout)
        else:
            r = http.request(method, self.cfg.api + path.lstrip("/"), json_body=body, headers=headers, timeout=timeout)
        if r.status == 401 and _retry_auth:
            self.auth.id_token(force_refresh=True)
            return self._call(method, path, body, timeout, _retry_auth=False, raw=raw, raw_type=raw_type)
        return r

    @staticmethod
    def _raise(r: http.HttpResponse, retryable: bool | None = None):
        msg = r.error_message(_STATUS_TEXT.get(r.status, ""))
        if retryable is None:
            retryable = r.status >= 500 or r.status == 429
        raise ApiError(msg, r.status, retryable)

    # ---- account ----
    def bootstrap(self) -> dict:
        r = self._call("POST", "v1/me", body={})
        if r.status not in (200, 201):
            self._raise(r)
        return r.body

    def commercial_state(self) -> dict:
        r = self._call("GET", "v1/commercial/me")
        if r.status != 200:
            self._raise(r)
        return r.body

    # ---- voices ----
    def list_voices(self) -> list[Voice]:
        r = self._call("GET", "v1/voices")
        if r.status != 200:
            self._raise(r)
        return [
            Voice(
                id=v.get("id", ""),
                name=v.get("name", ""),
                description=v.get("description", "") or "",
                owner_type=v.get("owner_type", ""),
                status=v.get("status", ""),
            )
            for v in (r.body or {}).get("voices", [])
        ]

    # ---- sessions ----
    def create_voice(self, name: str, wav: bytes, source_type: str = "RECORDED") -> Voice:
        """Same endpoint as the app's "Create voice": multipart WAV (mono 16 kHz PCM16, 45-60 s)."""
        import secrets as _s

        boundary = "----loki" + _s.token_hex(12)
        parts = []
        for k, v in (("name", name), ("source_type", source_type)):
            parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n'.encode())
        parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="voice.wav"\r\n'
                     f"Content-Type: audio/wav\r\n\r\n".encode() + wav + b"\r\n")
        parts.append(f"--{boundary}--\r\n".encode())
        r = self._call("POST", "v1/voices", raw=b"".join(parts), raw_type=f"multipart/form-data; boundary={boundary}",
                       timeout=120.0)
        if r.status not in (200, 201):
            self._raise(r, retryable=r.status >= 500)
        v = r.body or {}
        return Voice(id=v.get("id", ""), name=v.get("name", name), description=v.get("description", "") or "",
                     owner_type=v.get("owner_type", ""), status=v.get("status", ""))

    def start_session(
        self,
        voice_id: str,
        on_warming: Callable[[int, int], None] | None = None,
        should_cancel: Callable[[], bool] | None = None,
    ) -> SessionGrant:
        """Start a commercial session, riding out the R3 warming loop (<= 5 min)."""
        deadline = time.monotonic() + WAKE_BUDGET_S
        while True:
            r = self._call("POST", "v1/commercial/sessions/start",
                           body={"voice_id": voice_id, "realtime_session_id": ""}, timeout=60)
            if r.status == 503:
                raise ApiError("Waking Loki did not finish in time. Please try again.", 503, True)
            if r.status not in (200, 202):
                self._raise(r)
            b = r.body or {}
            status = str(b.get("status", ""))
            if status == "warming":
                retry = int(b.get("retry_after_seconds") or 0)
                if not 1 <= retry <= 30:
                    retry = DEFAULT_RETRY_AFTER_S
                left = deadline - time.monotonic()
                if left <= 0:
                    raise ApiError("Loki is still waking up after 5 minutes. Please try again.", 202, True)
                if on_warming:
                    on_warming(retry, int(b.get("eta_seconds") or 0))
                end = time.monotonic() + min(retry, left)
                while time.monotonic() < end:
                    if should_cancel and should_cancel():
                        raise ApiError("Cancelled.", 0, False)
                    time.sleep(0.25)
                continue
            if not b.get("allowed", False):
                raise ApiError(_denied_text(str(b.get("reason", ""))), r.status, False)
            sid = str(b.get("session_id", ""))
            if status == "FAILED" or not sid or not b.get("ws_url"):
                if sid:
                    self.complete(sid, attempts=1)
                raise ApiError("No Loki server is free right now. Please try again in a minute.", r.status, True)
            return SessionGrant(
                session_id=sid,
                worker_id=str(b.get("worker_id", "")),
                ws_url=str(b["ws_url"]),
                reference_audio_url=str(b.get("reference_audio_url", "") or ""),
                limit_ticket=str(b.get("limit_ticket", "") or ""),
                remaining_seconds=int(b.get("remaining_seconds") or 0),
                unlimited=bool(b.get("unlimited", False)),
            )

    def activate(self, session_id: str) -> str:
        r = self._call("POST", f"v1/commercial/sessions/{session_id}/activate", body={})
        if r.status != 200:
            self._raise(r)
        return str((r.body or {}).get("billable_started_at", ""))

    def complete(self, session_id: str, attempts: int = 4) -> CompleteInfo | None:
        """Best effort, bounded retries. None = result unknown (backend stays authoritative)."""
        delay = 1.0
        for i in range(attempts):
            try:
                r = self._call("POST", f"v1/commercial/sessions/{session_id}/complete", body={})
                if r.status == 200:
                    b = r.body or {}
                    return CompleteInfo(
                        measured_duration_seconds=int(b.get("measured_duration_seconds") or 0),
                        already_recorded=b.get("message") == "ALREADY_RECORDED",
                        raw=b,
                    )
                if r.status in (401, 403, 404):
                    return None  # definitive rejection; don't hammer
            except (http.NetworkError, Exception):
                pass
            if i < attempts - 1:
                time.sleep(delay)
                delay *= 2
        return None


def _denied_text(reason: str) -> str:
    r = reason.lower()
    if not reason:
        return "Loki can't start a session on this account right now."
    if "minute" in r or "exhaust" in r or "balance" in r or "limit" in r:
        return f"You're out of Loki minutes ({reason}). Top up in the Loki app or website."
    return reason
