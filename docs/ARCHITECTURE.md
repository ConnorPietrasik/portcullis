# Architecture

## Components & trust boundaries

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

## Decisions & rationale

**Panel UI in a container, API on the host.** The UI is static files — a perfect container citizen, routed by Traefik like everything
else. The API must run on the host: it reads GPU sysfs and invokes `sudo -n panel-do`. It binds `172.17.0.1` (the docker0 gateway):
edge containers reach it by addressing that IP directly (the host is their default gateway and owns the IP; `host.docker.internal`
would resolve to the edge network's own gateway instead, where nothing listens) — but the internet can't.

**Two independent gates in front of the API.** Traefik injects `X-Panel-Token` (from `/opt/panel/.env`) — clients can't set it,
Traefik overwrites it. Authelia forward-auth strips client-supplied `Remote-*` headers and replaces them with its verdict. The API
re-checks both. Forging either requires already controlling Traefik or the host.

**One privileged path: panel-do handles containers too.** There is exactly one way for the panel to touch docker or systemd:
`sudo -n panel-do`. Container listing/control are registry actions (`list-containers`, `start/stop/restart-container` with anchored
12-hex-ID regexes) alongside `restart-service` and `prune-docker` — same central arg validation, same journald audit, same timeouts,
and the UI renders everything from `--list`. An earlier loopback docker socket-proxy is gone: its `POST`/`ALLOW_*` whitelist had no
arg validation, no confirm gating, no audit. panel-api caches `list-containers` ~3s (the UI polls
~2s) and invalidates after any action.

**Traefik runs the file provider only — no docker.sock, not even `:ro`.** A read-only socket mount does not make the Docker API
read-only: `connect()` on a unix socket is not a filesystem write, so a `:ro`-mounted socket still grants full control (privileged
containers, exec, host bind-mounts → root equivalent). Traefik is the only internet-facing process, so it gets zero docker access.
All routers/services live in reviewed files under `traefik/dynamic/`, versioned in this repo; adding an app = edit a file +
`make update`. The file provider watches that directory, so route changes apply without restarting Traefik.

**Dynamic IP, self-healing DNS.** The public IP isn't static, and a stale A record takes down everything at once — including the
panel you'd fix it with. `panel-ddns` is a stdlib-python systemd timer (user `panel`, no root, outbound only): every 10 minutes it
detects the public IPv4 (2-of-3 agreement: an OpenDNS UDP resolver plus two
HTTPS services — the unauthenticated UDP answer can be spoofed on-path, so it
never decides alone) and reconciles — updating stale A records, creating missing
ones; CNAMEs at a configured host are respected and skipped (the wildcard `*` is a manual CNAME → apex, so it follows for free and
must never get its own A). Deliberately stateless with no short-circuit: a "nothing changed, skip" check can silently trust a stale
assumption, for ~6 tiny API calls/hour saved. Reuses the API key Traefik already needs for DNS-01 (nothing new to leak; never
logged; it arrives via a reduced env file, so the rest of the secret set never enters the oneshot's environ). TTL is pinned at
NameSilo's 3600 minimum, so worst-case cutover after an IP change is ~10 min of detection + 1 h of resolver caching.

**Privileged actions through a compiled dispatcher.** `panel-do` is a small Go binary: hardcoded action registry, central arg
validation (arity, printable ASCII, no leading `-`, no path separators, per-action anchored regexes), no shell, scrubbed env,
per-action timeout, root-owned + `0755`, audit logs to journald. The sudoers rule grants `panel` exactly one command. The UI renders
whatever `panel-do --list` reports, so the registry can never drift from what the binary enforces. The binary self-checks at every
startup — it refuses to run unless it is at the pinned path, root-owned, and not group/other-writable, so a swapped or loosened
binary fails at runtime, not just at install time.

**Auto-update: the same gated command, unattended.** The daily auto-update (`panel-autoupdate.timer` →
`panel-do update-run`) is *not* a second update path — it re-runs `setup/08-update.sh`, the identical script `make update`
runs, with the identical doctor precondition, snapshot, health + doctor gates and auto-rollback; the `flock` in the script
makes a double-fire a no-op. Two new trust facts. (1) **The auto path never pulls code** — no git is in the loop: it floats
image/npm/pip lines within their declared ranges and applies only what the server clone already holds. The clone moves only
when the admin edits it, majors are deliberate edits (the panel flags a line whose major version moved), and the admin who
edits the clone already has sudo — the clone is trusted by definition. (2) **The clone to run from is self-registered** —
every `make update` writes `repo_root` (+ `repo_head`) into the root-written state file, and every auto-exec re-validates the
registered clone the way `panel-do` validates itself: the script, its `setup/` directory, and every
ancestor directory up to `/` must not be group/other-writable and must not be owned by the `panel` user — a writable directory in the
chain would let a local user delete-and-replace a script root executes on the next tick. The check, not the ownership, is the control (which is why the
repo is *not* chowned to root: the admin's clone stays the admin's). The long work self-detaches before doing anything (new
session, root run log) — an update takes tens of minutes and restarts panel-api mid-run, so the trigger must not sit in its
process tree; the state file and run log are the control plane the dashboard reads (in-progress banner with the live log
tail, MAJOR badges on the last update's before→after, rolled-back alert), and a dirty clone is skipped rather than
applied — a clone whose cleanness cannot be verified is refused outright (fail closed) — keeping in-progress edits a
manual decision.

**Authelia groups.** `admins` (you) → panel; `friends` → e.g. Jellyfin; public demos bypass Authelia entirely and do their own auth;
everything else on any subdomain requires a logged-in user. Rule order matters (first match wins) and the bare-domain `bypass` sits
**last** so new subdomains are private by default.

**AMD GPUs without ROCm.** Everything glanceable lives in sysfs: `/sys/class/drm/card*/device` (busy %, VRAM) and its `hwmon`
(edge/junction/mem temps, power, fan). No `amd-smi` needed; revisit only for per-process VRAM or fan control.

**Private fleet instances.** The `gpu-<name>` naming contract (router, compose service and container share the name 1:1) has one
documented exception: a service carrying `gpu.private=true` is a fleet instance **without a public host** — the gen slots.
No router pair, no fleet-open host, no subdomain; reachable only via the edge network, and panel-api talks to it by container
IP exactly like the LLM fallback router — the router is never in the data path, so there is no public surface to gate. The
label asserts no-host in both directions: `make doctor` fails a private service that HAS a router (drift), and exempts a
private one from the router/fleet-open checks otherwise, while gpu.cards, the radiance config mount and the tp cross-check
still apply. The exemption is deliberately the LABEL, not the workload: any future internal GPU-holding service (not just
gen) rides the same class rather than a second special case.

**Gen: internal slots, one job engine, artifacts behind the existing panel host.** The gen feature
adds no public surface of its own: no new router, host, DNS record, firewall line, or bind for the
SLOTS — they are `gpu.private` fleet instances, reachable only via the edge network (invariant 6). The admin
UI is a tab on `panel.pietrasik.top` (the existing double gate, re-checked as always), and
`/api/gen/*` sits behind it like every other admin endpoint. The data path is panel-api → the gen
slots' container IPs over the edge network — the exact pattern of the LLM fallback router — with
the fleet's own `LLM_API_KEY` as bearer (no new key: a slot is a fleet instance, and the accepted
edge-network property — any edge container can reach a slot's :8000 unkeyed — is the same class as
the LLM instances'. A key is the gate; the segment is trusted by construction, as everywhere else
on the bridge). Prompt enhancement is OFF-SLOT: the engine runs it on the settings' ENHANCE TARGET
(default: the `gpu-writer` instance's `Writer` entry — a standard PUBLIC fleet instance, the 7th
card, `writer.pietrasik.top`, with the normal six name references and the same bearer gate as every
fleet host) over the same container-IP data path, starting it via the same `gpu-apply` when needed;
the target (instance + model) is a Gen setting, repointable at any chat-capable instance, and a
misconfigured target 400s at the door and shows in the Gen tab. The job engine is a background task
inside panel-api: state in
`/opt/panel-api/gen-jobs.json` / `gen-settings.json` (panel 0600, in the update snapshot, same as
the LLM router's settings), no new privileged path — slot AND enhance-target start/stop reuses the
existing panel-do `gpu-apply`/`gpu-stop`, because both are `gpu-*` fleet instances. Artifacts are written by
panel-api to `/models/gen-output` (panel-owned) and served read-only from panel-web at `/gen/*` —
nginx allowlists the URI to the `job-*` artifact names — so artifact delivery rides the panel host's
existing Authelia gate; the `GET /api/gen/jobs/{id}/content` twin exists so the machine surface
(`/machine/gen/*`, the fleet key as bearer — no Authelia, the servitor is an agent, not a browser)
needs no second artifact path.

**Machine surface: edge-segment-only, the fleet key as door, one namespace per key.** The
machine surface is the sanctioned public shape for machine consumers, but it carries NO public
route: it exists only on panel-api's direct bind (`172.17.0.1:8010`), whose only segment entrance
is the existing UFW 8010 edge rule — the servitor is a KVM domain on the edge bridge, and the
host-local destination matches that rule on INPUT exactly as it does for an edge container — so
the feature adds no firewall line, no Traefik route, no host, no DNS record, and no Authelia rule
(a machine consumer is not a browser; its door is the fleet key, `compare_digest`, never
dev-bypassed). The key is the identity: ONE machine namespace per `LLM_API_KEY` — machine-created
jobs record `user: "machine"`, and the machine door serves only that namespace (list/get/content/
cancel); a cross-namespace read answers 404, never 403 (ids are guessable sequence numbers, so a
not-yours answer must not confirm existence), while the admin surface sees everything — the
operator sees the agent's jobs in the gallery and cancels or archives them there. The trust class
is the key's own: the same key already opens the public `/v1` router and the search gate, so the
machine surface is strictly NARROWER than an existing public surface (edge-only + key vs internet
+ key), and the new capability it grants a key holder — driving the gen slots — sits in the same
owner-decision class as "a leaked key grants search too". The surface is curated: the settings and
batch endpoints stay admin-only (a shared fleet key must not rewrite operator state), and the
machine's overview carries the same scope (no settings keys on the machine door). `make doctor`
is the tripwire: no router rule may match the `/machine` tree (rule-based, comment-proof), and
every router serving panel-api must be path-scoped — making `/machine` publicly routable is a
security change that requires editing the doctor on purpose.

**Image EDITING: the same slots, the same dir, the same gate — no new surface.** The tp1 gen slots host a
**parking pair** rather than one model each: Krea 2 (text→picture) and NoctQ-V4 (a Qwen-Image 2.1 finetune,
which also SERVES `/v1/images/edits`). Their weights never fit one card together, so radiance keeps one
resident and swaps the other in — and the panel enforces **one model per slot at a time**
(`gen_jobs.admission`) precisely so two in-flight jobs cannot hand the card back and forth by parking each
other every step. That is a scheduler invariant, not a trust boundary; the trust story is unchanged, because
an edit is the same request shape over the same edge-network data path. What IS new is that a request now
carries picture bytes, and they are bounded where they arrive: `data:` URLs only, a format allowlist (png,
jpeg, webp — a mask png/webp for its alpha), a per-picture cap and a per-request count cap, decoded by panel-api
and written under the panel's OWN generated names (`job-NNNNNN-in0.png`, `job-NNNNNN-mask.png`) into the same
`/models/gen-output`. No user-chosen filename ever reaches the filesystem, so there is nothing to traverse;
the panel-web nginx allowlist grew to those two name shapes and nothing else (a hand-placed or temp file in
that dir stays unreachable, and the dir is still ro-bound into the container). Deleting a job removes its
sources with it, and the age GC matches them by the same `job-NNNNNN` prefix. No new privileged path, no new
secret, no new route: the source pictures ride the panel host's existing Authelia gate like every artifact.

**What a model can do is radiance's answer, not the panel's table.** Whether an entry serves `/v1/images/edits`
is a property of the weights, so the engine ASKS: a capability pass reads `capabilities.image_edit` off each
RUNNING slot's `/v1/models` into `/opt/panel-api/gen-capabilities.json`, keyed by model name and the config's
model PATH (a file swapped under the same name re-probes). That cache is what lets the Gen tab offer "attach a
picture" for NoctQ-V4, say "text only" for Krea 2, and budget an edit's frame against the entry's
`max-model-len` (the row budget ONE pass gets: prompt + every reference picture + the frame). It is a cache of
an internal answer, never a policy: a model radiance has never been asked (an entry its process has not
loaded) reads as UNVERIFIED, not as unable — so the probe must never guess, and the create endpoint's own
capability check refuses only what radiance has positively said it cannot do. The pass talks to slots panel-api
already talks to, over the same segment and the same fleet bearer — no new surface, no new key.

**A model's SIZE is the config's answer, and it can differ per seat — so cost routes.** `max-model-len` is
an entry's context bound and, for a generator, its KV floor: the bytes every restore has to find room for.
It is therefore sized per CARD, not per model: `NoctQ-V4` is bound at the card ceiling measured on this
box on a tp1 slot (upstream's own value is 8192, `docs/GUIDE` §5.6) — and at the pair's ceiling on the
tp2 pair (the long-pass seat — RUNBOOK → Editing pictures), one entry with two seats. Nothing about that is
a second trust boundary — same container class, same private slot, same config-driven discovery — but it
does mean a job's `model` field no longer determines where it runs. So the scheduler costs the pass (frame rows + a figure per reference picture +
the prompt, all upstream's numbers, in `gen_jobs` as ONE row model that `GET /api/gen` also hands the UI so
the chips and the routing cannot drift apart) and takes it to the **cheapest slot whose bound covers it**;
`create` refuses a pass no seat covers rather than spending a slot start to fail at radiance. Cost-first
routing is what keeps the expensive seat expensive: sending tp1-sized work to the tp2 pair would park the
video model that lives there for nothing, and a parked model costs its next job a full reload. Cheapest
AFTER "already running" — a cold slot costs a container start and a model load (and can stop an idle
container to get its cards), which is dearer than the card-minutes the rule saves.

**Secrets.** One `.env` (chmod 600) is the single source of truth: it feeds compose, and deploy derives the reduced env files the
panel-uid systemd units load — `/opt/panel/.panel-api.env` (0600; `PANEL_TOKEN`, `PANEL_DEV`, `PANEL_DISK_MOUNTS` +
`LLM_API_KEY` — the one deliberately non-PANEL key) and `/opt/panel/.panel-ddns.env` (0600, only `NAMESILO_API_KEY` + optional
`DDNS_HOSTS`) — because a panel-uid process can read its own `/proc/<pid>/environ`, so the panel-uid services (long-lived
panel-api, and the same-uid panel-ddns oneshot on each tick) never load the full set: each gets only its slice (`LLM_API_KEY` is
in panel-api's by design — the /v1 fallback router's bearer gate and the SearXNG search gate, which reuses it; the Authelia secrets are in neither). Deploy-time placeholders
(`__PANEL_TOKEN__`, `__ACME_EMAIL__`, `__ACME_CA_SERVER__`, `__SERVITOR_EDGE_KEY__`) are substituted into the deployed Traefik configs (static
`traefik.yml` + `dynamic/middlewares.yml`), and `__SEARXNG_SECRET__` into the deployed
`searxng/settings.yml` (the instance secret — see below), by `stack_sync_configs` in `setup/common.sh` — run by both
`setup/02-deploy-stack.sh` (first boot) and `setup/08-update.sh` (every `make update`); the repo copy stays clean.

**SearXNG: a forwardAuth key-gate, not a data path.** `search.pietrasik.top` (agent JSON API) is gated whole-host by
panel-api's `/gate/search` — a key CHECKER answering only 200/401/503, reached as Traefik's `forwardAuth` address, with the
search bytes going directly traefik→searxng (a proxy-through-panel-api would add a streaming failure surface for zero
gain — the gate IS the auth). Whole-host is safe because the host has no state-changing surface (instance state lives in
`settings.yml`; preferences are cookies) and no arbitrary-fetch surface: `/image` needs an HMAC under the sed-filled
instance secret, and `/metrics` needs its own password — carried structurally by the two settings guards
(`enable_metrics: true` so the stats surface exists, `open_metrics` empty so nothing opens Prometheus; and never setting
`open_metrics` to the gate key — the doctor's keyed `/metrics`→404 probe makes that tripwire-able). The key is the fleet's
`LLM_API_KEY` by owner decision: no search-only rotation (rotating it re-creates the `gpu-*` containers), a leaked key
grants search too, and the reduced-env plumbing is zero. The instance secret rides the repo's sed machinery, NOT the
image's env: SearXNG applies env > settings.yml (the `SCHEMA` in `searx/settings_defaults.py` carries `environ_name`
overrides applied at every boot), so the deployed file's guards (`secret_key`, `base_url`, `limiter`, `public_instance`,
`image_proxy`) are effective only while none of the guards' env names (`SEARXNG_SECRET`, `SEARXNG_BASE_URL`,
`SEARXNG_LIMITER`, `SEARXNG_PUBLIC_INSTANCE`, `SEARXNG_IMAGE_PROXY`) is set — the named compose env allow-list (its only
`SEARXNG_*` member, `SEARXNG_PORT`, maps to `server.port`, a non-guard) is that control, and the doctor's effective-value
probe (post-init `searx.settings`, compared against the deployed file inside the container, verdict-only) is the tripwire.
The deployed file is 977:977/0600: the owner is the container uid because the app reads it as uid 977 at import
(root:root 0600 would be EACCES → crashloop), and the sync lands chown + chmod together, every sync. Accepted edge-network
property: any edge container reaches `http://searxng:8080` unkeyed — search-only, attacker already on the fleet bridge,
same class as the accepted `/open` hole. No Authelia rule: the UI rides the `*.pietrasik.top` two_factor wildcard
(private-by-default), the API host never meets Authelia. Rate-limit/identity is the socket address — XFF is untrusted by
construction (the host never trusts client-supplied `X-Forwarded-*`), so the limit is a per-client-IP flood brake and the
key is the identity.

**Servitor: a VM behind the edge, not a container.** The servitor project hosts a
coding agent (pi) that must run arbitrary user-supplied and model-generated code
with a live network position and real credentials — prompt injection is the
dominant threat, so the isolation is a machine boundary, not a policy one: a
libvirt/KVM domain on the portcullis edge bridge (24 vCPU, 30 GB balloon ceiling,
~200 GB state disk, no GPU), with per-session slot uids, overlay workdirs, and a
default-deny guest nftables inside. Portcullis's role is deliberately thin —
three things, all inside its existing invariants: (1) **one file-provider route**
to the VM's ingress IP:8787, carrying two gates: the edge auth chain
(Authelia 2FA) authenticates the user, and the `servitor-edge` middleware
injects the edge credential (`X-Servitor-Edge-Key` — `SERVITOR_EDGE_KEY` in
this repo's .env, sedded into the deployed middlewares.yml, 0600) which the
app re-verifies on every route; the VM's own firewall admits the port from the
WHOLE edge subnet (the proxy's source IP is indistinguishable from a
neighbor's), so the credential — not mere reachability — is what stops a
neighbor container (the public gpu fleet) from driving the agent or reading
its files directly, and it is why the route may name a raw IP at all: an
attacker would already have to be on the edge segment AND hold the key. (2)
**Four panel-do actions** (`servitor-status/-vm-restart/-sync/-doctor`) —
`virsh` plus the servitor repo's host-side `deploy/sync.sh`/`deploy/doctor.sh`,
executed as root from a second checkout (`/opt/servitor-repo`) under the same
anti-swap standard as the auto-update clone (`checkManagedScript`: script +
directory chain to `/`, not group/other-writable, not panel-owned, bash
shebang). A hardcoded unvalidated script path was the original design and is
exactly the replaceable-root-script hole that standard exists to close. (3) **one
ufw line** — `route allow from <the VM's IP>/32`: the VM is not a docker
container, so docker's FORWARD rules never see its traffic and the host's
default-deny routed policy applies to its egress; without the line the VM has
no public DNS and its model/search calls die. The doctor parses the IP from
the route file and checks the rule against it. What portcullis does NOT do: run any servitor
process, or hold its model/search secrets (that key slice lives in the guest's
0600 env file, injected by the servitor sync pipeline). It DOES hold the edge
credential (`SERVITOR_EDGE_KEY`) — the value the middleware injects — and
`make doctor` cross-checks it against the servitor checkout's copy (a drift
403s the whole servitor UI with no other symptom). Nor does portcullis open
8787 on the host (nothing on the
host listens on it — the only host-side consumer is panel-do's 5 s healthz
probe). VM downtime is a first-class state: doctor warns (route 502s) but never
red-lights the update gate for a deliberately powered-down VM.
