"""Firebase email/password sign-in for Loki Desktop (same Firebase project as Android).

Uses the Firebase Auth REST API (Identity Toolkit + Secure Token). The refresh
token is stored in Windows Credential Manager via `keyring`; only the email and
uid go to %LOCALAPPDATA%\\Loki\\account.json. Tokens are never printed.
"""

from __future__ import annotations

import json
import os
import threading
import time
from dataclasses import dataclass

from . import http
from .config import ClientConfig, loki_home

KEYRING_SERVICE = "Loki Desktop"
KEYRING_USER = "firebase_refresh_token"
IDT = "https://identitytoolkit.googleapis.com/v1/"
STS = "https://securetoken.googleapis.com/v1/token"

# Firebase REST error codes -> plain English.
_FIREBASE_ERRORS = {
    "EMAIL_NOT_FOUND": "No Loki account uses that email. Create one in the Loki app or on the website first.",
    "INVALID_PASSWORD": "Wrong password.",
    "INVALID_LOGIN_CREDENTIALS": "Wrong email or password.",
    "USER_DISABLED": "This Loki account has been disabled. Contact support.",
    "TOO_MANY_ATTEMPTS_TRY_LATER": "Too many sign-in attempts. Wait a few minutes and try again.",
    "EMAIL_EXISTS": "An account with that email already exists. Sign in instead.",
    "WEAK_PASSWORD": "Password is too weak (at least 6 characters).",
    "INVALID_EMAIL": "That email address doesn't look right.",
    "TOKEN_EXPIRED": "Your sign-in expired. Please sign in again.",
    "INVALID_REFRESH_TOKEN": "Your sign-in expired. Please sign in again.",
    "USER_NOT_FOUND": "This account no longer exists. Please sign in again.",
}


class AuthError(RuntimeError):
    pass


def _firebase_error(resp: http.HttpResponse) -> AuthError:
    code = ""
    if isinstance(resp.body, dict):
        err = resp.body.get("error") or {}
        code = str(err.get("message", "")) if isinstance(err, dict) else str(err)
    key = code.split(":")[0].split(" ")[0].strip()
    if key in _FIREBASE_ERRORS:
        return AuthError(_FIREBASE_ERRORS[key])
    if "API_KEY" in code or "blocked" in code.lower() or "referer" in code.lower():
        return AuthError(
            "Firebase rejected the desktop app's client key (it is probably restricted to "
            "Android). Add a Web app in the Firebase console and put its apiKey in client.json. "
            f"[{code[:80]}]"
        )
    return AuthError(f"Sign-in failed ({resp.status}): {code[:120] or 'unknown error'}")


# ---- token storage ----------------------------------------------------------
def _store_refresh(token: str) -> None:
    try:
        import keyring

        keyring.set_password(KEYRING_SERVICE, KEYRING_USER, token)
        return
    except Exception:
        if os.environ.get("LOKI_INSECURE_TOKEN_FILE") != "1":
            raise AuthError("Could not save sign-in to Windows Credential Manager.")
    (loki_home() / "refresh_token.insecure").write_text(token, encoding="utf-8")


def _load_refresh() -> str:
    try:
        import keyring

        t = keyring.get_password(KEYRING_SERVICE, KEYRING_USER)
        if t:
            return t
    except Exception:
        pass
    p = loki_home() / "refresh_token.insecure"
    return p.read_text(encoding="utf-8").strip() if p.exists() else ""


def _clear_refresh() -> None:
    try:
        import keyring

        keyring.delete_password(KEYRING_SERVICE, KEYRING_USER)
    except Exception:
        pass
    p = loki_home() / "refresh_token.insecure"
    if p.exists():
        p.unlink()


@dataclass
class Account:
    uid: str
    email: str


class FirebaseAuth:
    def __init__(self, cfg: ClientConfig):
        self.cfg = cfg
        self._lock = threading.Lock()
        self._id_token = ""
        self._expires_at = 0.0
        self._account_path = loki_home() / "account.json"

    # -- public --
    def account(self) -> Account | None:
        if not self._account_path.exists() or not _load_refresh():
            return None
        d = json.loads(self._account_path.read_text(encoding="utf-8"))
        return Account(uid=d.get("uid", ""), email=d.get("email", ""))

    def sign_in(self, email: str, password: str) -> Account:
        r = http.request(
            "POST",
            f"{IDT}accounts:signInWithPassword?key={self.cfg.firebase_api_key}",
            json_body={"email": email, "password": password, "returnSecureToken": True},
        )
        if r.status != 200:
            raise _firebase_error(r)
        return self._accept(r.body)

    def sign_up(self, email: str, password: str) -> Account:
        r = http.request(
            "POST",
            f"{IDT}accounts:signUp?key={self.cfg.firebase_api_key}",
            json_body={"email": email, "password": password, "returnSecureToken": True},
        )
        if r.status != 200:
            raise _firebase_error(r)
        acct = self._accept(r.body)
        # Same as Android: ask Firebase to send the verification email.
        http.request(
            "POST",
            f"{IDT}accounts:sendOobCode?key={self.cfg.firebase_api_key}",
            json_body={"requestType": "VERIFY_EMAIL", "idToken": self._id_token},
        )
        return acct

    def sign_out(self) -> None:
        with self._lock:
            self._id_token = ""
            self._expires_at = 0
        _clear_refresh()
        if self._account_path.exists():
            self._account_path.unlink()

    def id_token(self, force_refresh: bool = False) -> str:
        with self._lock:
            if not force_refresh and self._id_token and time.time() < self._expires_at - 120:
                return self._id_token
            refresh = _load_refresh()
            if not refresh:
                raise AuthError("Not signed in. Run:  loki-engine signin")
            r = http.request(
                "POST",
                f"{STS}?key={self.cfg.firebase_api_key}",
                form={"grant_type": "refresh_token", "refresh_token": refresh},
            )
            if r.status != 200:
                raise _firebase_error(r)
            b = r.body
            self._id_token = b["id_token"]
            self._expires_at = time.time() + int(b.get("expires_in", 3600))
            if b.get("refresh_token") and b["refresh_token"] != refresh:
                _store_refresh(b["refresh_token"])
            return self._id_token

    # -- internal --
    def _accept(self, b: dict) -> Account:
        _store_refresh(b["refreshToken"])
        with self._lock:
            self._id_token = b["idToken"]
            self._expires_at = time.time() + int(b.get("expiresIn", 3600))
        acct = Account(uid=b.get("localId", ""), email=b.get("email", ""))
        self._account_path.write_text(json.dumps({"uid": acct.uid, "email": acct.email}), encoding="utf-8")
        return acct
