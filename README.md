# smartthings_app — Home Assistant integration + Windows bridge

Cloud integration for SmartThings appliances using the **OAuth token of the
SmartThings app** or the **SmartThings CLI login**, without a developer
subscription or Personal Access Token.

How it works:

```
SmartThings app (Windows, signed in)        SmartThings CLI (smartthings devices)
        │ AccessToken in settings.dat               │ OAuth access/refresh token
        │ (DPAPI, current Windows user)             │ %LOCALAPPDATA%\@smartthings\cli\Data\credentials.json
        ▼                                           ▼
windows_bridge/bridge.py --source app   |   windows_bridge/bridge.py --source cli
        │ GET /token (loopback HTTP)
        ▼
custom_components/smartthings_app  ──API v1──▶ api.smartthings.com
```

With `--source app` the bridge only reads the app's settings and swaps the
Samsung Account token for a SmartThings JWT (about 30 minutes, renewed on every
poll). With `--source cli` it uses the CLI's OAuth access token and refreshes
it automatically with the stored refresh token (valid ~24 hours); the
SmartThings Windows app is not needed at runtime. The CLI login is a one-off:
run `smartthings devices` once, then start the bridge with `--source cli`.


## Project layout

```
.
├── custom_components/
│   └── smartthings_app/          Home Assistant integration
│       ├── __init__.py
│       ├── binary_sensor.py
│       ├── config_flow.py        user, reconfigure, options, Supervisor discovery
│       ├── const.py
│       ├── coordinator.py        polls /status every scan_interval
│       ├── manifest.json
│       ├── number.py             writable fridge/freezer setpoints
│       ├── sensor.py             power, energy, temperatures, filter, versions
│       ├── switch.py             ice maker, Power Cool/Freeze, vacation mode
│       └── translations/         en.json, it.json
├── addon/
│   └── smartthings_bridge/       Home Assistant app (CLI + token bridge)
│       ├── config.yaml
│       ├── Dockerfile
│       ├── DOCS.md
│       ├── rootfs/
│       │   ├── etc/cont-init.d/  credential dir, discovery announcement, SSH tunnel setup
│       │   ├── etc/services.d/   bridge (8765), webui (8099 ingress), sshd (2222)
│       │   └── opt/smartthings_bridge/
│       │       ├── bridge.py     token server, CLI refresh
│       │       └── login_web.py  Samsung Account OAuth login page + callback
│       └── translations/         en.yaml, it.yaml
├── windows_bridge/               standalone bridge for Windows (app or CLI token)
│   ├── bridge.py
│   └── extract_token.py
├── tools/
│   └── merge_statistics.py       merge legacy recorder statistics after re-install
├── repository.yaml               Home Assistant app repository metadata
├── LICENSE                       MIT
└── README.md
```

## 1. Windows bridge

For the CLI source (recommended, no dependency on the app staying signed in):

```powershell
cd windows_bridge
$env:ST_BRIDGE_TOKEN = "choose-a-secret"
python bridge.py --source cli --port 8765
```

For the original app source, run as the same Windows user that runs the
signed-in SmartThings app:

```powershell
cd windows_bridge
$env:ST_BRIDGE_TOKEN = "choose-a-secret"
python bridge.py --port 8765
```

The CLI credentials are stored by the CLI in
`%LOCALAPPDATA%\@smartthings\cli\Data\credentials.json`; use
`--cli-credentials <path>` or `--cli-profile <name>` to override. The file
contains live tokens: restrict its access, and if the refresh token is revoked
run `smartthings devices` once to sign in again.

Endpoints:

- `GET /health` → `{"status":"ok"}`
- `GET /token` (header `X-Bridge-Token: <secret>` if configured) →
  `{"access_token": "<JWT>", "expires_at": ..., "expires_in": ...}`

### Polling interval

Default 30 s (`DEFAULT_SCAN_INTERVAL` in `const.py`). Configurable per entry:
**Settings → Devices & services → Samsung Family Hub with Cloud bridge → Configure** (options flow,
range 5–600 s). The coordinator reads `entry.options["scan_interval"]` and the
entry reloads automatically when it changes.

Notes:

- With `--source app` the app's Samsung Account token is short-lived (the app
  itself refreshes it while signed in). Keep the SmartThings app installed and
  signed in on this machine, and run the bridge as the same Windows user.
- With `--source cli` there is no dependency on the SmartThings app. The
  bridge refreshes the CLI token itself and writes the rotated tokens back to
  `credentials.json`; if the refresh token is revoked, re-run
  `smartthings devices` once.
- The bridge binds to `127.0.0.1` by default. If Home Assistant runs on another
  host, bind to the LAN interface (`--host 0.0.0.0`) and always set
  `--api-token`.
- `python extract_token.py --jwt` prints the tokens for debugging; do not share
  its output.

## 2. Home Assistant integration

Copy `custom_components/smartthings_app` into the HA `custom_components`
directory and restart Home Assistant.

Settings → Devices & services → Add integration → **Samsung Family Hub
with Cloud bridge**:

1. Bridge URL: `http://<bridge-host>:8765`
2. Bridge token: the `ST_BRIDGE_TOKEN` value
3. Choose the appliance from the list fetched with the app token

 SmartThings reports power in tenths of a watt and energy in Wh; the
 integration scales them to W and kWh (`power`, `energy` cumulative,
 `last_month_energy`, `this_month_energy`).

 Entities created: fridge/freezer temperature, writable fridge/freezer setpoints
(number), fridge/freezer door, energy saving mode, vacation mode, firmware
update available, power, energy, monthly energy, water filter, ice maker state,
software and firmware version, ice maker switch, Power Cool, Power Freeze and
Vacation mode switches (via the cloud commands API).

## Merging old statistics

If the integration is re-installed with new entity IDs after the old one was
removed, `tools/merge_statistics.py` merges the new recorder statistics into
the legacy statistic IDs (energy/power/water filter), rescales Wh<->kWh,
continues the cumulative energy sum and renames the entity registry entries.

Stop Home Assistant before running it. Dry-run first:

```bash
python3 tools/merge_statistics.py --db /config/home-assistant_v2.db
```

Apply (backs up `home-assistant_v2.db` and `.storage/core.entity_registry`):

```bash
python3 tools/merge_statistics.py --db /config/home-assistant_v2.db --apply --merge-states --drop-conflicting-registry-entries
```

Then start Home Assistant.

## Limits

- Unofficial: it reuses the SmartThings app token, not the public API plan.
  Samsung can change token formats, endpoints or scopes at any time.
- The app token must be refreshed by the app; if the app is signed out or the
  Samsung Account session expires, the bridge fails until the app refreshes it.

### SmartThings API plans (Nov-Dec 2026) and why not a PAT

Since November 4, 2026 Samsung sells the direct cloud API ("API Access Apps",
OAuth apps registered by a developer) through paid **Developer Plan** /
**Business Plan** subscriptions. From **December 15, 2026** an app without a
paid plan is suspended at the gateway (the app is not deleted, its API calls
are refused). That is why the official Home Assistant `smartthings`
integration stopped on December 16, 2026: its OAuth app lost access. HA now
asks for a Personal Access Token only to *provision* a per-user OAuth app, and
shows "SmartThings API Plan required" (`entitlement_required`) when the account
has no plan.

Personal Access Tokens (PATs) still exist on `account.smartthings.com/tokens`,
but Samsung describes them as meant for temporary developer testing and
lightweight scripts, not for ongoing integrations, and they do not remove the
plan requirement for API Access Apps.

This project does not use an API Access App, so it is not affected today:

| Credential source | What it is | Plan needed |
|---|---|---|
| `--source cli` (addon, default on Linux) | OAuth token of the SmartThings CLI public client (`controller:stCli`, `d18cf96e-...`) | no — the CLI stays free for both paid and non-paid users |
| `--source app` (Windows) | token of the official SmartThings app, exchanged at `client.smartthings.com/caravel/oauth/swap_token` | no |
| Home Assistant `smartthings` integration | own OAuth API Access App | **yes** (from Dec 15, 2026) |
| PAT pasted in an integration | used to create an OAuth app | **yes** |

Consequences: a PAT is not a useful fallback; the real fallback is `--source
app` (the Windows app, free) or, as a last resort and without 2FA support, a
direct Samsung Account email/password login (`us-auth2.samsungosp.com`, not
documented by Samsung). The CLI source may stop working if Samsung revokes the
`controller:stCli` client; in that case the addon log will show a 401/403 from
`auth-global.api.smartthings.com/oauth/token`.

- No local OCF access: the fridge's firmware does not expose a usable local
  stack (see the LocalThings probe results).

## 3. Home Assistant app (addon) — no Windows PC needed

`addon/smartthings_bridge/` is the Home Assistant app with the SmartThings CLI
inside the HA host plus the token bridge:

- runs `bridge.py --source cli --host 0.0.0.0 --port 8765 --api-token <bridge_token>`
  with `credentials.json` in `/config/xdg/@smartthings/cli/`;
- web UI (ingress `8099`) for the Samsung Account login (the callback port
  61973 is forwarded with a one-time SSH tunnel to the app's own forward-only
  SSH server on port 2222, enabled by the optional `ssh_password`);
- `bridge_token`: leave empty and the app generates it once in
  `/config/bridge_token`; the same value is sent to `smartthings_app` through
  Supervisor discovery (`discovery: [smartthings_app]`), so the integration
  needs no manual URL/token.

### Install

Home Assistant has no way to install an app from a folder on your PC, so the app
must either be published as a Git repository or copied into the **local apps**
folder of the HA host. Built-in apps and apps from custom repositories (e.g.
Hikvision) are *not* in that folder: Supervisor clones them into its own data
directory (`/mnt/data/supervisor/apps/git/<hash>`), which is why the local apps
folder is empty.

#### A. Git repository (same as Hikvision)

The repository root contains `repository.yaml`; the app is in
`addon/smartthings_bridge/`.

1. Push this folder (`repository.yaml` + `addon/smartthings_bridge/`) to a Git
   repository you can reach from HA (GitHub, Gitea, ...).
2. In Home Assistant: **Impostazioni → App → Installa app → ⋮ → Repository**,
   add the repository URL and close.
3. Reload (⋮ → **Ricarica** if needed), find **Samsung Family Hub Cloud Bridge** and
   click **Installa**.

#### B. Local app (copy into the local apps share)

The local apps share is the `local_apps` share in Samba (legacy name
`addons`; both point to the same directory: `/mnt/data/supervisor/apps/local`
on HA OS; older releases mounted it inside apps as `/addons`).

1. Copy the contents of `addon/smartthings_bridge/` (`config.yaml`,
   `Dockerfile`, `rootfs/`, `translations/`, `DOCS.md`) into
   `local_apps/smartthings_bridge/` on the HA host — via Samba
   (`\\<ha-ip>\local_apps\smartthings_bridge`), the **File editor** app, or
   an SSH shell (`scp -r addon/smartthings_bridge/* root@<ha-ip>:/mnt/data/supervisor/apps/local/smartthings_bridge/`).
2. In Home Assistant: **Impostazioni → App → Installa app → ⋮ → Ricarica**, then
   **Samsung Family Hub Cloud Bridge** (under *Local apps*) → **Installa**.

#### After install

1. (Optional) Configure: leave `bridge_token` empty (generated on first start
   in `/config/bridge_token`), `cli_profile: default`, set `ssh_password` only
   if you want the forward-only SSH tunnel on port 2222 for the browser login.
2. Start the app, open **Samsung Family Hub Cloud** in the sidebar and sign in with
   the Samsung Account following `addon/smartthings_bridge/DOCS.md` step 2.
3. Copy `custom_components/smartthings_app/` into HA `/config/custom_components/`
   and restart Home Assistant. The app sends the Supervisor discovery, so the
   integration is proposed with the addon internal URL (from the addon log) and the token
   already filled; choose the appliance.

Updating: for the Git route use the store's update/reload; for the local route
replace the folder and **Ricarica/Ricostruisci** the app. When changing
`bridge_token` or the app files, restart the app so discovery is sent again.

## Releasing

`tools/release.py` cuts a release in one step: it bumps both versions (integration
`manifest.json` and addon `config.yaml`), commits, creates tag `vX.Y.Z`, pushes
and creates the GitHub release (using the token stored in Git Credential
Manager; `--no-release` skips the API call).

```bash
python3 tools/release.py patch --dry-run       # show what would happen
python3 tools/release.py 1.1.0 --notes "..."   # bump, commit, tag, push, release
python3 tools/release.py minor                 # 1.0.1 -> 1.1.0
```

Then in Home Assistant: HACS picks up the new release for the integration;
the addon store shows **Aggiorna** (reload the store first).

## License

MIT — see [LICENSE](LICENSE).
