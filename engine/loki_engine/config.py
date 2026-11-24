"""Paths and client configuration for Loki Desktop.

Client config (NOT secret, but never printed or committed) lives in
%LOCALAPPDATA%\\Loki\\client.json:
    {"firebase_api_key": "...", "firebase_project_id": "...", "api_base_url": "https://..."}
Create it with tools/import-client-config.py (reads the Android google-services.json).
Env overrides: LOKI_API_BASE_URL, LOKI_HOME.
"""

from __future__ import annotations

import hashlib
import json
import os
import sys
from dataclasses import dataclass
from pathlib import Path

APP_NAME = "Loki"
VERSION = "0.1.0"
USER_AGENT = f"LokiDesktop/{VERSION} ({sys.platform})"
DEFAULT_API_BASE_URL = "https://lokiapi.duckdns.org/"


def loki_home() -> Path:
    override = os.environ.get("LOKI_HOME")
    if override:
        p = Path(override)
    elif sys.platform == "win32":
        p = Path(os.environ.get("LOCALAPPDATA", Path.home() / "AppData" / "Local")) / APP_NAME
    else:
        p = Path.home() / ".local" / "share" / "loki"
    p.mkdir(parents=True, exist_ok=True)
    return p


@dataclass
class ClientConfig:
    firebase_api_key: str
    firebase_project_id: str
    api_base_url: str

    @property
    def api(self) -> str:
        return self.api_base_url.rstrip("/") + "/"


class ConfigError(RuntimeError):
    pass


def load_client_config() -> ClientConfig:
    candidates = [loki_home() / "client.json"]
    if getattr(sys, "frozen", False):  # PyInstaller bundle
        candidates.append(Path(getattr(sys, "_MEIPASS", ".")) / "client.json")
    candidates.append(Path(__file__).with_name("client.json"))
    for path in candidates:
        if path.is_file():
            data = json.loads(path.read_text(encoding="utf-8"))
            key = data.get("firebase_api_key", "")
            if not key:
                raise ConfigError(f"{path} has no firebase_api_key")
            return ClientConfig(
                firebase_api_key=key,
                firebase_project_id=data.get("firebase_project_id", ""),
                api_base_url=os.environ.get("LOKI_API_BASE_URL")
                or data.get("api_base_url")
                or DEFAULT_API_BASE_URL,
            )
    raise ConfigError(
        "Loki client config not found. Run:  python tools\\import-client-config.py"
    )


def machine_id() -> str:
    """Stable per-PC id (Windows MachineGuid). Not sent raw; only hashed."""
    if sys.platform == "win32":
        try:
            import winreg

            with winreg.OpenKey(
                winreg.HKEY_LOCAL_MACHINE,
                r"SOFTWARE\Microsoft\Cryptography",
                0,
                winreg.KEY_READ | winreg.KEY_WOW64_64KEY,
            ) as k:
                return str(winreg.QueryValueEx(k, "MachineGuid")[0])
        except OSError:
            pass
    p = loki_home() / "machine_id"
    if not p.exists():
        p.write_text(os.urandom(16).hex(), encoding="utf-8")
    return p.read_text(encoding="utf-8").strip()


def device_hash() -> str:
    """64-hex value for the X-Loki-Device header (backend: one free grant per device)."""
    return hashlib.sha256(f"{machine_id()}:loki-desktop".encode()).hexdigest()
