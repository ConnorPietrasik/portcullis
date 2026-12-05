# portcullis

Home-server admin panel: dashboard and whitelisted privileged actions for a
home server with AMD GPUs, behind Traefik + Authelia 2FA. Also manages a
[Radiance](https://codeberg.org/StillDeadcode/radiance) GPU fleet (AMD AI PRO R9700s — chat LLMs + image/video generation) and a NameSilo
DDNS timer (for the server's dynamic IP).

The architecture follows its name: one gated entrance to the host (Traefik), one privileged path (panel-do), everything else default-deny.

```
Traefik ─┬─ pietrasik.top            → portfolio container
         ├─ panel.pietrasik.top/     → panel-web container
         ├─ panel.pietrasik.top/api  → host API on 172.17.0.1:8010
         ├─ llm.pietrasik.top/v1     → LLM fallback router (panel-api: first instance UP in the panel-configured order, Settings view)
         ├─ <name>.pietrasik.top     → gpu-<name> container
         ├─ search.pietrasik.top     → searxng agent API
         ├─ searx.pietrasik.top      → searxng UI
         ├─ servitor.pietrasik.top   → agent VM (chat UI; gates: Authelia + edge key)
         ├─ auth.pietrasik.top       → Authelia
         └─ *.pietrasik.top          → future apps

host API (systemd, user 'panel') ─┬─ /sys, /proc
                                 ├─ llm router
                                 ├─ gpu pool
                                 └─ sudo -n panel-do

panel-ddns (systemd timer, user 'panel') ─→ NameSilo API

(no docker.sock mounted anywhere — traefik is file provider only)
```

## Repo layout

| path | what it is |
|---|---|
| `setup/` | setup scripts to run in order, see below |
| `compose/` | the edge stack to deploy to /opt/panel (traefik file-provider only, authelia, panel UI) |
| `panel-api/` | FastAPI host service (→ /opt/panel-api, run by panel-api.service) |
| `panel-do/` | Go whitelist dispatcher (add actions [per RUNBOOK](docs/RUNBOOK.md#add-a-privileged-action)) |
| `ddns/` | stdlib-python systemd timer (updates the apex record in NameSilo for the dynamic IP) |
| `tools/` | client-side helpers (`panel-hosts.sh`: pins the routed names to the server LAN IP in *your* machine's /etc/hosts) |
| `docs/RUNBOOK.md` | phase-by-phase deploy + verify + hardening guide |
| `docs/ARCHITECTURE.md` | why it's built this way, trust boundaries |

## Quickstart (on the server)

Main target system: CachyOS (Arch), UFW ships installed and enabled (the only firewall change:
[RUNBOOK → UFW](docs/RUNBOOK.md#ufw-required) — two rules between `make deploy` and `make api`; never touches SSH). Any other Arch-based distro works: install and enable `ufw` before Phase 2 (RUNBOOK → UFW).

**[docs/RUNBOOK.md](docs/RUNBOOK.md) is the deploy guide.** Follow it step by step (0=manual NameSilo DNS prep, 5=final checks from an external network):

- **UFW is a required step between `make deploy` and `make api`** (RUNBOOK → UFW) — `make api` refuses to run until it is in place
```
make preflight
make secrets   # then fill NAMESILO_API_KEY + LLM_API_KEY in .env (uncomment it) and create users_database.yml
make deploy
make ddns
# (UFW rules here — make doctor checks)
make panel-do
make api       # gated on UFW
make doctor    # any time: whole-stack pass/fail report
```

`make stack` is the sequence `deploy → ddns → panel-do → api` for re-runs.

First login `https://auth.pietrasik.top` then `https://panel.pietrasik.top` (Authelia asks you to register TOTP at first login).

## Local dev (no deploy)

```
# on the server, in one shell:
cd /opt/panel-api && PANEL_DEV=1 venv/bin/uvicorn main:app --port 8010  # auth disabled, do not use in production
# in the repo:
cd compose/panel-frontend && npm install && npm run dev
```

(vite proxies API calls to localhost:8010)

Pre-push gates in the checkout (dev-only): `make verify` (bash syntax + shellcheck + python syntax + gofmt/vet), `make lint` (ruff), `make test` (pytest on the pure logic), `make typecheck` (frontend tsc).

## Day 2

- **Stack updates** = `make update`: one command for everything, requires `make doctor` before running, syncs the repo to the server (compose, routes, authelia, panel-frontend, searxng configs, `.env`) + floats package versions within their declared lines + auto-rollback. Details: [RUNBOOK → Updates](docs/RUNBOOK.md#updates)
- **New app** = compose service on network "edge" + router/service in compose/traefik/dynamic/ + optional authelia rule → `make update` → [RUNBOOK → Add an app](docs/RUNBOOK.md#add-an-app)
- **New privileged action** = edit the ACTIONS section of panel-do/main.go → `make panel-do` → [RUNBOOK → Add a privileged action](docs/RUNBOOK.md#add-a-privileged-action)
- **Update the LLM router's instance priority order** = the panel's Settings view, save order
- **GPU fleet** = GPUs tab in the panel: GPU assignment per instance (auto-grab N from the pool of free cards, or pick exact cards), start/stop, boot-autostart, assignments persist across stops/reboots/updates
- **Rotate secrets** = edit .env, `make update`
- Logs = `make logs`, status = `make status`

## From the LAN

The router doesn't hairpin and I can't control it, so `tools/panel-hosts.sh` pins the routed names (the Hosts from the `traefik/dynamic` routes in your checkout) to the server LAN IP in *your* machine's `/etc/hosts`. Only the address changes, so TLS/Authelia still work as usual (script details in RUNBOOK → Add an app). The server pins its own `/etc/hosts` on each `make update` (its route checks curl the public names from the server, which need the pin; `make doctor` only relies on the pin being there).

GPL-3.0 © Connor Pietrasik
