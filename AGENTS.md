# Portcullis

Home server admin panel and whitelisted privileged actions behind Traefik + Authelia 2FA on a CachyOS (Arch) machine (pietrasik.top). Radiance GPU fleet management (chat LLMs + image/video gen on the same pool of AMD AI PRO R9700 GPUs) and NameSilo DDNS timer (dynamic IP).

One gated entrance to the host (Traefik), one privileged path through it (panel-do), everything else default-deny.

- `docs/RUNBOOK.md` and `docs/ARCHITECTURE.md` are the reference documentation (deploy and Day-2 commands including UFW, troubleshooting) and the trust boundaries and rationale for this setup
- This container is a dev environment: You don't have sudo access (the setup scripts assume the server) and the make deploy/update targets will fail
- The repo is the single source of truth. Everything is deployed to the server one-way
- Keeps comments / docstrings / etc short and avoid including anything unneeded like restating information that's already said by the code / history / etc.

## Repo structure

- `setup/`: Idempotent bash scripts, run in numerical order (11-autoupdate.sh installs a timer that runs the update command daily but is disabled by default)
- `compose/`: The edge stack (docker-compose.yml, traefik/dynamic routes, authelia config, GPU fleet configs in gpu-configs/, frontend) deployed to `/opt/panel`
  * Radiance instances are started with `radiance --config`, so all instance settings are YAML config files in compose/gpu-configs/ — one per seat shape (`gpu-27b.yaml` serves gpu-27b/-1/-2, `gpu-gentp1.yaml` serves gentp1a/b); the compose block's mount is the service→config mapping (panel-do's gpu-fleet reports it to panel-api, doctor reads it — there is no name convention); fork a file when an instance diverges from its seat
- `panel-api/`: FastAPI host service (systemd, user: panel; 172.17.0.1:8010 — the docker0 gateway IP, so containers on the edge network can connect directly by IP). Deployed to `/opt/panel-api` by `make api` (panel-api.service)
  * `main.py`: Metrics, container list, actions, LLM router (fallback to first instance that's up, order configurable in the Settings UI), job engine for image/video gen (`/api/gen` + `/machine/gen`)
  * `gen_jobs.py`: Image/video gen job queue + settings logic: the per-slot claim + gen-phase caps + the enhance cap (on the target), slot discovery from radiance configs, the off-slot enhance target (default: the `Writer` entry of the `gpu-writer` instance), artifact GC
  * `gpu_pool.py`: Per-instance GPU assignment and boot autostart from the panel's GPUs view: state in `gpu-pool.json` (ledger), projected to compose via `gpu-pool-override.yml`
  * `gpu_autostart.py`: GPU autostart script that runs as oneshot systemd service at boot
- `panel-do/`: Go action whitelist dispatcher (the only privileged path from the panel to the host), deployed to `/usr/local/libexec/panel-do` by `make panel-do`
- `ddns/`: systemd timer/service (Python stdlib only) deployed by `make ddns`. Reconciles the NameSilo apex record with the current public IP
- `tests/`: dev-only pytest suite for the pure logic in gen_jobs.py + gpu_pool.py (`make test`; pytest via requirements-dev.txt into .venv-test — never deployed; `make lint` runs ruff from the same venv with the policy in ruff.toml; `make verify` = bash + python syntax plus shellcheck (system dep); `make typecheck` runs the frontend tsc from the checkout's node_modules)
- `tools/panel-hosts.sh`: Client-side workaround for the router not supporting hairpin: pins the routed hostnames to the server's LAN IP in the client machine's /etc/hosts (runs as part of `make update` on the server and manually on other machines when routes change)
- `ref/`: External reference repos (ignored)

## Security invariants

- **panel-do**: Whitelist is in the binary itself (panel-do/main.go); there's no config file to weaken
- **docker.sock**: None in the stack — read-only access to a unix socket still grants full access to the Docker API (Traefik uses the file provider and its routes are in `compose/traefik/dynamic`)
- **panel-api**: Requires both an `X-Panel-Token` header (injected by Traefik; clients can't spoof it because Traefik overwrites it) and the `Remote-User`/`Remote-Groups` headers set by Authelia's forward auth (also overwritten). Both re-verified with `secrets.compare_digest` and admins group. The LLM router (`/v1`) and the `/machine` namespace of the gen endpoints are instead gated by a single bearer `LLM_API_KEY` (also `secrets.compare_digest`) — never bypassed in development. The `/machine` namespace has no router (binds to edge-segment IP `172.17.0.1`; `make doctor` fails when a router rule would serve it). The `/api/gen` routes are admin endpoints just like the others — no new route/host/firewall line/DNS entry. The machine-facing gen surface (create, list, get, content, delete + its own overview) serves only the namespace of jobs created via it (404 if asked for another job; the admin surface can view anything).
- **Secrets**: The `.env` file is the source of truth and it feeds docker compose + the panel-api and panel-ddns reduced env files (root owned 0600; regenerated during every deploy; never edit them) because the panel-uid systemd processes are able to read their own `/proc/<pid>/environ` and shouldn't have the full secret set in their environment. The `.env.example` here contains placeholders, never real secrets. `.env` is never "source"d by bash — it's parsed literally by envload.sh and refused when a value would be read differently by docker compose or systemd
- **PANEL_DEV=1**: Used for local development only. The systemd service must never set it
- **GPU fleet instances**: The `gpu-<name>` prefix is a 1:1 naming contract between traefik router, compose service and container for ALL model classes the GPU pool serves (chat LLMs + image/video gen instances — the gpu- prefix refers to the pool, not a workload class). Exception: fleet instances labelled `gpu.private=true` have no public host and are not routed by traefik (e.g. gen slots); panel-api connects to them by container IP just like to the LLM router. That label must be asserted in `make doctor` bidirectionally (fails if a router exists for a private service or a router is missing from a non-private service). Shared/non-instance routers use `fleet-*` names because `make doctor`'s orphan router check assumes the `gpu-*` prefix (every `gpu-*` router must pair with a compose service). `gpuServiceRe` in panel-do and `GPU_NAME_RE` in panel-api must remain the same regex. (LLM fallback router, LLM_API_KEY and the LLM category label for the fallback order in the Settings UI are limited to the chat model class and keep their names)
- **GPU pool**: Every invocation of `docker compose` that could create/recreate a `gpu-*` container must include the override file `/opt/panel-api/gpu-pool-override.yml` (panel-do and setup/common.sh do this; without it, compose would pin the fallback cards and show them as drift in the GPU view). The override is panel-owned (panel-api's projection of the ledger; panel:panel 0644) but consumed as root — a panel foothold can rewrite it, and ownership/mode can't protect it (rename inside the panel-owned directory), so every root consumer validates its exact shape (render_override's output, or the `services: {}` seed) before rendering: `checkGpuOverride` in panel-do, `check_gpu_override` in setup/common.sh (guards `stack_compose`, the only door — `apply_snapshot` routes through it), and the doctor re-checks shape + owner as the detection half. A new root consumer of the file must take the same check
- **Auto-update**: `panel-do update-run` runs `setup/08-update.sh`, the exact script that `make update` runs — there's no second update path (it floats the lines, doesn't git pull). It verifies the registered repo clone in the state file (`repo_root` — every make update writes it) like panel-do does for itself — checks the executable bit and bash shebang of the script and that the script file, its directory and all ancestors up to / are not owned by panel and not group/other-writable (don't chown the repo to root!)
- **Managed scripts**: Every script that's executed as root passes checkManagedScript — the scripts in the auto-update clone (`setup/08-update.sh`, `09-rollback.sh`), the scripts in the servitor repo's host-side checkout (`deploy/sync.sh` and `deploy/doctor.sh` — executed by the `servitor-sync`/`servitor-doctor` panel actions) as well as the ones executed by the servitor tail in `setup/08-update.sh` outside of panel-do (`deploy/update.sh` + its bash siblings `deploy/sync.sh`/`deploy/doctor.sh` + `deploy/guest/build.sh`, mirrored as `managed_script_check` in `setup/common.sh`; and the *executed python script* `deploy/resolve_target.py` — file-level `managed_data_check`, its directory chain verified by the bash siblings). Every bash script must have an executable bit and a bash shebang (the python script is exempt from both — it runs under `python3`, so only the file-level writability/ownership check applies to it); for all of them, the directory and its ancestors up to `/` must not be group/other-writable and not be owned by the `panel` user — a writable checkout is a security incident, not a permissions quirk

## Workflows

- **Add an app**: add a service to the edge network in `compose/docker-compose.yml` + its router/service to a file in `compose/traefik/dynamic/`. Optionally an authelia rule in `compose/authelia/configuration.yml` (above the wildcard rule) and optionally the `panel.category` label on the service (collapsible group in the Services view; without it, services are in “Other”). `make update`
  * Details in RUNBOOK → Add an app
  * Machine-oriented apps (no Authelia; LLM_API_KEY as bearer) are gated via the SearXNG pattern (forwardAuth checker on panel-api, not a data path proxy)
- **Add a privileged action**: Go function + registry entry in panel-do/main.go; `make panel-do`
  * Details in RUNBOOK → Add a privileged action
- **Add a GPU fleet instance**: copy the block into compose/docker-compose.yml (mount the seat's config in compose/gpu-configs/ — a new seat shape forks its own file — and keep `gpu.cards` == `tp` in the config; non-LLM model classes get their own `panel.category`), router pair in `compose/traefik/dynamic/gpu.yml` + the `Host(...)` clause in the `fleet-open` router — six references that must match (five name the instance, the mount names the seat file — `make doctor` checks; also fails the v2-style `Host(a, b)` syntax that's a parse error silently discarded by Traefik v3)
  * private slots (no router — `gpu.private=true`) only have four references (the compose block, the seat-file mount, `gpu.cards` and `tp` label); `make doctor` fails when they have a router
  * Details in RUNBOOK → GPU fleet
- **Servitor** (RUNBOOK → Servitor)
- After editing `compose/traefik/dynamic/*`: `tools/panel-hosts.sh` (on client machines — the server does it itself when `make update`)
- Panel UI: Take a screenshot with `tools/demo` to make sure it looks good

## Gotchas

- `edge` network: auto-subnet (external: true), so derive the IP range when needed
- `make update` doesn't touch: major versions in any of the lines, panel-do/panel-ddns (no external deps — update is editing the repo + their make target), auto-update timer (`make autoupdate`), or OS packages
