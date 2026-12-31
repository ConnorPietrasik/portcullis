# Architecture

## Components and trust boundaries

```
                    internet
                       │  (only :80/:443 open)
                ┌──────▼──────┐
                │   traefik   │  wildcard cert via NameSilo DNS-01
                │  file provider ONLY — mounts no docker.sock
                └──┬───┬───┬──┘
     sec-headers + │   │   │  + Authelia forward-auth (admins only) + X-Panel-Token
                   │   │   │
   ┌───────────────┘   │   └──────────────────┐
   │                   │                      │
┌──▼───────┐    ┌──────▼──────┐        ┌──────▼───────────┐
│panel-web │    │  authelia   │        │ host API :8010   │ user 'panel'
│(react)   │    │ (2FA,groups)│        │ FastAPI, systemd │ binds 172.17.0.1
└──────────┘    └─────────────┘        └────────┬─────────┘
                                                │
                                     ┌──────────▼───────────┐
                                     │  sudo -n panel-do    │ root, whitelist
                                     │  /usr/local/libexec  │ the only privileged
                                     └──────────────────────┘ path — containers
                                       included (list/start/stop/restart)
```

## Decisions and rationale

**Panel UI in a container, API on the host**

The panel UI is static files — perfect for a container and routed through Traefik like everything else. The panel API has to be on the host (GPU metrics from /sys and `sudo -n panel-do`), but binds `172.17.0.1` (the docker0 gateway IP: all edge containers can address it because that IP belongs to the host and it's the default gateway, but internet clients can't). Note that `host.docker.internal` doesn't do the job: it resolves to the gateway IP of the *edge* network, where nothing is listening.

**Two independent gates in front of the API**

Traefik injects the `X-Panel-Token` header (from `/opt/panel/.env`) and clients can't set it (traefik overwrites it). Authelia replaces the `Remote-User` and `Remote-Groups` headers with its authentication result (stripping what the client sent). The panel API checks all of those again. Forging any of them requires taking over either the traefik container or the whole host.

**One privileged path**

`panel-do` is the only command the panel can sudo, and it handles containers too: `list-containers`, `start/stop/restart-container` (anchored 12-hex-ID regex) are registry actions alongside `restart-service` and `prune-docker`. Same central argument validation as the other actions, same journald audit log, same timeouts; the UI is rendered from what `panel-do --list` outputs. An earlier loopback-only docker socket proxy was removed because it had no validation on POST arguments, no confirm-gating on risky actions and no audit trail. panel-api has a ~3s cache of `list-containers` (the UI polls every ~2s) which is invalidated when an action runs.

**Traefik with the file provider only — no docker.sock mounted, not even read-only**

Mounting a unix socket read-only (`:ro`) doesn't make the Docker API read-only: a `connect()` call on it isn't a filesystem write, so the attacker can control docker anyway (running privileged containers, executing commands, bind-mounting host directories, etc). Since traefik is the only component with internet access, it doesn't get docker access at all: All routers and services are in reviewed files under `traefik/dynamic` (versioned here in the repo), and adding an app is editing a file + `make update`. Traefik's file provider watches that directory for changes, so routes can be changed without restarting traefik.

**Dynamic public IP, self-healing DNS**

The server's public IP address is not static, and stale DNS is worse than a temporary outage (including of the panel you would use to fix the DNS). `panel-ddns` is a systemd timer (run as the `panel` user, outbound connections only, no root) that reconciles the apex A record in NameSilo every 10 minutes. The public IPv4 is detected with a 2 of 3 votes: One OpenDNS resolver over UDP and two different HTTPS-based services (a UDP answer could be spoofed by anything on-path between the server and OpenDNS). Existing stale A records are updated, missing ones are created; CNAMEs are respected and skipped (the apex record is an A record and `*.pietrasik.top` is a CNAME to it). The reconciler is deliberately stateless and has no "no change, skip" short-circuit because that check might silently trust a stale assumption (at ~6 tiny API calls/hour). It reuses the NameSilo API key traefik already needs for DNS-01 certificates (there's no new secret to leak; never logged; doesn't leak to the process environ: only the needed values come via a dedicated env file). The NameSilo TTL of A records is pinned to the 3600s minimum, so the worst case time to cutover after an IP change is about 10 min of detection + 1 hour of client caching.

**Privileged actions via a compiled whitelist dispatcher**

The whitelist for privileged actions is in a small compiled binary (`panel-do`) — hardcoded registry, validation of all arguments before execution (exact number of arguments, printable ASCII only, no leading dash, no path separators, per-action anchored regexes), no shell execution, scrubbed env variables, per-action timeout, installed root-owned/0755, logs all runs to journald. The panel user is only allowed to execute this one command with sudo (see `setup/04-panel-do.sh`). The UI lists all available actions and parameters as reported by `panel-do --list` itself, so it can't get out of sync with the registry. The binary verifies itself on every start (path, ownership, permissions) so that a swapped or loosened binary will fail immediately.

**Auto-updates: the same gated command, unattended**

The auto-update (installed disabled by default via `make autoupdate`) runs `setup/08-update.sh`, i.e. re-runs exactly what `make update` runs. It is not a second update path with its own doctor preconditions, snapshot mechanism, update gates and automatic rollback: those are reused as-is (and a double-fire of the script can't happen because it runs under `flock`).

New security-relevant facts:

1. The automatic update doesn't pull code. It floats container image and npm/pip versions within their lines and applies only what the deployed version of the repo (server clone) contains. The clone is only updated when edited by the admin. Majors are deliberate repo edits (and the panel flags them when they land). The admin editing the clone has sudo privileges anyway — it's trusted.
2. The clone from which the update is executed is self-registered: every `make update` writes a state file (`repo_root` — plus `repo_head` when the checkout is a git repo) and the auto update action re-validates that clone before execution the same way panel-do checks its own binary: the script (executable bit + bash shebang), its `setup/` dir and every ancestor dir up to `/` must not be group/other-writable and must not be owned by the `panel` user — a writable directory in the chain would let a local user delete-and-replace a script root executes on the next tick. The check, not the ownership, is the control (which is why the repo is not chowned to root: the admin's clone stays the admin's).

The long part self-detaches into its own session + log (an update takes tens of minutes and panel-api is restarted mid-run). The state file is the control plane for the dashboard (banner for update in progress + live log tail, MAJOR badges on the line changes of the last update, rolled-back alert). A dirty clone (uncommitted changes) is skipped rather than applied, and a clone whose git status cannot be read is refused outright (fail closed — an unverifiable working tree is never applied unattended).

**Authelia groups**

`admins` = the panel user (you), `friends` = other users of e.g. jellyfin. Public demos don't use Authelia at all (they do their own authentication) and all other subdomains require a logged-in user by default. Rule order matters because the first matching one wins, and the bypass for the bare domain is last so that new subdomains are private by default.

**AMD GPUs without ROCm**

Everything that needs a glance is in sysfs (`/sys/class/drm/card*/device`: GPU busy % and VRAM; its `hwmon` subdirectory: junction/edge/mem temperatures, power consumption, fan rotation). No `amd-smi` necessary (revisit that only if you need per-process VRAM or fan control).

**Private fleet instances**

`gpu-<name>` in the compose file is a 1:1 naming contract between the service name, the corresponding router in traefik and the container name. There are two label-driven exceptions to that contract. Services with the label `gpu.private=true` are fleet instances without public host (gen slots): there's no router pair, no fleet-open host and no subdomain; only reachable via the edge network. panel-api can talk to a private instance by container IP as it does with the LLM fallback router (no router in the data path → no public surface to gate). `make doctor` makes the assertion of the label bidirectional: it fails when a private service has a router (drift) and exempts it from the router/fleet-open checks when it doesn't (the `gpu.cards`, radiance config and `tp` agreement checks still apply to it). The label rather than the workload defines the exception: a future internal GPU-holding service (not limited to gen) will follow the same class. A public instance may instead set `gpu.host=<host>` to share another instance's router/host — `gpu-fork` and `gpu-fork-tp6` both serve `fork.pietrasik.top`, so the one `gpu-fork` router's load-balancer service lists both container URLs with an active `/health` healthCheck and sends traffic only to whichever seat is up (the GPU pool prevents both from holding cards at once). `make doctor` checks the shared router/Host rule, the LB server URL under that service and its active `/health` healthCheck, and rejects `gpu.host` on a private instance; `gpu.host` is the only way multiple public fleet instances share a hostname.

**Gen: internal slots, one job engine, artifacts behind the existing panel host**

The gen feature adds no new surface that the internet can reach. SLOTS are private fleet instances (see above — `gpu.private` label). The admin UI is a tab in the panel (same double gate as all other admin endpoints), and `/api/gen/*` sit behind it. The data path is panel-api → container IP of a gen slot (over the edge network). Same data path as the LLM fallback router, and the fleet's API key as bearer (no new key: slots are fleet instances; the same edge-network property that applies to every LLM instance holds for gen slots as well: any edge container can connect to their :8000 without the key. A key is the gate, not the segment). The LLM used for prompt enhancement runs off-slot on a standard public fleet instance (`gpu-writer`) — see the RUNBOOK's GPU fleet section. The job engine is a background task inside panel-api; state files in `/opt/panel-api` (in the update snapshot like the LLM router settings), no new privileged path (starts/stops a slot via the existing `gpu-apply` panel-do action because it's a `gpu-*` container). Artifacts are written by panel-api to `/models/gen-output` and served read-only from the panel host by panel-web's nginx (allowlisted to the `job-*` artifact names). The same artifact can be requested via `GET /api/gen/jobs/{id}/content` for the machine surface.

**Machine surface**

The machine surface (`/machine/gen/*`, key = fleet's `LLM_API_KEY`) exists only on panel-api's direct bind. Its only segment entrance is the existing UFW rule that allows 8010 from the edge network, and the servitor is a KVM domain on that bridge (with host-local destination address matching the rule on the INPUT chain exactly as with edge containers). It adds no new Traefik route/host/DNS record/firewall line/Authelia rule. `make doctor` fails when a router rule would claim the `/machine` tree (checked rule-based, not by string glob — a `PathPrefix` that string-prefixes it or sits under it trips it, a sibling like `/machinery` must not).

Jobs created via the machine surface have the user recorded as "machine". The machine surface exposes only that user's namespace (list, get, content, delete; cross-namespace 404) — the admin surface sees everything.

The machine surface is a curated subset of the admin gen endpoints (batch operations and settings remain admin-only).

**Image editing**

The gen slots host a mix of models — some text-to-picture only, some also serving edits (`/v1/images/edits`); which entries can edit is radiance's answer (a capability pass over each running slot's `/v1/models`), not a panel-side list. An edit has the same request shape as a render but also carries source pictures, which panel-api decodes and writes under its own generated names into the same artifact directory (the nginx allowlist carries the corresponding name shape). Source pictures are served just like the results. A size-less edit whose own size fits no seat (or outruns the model's own largest image, the slot configs' `image-gen-max-pixels`) is auto-fitted to the largest frame the longest pass takes at the source's aspect — a frame budget, not a picture resample: the stored source pictures stay exactly as uploaded (radiance resamples them to its reference area at submit), so the panel's fit never decodes image data beyond the size headers.

**Video conditioning**

A video job can read media too: a pinned first frame, a first+last pair, reference pictures, or the source clips it re-renders. The panel's mode names map onto radiance's video tasks and one multipart part per file — the part names come from one table (`gen_jobs.video_parts`): create's door computes them and stores them on the record, and the submit posts the record, so a part name is never invented in one place only. A job that carries media posts a form, plain text→video keeps posting JSON. The files are panel-api's own writes under generated job names in the artifact directory (the name shape the nginx allowlist already carries for an edit's pictures), and the panel never resamples them. A conditioned video also plans under its own enhancement instruction: the settings' mode axis is the conditioning mode (`i2v`/`fl2v`/`ref2v`/`v2v`, with `video` spelling the plain case), and a miss is a refusal, never a fallback. What a model can condition on stays radiance's answer: the panel refuses media whose shape it knows is wrong (the mode's counts, the formats, the size caps) and takes the model's 400 for the rest.

**Servitor**

The [servitor project](https://github.com/ConnorPietrasik/servitor) (a home assistant running a coding agent in a VM on the edge segment) is hosted on this server. From the portcullis side there are only a few elements:

- A file-provider traefik route that proxies the VM's ingress IP and port. The auth chain authenticates the user, an additional middleware injects an edge credential that the servitor app checks in every route. The VM's own firewall allows the ingress port from the whole edge segment (the address of a proxied request isn't distinguishable from the one a container neighbor sends), so that credential — not mere reachability — is what stops a neighbor container from driving the agent.
- `panel-do` actions for status, VM restart, config sync (of the agent) and doctor run. They execute a script from a separate checkout of the servitor repo (`/opt/servitor-repo`) with the same checks that the auto update script undergoes (`checkManagedScript`).
- The VM is not a docker container: Its outgoing traffic is filtered by the default-deny `ufw route` policy and needs one `ufw route allow from <the VM's IP>/32` line (the doctor checks it against the route file).

**Armarium**

The [armarium project](https://github.com/ConnorPietrasik/armarium) (a web-novel scraper/translator that dispatches fetch jobs to a libvirt VM) is hosted on this server as its own compose project (`/opt/armarium-repo/compose.yaml`), deliberately outside the panel's compose file so an Armarium healthcheck failure cannot roll back Traefik, Authelia, and the GPU fleet. From the portcullis side:

- Only `armarium-ui` joins the external `edge` network; a file-provider traefik route dials it by service name. The auth chain authenticates the user (admins only), and an additional middleware injects an edge credential that the app re-checks — with `Remote-Groups` — on every route except `/healthz` (a mismatch is a 403, not a 401). The submit and worker services are not on `edge`; the submit listener is published only to the virbr0 address and is never routed.
- `panel-do` actions for status, VM restart, adapter sync, doctor, and update. They execute scripts from the separate checkout (`/opt/armarium-repo`) behind `checkManagedScript`; `make doctor` root-execs its doctor only behind the local managed-script mirror, and reports the app doctor warn-only (only the panel's own key/registry checks can be `bad`).
- `make update` runs Armarium's update as a second best-effort tail after the host gates pass (`ARMARIUM_UPDATE=0` skips it); a failure never rolls back the host stack, and rollback is Armarium's own (`deploy/update.sh --ref <previous sha>`).
