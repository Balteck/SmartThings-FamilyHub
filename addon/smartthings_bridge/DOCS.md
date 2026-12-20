# Samsung Family Hub Cloud Bridge

Home Assistant app that runs:

- a **token bridge** (`bridge.py --source cli`) on TCP 8765 that serves
  `GET /token` (header `X-Bridge-Token`) to the `smartthings_app` integration
  and refreshes the OAuth token automatically;
- a **web login UI** (ingress, port 8099) to sign in with the Samsung Account
  in your browser and store `credentials.json`;
- the **SmartThings CLI** (`@smartthings/cli` 3.0.1, Node 24) for diagnostics.

The SmartThings Windows app is not needed. The OAuth access/refresh token pair
is stored in `/config/xdg/@smartthings/cli/credentials.json`, mapped to the
app's persistent config folder (`app_config` -> `/addon_configs/smartthings_bridge`).

## 1. Configure

Keep `cli_profile: default` and start the app. `bridge_token` is optional: if
left empty the addon generates a random token once and stores it in
`/config/bridge_token` (persistent, mode 600); the same token is sent to the
integration through discovery, so you normally never have to touch it. Set it
explicitly only if you want a fixed secret (same value used in the integration).

Optional, for the browser login (step 2.A): set `ssh_password` to a password
(at least 8 characters recommended). This enables the addon's own forward-only
SSH server on port 2222 (user `tunnel`). If you leave it empty the SSH server
stays off and you can still complete the login by pasting the redirect URL.
After the login you can clear the option and restart the app to close port
2222.

## 2. Login (one time)

### A. Web UI (recommended)

1. Open **Samsung Family Hub Cloud** from the HA sidebar (ingress panel).
2. Click **Avvia login**: the page shows the Samsung authorize URL.
3. Open it in your browser, sign in with the Samsung Account and authorize.
4. SmartThings redirects the browser to `http://localhost:61973/finish?code=...`.
   That address is the OAuth client's loopback callback (Samsung does not allow
   any other redirect), so the PC's port 61973 must be forwarded to this addon
   (which listens on 61973 and publishes it on the HA host).

   The addon includes its own **forward-only SSH server** on port **2222**
   (chosen to avoid conflicts with the Terminal & SSH app on port 22; no
   separate SSH app is needed). Enable it by setting `ssh_password` in the app
   options: the server accepts password auth for the unprivileged user `tunnel`
   (no shell, `ForceCommand /bin/false`, `PermitTTY no`) and only permits
   forwarding to `127.0.0.1:61973` (`PermitOpen`). If `ssh_password` is empty
   the SSH server is not started and port 2222 stays closed.

   Open the tunnel before the authorize URL and keep it open until the login
   finishes (one time per session). Works on Windows (ssh.exe is included in
   Windows 10/11), Linux and macOS; no admin rights needed:

   ```bash
   ssh -N -p 2222 -L 61973:127.0.0.1:61973 tunnel@<home-assistant-ip>
   # type the ssh_password when asked; Ctrl+C to close. Answer "yes" to the host key prompt once.
   ```

   The addon page shows the same command with the HA host already filled in
   and a copy button. With the tunnel open the login completes automatically:
   the callback page exchanges the code and the addon page updates itself (it
   polls `/api/login/status`).
5. Without the forwarding, ignore the browser's connection error, copy the **full
   URL from the address bar** and paste it in the page, then click **Completa
   login**. The result is identical.

No password is sent to the addon: the login and the consent happen on Samsung's
site, and only the one-time authorization code reaches the addon.
The addon must be reachable from your browser (it is, via HA ingress).

### B. Reuse an existing CLI login

If you already ran `smartthings devices` on another machine (Windows/Linux/WSL),
copy that machine's `credentials.json` over the addon config file (for example
with the Terminal & SSH app, or the File editor app: `/addon_configs/smartthings_bridge/xdg/@smartthings/cli/credentials.json`).

File locations: Linux/WSL `~/.local/share/@smartthings/cli/credentials.json`,
Windows `%LOCALAPPDATA%\@smartthings\cli\Data\credentials.json`.

### C. CLI login (advanced)

The CLI is installed in the addon; `smartthings devices` opens the same OAuth
flow and writes the same `credentials.json`. To run a shell in the addon you
need your own SSH access (e.g. the Terminal & SSH app):

```bash
docker exec -it addon_smartthings_bridge bash
XDG_DATA_HOME=/config/xdg smartthings devices --profile default
```

It prints `http://localhost:61973/start`; open it in the browser on the PC that
has the tunnel from step A (port 2222). When the CLI prints the device list,
the credentials are saved.

## 3. Connect Home Assistant

No manual configuration is needed. The addon sends a Home Assistant discovery
message (`service: smartthings_app`) with the bridge URL and token:

```bash
# what the addon publishes (00-smartthings.sh)
smartthings_app -> { "bridge_url": "http://<addon-hostname>:8765",
                     "bridge_token": "<token from options or /config/bridge_token>" }
```

- **New install:** after the addon starts, Home Assistant offers the discovered
  `Samsung Family Hub with Cloud bridge` integration; follow the confirmation and pick the device.
  The token is generated by the addon (`/config/bridge_token`) and sent through
  discovery, so nothing has to be copied by hand. If the discovery was sent
  before the integration was installed, restart HA (Supervisor re-announces it
  at startup); no need to restart the addon as long as `bridge_token` did not
  change.
- **Existing entry (upgrade, e.g. from the Windows bridge):** the addon must be
  restarted after the new integration version is installed and HA is back up:
  discovery is sent by the addon init script, so a Home Assistant restart alone
  does not resend it. Once resent, it updates the stored `bridge_url` and
  `bridge_token` in place (same `unique_id`, so entities and statistics are
  kept) and aborts with "already configured". No deletion of the device is
  needed. (Alternatively use **Reconfigure** and type the URL/token from
  `/config/bridge_token`.)
- **Manual change:** integration entry menu (three dots) → **Reconfigure**
  (or **Configure** → options) lets you edit the bridge URL and token without
  removing the entry.

Use `http://<addon-hostname>:8765`, the addon's internal hostname shown in its
log (`Bridge discovery URL: http://<hostname>:8765`). For apps from a custom Git
repository Supervisor prefixes the slug with the repository hash, so the
hostname looks like `4e96c00e-smartthings-bridge` (not `smartthings-bridge`).
Do not use `127.0.0.1`: inside the Home Assistant container it is Home Assistant
itself, not the addon. `http://<home-assistant-ip>:8765` also works when the
addon publishes port 8765.

The bridge only serves `/health`, `/status` and `/token`; HA calls
`api.smartthings.com` directly. `/status` (same `X-Bridge-Token` header) returns
the credentials state without touching the token: source, whether an access
and a refresh token are stored, expiry and `expires_in` seconds — useful to
check the 24-hour refresh.

```bash
curl -s -H "X-Bridge-Token: $(cat /config/bridge_token)" \
  http://smartthings-bridge:8765/status | python3 -m json.tool
```

## Tokens and refresh

`bridge.py --source cli` uses the access token until ~60 s before expiry, then
refreshes it via `https://auth-global.api.smartthings.com/oauth/token` and
rotates `credentials.json` atomically. Do not run a second bridge or CLI
refresh against a copy of the same file: the refresh token is single-use.

If the refresh token is revoked/expired, `/token` returns 502 with an error
(and the bridge logs `Bridge token error: ... 401/403 ...`), and you repeat step
2. A 401/403 on the refresh call can also mean Samsung revoked the CLI client
or that the account needs a paid API plan; see the README section "SmartThings
API plans" for the difference.
