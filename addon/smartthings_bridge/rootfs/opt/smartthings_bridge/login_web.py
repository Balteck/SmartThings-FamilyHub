#!/usr/bin/env python3
"""Web UI for the SmartThings CLI OAuth login (Authorization Code + PKCE).

The SmartThings CLI uses a fixed public OAuth client (controller:stCli scope)
that only accepts loopback redirects (http://localhost:61973/finish). A browser
on another machine cannot reach that loopback listener, so this page drives the
same flow manually:

1. POST /api/login/start creates the PKCE verifier and returns the Samsung
   authorize URL (same parameters as the CLI).
2. The user signs in with the Samsung Account in their own browser and is
   redirected to http://localhost:61973/finish?code=... (the page fails to load,
   but the URL in the address bar contains the authorization code).
3. The user pastes that URL (or just the code) back into this page.
4. POST /api/login/complete exchanges the code at the OAuth token endpoint and
   writes credentials.json in the same format as the CLI.
"""

from __future__ import annotations

import base64
from datetime import datetime, timezone
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
import secrets
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

CLIENT_ID = "d18cf96e-c626-4433-bf51-ddbb10c5d1ed"
SCOPE = "controller:stCli"
OAUTH_BASE = "https://oauthin-regional.api.smartthings.com/oauth"
CALLBACK_URL = os.environ.get("ST_CALLBACK_URL", "http://localhost:61973").rstrip("/")


def _redirect_uri() -> str:
    """OAuth redirect_uri (must be reachable by the user's browser)."""
    return CALLBACK_URL + "/finish"
PROFILE = os.environ.get("CLI_PROFILE", "default")
CREDENTIALS_PATH = os.environ.get(
    "ST_CREDENTIALS_PATH", "/config/xdg/@smartthings/cli/credentials.json"
)
PORT = int(os.environ.get("ST_WEB_PORT", "8099"))
MAX_PENDING_AGE = 20 * 60

def _callback_port() -> int:
    default = "61973"
    try:
        parsed = urllib.parse.urlparse(CALLBACK_URL)
        if parsed.port:
            return int(parsed.port)
        return int(os.environ.get("ST_CALLBACK_PORT", default))
    except (ValueError, TypeError):
        return int(default)

PENDING: dict[str, dict] = {}
LOCK = threading.Lock()


def _profile_key() -> str:
    return f"{PROFILE}:api.smartthings.com"


def _read_credentials() -> dict:
    try:
        with open(CREDENTIALS_PATH, "r", encoding="utf-8") as handle:
            data = json.load(handle)
        if isinstance(data, dict):
            return data
    except (OSError, ValueError):
        pass
    return {}


def _write_credentials(data: dict) -> None:
    directory = os.path.dirname(CREDENTIALS_PATH) or "."
    os.makedirs(directory, exist_ok=True)
    tmp_path = CREDENTIALS_PATH + ".tmp"
    with open(tmp_path, "w", encoding="utf-8") as handle:
        json.dump(data, handle, indent=4)
    os.chmod(tmp_path, 0o600)
    os.replace(tmp_path, CREDENTIALS_PATH)


def _status() -> dict:
    entry = _read_credentials().get(_profile_key())
    if not isinstance(entry, dict) or not entry.get("accessToken"):
        return {"logged_in": False}
    return {
        "logged_in": True,
        "expires": entry.get("expires"),
        "has_refresh_token": bool(entry.get("refreshToken")),
        "profile": _profile_key(),
    }


def _start_login() -> dict:
    verifier = base64.urlsafe_b64encode(secrets.token_bytes(32)).rstrip(b"=").decode()
    challenge = (
        base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest())
        .rstrip(b"=")
        .decode()
    )
    login_id = secrets.token_urlsafe(12)
    now = time.time()
    with LOCK:
        for key in [k for k, entry in PENDING.items() if now - entry["ts"] > MAX_PENDING_AGE]:
            PENDING.pop(key, None)
        PENDING[login_id] = {
            "verifier": verifier,
            "ts": now,
            "status": "pending",
            "error": "",
            "expires": "",
        }
    query = urllib.parse.urlencode(
        {
            "scope": SCOPE,
            "response_type": "code",
            "client_id": CLIENT_ID,
            "code_challenge": challenge,
            "code_challenge_method": "S256",
            "redirect_uri": _redirect_uri(),
            "client_type": "USER_LEVEL",
            "state": login_id,
        }
    )
    return {"login_id": login_id, "authorize_url": f"{OAUTH_BASE}/authorize?{query}"}


def _extract_code(value: str) -> str:
    value = (value or "").strip()
    if not value:
        return ""
    if "code=" in value:
        query = value.split("?", 1)[1] if "?" in value else value
        params = urllib.parse.parse_qs(query.split("#", 1)[0])
        return (params.get("code") or [""])[0]
    return value if "/" not in value and " " not in value else ""


def _exchange_code(verifier: str, code: str) -> dict:
    body = urllib.parse.urlencode(
        {
            "grant_type": "authorization_code",
            "client_id": CLIENT_ID,
            "code_verifier": verifier,
            "code": code,
            "redirect_uri": _redirect_uri(),
        }
    ).encode()
    request = urllib.request.Request(
        f"{OAUTH_BASE}/token",
        data=body,
        headers={
            "Content-Type": "application/x-www-form-urlencoded",
            "Accept": "application/json",
            "User-Agent": "@smartthings/cli",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            data = json.load(response)
    except urllib.error.HTTPError as err:
        detail = err.read().decode("utf-8", "replace")[:300]
        return {"ok": False, "error": f"Token endpoint HTTP {err.code}: {detail}"}
    except Exception as err:  # noqa: BLE001
        return {"ok": False, "error": f"Token exchange failed: {err}"}
    access = data.get("access_token")
    if not isinstance(access, str) or not access:
        return {"ok": False, "error": "Il token endpoint non ha restituito access_token."}
    expires = datetime.fromtimestamp(
        time.time() + int(data.get("expires_in", 0) or 0), timezone.utc
    ).strftime("%Y-%m-%dT%H:%M:%S.000Z")
    entry = {
        "accessToken": access,
        "refreshToken": data.get("refresh_token", ""),
        "expires": expires,
        "scope": data.get("scope", SCOPE),
        "installedAppId": data.get("installed_app_id"),
        "deviceId": data.get("device_id"),
    }
    credentials = _read_credentials()
    credentials[_profile_key()] = entry
    _write_credentials(credentials)
    return {"ok": True, "expires": expires, "profile": _profile_key()}


def _complete_login(login_id: str, pasted: str) -> dict:
    code = _extract_code(pasted)
    if not code:
        return {"ok": False, "error": "URL di redirect non valido: manca il parametro code."}
    with LOCK:
        pending = PENDING.get(login_id)
        if pending is None:
            return {"ok": False, "error": "Sessione di login scaduta: ricarica la pagina e riprova."}
        if pending["status"] == "done":
            return {"ok": False, "error": "Login già completato.", "expires": pending["expires"]}
        verifier = pending["verifier"]
        PENDING.pop(login_id, None)
    result = _exchange_code(verifier, code)
    with LOCK:
        pending["status"] = "done" if result.get("ok") else "error"
        pending["error"] = "" if result.get("ok") else str(result.get("error", ""))
        pending["expires"] = str(result.get("expires", ""))
        PENDING[login_id] = pending
    return result


def _callback_finish(code: str, state: str) -> tuple[int, str]:
    """Handle the OAuth redirect (GET /finish?code=...&state=...) from the browser."""
    if not code:
        return 400, "Autorizzazione negata o codice mancante."
    with LOCK:
        if state and state in PENDING and PENDING[state]["status"] == "pending":
            login_id = state
        else:
            pending_ids = [
                key for key, entry in PENDING.items() if entry["status"] == "pending"
            ]
            login_id = pending_ids[-1] if pending_ids else ""
        if not login_id:
            return 400, "Nessun login in corso: avvia il login dalla pagina dell'addon."
        pending = PENDING[login_id]
        verifier = pending["verifier"]
        pending["status"] = "exchanging"
    result = _exchange_code(verifier, code)
    with LOCK:
        pending["status"] = "done" if result.get("ok") else "error"
        pending["error"] = "" if result.get("ok") else str(result.get("error", ""))
        pending["expires"] = str(result.get("expires", ""))
    if result.get("ok"):
        return 200, "Login completato: credenziali salvate. Puoi chiudere questa finestra."
    return 400, str(result.get("error", "Errore sconosciuto"))


def _login_status(login_id: str) -> dict:
    with LOCK:
        pending = PENDING.get(login_id)
        if pending is None:
            return {"status": "unknown"}
        return {
            "status": pending["status"],
            "error": pending["error"],
            "expires": pending["expires"],
        }


PAGE = """<!DOCTYPE html>
<html lang="it">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>SmartThings Bridge - Login</title>
<style>
  :root { color-scheme: light dark; }
  body { font-family: system-ui, -apple-system, "Segoe UI", Roboto, sans-serif; margin: 0; padding: 24px; max-width: 820px; margin: auto; }
  h1 { font-size: 1.4rem; margin-bottom: .2rem; }
  .sub { opacity: .7; margin-top: 0; font-size: .9rem; }
  .card { border: 1px solid #8884; border-radius: 12px; padding: 18px; margin: 18px 0; }
  button { background: #03a9f4; color: #fff; border: 0; border-radius: 8px; padding: 10px 16px; font-size: 1rem; cursor: pointer; }
  button:disabled { opacity: .5; cursor: default; }
  button.secondary { background: #8886; color: inherit; }
  code, .url { background: #8882; border-radius: 6px; padding: 10px; display: block; overflow-wrap: anywhere; font-family: ui-monospace, Consolas, monospace; font-size: .85rem; }
  textarea, input[type=text] { width: 100%; box-sizing: border-box; border: 1px solid #8886; border-radius: 8px; padding: 10px; font-family: ui-monospace, Consolas, monospace; font-size: .85rem; }
  textarea { min-height: 70px; }
  .row { display: flex; gap: 10px; align-items: center; flex-wrap: wrap; margin-top: 12px; }
  .msg { margin-top: 10px; font-size: .92rem; }
  .ok { color: #2e7d32; } .err { color: #c62828; }
  ol { line-height: 1.55; padding-left: 1.2rem; }
  .hidden { display: none; }
  .cmd { background: #8882; border-radius: 8px; padding: 10px; margin: 8px 0; }
  .cmd pre { margin: 0 0 6px; overflow-x: auto; font-family: ui-monospace, Consolas, monospace; font-size: .82rem; white-space: pre-wrap; overflow-wrap: anywhere; }
  .cmd button { padding: 5px 10px; font-size: .8rem; }
  .os { font-weight: 600; margin-top: 12px; }
</style>
</head>
<body>
<h1>SmartThings Bridge</h1>
<p class="sub">Login con Samsung Account (OAuth del client SmartThings CLI, scope controller:stCli)</p>

<div class="card">
  <strong>Stato:</strong> <span id="status">caricamento…</span>
  <div class="row">
    <button class="secondary" id="refresh">Aggiorna stato</button>
  </div>
</div>

<div class="card" id="step1">
  <h2>1. Avvia il login</h2>
  <p>Genera l'URL di autorizzazione Samsung (PKCE). Nessuna password passa da questo server.</p>
  <div class="row"><button id="start">Avvia login</button></div>
  <div id="urlBox" class="hidden">
    <p>Apri questo URL nel browser, accedi col tuo Samsung Account e autorizza:</p>
    <div class="url"><a id="url" target="_blank" rel="noopener"></a></div>
    <div class="row"><button class="secondary" id="copy">Copia URL</button></div>
  </div>
</div>

<div class="card hidden" id="step2">
  <h2>2. Completa il login</h2>
  <p>Dopo l'autorizzazione il browser aprirà <code>http://localhost:61973/finish?code=...</code>
  (porta loopback imposta da Samsung: non è un URL di Home Assistant).
  Perché il login si completi da solo, apri questo tunnel SSH <b>prima</b> di aprire
  l'URL di autorizzazione e lascialo aperto finché il login non è finito
  (una sola volta per sessione):</p>

  <div class="os">Windows / Linux / macOS (terminale)</div>
  <div class="cmd">
    <pre id="cmdSsh">ssh -N -p 2222 -L 61973:127.0.0.1:61973 tunnel@HA_HOST</pre>
    <button class="secondary" data-copy="cmdSsh">Copia comando</button>
  </div>
  <p class="sub"><code>HA_HOST</code> è l'indirizzo IP di Home Assistant
  (<code id="haHost">HA_HOST</code>). Il server SSH è incluso in questo addon sulla porta
  <b>2222</b> (solo inoltro, nessuna shell: accetta soltanto <code>127.0.0.1:61973</code>)
  e si attiva impostando l'opzione <b>ssh_password</b> nelle impostazioni dell'addon.
  Alla richiesta della password digita quella impostata in <b>ssh_password</b>.
  Su Windows 10/11 il client <code>ssh</code> è già incluso, non servono privilegi di
  amministratore. Il tunnel inoltra <code>127.0.0.1:61973</code> del tuo PC alla porta 61973
  dell'addon, è cifrato e si chiude con Ctrl+C. Alla richiesta di conferma dell'host key
  rispondi <code>yes</code>.</p>

  <p>Se non vuoi inoltrare la porta, ignora l'errore di connessione del browser,
  copia l'<b>URL completo dalla barra degli indirizzi</b> (contiene <code>?code=</code>) e incollalo qui sotto.</p>
  <textarea id="redirect" placeholder="http://localhost:61973/finish?code=..."></textarea>
  <div class="row">
    <button id="complete">Completa login</button>
    <button class="secondary" id="again">Ricomincia</button>
  </div>
  <div class="msg" id="result"></div>
</div>

<script>
let loginId = null;
const $ = (id) => document.getElementById(id);

async function api(path, body) {
  const opts = { method: body === undefined ? 'GET' : 'POST', headers: {} };
  if (body !== undefined) { opts.headers['Content-Type'] = 'application/json'; opts.body = JSON.stringify(body); }
  const res = await fetch(path, opts);
  return await res.json();
}

async function loadStatus() {
  try {
    const s = await api('api/status');
    $('status').textContent = s.logged_in
      ? `autenticato (scade ${s.expires || '?'}, refresh token ${s.has_refresh_token ? 'presente' : 'assente'})`
      : 'non autenticato';
  } catch (e) { $('status').textContent = 'errore: ' + e; }
}

$('refresh').onclick = loadStatus;

$('start').onclick = async () => {
  $('start').disabled = true;
  try {
    const r = await api('api/login/start', {});
    if (!r.authorize_url) throw new Error(JSON.stringify(r));
    loginId = r.login_id;
    const a = $('url'); a.href = r.authorize_url; a.textContent = r.authorize_url;
    $('urlBox').classList.remove('hidden');
    $('step2').classList.remove('hidden');
    startPolling();
  } catch (e) { alert('Errore: ' + e); }
  $('start').disabled = false;
};

// Fill HA host in the copy/paste commands (hostname used to open this page).
(function () {
  const host = window.location.hostname || 'HA_HOST';
  document.querySelectorAll('#cmdSsh').forEach((el) => {
    el.textContent = el.textContent.replaceAll('HA_HOST', host);
  });
  const h = document.getElementById('haHost');
  if (h) h.textContent = host;
  document.querySelectorAll('button[data-copy]').forEach((btn) => {
    btn.onclick = async () => {
      const text = document.getElementById(btn.dataset.copy).textContent;
      try { await navigator.clipboard.writeText(text); btn.textContent = 'Copiato'; }
      catch (e) { btn.textContent = 'Copia manuale'; }
      setTimeout(() => { btn.textContent = 'Copia comando'; }, 1500);
    };
  });
})();

let pollTimer = null;
function startPolling() {
  if (pollTimer) clearInterval(pollTimer);
  pollTimer = setInterval(async () => {
    if (!loginId) { clearInterval(pollTimer); pollTimer = null; return; }
    try {
      const s = await api('api/login/status?login_id=' + encodeURIComponent(loginId));
      if (s.status === 'done') {
        clearInterval(pollTimer); pollTimer = null;
        $('result').innerHTML = '<span class="ok">Login completato (redirect automatico ricevuto). Scade: ' + (s.expires || '?') + '</span>';
        loginId = null;
        await loadStatus();
      } else if (s.status === 'error') {
        clearInterval(pollTimer); pollTimer = null;
        $('result').innerHTML = '<span class="err">' + (s.error || 'Errore sconosciuto') + '</span>';
      }
    } catch (e) { /* ignore transient errors */ }
  }, 1500);
}

$('copy').onclick = () => { navigator.clipboard && navigator.clipboard.writeText($('url').textContent); };

$('complete').onclick = async () => {
  const pasted = $('redirect').value.trim();
  if (!loginId) { $('result').innerHTML = '<span class="err">Prima avvia il login.</span>'; return; }
  if (!pasted) { $('result').innerHTML = "<span class='err'>Incolla l'URL di redirect.</span>"; return; }
  $('complete').disabled = true;
  $('result').textContent = 'Scambio del codice…';
  try {
    const r = await api('api/login/complete', { login_id: loginId, redirect_url: pasted });
    if (r.ok) {
      $('result').innerHTML = '<span class="ok">Login completato e credenziali salvate. Scade: ' + (r.expires || '?') + '</span>';
      loginId = null;
      await loadStatus();
    } else {
      $('result').innerHTML = '<span class="err">' + (r.error || 'Errore sconosciuto') + '</span>';
    }
  } catch (e) { $('result').innerHTML = '<span class="err">Errore: ' + e + '</span>'; }
  $('complete').disabled = false;
};

$('again').onclick = () => { $('redirect').value = ''; $('result').textContent = ''; $('start').click(); };

loadStatus();
</script>
</body>
</html>
"""


class Handler(BaseHTTPRequestHandler):
    server_version = "SmartThingsLogin/1.0"

    def log_message(self, fmt: str, *args) -> None:
        print("[login_web] " + fmt % args, flush=True)

    def _json(self, status: int, payload: dict) -> None:
        body = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _html(self, content: str) -> None:
        body = content.encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path.rstrip("/") or "/"
        if path.endswith("/api/status"):
            self._json(200, _status())
        elif path.endswith("/api/login/status"):
            query = urllib.parse.parse_qs(parsed.query)
            self._json(200, _login_status((query.get("login_id") or [""])[0]))
        elif path.endswith("/api/login/start"):
            self._json(405, {"error": "POST required"})
        elif path.endswith("/api/login/complete"):
            self._json(405, {"error": "POST required"})
        else:
            self._html(PAGE)

    def do_POST(self) -> None:
        path = urllib.parse.urlparse(self.path).path.rstrip("/") or "/"
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(min(length, 65536)) if length else b"{}"
        try:
            payload = json.loads(raw.decode("utf-8") or "{}")
        except ValueError:
            payload = {}
        if path.endswith("/api/login/start"):
            self._json(200, _start_login())
        elif path.endswith("/api/login/complete"):
            self._json(200, _complete_login(str(payload.get("login_id", "")), str(payload.get("redirect_url", ""))))
        else:
            self._json(404, {"error": "not found"})


class CallbackHandler(BaseHTTPRequestHandler):
    """OAuth redirect target (http://localhost:61973/finish)."""

    server_version = "SmartThingsCallback/1.0"

    def log_message(self, fmt: str, *args) -> None:
        print("[login_cb] " + fmt % args, flush=True)

    def _send(self, status: int, message: str) -> None:
        body = (
            "<!DOCTYPE html><html lang='it'><head><meta charset='utf-8'>"
            "<title>SmartThings Bridge</title></head>"
            f"<body style='font-family:sans-serif;padding:24px'><h2>{message}</h2></body></html>"
        ).encode()
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        if parsed.path.rstrip("/") != "/finish":
            self._send(404, "Not found")
            return
        query = urllib.parse.parse_qs(parsed.query)
        error = (query.get("error") or [""])[0]
        if error:
            desc = (query.get("error_description") or [error])[0]
            self._send(400, f"Autorizzazione negata: {desc}")
            return
        code = (query.get("code") or [""])[0]
        state = (query.get("state") or [""])[0]
        status, message = _callback_finish(code, state)
        self._send(status, message)


def _start_callback_server() -> None:
    try:
        port = _callback_port()
        server = ThreadingHTTPServer(("0.0.0.0", port), CallbackHandler)
    except OSError as err:
        print(f"[login_cb] cannot listen on {_callback_port()}: {err}", flush=True)
        return
    print(f"[login_cb] listening on 0.0.0.0:{_callback_port()}", flush=True)
    server.serve_forever()


def main() -> None:
    os.makedirs(os.path.dirname(CREDENTIALS_PATH) or ".", exist_ok=True)
    threading.Thread(target=_start_callback_server, daemon=True).start()
    print(f"[login_web] listening on 0.0.0.0:{PORT}, credentials {CREDENTIALS_PATH}", flush=True)
    ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()


if __name__ == "__main__":
    main()
