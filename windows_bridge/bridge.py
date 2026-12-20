"""Local SmartThings bridge for Home Assistant.

Two token sources:

- ``--source app`` (default): reads the token that the SmartThings app for
  Windows keeps in its LocalSettings (settings.dat), exchanges the short-lived
  Samsung Account token for a SmartThings JWT at
  client.smartthings.com/caravel/oauth/swap_token, and exposes it over HTTP.
  The app's files are only read, never modified.
- ``--source cli``: reads the OAuth access/refresh token pair stored by the
  SmartThings CLI (``smartthings devices`` login) in
  %LOCALAPPDATA%\\@smartthings\\cli\\Data\\credentials.json and refreshes it
  automatically through auth-global.api.smartthings.com/oauth/token.

The token is exposed to the smartthings_app Home Assistant integration on the
loopback interface (or on the LAN with --host 0.0.0.0 and --api-token).
"""

from __future__ import annotations

import argparse
import base64
import ctypes
from datetime import datetime, timezone
import hashlib
import json
import logging
import os
import re
import struct
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, HTTPServer

LOG = logging.getLogger("st_bridge")

SETTINGS_REL = (
    r"Packages\SAMSUNGELECTRONICSCO.LTD.SmartThingsWindows_3c1yjt4zspk6g"
    r"\Settings\settings.dat"
)
TOKEN_URL = "https://client.smartthings.com/caravel/oauth/swap_token"
CLI_REFRESH_URL = "https://auth-global.api.smartthings.com/oauth/token"
CLI_CLIENT_ID = "d18cf96e-c626-4433-bf51-ddbb10c5d1ed"
CLI_SCOPE = "controller:stCli"


def default_cli_credentials_path() -> str:
    """Return the location where the SmartThings CLI keeps credentials.json."""
    home = os.path.expanduser("~")
    if os.name == "nt":
        base = os.environ.get("LOCALAPPDATA") or os.path.join(home, "AppData", "Local")
        return os.path.join(base, "@smartthings", "cli", "Data", "credentials.json")
    import sys

    if sys.platform == "darwin":
        return os.path.join(
            home, "Library", "Application Support", "@smartthings", "cli", "credentials.json"
        )
    base = os.environ.get("XDG_DATA_HOME") or os.path.join(home, ".local", "share")
    return os.path.join(base, "@smartthings", "cli", "credentials.json")


def _dpapi_unprotect(raw: bytes) -> bytes:
    if os.name != "nt":
        raise BridgeError(
            "The SmartThings Windows app token source (settings.dat/DPAPI) is "
            "only available on Windows. Use --source cli on this platform."
        )
    import ctypes.wintypes as wt

    class DATA_BLOB(ctypes.Structure):
        _fields_ = [("cbData", wt.DWORD), ("pbData", ctypes.POINTER(ctypes.c_char))]

    crypt32 = ctypes.windll.crypt32
    kernel32 = ctypes.windll.kernel32
    buf = ctypes.create_string_buffer(raw, len(raw))
    blobin = DATA_BLOB(len(raw), ctypes.cast(buf, ctypes.POINTER(ctypes.c_char)))
    blobout = DATA_BLOB()
    if not crypt32.CryptUnprotectData(
        ctypes.byref(blobin), None, None, None, None, 0, ctypes.byref(blobout)
    ):
        raise OSError(f"CryptUnprotectData failed: {ctypes.GetLastError()}")
    try:
        return ctypes.string_at(blobout.pbData, blobout.cbData)
    finally:
        kernel32.LocalFree(blobout.pbData)


class BridgeError(Exception):
    """Expected failure that should be reported to the caller."""


class SmartThingsSettings:
    """Reads the SmartThings Windows app settings and extracts its tokens."""

    def __init__(self, settings_path: str | None = None) -> None:
        self.settings_path = settings_path or os.path.join(
            os.environ.get("LOCALAPPDATA", ""), SETTINGS_REL
        )

    def _read_settings(self) -> bytes:
        last: Exception | None = None
        for path in (
            self.settings_path,
            # ESENT may keep the live file locked; a shadow copy also works.
            os.path.join(os.environ.get("TEMP", ""), "st_settings_copy.dat"),
        ):
            try:
                with open(path, "rb") as handle:
                    data = handle.read()
                if data:
                    return data
            except OSError as err:
                last = err
        raise BridgeError(
            "Cannot read SmartThings settings.dat. Is the SmartThings app "
            "installed and signed in on this Windows account? "
            f"({last})"
        )

    @staticmethod
    def _extract_json_blob(data: bytes) -> dict:
        marker = '{"DBid"'.encode("utf-16le")
        start = data.find(marker)
        if start < 0:
            raise BridgeError(
                "No SmartThings token record found in settings.dat. "
                "Sign in to the SmartThings app first."
            )
        end = start
        while end + 1 < len(data) and data[end : end + 2] != b"\x00\x00":
            end += 2
        text = data[start:end].decode("utf-16le", "replace")
        # Registry values may escape '+' as \u002B.
        text = text.replace("\\u002B", "+").replace("\\u002b", "+")
        try:
            return json.loads(text)
        except json.JSONDecodeError as err:
            raise BridgeError(f"Token record is not valid JSON: {err}") from err

    def tokens(self) -> tuple[str, str, str]:
        """Return (samsung_account_token, access_token_expires_in, client_id)."""
        record = self._extract_json_blob(self._read_settings())
        raw = record.get("AccessToken")
        if not isinstance(raw, str) or not raw:
            raise BridgeError("SmartThings settings record has no AccessToken.")
        try:
            plain = _dpapi_unprotect(base64.b64decode(raw))
            token = plain.decode("utf-8")
        except OSError as err:
            raise BridgeError(
                "Token in settings.dat is encrypted with a different Windows "
                "user profile or machine; run the bridge as the same user "
                f"that runs the SmartThings app. ({err})"
            ) from err
        except Exception as err:
            raise BridgeError(f"Cannot decode SmartThings token: {err}") from err
        return token, str(record.get("AccessTokenExpiresIn") or ""), str(
            record.get("ClientId") or ""
        )


class TokenBroker:
    """Exchanges the SmartThings Settings token for a SmartThings JWT."""

    def __init__(self, settings: SmartThingsSettings) -> None:
        self._settings = settings
        self._lock = threading.Lock()
        self._jwt: str | None = None
        self._expires = 0

    @staticmethod
    def _jwt_expiry(jwt: str) -> int:
        try:
            payload = jwt.split(".")[1]
            payload += "=" * (-len(payload) % 4)
            return int(json.loads(base64.urlsafe_b64decode(payload)).get("exp", 0))
        except Exception:
            return 0

    def _swap(self, samsung_token: str) -> tuple[str, int]:
        body = urllib.parse.urlencode({"token": samsung_token}).encode()
        request = urllib.request.Request(
            TOKEN_URL,
            data=body,
            headers={
                "Content-Type": "application/x-www-form-urlencoded",
                "Accept": "application/json",
                "User-Agent": "SmartThings/1.26391",
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(request, timeout=20) as response:
                data = json.load(response)
        except urllib.error.HTTPError as err:
            detail = err.read().decode("utf-8", "replace")[:300]
            if err.code in (401, 403):
                hint = (
                    " Samsung may have suspended the CLI client or the account needs a "
                    "paid API plan; open the addon web page and sign in again."
                )
                raise BridgeError(
                    f"SmartThings token swap failed with HTTP {err.code}: {detail}.{hint}"
                ) from err
            raise BridgeError(
                f"SmartThings token swap failed with HTTP {err.code}: {detail}"
            ) from err
        except Exception as err:
            raise BridgeError(f"SmartThings token swap failed: {err}") from err
        jwt = data.get("token") or data.get("access_token")
        if not isinstance(jwt, str) or jwt.count(".") != 2:
            raise BridgeError("SmartThings token swap returned no JWT.")
        return jwt, self._jwt_expiry(jwt)

    def jwt(self, force: bool = False) -> tuple[str, int]:
        with self._lock:
            now = int(time.time())
            if not force and self._jwt and self._expires - 60 > now:
                return self._jwt, self._expires
            samsung_token, _, _ = self._settings.tokens()
            jwt, expires = self._swap(samsung_token)
            self._jwt, self._expires = jwt, expires
            LOG.info("Token swapped; JWT expires at %s", expires)
            return jwt, expires

    def token(self, force: bool = False) -> tuple[str, int]:
        """Return the SmartThings JWT and its expiry (epoch seconds)."""
        return self.jwt(force=force)

    def check(self) -> dict:
        """Return a diagnostic dict for /status without touching the token."""
        return {"source": "app", "ok": True, "settings": self._settings.path}


class CliTokenBroker:
    """Uses the OAuth token pair stored by the SmartThings CLI.

    The CLI performs the browser OAuth login (Authorization Code + PKCE) and
    keeps an access/refresh token pair in credentials.json. This broker reuses
    that file and refreshes the token itself when it is about to expire, so
    the SmartThings Windows app is not needed at runtime.
    """

    def __init__(self, credentials_path: str | None = None, profile: str = "default") -> None:
        self.credentials_path = credentials_path or default_cli_credentials_path()
        self.profile_key = f"{profile}:api.smartthings.com"
        self._lock = threading.Lock()

    def _read(self) -> dict:
        try:
            with open(self.credentials_path, "r", encoding="utf-8") as handle:
                data = json.load(handle)
        except OSError as err:
            raise BridgeError(
                "Cannot read SmartThings CLI credentials. Run 'smartthings devices' "
                f"once to sign in. ({err})"
            ) from err
        if self.profile_key not in data:
            raise BridgeError(
                f"Profile '{self.profile_key}' not found in {self.credentials_path}; "
                "run 'smartthings devices' to sign in with the CLI."
            )
        return data

    @staticmethod
    def _expires_epoch(value: str | None) -> int:
        if not value:
            return 0
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=timezone.utc)
            return int(parsed.timestamp())
        except ValueError:
            return 0

    def _refresh(self, profile: dict) -> tuple[str, int]:
        body = urllib.parse.urlencode(
            {
                "grant_type": "refresh_token",
                "client_id": CLI_CLIENT_ID,
                "refresh_token": profile.get("refreshToken", ""),
            }
        ).encode()
        request = urllib.request.Request(
            CLI_REFRESH_URL,
            data=body,
            headers={
                "Content-Type": "application/x-www-form-urlencoded",
                "Accept": "application/json",
                "User-Agent": "@smartthings/cli",
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(request, timeout=20) as response:
                data = json.load(response)
        except urllib.error.HTTPError as err:
            detail = err.read().decode("utf-8", "replace")[:300]
            if err.code in (401, 403):
                raise BridgeError(
                    f"SmartThings CLI token refresh rejected with HTTP {err.code}: {detail}. "
                    "The refresh token is expired or revoked (or Samsung suspended the CLI "
                    "client): sign in again from the addon web page."
                ) from err
            raise BridgeError(
                f"SmartThings CLI token refresh failed with HTTP {err.code}: {detail}. "
                "Re-run 'smartthings devices' to sign in again."
            ) from err
        except Exception as err:
            raise BridgeError(f"SmartThings CLI token refresh failed: {err}") from err
        access = data.get("access_token")
        if not isinstance(access, str) or not access:
            raise BridgeError("SmartThings CLI token refresh returned no access_token.")
        expires = int(time.time()) + int(data.get("expires_in", 0) or 0)
        data_file = self._read()
        entry = data_file[self.profile_key]
        entry["accessToken"] = access
        if data.get("refresh_token"):
            entry["refreshToken"] = data["refresh_token"]
        entry["expires"] = datetime.fromtimestamp(expires, timezone.utc).strftime(
            "%Y-%m-%dT%H:%M:%S.000Z"
        )
        if data.get("scope"):
            entry["scope"] = data["scope"]
        if data.get("installed_app_id"):
            entry["installedAppId"] = data["installed_app_id"]
        if data.get("device_id"):
            entry["deviceId"] = data["device_id"]
        tmp_path = self.credentials_path + ".tmp"
        with open(tmp_path, "w", encoding="utf-8") as handle:
            json.dump(data_file, handle, indent=4)
        os.replace(tmp_path, self.credentials_path)
        LOG.info("Refreshed SmartThings CLI token; expires at %s", expires)
        return access, expires

    def token(self, force: bool = False) -> tuple[str, int]:
        with self._lock:
            data = self._read()
            profile = data[self.profile_key]
            expires = self._expires_epoch(profile.get("expires"))
            access = profile.get("accessToken")
            now = int(time.time())
            fresh = isinstance(access, str) and access and expires - 60 > now
            if fresh and not force:
                return access, expires
            if profile.get("refreshToken"):
                return self._refresh(profile)
            if isinstance(access, str) and access:
                return access, expires
            raise BridgeError("SmartThings CLI credentials contain no token.")

    def check(self) -> dict:
        """Return a diagnostic dict for /status without touching the token."""
        result: dict = {"source": "cli", "credentials": self.credentials_path}
        try:
            data = self._read()
        except BridgeError as err:
            result["ok"] = False
            result["error"] = str(err)
            return result
        profile = data[self.profile_key]
        expires = self._expires_epoch(profile.get("expires"))
        result.update(
            ok=bool(profile.get("accessToken")),
            has_access_token=bool(profile.get("accessToken")),
            has_refresh_token=bool(profile.get("refreshToken")),
            expires=expires,
            expires_in=max(0, expires - int(time.time())),
            profile=self.profile_key,
        )
        return result


class Handler(BaseHTTPRequestHandler):
    broker: TokenBroker
    api_token: str | None = None

    def log_message(self, fmt: str, *args) -> None:  # quieter default logging
        LOG.debug("HTTP %s - " + fmt, self.address_string(), *args)

    def _send(self, status: int, payload: dict) -> None:
        body = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:  # noqa: N802
        if self.api_token:
            supplied = self.headers.get("X-Bridge-Token", "")
            if supplied != self.api_token:
                self._send(401, {"error": "unauthorized"})
                return
        if self.path == "/health":
            self._send(200, {"status": "ok"})
            return
        if self.path == "/status":
            check = getattr(self.broker, "check", None)
            if check is None:
                self._send(200, {"source": "app", "ok": True})
                return
            self._send(200, check())
            return
        if self.path == "/token":
            try:
                jwt, expires = self.broker.token(force=False)
            except BridgeError as err:
                text = str(err)
                LOG.error("Bridge token error: %s", text)
                self._send(502, {"error": text})
                return
            self._send(
                200,
                {"access_token": jwt, "expires_at": expires, "expires_in": max(0, expires - int(time.time()))},
            )
            return
        self._send(404, {"error": "not found"})


def run(
    host: str,
    port: int,
    api_token: str | None,
    settings: str | None,
    source: str = "app",
    cli_credentials: str | None = None,
    cli_profile: str = "default",
) -> None:
    if source == "auto":
        source = "app" if os.name == "nt" else "cli"
    if source == "cli":
        broker = CliTokenBroker(cli_credentials, cli_profile)
    else:
        broker = TokenBroker(SmartThingsSettings(settings))
    LOG.info("Token source: %s", source)
    handler = type(
        "BoundHandler",
        (Handler,),
        {"broker": broker, "api_token": api_token},
    )
    server = HTTPServer((host, port), handler)
    LOG.info("SmartThings bridge listening on http://%s:%s", host, port)
    server.serve_forever()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--api-token", default=os.environ.get("ST_BRIDGE_TOKEN"))
    parser.add_argument("--settings", help="override settings.dat path")
    parser.add_argument(
        "--source",
        choices=("auto", "app", "cli"),
        default="auto",
        help="token source: auto (app on Windows, CLI elsewhere), app or cli",
    )
    parser.add_argument("--cli-credentials", help="override CLI credentials.json path")
    parser.add_argument("--cli-profile", default="default", help="CLI profile name (default: default)")
    parser.add_argument("--verbose", action="store_true")
    args = parser.parse_args()
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    run(
        args.host,
        args.port,
        args.api_token,
        args.settings,
        args.source,
        args.cli_credentials,
        args.cli_profile,
    )


if __name__ == "__main__":
    main()
