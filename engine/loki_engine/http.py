"""Tiny JSON-over-HTTPS helper (stdlib only, so the PyInstaller bundle stays small)."""

from __future__ import annotations

import json
import socket
import ssl
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from typing import Any

from .config import USER_AGENT


@dataclass
class HttpResponse:
    status: int
    body: Any  # parsed JSON (dict/list) or raw text

    def error_message(self, fallback: str = "") -> str:
        b = self.body
        if isinstance(b, dict):
            err = b.get("error")
            if isinstance(err, dict) and err.get("message"):
                return str(err["message"])
            if isinstance(b.get("detail"), str):
                return b["detail"]
            if isinstance(b.get("message"), str):
                return b["message"]
        return fallback or f"Request failed ({self.status})"


class NetworkError(RuntimeError):
    """The request never got an HTTP answer (offline, DNS, TLS, timeout)."""


_ctx = ssl.create_default_context()


def request(
    method: str,
    url: str,
    *,
    json_body: Any = None,
    form: dict | None = None,
    raw: bytes | None = None,
    raw_type: str = "application/octet-stream",
    headers: dict | None = None,
    timeout: float = 30.0,
) -> HttpResponse:
    h = {"User-Agent": USER_AGENT, "Accept": "application/json"}
    data = None
    if json_body is not None:
        data = json.dumps(json_body).encode()
        h["Content-Type"] = "application/json"
    elif raw is not None:
        data = raw
        h["Content-Type"] = raw_type
    elif form is not None:
        data = urllib.parse.urlencode(form).encode()
        h["Content-Type"] = "application/x-www-form-urlencoded"
    if headers:
        h.update(headers)
    req = urllib.request.Request(url, data=data, headers=h, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout, context=_ctx) as r:
            return HttpResponse(r.status, _parse(r.read()))
    except urllib.error.HTTPError as e:
        return HttpResponse(e.code, _parse(e.read()))
    except (urllib.error.URLError, socket.timeout, TimeoutError, ConnectionError, ssl.SSLError) as e:
        reason = getattr(e, "reason", e)
        raise NetworkError(f"Can't reach {urllib.parse.urlparse(url).netloc}: {reason}") from e


def _parse(raw: bytes) -> Any:
    if not raw:
        return {}
    try:
        return json.loads(raw)
    except ValueError:
        return raw.decode("utf-8", "replace")
