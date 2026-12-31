#!/usr/bin/env bash
# Doctor — post-deploy smoke test (READ-ONLY: changes nothing). Encodes every
# verification step from docs/RUNBOOK.md as one pass/fail report.
# Run ON THE SERVER: make doctor
set -uo pipefail  # deliberately NOT -e — every check runs; report everything
# shellcheck source=setup/envload.sh
source "$(dirname "$(realpath "$0")")/envload.sh"

C_G=$'\033[1;32m'; C_Y=$'\033[1;33m'; C_R=$'\033[1;31m'; C_D=$'\033[2m'; C_0=$'\033[0m'
pass=0; fail=0; warnn=0; skipn=0
ok()   { pass=$((pass+1)); printf '  %sPASS%s %s\n' "$C_G" "$C_0" "$*"; }
bad()  { fail=$((fail+1)); printf '  %sFAIL%s %s\n' "$C_R" "$C_0" "$*"; }
warn() { warnn=$((warnn+1)); printf '  %sWARN%s %s\n' "$C_Y" "$C_0" "$*"; }
skip() { skipn=$((skipn+1)); printf '  %sSKIP%s %s\n' "$C_D" "$C_0" "$*"; }
hint() { printf '      %s↳ %s%s\n' "$C_D" "$*" "$C_0"; }

code_matches() { # <code> <want:200|30x> — exact match, or any 30x for redirects
  local c="$1" want="$2"
  [[ "$c" == "$want" ]] && return 0
  [[ "$want" == 30x && "$c" =~ ^30 ]] && return 0
  return 1
}

gpu_override_shape_error() { # <file> → empty + 0 when the shape is exactly what
  # render_override (panel-api/gpu_pool.py) or the setup seed (`services: {}`)
  # emits; one line + 1 otherwise. Mirror of common.sh's gpu_override_error —
  # the content gate stack_compose and panel-do run at the point of use, here
  # as the detection half (a hand-tampered override must read red).
  python3 - "$1" <<'PYEOF'
import re, sys

path = sys.argv[1]
try:
    text = open(path, "rb").read().decode("utf-8")
except (OSError, UnicodeDecodeError) as e:
    print("unreadable: " + str(e))
    sys.exit(1)
if not text.endswith("\n"):
    print("missing trailing newline")
    sys.exit(1)
lines = text.split("\n")[:-1]
block_re = re.compile(r"^  gpu-[a-z0-9][a-z0-9-]{0,62}:$")
rocr_re = re.compile(r'^      ROCR_VISIBLE_DEVICES: "[0-9]+(,[0-9]+)*"$')

def bad(msg):
    print(msg)
    sys.exit(1)

i = 0
while i < len(lines) and lines[i].startswith("#"):
    i += 1
if i >= len(lines):
    bad("no services key")
if lines[i] == "services: {}":
    if i + 1 != len(lines):
        bad("trailing content after 'services: {}'")
    sys.exit(0)
if lines[i] != "services:":
    bad("expected 'services:', got %r" % lines[i])
i += 1
seen = set()
while i < len(lines):
    line = lines[i]
    if line == "  {}":
        if seen:
            bad("'{}' mixed with service blocks")
        if i + 1 != len(lines):
            bad("trailing content after '{}'")
        sys.exit(0)
    if not block_re.match(line):
        bad("expected a gpu-* service block, got %r" % line)
    name = line[2:-1]
    if name in seen:
        bad("duplicate service %r" % name)
    if i + 3 > len(lines) or lines[i + 1] != "    environment:" or not rocr_re.match(lines[i + 2]):
        bad("malformed block for %r (want environment: + ROCR_VISIBLE_DEVICES)" % name)
    seen.add(name)
    i += 3
if not seen:
    bad("'services:' with no entries")
PYEOF
}

# <url> <want:200|30x> <desc> — trusted curl first; on mismatch, retry with -k
# to classify "staging cert" vs "actually down".
https_check() {
  local url="$1" want="$2" desc="$3" code kcode
  code="$(curl -s -o /dev/null -w '%{http_code}' --max-time 10 "$url" 2>/dev/null)"
  [[ -z "$code" ]] && code="000"
  if code_matches "$code" "$want"; then
    ok "$desc → $code"; return
  fi
  kcode="$(curl -sk -o /dev/null -w '%{http_code}' --max-time 10 "$url" 2>/dev/null)"
  [[ -z "$kcode" ]] && kcode="000"
  if code_matches "$kcode" "$want"; then
    warn "$desc → $kcode but over an UNTRUSTED cert"; hint "staging cert still in place — make promote (RUNBOOK Phase 2)"
  elif [[ "$kcode" == "000" ]]; then
    bad "$desc unreachable"; hint "DNS checks above; is traefik up? sudo docker compose --project-directory /opt/panel ps"
  else
    bad "$desc → $kcode (wanted $want)"; hint "check the router in compose/traefik/dynamic/ + make logs"
  fi
}

section() { printf '\n%s\n' "$*"; }

# Project name of the deployed stack (compose derives it from the project
# directory /opt/panel) — compose sets it as a label on every container it
# creates. The running/health checks below read those LABELS instead of
# `docker compose ps`: that must interpolate the deployed compose file first,
# so a .env missing a required var makes the whole command fail and every
# healthy container masquerades as "not running" (the 4x phantom FAIL after a
# half-synced update). `docker ps` needs no config at all.
STACK_PROJECT=panel
stack_running_services_ids() { # service|id, one per running container
  sudo docker ps --filter "label=com.docker.compose.project=$STACK_PROJECT" \
    --format '{{.Label "com.docker.compose.service"}}|{{.ID}}' 2>/dev/null || true
}
stack_running_services() { stack_running_services_ids | cut -d'|' -f1; }

# ── config ───────────────────────────────────────────────────────────────────
section "config (.env)"
REPO_ROOT="$(cd "$(dirname "$(realpath "$0")")/.." && pwd)"
if [[ -f "$REPO_ROOT/.env" ]]; then
  # Literal parse, never `source` (setup/envload.sh): the parser refuses values
  # compose or systemd would reinterpret, so the checks below see what the
  # containers actually receive.
  if ! env_file_load "$REPO_ROOT/.env"; then
    bad ".env has unparseable or unsafe lines (see warnings above)"
    hint "every line must be KEY=VALUE; values: no \$, no backslash, no ' #' (setup/envload.sh)"
  fi
  if [[ -n "${NAMESILO_API_KEY:-}" && "${NAMESILO_API_KEY:-}" != "REPLACE_ME" ]]; then
    ok "NAMESILO_API_KEY set"
  else
    bad "NAMESILO_API_KEY missing/placeholder"; hint "make secrets, then edit .env (RUNBOOK Phase 1)"
  fi
  if [[ -n "${ACME_EMAIL:-}" && "${ACME_EMAIL:-}" != "REPLACE_ME" ]]; then
    ok "ACME_EMAIL set"
  else
    bad "ACME_EMAIL missing/placeholder"; hint "edit .env (RUNBOOK Phase 1)"
  fi
else
  skip ".env not found"; hint "make secrets (RUNBOOK Phase 1)"
fi

# ── configs render ───────────────────────────────────────────────────────────
# Both compose trees must interpolate with their .env BEFORE anything runs —
# a required var a new block needs but .env lacks (a ${LLM_API_KEY:?...} added
# with a new gpu-* block after git pull) would otherwise surface only at
# pull/up time, after the configs are already half-synced. `config -q`
# renders the model without touching any container.
section "configs render"
if [[ -f "$REPO_ROOT/.env" && -f "$REPO_ROOT/compose/docker-compose.yml" ]]; then
  if render_out="$(sudo docker compose --env-file "$REPO_ROOT/.env" \
      -f "$REPO_ROOT/compose/docker-compose.yml" config -q 2>&1)"; then
    ok "repo compose renders with repo .env (make update preflight)"
  else
    bad "repo compose does NOT render with repo .env — make update will be refused"
    hint "$(head -1 <<<"$render_out") → add the missing key(s) to .env (see .env.example), then re-run"
  fi
else
  skip "repo compose render (.env or compose/ missing — fresh clone: make secrets)"
fi
if [[ -f /opt/panel/docker-compose.yml ]]; then
  # the deployed render includes the GPU pool override — that is exactly what
  # COMPOSE_STACK (make update / rollback / panel-do) renders, so a stale or
  # broken override surfaces HERE, not mid-update.
  if [[ ! -f /opt/panel-api/gpu-pool-override.yml ]]; then
    bad "gpu-pool-override.yml missing — every compose render on this host is broken"
    hint "sudo mkdir -p /opt/panel-api && printf 'services: {}\\n' | sudo tee /opt/panel-api/gpu-pool-override.yml >/dev/null && sudo chown panel:panel /opt/panel-api/gpu-pool-override.yml && sudo chmod 644 /opt/panel-api/gpu-pool-override.yml — or re-run: make api (re-creates it)"
  else
    # The override is panel-owned (panel-api re-renders it) but consumed by
    # ROOT in every render — a panel foothold could rewrite it, so its
    # content is re-validated here: the same shape gate stack_compose and
    # panel-do run at the point of use.
    if shape="$(gpu_override_shape_error /opt/panel-api/gpu-pool-override.yml)"; then
      ok "gpu-pool-override.yml shape valid (render_override's output)"
    else
      bad "gpu-pool-override.yml failed the shape check: $shape — every compose render (make update, panel-do) will refuse it"; hint "open the panel's GPUs view once (re-renders it from the ledger) — or sudo rm -f /opt/panel-api/gpu-pool-override.yml && make api (re-seeds an empty projection; the next GPUs view restores it) — a hand-edit, or a panel foothold"
    fi
    if render_out="$(sudo docker compose --project-directory /opt/panel \
      -f /opt/panel/docker-compose.yml -f /opt/panel-api/gpu-pool-override.yml config -q 2>&1)"; then
      ok "deployed compose (+ GPU override) renders with /opt/panel/.env"
    else
      bad "deployed compose does NOT render with /opt/panel/.env (half-synced state?)"
      hint "$(head -1 <<<"$render_out") → re-run: make deploy (re-syncs the repo .env; ungated — make update refuses while this check is red) — or make rollback if the last snapshot was known-good"
    fi
  fi
else
  skip "deployed compose render (no /opt/panel — make deploy, RUNBOOK Phase 2)"
fi

# ── fleet routes ───────────────────────────────────────────────────────────────
# A fleet instance is reachable only through its router pair in
# traefik/dynamic/gpu.yml: router <name> (rule Host(<sub>.pietrasik.top)) +
# service <name> (url http://<name>:8000), and it runs only through its
# radiance config (the gpu-configs file its block mounts — radiance 2.x takes no
# command-line flags, only --config). Those name references come from a
# hand-copied block, and one wrong one leaves the container up but the
# subdomain dead — silently — or the block red at panel-do gpu-fleet.
# Both trees are checked: the repo's (make update refuses to run while this
# is red — doctor is its precondition) and the deployed one (what actually
# routes). The gpu-* prefix IS the instance marker: the orphan check below
# assumes any gpu-* router pairs with a compose service, so shared
# (non-instance) routers carry the fleet-* prefix instead (fleet-fallback,
# fleet-open — both route to the panel-api service in panel.yml); a shared
# router named gpu-* reports as stale on purpose (rename it). fleet-open's
# Host() list is checked separately: it must name every instance host (end
# of fleet_routes).
# The gpu.cards label is the GPU pool's ONLY source of the instance's card
# need (radiance 2.x: no --tp left in the command to fall back to) — a
# missing label is checked here, not left to panel-do's runtime error.
# gpu.private=true marks a fleet instance WITHOUT a public host (gen slots):
# no router pair, no fleet-open host — reachable only via the edge network
# (panel-api talks to it by container IP, like the LLM router). The flag
# asserts no-host BOTH ways: a router on a private service is drift.
fleet_routes() { # <compose.yml> <gpu.yml> <label>
  local comp="$1" routes="$2" label="$3" svc sub host hlabel hraw hset svcblock orph cards cfg tps widest over t priv block
  local -a svcs=() pub_hosts=() priv_hosts_arr=()
  mapfile -t svcs < <(grep -oE '^  gpu-[a-z0-9][a-z0-9-]*:' "$comp" | sed 's/^  //; s/:$//' | sort -u)
  for svc in "${svcs[@]}"; do
    sub="${svc#gpu-}"
    # The block's own lines: from its key to the next top-level service.
    block="$(awk -v start="  ${svc}:" 'index($0, start) == 1 {f=1; next} f && /^  [a-z0-9]/ {f=0} f' "$comp")"
    # gpu.private=true — the no-host class; read BEFORE the router check,
    # because it decides what "correct" looks like for this service. Anchored
    # to the label-line form (- gpu.private=true...), like the gen-slot check
    # below: a comment mentioning the flag in prose (the gen section header,
    # which sits INSIDE the previous service's block) must not classify it.
    priv=""
    if grep -qE '^[[:space:]]*- gpu\.private=true([[:space:]]|$)' <<<"$block"; then
      priv=1
      priv_hosts_arr+=("${sub}.pietrasik.top")
    fi
    hset=""
    if printf '%s\n' "$block" | grep -qE '^[[:space:]]*- gpu\.host='; then
      hset=1
    fi
    hraw="$(printf '%s\n' "$block" | sed -nE 's/^[[:space:]]*- gpu\.host=([^[:space:]]+).*/\1/p' | head -n1)"
    hlabel=""
    if [[ -n $hraw && $hraw =~ ^[a-z0-9][a-z0-9-]{0,62}$ ]]; then
      hlabel="$hraw"
    fi
    host="${hlabel:-$sub}"
    if [[ -n $priv ]]; then
      if [[ -n $hset ]]; then
        bad "$label: $svc is gpu.private but also sets gpu.host=${hraw:-?} (private instances have no public host)"
      fi
      if grep -q "^    ${svc}:" "$routes"; then
        bad "$label: $svc is gpu.private but has a router entry in gpu.yml"
        hint "private instances have no public host — remove the router + service pair (one block each)"
      else
        ok "$label: $svc is private (no router, no fleet-open host — by design)"
      fi
    else
      if [[ -n $hset && -z $hlabel ]]; then
        bad "$label: $svc has a malformed gpu.host label (want gpu.host=<lowercase-subdomain>)"
      fi
      pub_hosts+=("${host}.pietrasik.top")
      # The gpu-<host> service block's servers: the URL must live under THIS
      # load balancer (not just anywhere in gpu.yml), and a shared host needs
      # an active HTTP /health check so the stopped seat is never sent traffic.
      svcblock="$(awk '$0 == "  services:" {f=1; next} f && /^  [a-z]/ {f=0} f' "$routes" \
        | awk -v start="    gpu-${host}:" 'index($0, start) == 1 {f=1; next} f && /^    [a-z]/ {f=0} f')"
      if ! grep -q "^    gpu-${host}:" "$routes"; then
        bad "$label: $svc (compose) has no router entry in gpu.yml (gpu-${host})"
        hint "the container would run but ${host}.pietrasik.top would 404 — add the router + service pair (one block each), or fix gpu.host"
      elif ! grep -qF "Host(\`${host}.pietrasik.top\`)" "$routes"; then
        bad "$label: $svc — Host(\`${host}.pietrasik.top\`) not found in gpu.yml"
        hint "the subdomain would not reach this instance — fix the router's rule"
      elif ! grep -qF "http://${svc}:8000" <<<"$svcblock"; then
        bad "$label: $svc — no service url http://${svc}:8000 in the gpu-${host} loadBalancer in gpu.yml"
        hint "the subdomain would 503 — add the server url under services → gpu-${host} → loadBalancer → servers"
      elif [[ -n $hlabel && $host != "$sub" ]]; then
        if ! grep -qE '^[[:space:]]*healthCheck:[[:space:]]*(#.*)?$' <<<"$svcblock"; then
          bad "$label: $svc shares ${host}.pietrasik.top via gpu.host=$host but gpu-${host} has no healthCheck — the stopped seat would still receive traffic"
          hint "add healthCheck: {path: /health, interval: 60s, unhealthyInterval: 60s, timeout: 3s} to the gpu-${host} loadBalancer in gpu.yml (the active check takes the down seat out of rotation; 60s probes keep a stopped seat from spamming WRNs — the seats are mutually exclusive, not a failover pair)"
        elif ! grep -qE '^[[:space:]]*path:[[:space:]]*"?/health"?([[:space:]]|$)' <<<"$svcblock"; then
          bad "$label: $svc shares ${host}.pietrasik.top via gpu.host=$host but gpu-${host}'s healthCheck path is not /health"
          hint "set healthCheck.path: /health on the gpu-${host} loadBalancer (radiance's unauthenticated health endpoint)"
        elif grep -qE '^[[:space:]]*mode:' <<<"$svcblock" && ! grep -qE '^[[:space:]]*mode:[[:space:]]*"?http"?([[:space:]]|$)' <<<"$svcblock"; then
          bad "$label: $svc shares ${host}.pietrasik.top via gpu.host=$host but gpu-${host}'s healthCheck mode is not http"
          hint "use an HTTP health check (mode: http, path: /health) on the gpu-${host} loadBalancer"
        else
          ok "$label: $svc ↔ ${host}.pietrasik.top (shared host via gpu.host=$host, health-checked LB)"
        fi
        # Effective down-seat probe cadence: unhealthyInterval if set, else
        # interval (Traefik default 30s). Warn when it is <60s — a stopped seat
        # spams 'Health check failed' WRNs; 60s is fine, seats are mutually exclusive.
        if grep -qE '^[[:space:]]*healthCheck:' <<<"$svcblock"; then
          if grep -qE '^[[:space:]]*unhealthyInterval:' <<<"$svcblock"; then
            eff="$(grep -oE '^[[:space:]]*unhealthyInterval:[[:space:]]*[0-9]+[sm]' <<<"$svcblock" | grep -oE '[0-9]+[sm]' | head -n1)"
          else
            eff="$(grep -oE '^[[:space:]]*interval:[[:space:]]*[0-9]+[sm]' <<<"$svcblock" | grep -oE '[0-9]+[sm]' | head -n1)"
          fi
          case "$eff" in
            *m) eff_s=$(( ${eff%m} * 60 )) ;;
            *s) eff_s=${eff%s} ;;
            *)  eff_s=30 ;;
          esac
          if (( eff_s < 60 )); then
            warn "$label: gpu-${host} healthCheck probes a down seat every ${eff:-30s} — 'Health check failed' WRN spam"
            hint "set interval: 60s and unhealthyInterval: 60s on the gpu-${host} healthCheck"
          fi
        fi
      else
        ok "$label: $svc ↔ ${host}.pietrasik.top (router + Host + url)"
      fi
    fi
    # gpu.cards — the pool's card-need source (panel-do gpu-fleet errors
    # without it, taking the whole GPUs view red with it).
    cards="$(printf '%s\n' "$block" | grep -oE 'gpu\.cards=[0-9]+' | head -n1 | cut -d= -f2)"
    if ! [[ "${cards:-0}" =~ ^[1-9][0-9]*$ ]]; then
      bad "$label: $svc (compose) has no positive gpu.cards label (the GPU pool's card need)"
      hint "add '- gpu.cards=N' to the block — N == tp in the config the block mounts (radiance 2.x has no --tp to fall back to)"
    fi
    # The radiance config (2.x's ONLY settings surface) — mounted per block;
    # the mount IS the service→config mapping (one config per seat shape). EVERY entry's tp is checked (a config is a
    # parking pair — "the config's tp" is a set): no entry may want more cards
    # than the container holds (radiance cannot shard an entry wider than its
    # placement), and the widest entry should fill it.
    cfg="$(printf '%s\n' "$block" | grep -oE '\./gpu-configs/[a-z0-9._-]+\.yaml' | head -n1)"
    if [[ -z "$cfg" ]]; then
      bad "$label: $svc (compose) mounts no radiance config (2.x runs on --config only)"
      hint "add a radiance config mount to the block's volumes (an existing seat's file, or a new one named after the seat)"
    elif [[ ! -f "$(dirname "$comp")/$cfg" ]]; then
      bad "$label: $svc (compose) mounts $cfg, which does not exist"
      hint "create the mounted file (copy a sibling; adapt its entries) or point the mount at an existing seat file"
    else
      tps="$(grep -oE '^[[:space:]]*tp:[[:space:]]*[0-9]+' "$(dirname "$comp")/$cfg" | grep -oE '[0-9]+' | sort -un)"
      if [[ -z "$tps" ]]; then
        bad "$label: $cfg has no tp: key (the engine defaults to 1 — the card pin will not match)"
      else
        widest="$(printf '%s\n' "$tps" | tail -n1)"
        over=""
        for t in $tps; do
          [[ -n "$cards" && "$t" -gt "$cards" ]] && over="${over} ${t}"
        done
        if [[ -n "$over" ]]; then
          bad "$label: $cfg has entries at tp:${over} but gpu.cards=${cards} — the container cannot hold them (radiance cannot shard an entry wider than the cards it is placed on)"
          hint "raise gpu.cards (the pool grabs that many) or shard those entries down to tp: ${cards}"
        elif [[ -n "$cards" && "$widest" != "$cards" ]]; then
          warn "$label: $svc — gpu.cards=${cards} but the widest entry in $cfg is tp: ${widest} (the pool grabs a card no entry uses)"
        fi
      fi
    fi
  done
  while IFS= read -r orph; do
    if ! grep -q "^  ${orph}:" "$comp"; then
      bad "$label: $orph router in gpu.yml but no compose service"
      hint "stale route (instance deleted?) — remove the router + service pair"
    fi
  done < <(awk '/^  routers:/{f=1;next} f && /^  [a-z]/{f=0} f && /^    gpu-[a-z0-9][a-z0-9-]*:/{print}' "$routes" \
    | sed 's/^    //; s/:$//' | sort -u)
  [[ ${#svcs[@]} -eq 0 ]] && warn "$label: no gpu-* services in compose (fleet not configured?)"
  # The fleet-open list — the one copy of instance names that is not a
  # router/service pair: the shared key-bootstrap router routes to the
  # panel-api service (no compose service to pair), but its host list must
  # still name EVERY public instance (private ones have no host to name). A
  # missing host leaves that instance's dashboard link dead: /open falls
  # through to the instance's bare-Host router (no forward-auth there), and
  # radiance's API-key gate answers the browser with 401
  # {"error":{"message":"invalid api key",…}} — that JSON IS the page the
  # user sees. A stale host is harmless clutter (warn only).
  if (( ${#svcs[@]} )); then
    local open_hosts inst_hosts missing stale stale_priv stale_pub add h badhost
    # Syntax canary: Traefik v3's Host() takes ONE value. The v2 multi-value
    # form is a rule parse error — and traefik SWALLOWS it (logs the error,
    # drops just that router, keeps serving the rest of the file): the
    # host-list check below would still PASS on the dead rule, so flag the
    # syntax itself.
    badhost="$(grep -nE '^[[:space:]]*rule:.*Host\([^)]*,[^)]*\)' "$routes" | cut -d: -f1 | tr '\n' ' ')"
    if [[ -n $badhost ]]; then
      bad "$label: multi-value Host() at line(s) $badhost in $routes — Traefik v3 takes ONE host per Host() and SWALLOWS the parse error (the router is dropped, the rest of the file still loads), so every dashboard link falls through to the instance's bare-Host router and 401s 'invalid api key'"
      hint "OR the hosts: (Host(\`a.pietrasik.top\`) || Host(\`b.pietrasik.top\`)) && PathPrefix(...)"
    fi
    open_hosts="$(awk '/^  routers:/{f=1;next} f && /^  [a-z]/{f=0} f && /^    fleet-open:$/{g=1;next} f && g && /^    [a-z]/{g=0;next} f && g{print}' "$routes" \
      | sed 's/#.*$//' \
      | { grep -oE 'Host\([^)]*\)' || true; } | { grep -oE '`[^`]+`' || true; } | tr -d '`' | LC_ALL=C sort -u)"
    # Public hosts come from gpu.host or the service name minus gpu-; private
    # instances have no host. Dedupe: shared hosts (gpu.host=fork) are one host.
    local priv_hosts
    inst_hosts="$(printf '%s\n' "${pub_hosts[@]+"${pub_hosts[@]}"}" | grep -v '^$' | LC_ALL=C sort -u || true)"
    priv_hosts="$(printf '%s\n' "${priv_hosts_arr[@]+"${priv_hosts_arr[@]}"}" | grep -v '^$' | LC_ALL=C sort -u || true)"
    if [[ -z $inst_hosts ]]; then
      # Fleet is all private: the fleet-open list must be empty.
      if [[ -n $open_hosts ]]; then
        warn "$label: fleet-open rule lists $(tr '\n' ' ' <<<"$open_hosts" | sed 's/ *$//') but every instance is private — trim the list"
      else
        ok "$label: no public instance hosts (fleet all private) — fleet-open list empty"
      fi
    elif [[ -z $open_hosts ]]; then
      bad "$label: no hosts parseable from the fleet-open rule in gpu.yml — every dashboard link 401s 'invalid api key'"
      hint "restore the fleet-open router block (key bootstrap → panel-api; see its comment in gpu.yml)"
    else
      missing="$(LC_ALL=C comm -13 <(printf '%s\n' "$open_hosts") <(printf '%s\n' "$inst_hosts") || true)"
      stale="$(LC_ALL=C comm -23 <(printf '%s\n' "$open_hosts") <(printf '%s\n' "$inst_hosts") || true)"
      if [[ -n $missing ]]; then
        add=""
        while IFS= read -r h; do
          [[ -n $h ]] || continue
          add+="${add:+ || }Host(\`${h}\`)"
        done <<<"$missing"
        bad "$label: fleet-open rule missing $(tr '\n' ' ' <<<"$missing" | sed 's/ *$//') — its dashboard link(s) 401 'invalid api key'"
        hint "add ${add} to the fleet-open rule (between the parens): gpu.yml → fleet-open → rule"
      fi
      # A stale host of a PRIVATE instance is a different drift than a
      # deleted one: the service exists — it simply has no host by design.
      if [[ -n $stale && -n ${priv_hosts:-} ]]; then
        stale_priv="$(LC_ALL=C comm -12 <(printf '%s\n' "$stale") <(printf '%s\n' "$priv_hosts"))"
        stale_pub="$(LC_ALL=C comm -23 <(printf '%s\n' "$stale") <(printf '%s\n' "$priv_hosts"))"
      else
        stale_priv=""
        stale_pub="$stale"
      fi
      [[ -n $stale_priv ]] && warn "$label: fleet-open rule lists private instance host(s) $(tr '\n' ' ' <<<"$stale_priv" | sed 's/ *$//') — private instances have no host by design; trim the list"
      [[ -n $stale_pub ]] && warn "$label: fleet-open rule lists $(tr '\n' ' ' <<<"$stale_pub" | sed 's/ *$//') with no compose service (instance deleted?) — trim the list"
      [[ -z $missing && -z $stale ]] && ok "$label: fleet-open Host() list ↔ $(grep -c . <<<"$inst_hosts") public instance host(s)"
    fi
  fi
  return 0
}
section "fleet routes"
if [[ -f "$REPO_ROOT/compose/docker-compose.yml" && -f "$REPO_ROOT/compose/traefik/dynamic/gpu.yml" ]]; then
  fleet_routes "$REPO_ROOT/compose/docker-compose.yml" "$REPO_ROOT/compose/traefik/dynamic/gpu.yml" "repo"
else
  skip "repo fleet routes (compose/ tree missing — fresh clone: make secrets/deploy)"
fi
if [[ -f /opt/panel/docker-compose.yml && -f /opt/panel/traefik/dynamic/gpu.yml ]]; then
  fleet_routes /opt/panel/docker-compose.yml /opt/panel/traefik/dynamic/gpu.yml "deployed"
else
  skip "deployed fleet routes (no /opt/panel — make deploy, RUNBOOK Phase 2)"
fi

# ── local-only fleet images ────────────────────────────────────────────────────
# Fork seats (gpu-fork, gpu-fork-tp6) run a server-built fork as radiance:latest
# (RUNBOOK → Fork instances): no registry, so `make update` reuses whatever
# latest resolves to. Presence is what the pull step aborts on.
if [[ -f /opt/panel/docker-compose.yml ]]; then
  local_pairs=()
  while IFS= read -r svc; do
    [[ -n $svc ]] || continue
    block="$(awk -v start="  ${svc}:" 'index($0, start) == 1 {f=1; next} f && /^  [a-z0-9]/ {f=0} f' /opt/panel/docker-compose.yml)"
    img="$(printf '%s\n' "$block" | sed -nE 's/^[[:space:]]*image:[[:space:]]*([^[:space:]]+).*/\1/p' | head -n1)"
    if [[ -n $img && "$img" != */* ]]; then
      local_pairs+=("${svc}:${img}")
    fi
  done < <(grep -oE '^  gpu-[a-z0-9][a-z0-9-]*:' /opt/panel/docker-compose.yml | sed 's/^  //; s/:$//')
  if (( ${#local_pairs[@]} == 0 )); then
    skip "local-only fleet images (no gpu-* block names one)"
  else
    seen_imgs=()
    for pair in ${local_pairs[@]+"${local_pairs[@]}"}; do
      img="${pair#*:}"
      dup=0
      for seen in ${seen_imgs[@]+"${seen_imgs[@]}"}; do
        [[ $seen == "$img" ]] && dup=1 && break
      done
      (( dup )) && continue
      seen_imgs+=("$img")
      if sudo docker image inspect "$img" >/dev/null 2>&1; then
        ok "local-only fleet image $img present"
      else
        bad "local-only fleet image $img missing locally — make update aborts at the pull step"
        hint "build it in the fork checkout (docker/build.sh -t gfx1201 — a full build tags radiance:latest)"
      fi
    done
  fi
fi

# ── GPU fleet host tuning ──────────────────────────────────────────────────────
# radiance pins tens of GiB of host RAM (expert pools, ROCm/ROCr mappings).
# vm.compact_unevictable_allowed=1 lets the compactor migrate locked pages; the
# MMU notifier then evicts the process's KFD queues, gfx1201 MES times out
# REMOVE_QUEUE, and the card stays wedged at 100% until a full reset
# (ROCm/TheRock #10783). make deploy/api/update persist + apply 0.
section "GPU fleet host tuning"
pin_file=/etc/sysctl.d/99-radiance-pin.conf
pin_live="$(cat /proc/sys/vm/compact_unevictable_allowed 2>/dev/null || true)"
if [[ "$pin_live" == "0" ]] \
   && grep -qE '^[[:space:]]*vm\.compact_unevictable_allowed[[:space:]]*=[[:space:]]*0[[:space:]]*$' "$pin_file" 2>/dev/null; then
  ok "vm.compact_unevictable_allowed=0 (live + persisted in $pin_file)"
elif [[ "$pin_live" == "0" ]]; then
  warn "vm.compact_unevictable_allowed=0 live but not persisted in $pin_file — lost on reboot"
  hint "make api / make update writes the sysctl drop-in"
else
  warn "vm.compact_unevictable_allowed=${pin_live:-?} — compaction can migrate the fleet's pinned host pages (KFD queue eviction → gfx1201 MES wedge, card stuck at 100%)"
  hint "make api / make update applies + persists 0; manual: echo 'vm.compact_unevictable_allowed = 0' | sudo tee $pin_file && echo 0 | sudo tee /proc/sys/vm/compact_unevictable_allowed"
fi
if [[ -r /sys/module/amdgpu/parameters/cwsr_enable ]]; then
  cwsr="$(cat /sys/module/amdgpu/parameters/cwsr_enable 2>/dev/null || true)"
  if [[ "$cwsr" == "1" ]]; then
    ok "amdgpu cwsr_enable=1 (queue preemption available)"
  else
    warn "amdgpu cwsr_enable=${cwsr:-?} — MES cannot preempt a running queue; queue eviction hangs MES (TheRock #9861)"
    hint "remove amdgpu.cwsr_enable=0 from the kernel cmdline (or set =1), rebuild the initramfs, reboot"
  fi
fi

# ── machine surface ────────────────────────────────────────────────────────────
# /machine/gen/* (the servitor's gen API) lives ONLY on the 172.17.0.1:8010
# bind, gated by the fleet key — the edge segment is its only door (the
# existing UFW 8010 line; the VM is on the edge bridge). No public router may
# claim the /machine tree: a route would hand the key-gated API to the
# internet, and an UNscoped panel-api router would do it the same way (its
# host-only rule would also route /api, where the admin gate's headers are
# client-supplied on the direct bind). Rule-based, NOT a word grep: only
# `rule:` lines are read (a comment mentioning PathPrefix(/machine) must not
# trip the check), and any rule shape the check doesn't model (anything but
# a single-line quoted Host()/Path()/PathPrefix() rule at the canonical
# 6-space indent) fails for manual review instead of passing unexamined.
# Exposing /machine publicly is a security change — it needs this check
# edited on purpose.
machine_routes() { # <dynamic-dir> <label>
  local dir="$1" label="$2" rules offindent line body inner residue badshape hit pp p unscoped u
  if [[ ! -d $dir ]]; then
    skip "$label: machine surface routes (no $dir — make deploy, RUNBOOK Phase 2)"
    return
  fi
  # Indent gate: the awk scan below only reads rule:/service: lines at the
  # canonical 6-space indent (router keys under `routers:`); a line at any
  # other indent would sail past the shape checks and stay invisible to it
  # — fail for review instead of letting a router hide.
  offindent="$( { grep -HnE '^[[:space:]]*(rule|service):' "$dir"/*.yml 2>/dev/null || true; } |
    { grep -vE '^[^:]*:[0-9]+:      (rule|service):' || true; })"
  if [[ -n $offindent ]]; then
    bad "$label: rule:/service: line(s) outside the modeled 6-space indent:"
    while IFS= read -r u; do hint "$u"; done <<<"$offindent"
    hint "the unscoped-router scan only reads router keys at that indent — re-indent them or review by hand and widen the gate"
    return
  fi
  # A trailing # comment is not part of the rule.
  rules="$(grep -hE '^[[:space:]]*rule:' "$dir"/*.yml 2>/dev/null | sed -E 's/[[:space:]]#.*$//' || true)"
  if [[ -z $rules ]]; then
    skip "$label: machine surface routes (no router rules in $dir)"
    return
  fi
  # Shape gate: fail loud on anything the scans below can't fully read
  # (PathRegexp, block scalars, odd quoting) instead of mis-parsing it —
  # a rule shape outside the modeled set is a deliberate edit to review.
  badshape=""
  while IFS= read -r line; do
    body="${line#*rule:}"
    body="${body#"${body%%[![:space:]]*}"}"
    residue="not quoted"
    if [[ $body == \"*\" || $body == \'*\' ]]; then
      inner="${body:1:${#body}-2}"
      residue="$(sed -E 's/(PathPrefix|Path|Host)\(`[^`]*`\)//g; s/[[:space:]()&|]+//g' <<<"$inner")"
      # A rule of nothing but whitespace/operators/parens claims no path and
      # is not a rule Traefik would serve — reject it instead of passing it.
      [[ -z $residue && $inner != *'(`'* ]] && residue="no predicate"
    fi
    [[ -n $residue ]] && badshape+="
       $line"
  done <<<"$rules"
  if [[ -n $badshape ]]; then
    bad "$label: rule(s) whose shape the tripwire doesn't model:$badshape"
    hint "only single-line quoted Host()/Path()/PathPrefix() rules are modeled — rewrite anything else into that form, or review it by hand and widen the gate"
    return
  fi
  hit=""
  # The /machine tree is RESERVED. PathPrefix(X) claims it iff X is a
  # string-prefix of /machine (Traefik's PathPrefix is a plain string prefix
  # — X=/ or /m already matches every /machine/... path) or X lives UNDER
  # the namespace (X == /machine/*). Not the string prefix /machine*:
  # /machinery matches no path under /machine, so it must not trip this.
  while IFS= read -r pp; do
    [[ -z $pp ]] && continue
    if [[ "/machine" == "$pp"* || "$pp" == /machine/* ]]; then
      hit+=" PathPrefix($pp)"
    fi
  done < <(grep -oE 'PathPrefix\(`[^`]*`\)' <<<"$rules" | sed -E 's/^PathPrefix\(`([^`]*)`\)$/\1/' | sort -u)
  # Path(X) matches exactly one path: it claims the tree iff X IS the root
  # or lives under the namespace (again /machine/*, not /machine* —
  # /machineless-stuff is a different path). (A bare `Path\(` can't match
  # inside `PathPrefix(` — the P breaks the Path-( adjacency.)
  while IFS= read -r p; do
    [[ $p == /machine || $p == /machine/* ]] && hit+=" Path($p)"
  done < <(grep -oE 'Path\(`[^`]*`\)' <<<"$rules" | sed -E 's/^Path\(`([^`]*)`\)$/\1/' | sort -u)
  if [[ -n $hit ]]; then
    bad "$label: a router rule claims the /machine tree:$hit"
    hint "/machine/gen is edge-segment-only (the 8010 bind + the fleet key) — remove the path predicate; a public /machine route is a security change"
    return
  fi
  # The invariant behind the tripwire: every router SERVING panel-api must be
  # path-scoped. awk walks the router blocks (4-space keys under `routers:`)
  # in every dynamic file; the check is per (router, service) pair, so a
  # host-only rule that names the API service fails wherever it lives.
  # Pending routers flush at every file boundary (FNR), at every new
  # `routers:` header, and at every sibling 2-space KEY line (a 2-space
  # comment inside a block is not a key and must not end it) — a file that
  # ends mid-block can never hide its last router. rule/service values are
  # read with their trailing comments stripped and service values unquoted
  # (the shape + indent gates already guarantee the rules themselves hold
  # no unmodeled predicates). -v dq/sq carry the quote chars to strip —
  # the awk program itself is single-quoted.
  unscoped="$(awk -v dq='"' -v sq="'" '
    function finish() {
      if (name != "" && (svc == "panel-api" || svc == "panel-api@file") && rule !~ /PathPrefix\(/ && rule !~ /(^|[^a-zA-Z])Path\(/)
        printf "%s — rule: %s\n", name, rule
    }
    FNR == 1 { finish(); inr = 0; name = "" }
    /^  routers:[[:space:]]*$/ { finish(); inr = 1; name = ""; next }
    inr && /^  [A-Za-z0-9][A-Za-z0-9_-]*:[[:space:]]*$/ { finish(); inr = 0; name = "" }
    inr && /^    [A-Za-z0-9][A-Za-z0-9_-]*:[[:space:]]*$/ { finish(); name = $0; rule = ""; svc = ""; next }
    inr && /^      rule:/ { rule = $0; sub(/^      rule:[[:space:]]*/, "", rule); sub(/[[:space:]]#.*$/, "", rule); next }
    inr && /^      service:/ { svc = $0; sub(/^      service:[[:space:]]*/, "", svc); sub(/[[:space:]]#.*$/, "", svc); sub(/[[:space:]]+$/, "", svc); gsub(dq, "", svc); gsub(sq, "", svc); next }
    END { finish() }' "$dir"/*.yml 2>/dev/null || true)"
  if [[ -n $unscoped ]]; then
    bad "$label: router(s) serving panel-api WITHOUT a path predicate:"
    while IFS= read -r u; do hint "$u"; done <<<"$unscoped"
    hint "a host-only rule on the API bind would route /machine (and /api) on that host — scope the rule with PathPrefix(...)"
    return
  fi
  ok "$label: no router rule matches the /machine tree; every panel-api router is path-scoped"
}
section "machine surface"
machine_routes "$REPO_ROOT/compose/traefik/dynamic" "repo"
machine_routes /opt/panel/traefik/dynamic "deployed"

# ── edge stack ───────────────────────────────────────────────────────────────
section "edge stack (docker)"
if [[ -d /opt/panel ]]; then
  # `edge` is EXTERNAL to compose — only make deploy / make stack creates it.
  # If the edge containers are stopped (or removed) and unused networks are
  # pruned, `edge` is deleted and `up -d` fails with "network edge declared as
  # external, but could not be found".
  if sudo docker network inspect edge >/dev/null 2>&1; then
    ok "network: edge present"
  else
    bad "network: edge missing — `docker compose up -d` will refuse to start"; hint "sudo docker network create edge (make deploy / make stack recreate it automatically)"
  fi
  running="$(stack_running_services)"
  for svc in traefik authelia panel-web portfolio; do
    if grep -qx "$svc" <<<"$running"; then
      ok "container: $svc running"
    else
      bad "container: $svc not running"; hint "sudo docker compose --project-directory /opt/panel up -d --build"
    fi
  done

  # Health status per running container via `docker inspect` (same
  # config-independence as the running check above — `compose ps` would need
  # to interpolate the deployed file). Only containers defining a healthcheck
  # report one; the rest render as "none" → skipped below.
  health_out="$(stack_running_services_ids | while IFS='|' read -r svc id; do
    [[ -n "$svc" ]] || continue
    h="$(sudo docker inspect --format '{{if .State.Health}}{{.State.Health.Status}}{{else}}none{{end}}' "$id" 2>/dev/null || echo none)"
    printf '%s\t%s\n' "$svc" "$h"
  done || true)"
  if [[ -n "$health_out" ]]; then
    while IFS=$'\t' read -r svc h; do
      case "$h" in
        healthy)   ok "health: $svc healthy" ;;
        unhealthy) bad "health: $svc UNHEALTHY"; hint "sudo docker compose --project-directory /opt/panel logs $svc --tail 50" ;;
        starting)  warn "health: $svc still starting"; hint "re-check in a couple of minutes" ;;
        *)         skip "health: $svc (no healthcheck defined)" ;;
      esac
    done <<<"$health_out"
  fi
else
  skip "/opt/panel missing"; hint "make deploy (RUNBOOK Phase 2)"
fi

# ── dns ──────────────────────────────────────────────────────────────────────
# Two different questions: do the names resolve ON THIS MACHINE (what the
# https checks below depend on — with the /etc/hosts pins from
# tools/panel-hosts.sh, that resolution IS the pin), and is the zone at the
# registrar healthy (panel-ddns keeps the apex A current; the * CNAME is a
# one-time manual record). The zone is asked of NameSilo's AUTHORITATIVE name
# servers: a recursive resolver serves a cached answer that can lag a healthy
# ddns tick by the record TTL (1h) — "fixed within one tick" must be
# observable in that tick — and through /etc/hosts the pins would hide
# everything local anyway.
section "dns"
# ns_query <name> — answer from the first reachable authoritative NS (ns1→2→3).
# Reachability is proven with a SOA probe (always present in an authoritative
# zone): an empty answer alone can't say whether the NS said "no record" or
# was simply unreachable, and that distinction is FAIL vs skip. rc 0 = an
# authoritative NS answered (an empty result is a definite no-record);
# rc 9 = no NS reachable.
ns_query() {
  local out ns
  for ns in ns1.dnsowl.com ns2.dnsowl.com ns3.dnsowl.com; do
    dig -4 +short +time=3 +tries=1 SOA pietrasik.top "@$ns" >/dev/null 2>&1 || continue
    out="$(dig -4 +short +time=3 +tries=1 "$1" "@$ns" 2>/dev/null)"
    printf '%s' "$out"
    return 0
  done
  return 9
}
have_dig=0
command -v dig >/dev/null 2>&1 && have_dig=1
apex="$(getent hosts pietrasik.top 2>/dev/null | awk '{print $1; exit}')"
if [[ -n "$apex" ]]; then
  ok "apex resolves locally: pietrasik.top → $apex"
  if (( have_dig )); then
    apex_ans="$(ns_query pietrasik.top)"; ns_ok=$?
    # OpenDNS is kept only for the public-IP echo (our egress address) — not
    # part of the zone.
    pub="$(dig -4 +short myip.opendns.com @resolver1.opendns.com 2>/dev/null | grep -E '^[0-9.]+$' | head -1)"
    pub_apex="$(grep -m1 -E '^[0-9.]+$' <<<"$apex_ans" || true)"
    if (( ns_ok )); then
      skip "published-zone check skipped (none of ns1..ns3.dnsowl.com reachable)"
    elif [[ -z "$pub_apex" ]]; then
      bad "no published apex A for pietrasik.top (authoritative NS)"; hint "apex A is created by panel-ddns (make ddns)"
    elif [[ -n "$pub" ]]; then
      if [[ "$pub_apex" == "$pub" ]]; then
        ok "apex A matches public IP ($pub)"
      else
        warn "apex A ($pub_apex) != public IP ($pub)"; hint "sudo systemctl start panel-ddns.service — fixed within one tick"
      fi
    else
      ok "published apex A: pietrasik.top → $pub_apex"
      skip "public IP detection failed"
    fi
  else
    skip "public-IP compare (dig not installed)"
  fi
else
  bad "pietrasik.top does not resolve"; hint "apex A is created by panel-ddns (make ddns); also check the * CNAME exists (Phase 0)"
fi
for h in auth.pietrasik.top panel.pietrasik.top; do
  if (( have_dig )); then
    ans="$(ns_query "$h")"; rc=$?
    if (( ! rc )); then
      # +short prints only the Answer section, and dig does NOT follow CNAMEs.
      # A recursive resolver chases the chain server-side (why local `dig`
      # shows the final A), but an authoritative NS answers "A auth" with the
      # CNAME RR alone — so walk the chain ourselves: re-query the last line
      # until it is an IP (bounded, so a CNAME cycle can't spin). A line with
      # a digit in it is an IP (a CNAME target like 'pietrasik.top.' has none).
      chained=0  # 1 once we actually had to re-query a CNAME target
      for _ in 1 2 3 4 5 6 7 8; do
        grep -qE '^[0-9a-fA-F:]*[0-9][0-9a-fA-F:.]*$' <<<"$ans" && break
        chained=1
        next="$(tail -1 <<<"$ans")"
        [[ -z "$next" ]] && break
        more="$(ns_query "${next%.}")" || break
        [[ -z "$more" ]] && break
        ans+=$'\n'"$more"
      done
      if grep -qE '^[0-9a-fA-F:]*[0-9][0-9a-fA-F:.]*$' <<<"$ans"; then
        if (( chained )); then
          ok "$h resolves publicly (wildcard CNAME chain)"
        else
          ok "$h resolves publicly (direct A record)"
        fi
      else
        bad "$h does not resolve publicly"; hint "check the * CNAME → pietrasik.top at NameSilo (Phase 0)"
      fi
      continue
    fi
  fi
  # no dig, or no authoritative NS reachable — local check only.
  if getent hosts "$h" >/dev/null 2>&1; then
    ok "$h resolves locally (weak: an /etc/hosts pin passes this even if the public record is gone)"
  else
    bad "$h does not resolve"; hint "check the * CNAME → pietrasik.top at NameSilo (Phase 0)"
  fi
done

# ── tls ──────────────────────────────────────────────────────────────────────
section "tls"
leaf="$(echo | timeout 15 openssl s_client -connect pietrasik.top:443 -servername pietrasik.top 2>/dev/null)"
if [[ -z "$leaf" ]]; then
  skip "no TLS handshake on pietrasik.top:443 (stack down, or DNS checks above failed)"
else
  issuer="$(openssl x509 -noout -issuer <<<"$leaf" 2>/dev/null || true)"
  if grep -qi "staging\|fake" <<<"$issuer"; then
    warn "cert is STAGING (untrusted)"; hint "make promote (RUNBOOK Phase 2)"
  elif grep -qi "let.s encrypt" <<<"$issuer"; then
    ok "production Let's Encrypt cert"
  else
    warn "unrecognized issuer: $issuer"
  fi
  if openssl x509 -noout -checkend 604800 <<<"$leaf" >/dev/null 2>&1; then
    ok "cert valid for >7 days"
  else
    warn "cert expires within 7 days — traefik renews at 30; if stuck: make logs"
  fi
  if grep -q "DNS:\*\.pietrasik\.top" <(openssl x509 -noout -ext subjectAltName <<<"$leaf" 2>/dev/null); then
    ok "cert covers *.pietrasik.top"
  else
    warn "wildcard missing from cert SANs"
  fi
fi

# ── https endpoints ──────────────────────────────────────────────────────────
section "https endpoints"
https_check "https://auth.pietrasik.top"   200 "auth portal"
https_check "https://pietrasik.top"        200 "portfolio (public)"
https_check "https://www.pietrasik.top"    200 "portfolio via www (public)"
https_check "https://panel.pietrasik.top"  30x "panel (unauth → Authelia redirect)"
# LLM fallback router: 200 (some instance up) or 503 (all down) is both
# HEALTHY — the router is answering. 401 = key mismatch, 404/502 = broken
# route or panel-api. Only meaningful with a configured fleet.
if [[ -n "${LLM_API_KEY:-}" ]]; then
  llm_code="$(curl -sk -o /dev/null -w '%{http_code}' --max-time 10 \
    -H "Authorization: Bearer $LLM_API_KEY" \
    https://llm.pietrasik.top/v1/models 2>/dev/null || true)"
  if [[ "$llm_code" == 200 || "$llm_code" == 503 ]]; then
    ok "llm.pietrasik.top/v1/models → $llm_code (router answers; 503 = all instances down)"
  else
    bad "llm.pietrasik.top/v1/models → ${llm_code:-000} (want 200 or 503)"
    hint "401 = LLM_API_KEY mismatch; 404/502 = fleet-fallback router (traefik/dynamic/llm.yml) or panel-api down (make logs)"
  fi
else
  skip "llm.pietrasik.top (no LLM_API_KEY in .env — fleet not configured)"
fi

# ── search (searxng) ─────────────────────────────────────────────────────────
# SearXNG agent API + private browser UI (docs/RUNBOOK.md → "Web search (SearXNG)").
#
# Tri-state gate mirroring the fleet's deadlock protection: the repo-side NEW
# doctor runs as the precondition of the update that introduces the feature,
# so feature-absent = SKIP, never FAIL. Defined-but-not-running = FAIL
# (searxng is always-on — restart: unless-stopped, not on-demand: a WARN
# would green-light the "defined, no container" state). Running = the full
# probe matrix.
#
# Never `docker compose config` for expectations (interpolation makes healthy
# containers look dead); the deployed files
# are grepped raw and container state comes from compose LABELS
# (config-independent).
section "search (searxng)"
# The searxng service's environment: keys. The block must carry ONLY the
# allow-list — additions are a deliberate diff, and a guard key fails
# LOUDLY: a guard key in env silently overrides the deployed settings.yml
# (env > file) and every deployed-file check would pass on it. GRANIAN_HOST
# is NOT a member: no host pin has been needed (both loopback families
# answer) — a future change that needs one forces a deliberate edit here.
SEARXNG_ENV_ALLOW=(SEARXNG_PORT FORCE_OWNERSHIP GRANIAN_BLOCKING_THREADS)
SEARXNG_ENV_GUARDS=(SEARXNG_SECRET SEARXNG_BASE_URL SEARXNG_LIMITER SEARXNG_PUBLIC_INSTANCE SEARXNG_IMAGE_PROXY)
searxng_env_keys() { # <compose-file> → key, one per line
  awk '/^  searxng:/{f=1;next} f && /^  [a-z]/{f=0}
       f && /^    environment:/{e=1;next} f && e && /^    [a-z]/{e=0}
       f && e && /^[[:space:]]+[A-Za-z_][A-Za-z0-9_]*:/{print}' "$1" \
    | sed -E 's/^[[:space:]]+([A-Za-z_][A-Za-z0-9_]*):.*/\1/' | LC_ALL=C sort -u
}
searxng_env_check() { # <label> <compose-file>
  local label="$1" file="$2" k g keys allowed clean=1 is_guard
  keys="$(searxng_env_keys "$file")"
  allowed="$(printf '%s\n' "${SEARXNG_ENV_ALLOW[@]}" | LC_ALL=C sort -u)"
  for k in "${SEARXNG_ENV_GUARDS[@]}"; do
    if grep -qx "$k" <<<"$keys"; then
      bad "$label: guard key $k in the searxng env block — env > settings.yml, the deployed file is overridden (the secret path's premise is 'the env name is absent')"
      hint "remove $k from the compose environment: block — the named allow-list is the control (RUNBOOK → Web search)"
      clean=0
    fi
  done
  for k in $keys; do
    is_guard=0
    for g in "${SEARXNG_ENV_GUARDS[@]}"; do [[ "$k" == "$g" ]] && is_guard=1; done
    if (( is_guard )); then continue; fi   # already reported
    if ! grep -qx "$k" <<<"$allowed"; then
      bad "$label: env member $k outside the searxng allow-list (${SEARXNG_ENV_ALLOW[*]})"
      hint "additions are a deliberate diff — add it to SEARXNG_ENV_ALLOW in this script with a reason, or remove it from compose"
      clean=0
    fi
  done
  (( clean )) && ok "$label: searxng env block carries only allow-list members"
  return 0
}
# One search-matrix probe. Sets SX_CODE / SX_BODY / SX_INSECURE. NEVER -L:
# following redirects would turn the API host's 302 auth-chain drift into a
# 200 from the Authelia portal. Trusted cert first; a transport failure
# (000) is retried with -k to classify "staging cert" from "actually down".
SX_CODE=""; SX_BODY=""; SX_INSECURE=0
sx_get() { # <url> <curl args...>
  local url="$1" resp
  shift
  resp="$(curl -s --max-time 10 -w '|%{http_code}' "$@" "$url" 2>/dev/null)"
  SX_CODE="${resp##*|}"; SX_BODY="${resp%|*}"
  [[ -z "$SX_CODE" ]] && SX_CODE="000"
  if [[ "$SX_CODE" == "000" ]]; then
    SX_INSECURE=1
    resp="$(curl -sk --max-time 10 -w '|%{http_code}' "$@" "$url" 2>/dev/null)"
    SX_CODE="${resp##*|}"; SX_BODY="${resp%|*}"
    [[ -z "$SX_CODE" ]] && SX_CODE="000"
  fi
}

repo_has_searxng=0; deployed_has_searxng=0
[[ -f "$REPO_ROOT/compose/docker-compose.yml" ]] && grep -q '^  searxng:' "$REPO_ROOT/compose/docker-compose.yml" && repo_has_searxng=1
[[ -f /opt/panel/docker-compose.yml ]] && grep -q '^  searxng:' /opt/panel/docker-compose.yml && deployed_has_searxng=1

if (( ! repo_has_searxng )); then
  skip "searxng not in the repo compose (feature not in this checkout)"
else
  # Repo-side pairing — a half-landed feature is the failure mode: route
  # without service, service without settings, settings without the json
  # surface.
  if [[ ! -f "$REPO_ROOT/compose/traefik/dynamic/search.yml" ]]; then
    bad "repo compose defines searxng but traefik/dynamic/search.yml is missing"
    hint "the container would run with no route — restore the route file"
  else
    ok "repo: search.yml ↔ compose searxng block (route pair present)"
  fi
  if [[ ! -f "$REPO_ROOT/compose/searxng/settings.yml" ]]; then
    bad "repo compose defines searxng but compose/searxng/settings.yml is missing"
    hint "restore the settings file (the deployed dir is a config ROOT — the sync prunes stale files from it)"
  else
    s="$REPO_ROOT/compose/searxng/settings.yml"
    if grep -qE '^[[:space:]]*formats:.*json' "$s"; then
      ok "repo settings.yml: json in formats (the agent API surface — 403 without it)"
    else
      bad "repo settings.yml: json NOT in formats — every keyed /search?format=json would 403 (the single most likely silent misconfiguration)"
    fi
    if grep -qE '^[[:space:]]*lock:.*image_proxy' "$s"; then
      ok "repo settings.yml: preferences.lock carries image_proxy (the per-request re-arm is locked)"
    else
      bad "repo settings.yml: preferences.lock missing image_proxy — a bare &image_proxy=1 on a keyed /search would re-arm the image proxy"
    fi
    if grep -qF 'secret_key: "__SEARXNG_SECRET__"' "$s"; then
      ok "repo settings.yml: secret_key placeholder intact (the deployed-file sed owns it)"
    else
      bad "repo settings.yml: secret_key is not the __SEARXNG_SECRET__ placeholder — the secret path (01-secrets → sync sed) is broken"
    fi
  fi
  searxng_env_check "repo" "$REPO_ROOT/compose/docker-compose.yml"
  if [[ ! -f "$REPO_ROOT/.env" ]]; then
    skip "searxng .env checks (no .env — make secrets, RUNBOOK Phase 1)"
  else
    if [[ -n "${SEARXNG_SECRET:-}" && "${SEARXNG_SECRET}" != __*__ ]]; then
      ok ".env: SEARXNG_SECRET set (non-placeholder)"
    else
      bad ".env: SEARXNG_SECRET missing or still a placeholder"
      hint "make secrets (fresh install) or add SEARXNG_SECRET=\$(openssl rand -hex 32) to the repo .env, then make update"
    fi
    if [[ -n "${LLM_API_KEY:-}" ]]; then
      ok ".env: LLM_API_KEY set (the search GATE key — reused from the fleet, owner decision)"
    else
      bad ".env: LLM_API_KEY missing — the gate answers 503 until it exists (search reuses the fleet key)"
      hint "set LLM_API_KEY in .env (fleet + search share it), then make update"
    fi
  fi
  # Placeholder-set equality: every __X__ token in the route/config trees
  # must be owned by a sed line in stack_sync_configs, and vice versa — a
  # token with no sed line is a public string running live. Scoped: unscoped
  # it is permanently red on node_modules. Mirrors the deployed-side
  # survival grep (which covers docker-compose.yml too).
  owned="$(grep -oE 's\|__[A-Z_]+__\|' "$REPO_ROOT/setup/common.sh" | grep -oE '__[A-Z_]+__' | LC_ALL=C sort -u || true)"
  found="$(grep -rohE '__[A-Z_]+__' "$REPO_ROOT/compose/traefik/" "$REPO_ROOT/compose/searxng/" "$REPO_ROOT/compose/docker-compose.yml" 2>/dev/null | LC_ALL=C sort -u || true)"
  if [[ -z "$owned" ]]; then
    bad "placeholder-set derivation is empty (the sed lines in setup/common.sh changed shape — this check is blind)"
  elif [[ "$owned" == "$found" ]]; then
    ok "placeholder sets equal ($(tr '\n' ' ' <<<"$owned" | sed 's/ $//')) — every __X__ token in compose/traefik+searxng+docker-compose.yml is owned by a sed line"
  else
    bad "placeholder sets differ — owned by the sync's seds: [$(tr '\n' ' ' <<<"$owned" | sed 's/ $//')] vs in the trees: [$(tr '\n' ' ' <<<"$found" | sed 's/ $//')]"
    hint "a token with no sed line is a public string running live; a sed line with no token is a dead fill"
  fi
  # Placement: set equality is blind to WHERE a token lives — a token in a
  # file the sync's sed never rewrites survives the sync verbatim, and the
  # deployed survival grep then red-lights every update. Every
  # token-carrying file must be a sed target of stack_sync_configs.
  token_files="$(grep -rlE '__[A-Z_]+__' "$REPO_ROOT/compose/traefik/" "$REPO_ROOT/compose/searxng/" "$REPO_ROOT/compose/docker-compose.yml" 2>/dev/null || true)"
  misplaced=""
  while IFS= read -r tf; do
    [[ -n "$tf" ]] || continue
    case "$tf" in
      "$REPO_ROOT/compose/traefik/traefik.yml"|\
      "$REPO_ROOT/compose/traefik/dynamic/middlewares.yml"|\
      "$REPO_ROOT/compose/searxng/settings.yml") : ;;   # the sync's sed targets
      *) misplaced+="$tf"$'\n' ;;
    esac
  done <<<"$token_files"
  if [[ -n "$misplaced" ]]; then
    bad "placeholder token(s) in file(s) the sync's sed does not rewrite:
$(sed "s|^${REPO_ROOT}/|  |" <<<"$misplaced")"
    hint "tokens belong only in the sed targets (traefik.yml, dynamic/middlewares.yml, searxng/settings.yml) — name them descriptively in prose"
  else
    ok "every __X__ token lives in a sed-targeted file (the sync rewrites each one)"
  fi
fi

if (( ! deployed_has_searxng )); then
  if (( repo_has_searxng )); then
    warn "deployed compose lacks searxng (repo has it) — lands on the next make update (WARN only: a cross-tree FAIL would red-light the very update that introduces the feature)"
  else
    skip "searxng not in the deployed compose (feature not landed)"
  fi
else
  # Deployed-file checks — run whenever the deployed compose defines searxng,
  # running or not.
  f=/opt/panel/searxng/settings.yml
  if [[ ! -f "$f" ]]; then
    bad "deployed searxng/settings.yml missing"
    hint "make update (the sync ships compose/searxng/ + fills the secret)"
  else
    og="$(stat -c '%u:%g' "$f" 2>/dev/null || true)"   # numeric — %U:%G would print a NAME if the host has a local uid-977 user
    mo="$(stat -c '%a' "$f" 2>/dev/null || true)"
    if [[ "$og" == "977:977" && "$mo" == "600" ]]; then
      ok "deployed settings.yml 977:977/600 (the app reads it as uid 977 at import; the sync re-applies both after every tar)"
    elif [[ "$og" != "977:977" ]]; then
      bad "deployed settings.yml owner ${og:-unreadable} (want 977:977) — the next boot crashloops on EACCES (root:root 0600 is unreadable to the app)"
      hint "sudo chown 977:977 $f (make update re-applies it)"
    else
      bad "deployed settings.yml mode ${mo:-unreadable} (want 600) — the instance secret is over-exposed"
      hint "sudo chmod 600 $f (make update re-applies it)"
    fi
    if sudo grep -qE '__[A-Z_]+__' "$f"; then
      bad "placeholder(s) survived in the deployed settings.yml — the sed line was skipped; the instance would run on a literal public string"
      hint "make update (re-runs the substitution + the survival check)"
    else
      ok "no __*__ placeholder survives in the deployed settings.yml"
    fi
  fi
  searxng_env_check "deployed" /opt/panel/docker-compose.yml

  running="$(stack_running_services)"
  if ! grep -qx searxng <<<"$running"; then
    bad "searxng defined but not running (always-on service — restart: unless-stopped, not on-demand)"
    hint "sudo docker compose --project-directory /opt/panel up -d searxng (a WARN would green-light the defined-no-container state)"
  else
    cid="$(sudo docker ps --filter "label=com.docker.compose.project=$STACK_PROJECT" \
      --filter 'label=com.docker.compose.service=searxng' --format '{{.ID}}' 2>/dev/null | head -1 || true)"
    # Mount check: a dropped/renamed bind hands out an ANONYMOUS volume (it
    # carries NO inspect flag — grep the bind string) and the entrypoint
    # template-copies (the template's image_proxy: true + formats [html] —
    # agents 403, healthcheck green, compose diff clean).
    mounts="$(sudo docker inspect --format '{{range .Mounts}}{{.Type}} {{.Source}} {{.Destination}} {{.Mode}}{{"\n"}}{{end}}' "$cid" 2>/dev/null || true)"
    if grep -qx 'bind /opt/panel/searxng /etc/searxng ro' <<<"$mounts"; then
      ok "config bind intact: /opt/panel/searxng → /etc/searxng (ro)"
    else
      bad "config bind missing/renamed — an anonymous volume would carry the entrypoint template and boot healthy"
      hint "make update (re-syncs the volume line); check: sudo docker inspect --format '{{json .Mounts}}' \$(docker compose --project-directory /opt/panel ps -q searxng)"
    fi
    # Effective-secret probe — the POST-INIT searx.settings value (env
    # overrides included), compared against the deployed file INSIDE the
    # container: verdict only, the secret never leaves (the landing spike's
    # stage-0 check, at day-2 cadence).
    verdict="$(sudo docker exec -w /usr/local/searxng "$cid" /usr/local/searxng/.venv/bin/python -c 'from searx import settings
file_val = ""
for line in open("/etc/searxng/settings.yml"):
    if line.strip().startswith("secret_key:"):
        file_val = line.split(":", 1)[1].strip().strip(chr(34)).strip(chr(39))
eff = settings["server"]["secret_key"]
print("OK" if eff == file_val and eff not in ("ultrasecretkey", "__SEARXNG_SECRET__") and len(eff) >= 32 else "FAIL")' 2>/dev/null || true)"
    if [[ "$verdict" == "OK" ]]; then
      ok "effective secret == deployed file value (post-init — an env override would show up here)"
    else
      bad "effective-secret probe FAIL (override mode: the image set SEARXNG_* in its own ENV, or an env line slipped the allow-list; sed-skip mode: file and effective both bad)"
      hint "check the env allow-list + owner/mode checks above; re-run: make update"
    fi

    # ── probe matrix ── Exact status codes + body shape. `code != 401`-style
    # assertions are forbidden (403/404/502/503 would all pass one and hide
    # the drift). Never a live search: the no-q 400 and the /healthz +
    # /metrics probes all run before any engine contact — the matrix must
    # stay engine-free (twice per update, from the home IP, against engines
    # that throttle).
    if [[ -n "${LLM_API_KEY:-}" ]]; then
      sx_get "https://search.pietrasik.top/search?format=json"
      if [[ "$SX_CODE" == "401" ]]; then
        ok "unkeyed search. /search?format=json → 401 (the key gate answers)"
      else
        bad "unkeyed search. /search?format=json → ${SX_CODE} (want exactly 401)"
        hint "400 = the gate middleware fell off — WIDENED ROUTE, incident class (this probe carries no q, so SearXNG answering directly is 400 'No query', never 200): restore search-gate in search.yml; 200 = not SearXNG answering (it cannot 200 a no-q json request) — the router's service drifted; 302 = auth-chain drift; 404 = router/file-tree missing; 500 = the gate (panel-api) unreachable; 429 = the shared search-rate bucket is busy (live traffic — RUNBOOK → Web search, shared-bucket note): re-run in a few seconds"
        (( SX_INSECURE )) && hint "over an UNTRUSTED cert — staging? make promote"
      fi
      sx_get "https://search.pietrasik.top/search?format=json" -H "Authorization: Bearer $LLM_API_KEY"
      if [[ "$SX_CODE" == "400" && "$SX_BODY" == *"No query"* ]]; then
        ok "keyed /search (no q) → 400 'No query' (credential + chain + json format, zero engine queries)"
      else
        bad "keyed /search (no q) → ${SX_CODE} (want exactly 400 with JSON containing 'No query')"
        hint "401 = key mismatch (repo .env vs deployed); 403 = json missing from the deployed formats (the silent misconfiguration — re-run: make update); 500 = the gate unreachable (panel-api down); 429 = the shared search-rate bucket is busy (live traffic — RUNBOOK → Web search, shared-bucket note): re-run in a few seconds"
        (( SX_INSECURE )) && hint "over an UNTRUSTED cert — staging? make promote"
      fi
      sx_get "https://search.pietrasik.top/healthz" -H "Authorization: Bearer $LLM_API_KEY"
      if [[ "$SX_CODE" == "200" && "$SX_BODY" == "OK" ]]; then
        ok "keyed /healthz → 200 OK"
      else
        bad "keyed /healthz → ${SX_CODE} (want 200, body OK)"
        hint "liveness disambiguator: 503 = the gate answered key-unset OR no healthy searxng server; 500 = the gate unreachable"
      fi
      sx_get "https://search.pietrasik.top/metrics" -H "Authorization: Bearer $LLM_API_KEY"
      if [[ "$SX_CODE" == "404" ]]; then
        ok "keyed /metrics → 404 (open_metrics still empty — the fleet key does not open Prometheus)"
      else
        bad "keyed /metrics → ${SX_CODE} (want exactly 404 — open_metrics was SET)"
        hint "if it was set to the LLM key, the fleet key now opens Prometheus: clear open_metrics in compose/searxng/settings.yml + make update"
      fi
    else
      skip "keyed probes (no LLM_API_KEY in the repo .env — the gate answers 503 until the fleet key exists)"
    fi
    # The direct gate probe — the CONFIGURED check, independent of traefik.
    gcode="$(curl -s -o /dev/null -w '%{http_code}' --max-time 5 http://172.17.0.1:8010/gate/search 2>/dev/null || true)"
    if [[ "$gcode" == "401" ]]; then
      ok "direct gate probe → 401 (gate configured; 503 would mean LLM_API_KEY missing from the reduced env)"
    else
      bad "direct gate probe → ${gcode:-000} (want exactly 401, never 503)"
      hint "503 = LLM_API_KEY missing from /opt/panel/.panel-api.env (make api re-derives it); 404 = stale panel-api code (make api); 000 = panel-api down (systemctl status panel-api)"
    fi
    # Negative reachability: the gate must NOT answer on the panel host — an
    # unauth curl sees the Authelia redirect; gate JSON there means a router
    # edit turned /gate/search into a browser-routable key oracle.
    px_code="$(curl -s -o /dev/null -w '%{http_code}' --max-time 10 "https://panel.pietrasik.top/gate/search" 2>/dev/null || true)"
    px_insecure=0
    if [[ "$px_code" == "000" || -z "$px_code" ]]; then
      px_code="$(curl -sk -o /dev/null -w '%{http_code}' --max-time 10 "https://panel.pietrasik.top/gate/search" 2>/dev/null || true)"; px_insecure=1
    fi
    if [[ "$px_code" =~ ^30 ]]; then
      ok "panel host /gate/search → $px_code (Authelia answers, never the gate${px_insecure:+ — over an UNTRUSTED cert, staging? make promote})"
    elif [[ "$px_code" == "401" || "$px_code" == "503" ]]; then
      bad "panel host /gate/search → $px_code — the GATE is answering on the panel host (route drifted to panel-api)"
      hint "root-level placement is one panel.yml edit from becoming a key oracle — audit compose/traefik/dynamic/panel.yml"
    else
      bad "panel host /gate/search → ${px_code:-000} (want 30x — the Authelia redirect for an unauth curl)"
      hint "200 = an authed session or the auth-chain fell off; 000 = unreachable (DNS checks above)"
    fi
  fi
fi

# ── panel-api ────────────────────────────────────────────────────────────────
section "panel-api (host service)"
if systemctl is-active --quiet panel-api 2>/dev/null; then
  ok "systemd: panel-api active"
else
  bad "systemd: panel-api inactive"; hint "sudo journalctl -u panel-api -n 50 (RUNBOOK Phase 4)"
fi
# The reduced env file: must hold the token and ONLY the keys its service
# reads (whitelist, shared with the derivation — envload.sh). A regression
# here = the full secret set sitting in a panel-uid /proc environ.
if [[ -f /opt/panel/.panel-api.env ]]; then
  env_mode="$(stat -c %a /opt/panel/.panel-api.env 2>/dev/null || true)"
  if [[ "$env_mode" == 600 ]]; then ok ".panel-api.env mode 600"; else
    warn ".panel-api.env mode ${env_mode:-unreadable} (want 600)"; hint "make api re-derives it root-owned"
  fi
  if sudo grep -qE '^[[:space:]]*PANEL_TOKEN[[:space:]]*=' /opt/panel/.panel-api.env; then
    ok ".panel-api.env holds PANEL_TOKEN"
  else
    bad ".panel-api.env missing PANEL_TOKEN"; hint "make api (re-derives from /opt/panel/.env)"
  fi
  # PANEL_DEV=1 disables the API's own auth checks (local development only).
  # It is a legal member of the allowed set, so the whitelist check below
  # would pass a production deployment with auth off — catch it here. The
  # value must be exactly 1 (optionally quoted), so the pattern is anchored.
  if sudo grep -qE "^[[:space:]]*PANEL_DEV[[:space:]]*=[[:space:]]*[\"']?1[\"']?[[:space:]]*$" /opt/panel/.panel-api.env; then
    bad "panel-api runs with PANEL_DEV=1 — API auth checks disabled"; hint "remove PANEL_DEV from /opt/panel/.env (and the repo .env — local dev only), then re-run: make api"
  else
    ok "PANEL_DEV not enabled in .panel-api.env"
  fi
  api_allow="${panel_api_env_keys[*]}"; api_allow="${api_allow// /|}"
  if sudo grep -qEv "^[[:space:]]*(${api_allow})[[:space:]]*=" /opt/panel/.panel-api.env; then
    bad ".panel-api.env holds a key outside its allowed set (${panel_api_env_keys[*]})"
    hint "make api (re-derives it from /opt/panel/.env — never hand-edit)"
  else
    ok ".panel-api.env holds only its allowed keys"
  fi
else
  bad "/opt/panel/.panel-api.env missing"; hint "make api (derives it from /opt/panel/.env)"
fi
health="$(curl -s --max-time 5 http://172.17.0.1:8010/api/health 2>/dev/null || true)"
if grep -q '"ok":true' <<<"$health"; then
  ok "GET /api/health → ok (open liveness endpoint)"
else
  bad "GET /api/health failed"; hint "systemctl status panel-api"
fi
# GPU pool state (the ledger is intent — panel-owned 0600; the override is
# its compose projection — 0644, read by docker compose as root). Both are
# seeded by make deploy / make api and re-seeded by panel-api at startup.
if [[ -f /opt/panel-api/gpu-pool.json ]]; then
  m="$(stat -c %a /opt/panel-api/gpu-pool.json 2>/dev/null || true)"
  if [[ "$m" == 600 ]]; then ok "gpu-pool.json (GPU ledger) mode 600"; else
    warn "gpu-pool.json mode ${m:-unreadable} (want 600)"; hint "sudo chown panel:panel && sudo chmod 600 /opt/panel-api/gpu-pool.json"
  fi
else
  warn "gpu-pool.json missing — panel-api seeds it at startup"; hint "systemctl restart panel-api (or make api)"
fi
if [[ -f /opt/panel-api/gpu-pool-override.yml ]]; then
  om="$(stat -c '%U:%G %a' /opt/panel-api/gpu-pool-override.yml 2>/dev/null || true)"
  if [[ "$om" == "panel:panel 644" ]]; then
    ok "gpu-pool-override.yml present, panel:panel 644 (GPU pool compose projection)"
  else
    warn "gpu-pool-override.yml is ${om:-unreadable} (want panel:panel 644 — panel-api re-renders it)"
    hint "sudo chown panel:panel /opt/panel-api/gpu-pool-override.yml && sudo chmod 644 /opt/panel-api/gpu-pool-override.yml — or re-run: make api"
  fi
else
  bad "gpu-pool-override.yml missing — compose renders (make update) will fail"; hint "make api (re-creates it)"
fi
if systemctl is-enabled --quiet gpu-autostart 2>/dev/null; then
  ok "gpu-autostart.service enabled (fleet boot autostart)"
  # enabled says nothing about this boot. A partial boot (a probe or a
  # gpu-apply failure) exits 1 and leaves the oneshot failed — it never
  # blocks boot, and unit runtime state doesn't survive a reboot, so a
  # failed state here is always this boot's. Every instance skipped (no free
  # cards) exits 0 — a legitimate no-op; the journal is the record. A
  # never-run unit also reads Result=success (the default), so a clean run
  # is credited only on an exit timestamp from this boot.
  ga_state="$(systemctl show -p ActiveState --value gpu-autostart 2>/dev/null)"
  if [[ $ga_state == failed ]]; then
    ga_status="$(systemctl show -p ExecMainStatus --value gpu-autostart 2>/dev/null)"
    warn "gpu-autostart failed this boot (status ${ga_status:-?}) — the boot fleet may be partial"
    hint "journalctl -b -u gpu-autostart (per-instance reasons); the GPU view shows what's up — a partial fleet doesn't block boot"
  else
    ga_result="$(systemctl show -p Result --value gpu-autostart 2>/dev/null)"
    ga_ts="$(systemctl show -p ExecMainExitTimestamp --value gpu-autostart 2>/dev/null)"
    ga_epoch=""
    [[ -n $ga_ts ]] && ga_epoch="$(date -d "$ga_ts" +%s 2>/dev/null || true)"
    ga_this_boot=no
    [[ -n $ga_epoch ]] && (( ga_epoch >= $(date +%s) - $(awk '{print int($1)}' /proc/uptime) )) && ga_this_boot=yes
    if [[ $ga_result == success && $ga_this_boot == yes ]]; then
      ok "gpu-autostart ran this boot: success"
    else
      skip "gpu-autostart hasn't completed a run this boot yet (state: ${ga_state:-?}) — check again once boot settles"
    fi
  fi
else
  warn "gpu-autostart.service not enabled — the fleet won't auto-start on boot"; hint "make api (installs + enables it)"
fi
# Gen section state (job queue + settings + the probed capabilities: the same
# 0600-panel-owned pattern as the GPU ledger; missing files are legal —
# panel-api reads defaults and creates them on first write).
for f in gen-jobs.json gen-settings.json gen-capabilities.json; do
  if [[ -f "/opt/panel-api/$f" ]]; then
    m="$(stat -c %a "/opt/panel-api/$f" 2>/dev/null || true)"
    if [[ "$m" == 600 ]]; then ok "$f (gen state) mode 600"
    else warn "$f mode ${m:-unreadable} (want 600)"; hint "sudo chown panel:panel && sudo chmod 600 /opt/panel-api/$f"; fi
  else
    skip "$f absent (panel-api creates it on first write — defaults until then)"
  fi
done
# Gen artifacts: the rw dir panel-api writes into, ro-served by panel-web at
# /gen. Ownership panel (the writer) — docker auto-creates a missing bind
# source as root:root, which would silently break every job's artifact write.
if [[ ! -d /models ]]; then
  skip "gen artifacts (/models/gen-output — /models absent: GPU fleet phase pending)"
elif [[ ! -d /models/gen-output ]]; then
  bad "/models/gen-output missing"; hint "make api (creates it panel-owned 755) — until then docker auto-creates it root-owned on the next panel-web start"
else
  go_owner="$(stat -c %U /models/gen-output 2>/dev/null || true)"
  go_mode="$(stat -c %a /models/gen-output 2>/dev/null || true)"
  if [[ "$go_owner" == panel ]]; then
    ok "/models/gen-output panel-owned (mode $go_mode)"
  else
    bad "/models/gen-output owned by ${go_owner:-?} (panel-api can't write artifacts)"; hint "sudo chown panel:panel /models/gen-output && sudo chmod 755 (make api does both)"
  fi
fi
# The gen slots: gpu.private instances whose radiance config actually hosts an
# image/video model (that IS the slot — panel-api discovers slots from the
# configs, so a private instance without gen models is a dead slot). Read from
# the deployed copy (the running truth); skipped before the GPU fleet phase.
if [[ -f /opt/panel/docker-compose.yml ]]; then
  # last-seen gpu-* service line + a LABEL-line gpu.private=true inside its
  # block (anchored: the header comment mentions the flag in prose)
  gen_svcs="$(awk '/^  gpu-[a-z0-9][a-z0-9-]*:$/{svc=$0} $0 ~ /^[[:space:]]*- gpu\.private=true([[:space:]]|$)/{gsub(/^  |:$/, "", svc); print svc}' /opt/panel/docker-compose.yml)" || true
  if [[ -z $gen_svcs ]]; then
    skip "gen slots (none deployed yet — GPU fleet phase)"
  else
    while IFS= read -r gs; do
      # The config the block mounts (the service→config mapping — a seat's
      # config may serve several instances), not a service-name file.
      block="$(awk -v start="  ${gs}:" 'index($0, start) == 1 {f=1; next} f && /^  [a-z0-9]/ {f=0} f' /opt/panel/docker-compose.yml)"
      rel="$(printf '%s\n' "$block" | grep -oE '\./gpu-configs/[a-z0-9._-]+\.yaml' | head -n1)"
      if [[ -z $rel ]]; then
        bad "gen slot $gs: its compose block mounts no radiance config — panel-api would never see it"; continue
      fi
      cfg="/opt/panel/$rel"
      if [[ ! -f $cfg ]]; then
        bad "gen slot $gs: mounted config ${cfg##*/} missing"; continue
      fi
      # Anchored to the active line: a COMMENTED-OUT gen model must not pass
      # (the engine's parser strips comments — such a config is not a slot,
      # and a doctor pass here would hide that drift).
      if grep -qE '^[[:space:]]*model:[[:space:]]+/models/(image|video)/' "$cfg"; then
        ok "gen slot $gs hosts image/video models"
      else
        bad "gen slot $gs is gpu.private but its config hosts no image/video model — panel-api would never see it"; hint "a slot needs ≥1 model under /models/image/ or /models/video/ (see compose/gpu-configs/ in the repo)"
      fi
    done <<<"$gen_svcs"
  fi
fi
code="$(curl -s -o /dev/null -w '%{http_code}' --max-time 5 http://172.17.0.1:8010/api/metrics 2>/dev/null)"
if [[ "$code" == 401 ]]; then
  ok "GET /api/metrics unauthenticated → 401 (auth enforced)"
else
  bad "GET /api/metrics unauthenticated → ${code:-000} (expected 401)"
fi
code="$(curl -s -o /dev/null -w '%{http_code}' --max-time 5 http://172.17.0.1:8010/v1/models 2>/dev/null)"
if [[ "$code" == 401 ]]; then
  ok "GET /v1/models unauthenticated → 401 (LLM router key enforced)"
else
  bad "GET /v1/models unauthenticated → ${code:-000} (expected 401)"
fi
# Machine surface: the fleet-key-gated /machine/gen on the SAME bind —
# the servitor's door (edge segment only; the route tripwire above keeps it
# off the public side). 401 = the key is set and the gate held; 503 = the
# fleet key is unset (the fleet never stood up) — the gate still refuses.
code="$(curl -s -o /dev/null -w '%{http_code}' --max-time 5 http://172.17.0.1:8010/machine/gen 2>/dev/null)"
if [[ "$code" == 401 || "$code" == 503 ]]; then
  ok "GET /machine/gen unauthenticated → $code (machine key enforced)"
else
  bad "GET /machine/gen unauthenticated → ${code:-000} (expected 401 or 503)"
fi
# Positive: the fleet key from the reduced env (root 0600 — doctor sudo's,
# like the other env-file checks) must OPEN the door. Read-only: the overview
# costs no slot, and it proves the reduced-env wiring end-to-end.
mkey="$(sudo grep -E '^[[:space:]]*LLM_API_KEY[[:space:]]*=' /opt/panel/.panel-api.env 2>/dev/null | head -1 | sed -E 's/^[[:space:]]*LLM_API_KEY[[:space:]]*=[[:space:]]*//' || true)"
# .env values may be quoted (envload.sh allows it; systemd strips the
# quotes) — drop a matching pair so the probe sees what the process sees.
case $mkey in
  \"*\") mkey=${mkey#\"}; mkey=${mkey%\"} ;;
  \'*\') mkey=${mkey#\'}; mkey=${mkey%\'} ;;
esac
if [[ -n $mkey ]]; then
  code="$(curl -s -o /dev/null -w '%{http_code}' --max-time 5 -H "Authorization: Bearer $mkey" http://172.17.0.1:8010/machine/gen 2>/dev/null)"
  if [[ "$code" == 200 ]]; then
    ok "GET /machine/gen with the fleet key → 200 (machine door open)"
  else
    bad "GET /machine/gen with the fleet key → ${code:-000} (expected 200)"
    hint "key mismatch between .panel-api.env and the RUNNING panel-api? sudo systemctl restart panel-api — or make api (re-derives the env)"
  fi
else
  skip "machine door positive probe (no LLM_API_KEY in .panel-api.env — fleet not stood up)"
fi
# The REAL data path: edge container → host API. The host curls above pass
# even when traefik's route 502s (wrong bind IP or missing UFW rule).
panel_web_id="$(sudo docker ps --filter "label=com.docker.compose.project=$STACK_PROJECT" \
  --filter 'label=com.docker.compose.service=panel-web' --format '{{.ID}}' 2>/dev/null | head -1 || true)"
if [[ -d /opt/panel && -n "$panel_web_id" ]]; then
  # Probe with busybox-wget-compatible options ONLY: panel-web is
  # nginx:stable-alpine, whose wget has no --timeout (GNU-only). Passing it
  # makes the probe abort at argument parsing (usage on stderr, no request
  # ever made, stdout empty) — a permanent false FAIL with the network
  # perfectly healthy. Busybox wget also has no connect timeout (wget's -T
  # only caps reads), so a genuinely DROPped port would hang the doctor
  # forever: cap the whole probe with the timeout applet. 2>&1 so a real
  # failure (refused/no route) surfaces in the hint instead of masquerading
  # as an empty response. No -T on exec: redundant without -t, and removed
  # in Docker 29.
  edge_health="$(sudo docker exec "$panel_web_id" \
    timeout 5 wget -q -O - http://172.17.0.1:8010/api/health 2>&1 || true)"
  if grep -q '"ok":true' <<<"$edge_health"; then
    ok "edge container → 172.17.0.1:8010 reachable (real API path)"
  else
    bad "edge container cannot reach 172.17.0.1:8010 — panel /api/* will 502"
    probe_err="$(head -1 <<<"$edge_health")"
    hint "${probe_err:+$probe_err | }compare the 8010 rule's From with the live subnet: sudo docker network inspect edge -f '{{(index .IPAM.Config 0).Subnet}}' (stale scope → RUNBOOK → UFW); bind: ss -tln | grep 8010"
  fi
else
  skip "edge → API path (panel-web not running)"
fi

# ── secret file modes ────────────────────────────────────────────────────────
# tar restores the repo's 0644 on every sync, so the deploy re-tightens the
# credential files — verify that actually happened (and catch manual edits).
section "secret file modes"
if [[ -d /opt/panel ]]; then
  for f in /opt/panel/.env /opt/panel/traefik/dynamic/middlewares.yml /opt/panel/authelia/users_database.yml; do
    if [[ -f "$f" ]]; then
      m="$(stat -c %a "$f" 2>/dev/null || true)"
      if [[ "$m" == 600 ]]; then ok "$f mode 600"
      else warn "$f mode ${m:-unreadable} (want 600)"; hint "sudo chmod 600 $f (make deploy/update re-tightens it)"
      fi
    else
      bad "$f missing"; hint "make deploy"
    fi
  done
  if [[ -f /opt/panel/authelia/db.sqlite3 ]]; then
    m="$(stat -c %a /opt/panel/authelia/db.sqlite3 2>/dev/null || true)"
    if [[ "$m" == 600 ]]; then ok "authelia db.sqlite3 mode 600 (TOTP seeds)"
    else warn "authelia db.sqlite3 mode ${m:-unreadable} (want 600 — TOTP seeds)"; hint "sudo chmod 600 /opt/panel/authelia/db.sqlite3"
    fi
  else
    warn "authelia db.sqlite3 missing (authelia hasn't booted yet?)"
  fi
else
  skip "secret file modes (no /opt/panel)"
fi

# ── panel-do ─────────────────────────────────────────────────────────────────
section "panel-do (privileged dispatcher)"
if [[ -x /usr/local/libexec/panel-do ]]; then
  if sudo -u panel sudo -n /usr/local/libexec/panel-do --list 2>/dev/null | python3 -m json.tool >/dev/null 2>&1; then
    ok "--list emits valid registry JSON (sudoers path works)"
  else
    bad "panel-do --list failed"; hint "make panel-do; check /etc/sudoers.d/panel"
  fi
  # The LLM fallback router resolves instance names via edge-ips. A stale
  # binary (pre-edge-ips) makes llm.pietrasik.top report every instance
  # "not on the edge network" — a 503 the route check above still calls
  # healthy — so the action's presence must be checked explicitly.
  if sudo -u panel sudo -n /usr/local/libexec/panel-do --list 2>/dev/null | grep -q '"name":"edge-ips"'; then
    ok "edge-ips action present (LLM router name→IP map)"
  else
    bad "panel-do registry missing edge-ips — llm.pietrasik.top will report every instance down"
    hint "binary is stale — make panel-do (rebuilds + reinstalls it)"
  fi
  # The GPU view (panel tab "GPUs") rides on gpu-fleet/gpu-live/gpu-apply/
  # gpu-stop; a stale binary makes the view error instead of erroring
  # silently, so presence is a hard check like the others above.
  if sudo -u panel sudo -n /usr/local/libexec/panel-do --list 2>/dev/null | grep -q '"name":"gpu-apply"'; then
    ok "gpu-apply action present (GPU pool: (re)create an instance on its card set)"
  else
    bad "panel-do registry missing gpu-apply — the GPU view cannot assign cards"
    hint "binary is stale — make panel-do (rebuilds + reinstalls it)"
  fi
  # The Services view's "defined, no container" → create+start button rides on
  # start-service/list-services; a stale binary makes that section silently
  # vanish (and /api/stack-services 500), so check presence explicitly too.
  if sudo -u panel sudo -n /usr/local/libexec/panel-do --list 2>/dev/null | grep -q '"name":"start-service"'; then
    ok "start-service action present (Services view create+start)"
  else
    bad "panel-do registry missing start-service — the panel can't bring up container-less services"
    hint "binary is stale — make panel-do (rebuilds + reinstalls it)"
  fi
else
  skip "not installed"; hint "make panel-do (RUNBOOK Phase 3)"
fi

# ── servitor (agent VM) ──────────────────────────────────────────────────────
# The servitor VM is a separate project this server hosts on the edge segment
# (RUNBOOK → "Servitor (agent VM)"): a libvirt domain on the edge bridge, one
# file-provider route to its ingress IP, four panel-do actions. Tri-state like
# searxng: the repo-side doctor is the precondition of the update that adds
# the route, so feature-absent = SKIP, never FAIL. Defined-but-broken splits
# by what the operator can legitimately do:
#   - VM stopped            → WARN (planned downtime is a first-class state;
#                             the route 502s until it is up again)
#   - no libvirt / no domain → FAIL (the deploy is incomplete, nothing works)
#   - stale panel-do binary  → FAIL (the panel's servitor buttons are dead)
#   - no egress rule         → FAIL (one ufw line; without it the VM has no
#                             public DNS and its search/model calls die)
section "servitor (agent VM)"
servitor_defined=0
grep -rqs "servitor\.pietrasik\.top" "$REPO_ROOT/compose/traefik/dynamic/" 2>/dev/null && servitor_defined=1
grep -rqs "servitor\.pietrasik\.top" /opt/panel/traefik/dynamic/ 2>/dev/null && servitor_defined=1
if (( ! servitor_defined )); then
  skip "no servitor route in the repo or deployed tree (not installed)"
else
  if ! command -v virsh >/dev/null 2>&1; then
    bad "servitor route defined but libvirt (virsh) is not installed"
    hint "RUNBOOK → Servitor (host packages) — the VM cannot exist without it"
  else
    # Capture stderr too: "no domain" and "libvirtd down" both print
    # NOTHING to stdout, and the operator needs to know which it is
    # (define the domain vs. start the daemon) — a merged "no domain"
    # message for a stopped libvirtd sends them editing the wrong thing.
    state="$(sudo virsh domstate servitor 2>&1 || true)"
    case "$state" in
      running) ok "VM running" ;;
      "shut off"|paused|blocked|noshutdown|pmsuspended|crashed)
        warn "VM not running ($state) — servitor.pietrasik.top will 502 until it is up"
        hint "planned downtime is fine; otherwise: sudo virsh start servitor (RUNBOOK → Servitor)" ;;
      *not\ found*|"")
        # virsh's no-domain error, or no state and no recognized error:
        # treat as not defined (the remediation is the same). A
        # ${state:-missing} here would make this branch unreachable and
        # downgrade the missing domain to a warn.
        bad "no 'servitor' domain defined"
        hint "RUNBOOK → Servitor (state disk + virsh define + virsh start)" ;;
      *)
        # Any other output is a virsh/daemon error, not a VM state.
        if grep -qiE 'connect|hypervisor' <<<"$state"; then
          bad "cannot reach libvirtd — could not query the 'servitor' domain"
          hint "sudo systemctl status libvirtd (RUNBOOK → Servitor, host packages)"
        else
          warn "could not read the VM state (virsh said: ${state//$'\n'/; })"
        fi
        ;;
    esac
    if [[ "$state" == "running" ]]; then
      # The route end-to-end, the way the operator's browser will see it:
      # unauthenticated → Authelia redirect (30x) or 200 = healthy. The
      # upstream is a raw VM IP — nothing else in the route set is — so a
      # dead endpoint means VM/app down or route IP drift, not a container
      # issue. WARN, not FAIL: a deliberately powered-down VM is a first-
      # class state, and red-lighting every make update while it is off
      # would punish the operator for the panel's own reboot button.
      serv_code="$(curl -sk -o /dev/null -w '%{http_code}' --max-time 10 https://servitor.pietrasik.top 2>/dev/null || true)"
      if [[ "$serv_code" =~ ^30 || "$serv_code" == 200 ]]; then
        ok "servitor.pietrasik.top → $serv_code (route + VM + app answering; 30x = the Authelia gate)"
      else
        warn "servitor.pietrasik.top → ${serv_code:-000} (want 30x/200)"
        hint "panel servitor-status (vm + healthz), sudo virsh console servitor, and the route's upstream IP vs the VM's actual IP (RUNBOOK → Servitor)"
      fi
    fi
    # Egress (host-side, independent of VM state): the VM is NOT a docker
    # container — docker's FORWARD rules never see its traffic, so the
    # host's ufw FORWARD policy (default deny routed) applies and the
    # explicit route rule is the whole story (the laptop lesson: the NAT
    # masquerade alone is not enough).
    # Scoped to the VM's exact /32 (the bridge's only non-docker resident);
    # the IP is parsed from the route file — the record of which address the
    # edge serves; deployed tree first, repo fallback.
    serv_route_ip="$(grep -hoE 'url: "http://(([0-9]{1,3}\.){3}[0-9]{1,3}):[0-9]+"' \
        /opt/panel/traefik/dynamic/servitor.yml \
        "$REPO_ROOT/compose/traefik/dynamic/servitor.yml" 2>/dev/null \
        | head -n1 | grep -oE '([0-9]{1,3}\.){3}[0-9]{1,3}' || true)"
    if [[ -z "$serv_route_ip" ]]; then
      warn "could not parse the servitor route's upstream IP — could not verify the guest egress rule"
    else
      serv_ufw_status="$(sudo ufw status 2>/dev/null || true)"
      if ! grep -q "Status: active" <<<"$serv_ufw_status"; then
        # The firewall section below fails separately when ufw is not
        # active — there is simply nothing to verify here.
        warn "ufw not active — could not verify the guest egress rule"
      else
        # No `ufw status route` — status takes only verbose|numbered and
        # rejects anything else (non-zero exit, no rule output). Route
        # rules render as the ALLOW FWD lines of plain `ufw status`, and
        # we grep only those: the edge subnet legitimately appears in the
        # panel-api ingress rule (allow from <subnet> to 172.17.0.1 port
        # 8010), so a whole-output grep would false-positive on it. ufw
        # renders a /32 source as the bare IP — anchor on field boundaries.
        route_rules="$(grep -F 'ALLOW FWD' <<<"$serv_ufw_status" || true)"
        if grep -qE "(^|[[:space:]])${serv_route_ip}([[:space:]]|$)" <<<"$route_rules"; then
          ok "guest egress rule present (ufw route allow from ${serv_route_ip}/32)"
        else
          bad "no ufw route rule for the servitor VM (${serv_route_ip}/32) — the VM's public egress (DNS, search, npm) is dropped"
          hint "sudo ufw route allow from ${serv_route_ip}/32 comment 'servitor VM egress' (RUNBOOK → Servitor)"
        fi
      fi
    fi
  fi
  # A stale panel-do binary makes the panel's servitor buttons 500 — the same
  # hard presence check as edge-ips / gpu-apply / start-service above.
  if sudo -u panel sudo -n /usr/local/libexec/panel-do --list 2>/dev/null | grep -q '"name":"servitor-status"'; then
    ok "servitor-* actions present in the panel-do registry"
  else
    bad "panel-do registry missing servitor-status — the panel's servitor actions are dead"
    hint "binary is stale — make panel-do (rebuilds + reinstalls it)"
  fi
  # Edge credential drift (invariant 3 in the servitor repo): the middleware's
  # value (this repo's .env, sedded into the deployed middlewares.yml) and the
  # guest's (the servitor checkout's .env, synced into the guest env file by
  # its key slice) must agree — a drift 403s EVERY servitor request with no
  # other symptom, so it gets a hard check here. Values are compared in shell
  # variables and never printed (either side may be the secret store's only
  # readable record). Compare what the two CONSUMERS actually receive: trim +
  # strip one pair of matching surrounding quotes (envload.sh, the servitor's
  # `source`, and systemd's EnvironmentFile all agree on that) — a value
  # quoted in one file and bare in the other is the SAME key, not drift.
  # Absent checkout = SKIP (the route pre-dates the install; INSTALL.md §3
  # owns the pairing).
  if [[ -d /opt/servitor-repo && -f /opt/servitor-repo/.env ]]; then
    serv_pk_a="$(sudo grep -m1 -E '^[[:space:]]*SERVITOR_EDGE_KEY[[:space:]]*=' "$REPO_ROOT/.env" 2>/dev/null | cut -d= -f2- || true)"
    serv_pk_b="$(sudo grep -m1 -E '^[[:space:]]*SERVITOR_EDGE_KEY[[:space:]]*=' /opt/servitor-repo/.env 2>/dev/null | cut -d= -f2- || true)"
    # The consumer-equivalent of the value (never echoes — the value may be
    # the secret store's only readable record): ltrim/rtrim, then one pair of
    # matching surrounding quotes, exactly as envload.sh / `source` / systemd
    # parse it. A lone quote or an unterminated one is left alone (drifts
    # against the bare value, as it would at deploy time).
    serv_pk_norm() {
      local v="$1"
      v="${v#"${v%%[![:space:]]*}"}"
      v="${v%"${v##*[![:space:]]}"}"
      case "$v" in
        '"'*'"') v="${v:1:${#v}-2}" ;;
        "'"*"'") v="${v:1:${#v}-2}" ;;
      esac
      printf '%s' "$v"
    }
    serv_pk_a="$(serv_pk_norm "$serv_pk_a")"
    serv_pk_b="$(serv_pk_norm "$serv_pk_b")"
    if [[ -z "$serv_pk_a" || -z "$serv_pk_b" ]]; then
      bad "SERVITOR_EDGE_KEY missing from one of the two .env files (portcullis / the servitor checkout) — the route and the VM disagree, every request 403s"
      hint "generate ONE value (openssl rand -hex 32) and set it in BOTH: this repo's .env and /opt/servitor-repo/.env, then make update + panel servitor-sync"
    elif [[ "$serv_pk_a" != "$serv_pk_b" ]]; then
      bad "SERVITOR_EDGE_KEY drift: the portcullis .env and /opt/servitor-repo/.env disagree — every servitor request 403s"
      hint "make the two files hold the SAME value, then make update (the middleware) + panel servitor-sync (the guest key slice)"
    else
      ok "SERVITOR_EDGE_KEY agrees between the portcullis .env and the servitor checkout"
    fi
  fi
fi

# ── armarium (translation agent VM) ──────────────────────────────────────────
# Armarium is a separate project (its own repo, checked out at
# /opt/armarium-repo, three compose services on the `edge` network plus a
# libvirt scraper VM): one file-provider route to the armarium-ui service.
# Gated on the route like servitor: absent = SKIP. `bad` is reserved for
# what this section can check itself (the panel's files: the edge key and
# the panel-do registry); Armarium's own doctor is printed but never `bad`
# — it fails for reasons that have nothing to do with this panel's config
# (VM off, dispatch route not applied, guest not rebuilt after a key
# rotation), and a `bad` here rolls the fleet back on every update.
# armarium_key_norm / check_armarium_edge_key live HERE, not in common.sh:
# this file sources only envload.sh, so a helper in common.sh would be
# "command not found" and 127 would fall through to `bad`.
armarium_key_norm() {
  local v="$1"
  v="${v#"${v%%[![:space:]]*}"}"; v="${v%"${v##*[![:space:]]}"}"
  # Strip one pair of matching surrounding quotes (a lone/unterminated one
  # is left alone — it drifts against the bare value, as it would at deploy).
  if (( ${#v} >= 2 )) && { [[ "${v:0:1}" == '"' && "${v: -1}" == '"' ]] \
      || [[ "${v:0:1}" == "'" && "${v: -1}" == "'" ]]; }; then
    v="${v:1:${#v}-2}"
  fi
  printf '%s' "$v"
}
# 0 agree, 1 unusable/empty/placeholder, 2 mismatch — the caller decides how loud.
check_armarium_edge_key() {
  local a b
  # Read both files with `sudo grep`: they are root-owned 0600 and this runs
  # as the operator, so a plain read comes back empty and reports "not
  # filled in" about a key that is sitting there. Trim, then strip one pair
  # of matching quotes, so a value quoted on one side and bare on the other
  # is the SAME key. Neither branch ever prints a value. Never `source`:
  # the secret is allowed to contain $(...).
  a="$(sudo grep -m1 -E '^[[:space:]]*ARMARIUM_EDGE_KEY[[:space:]]*=' "$REPO_ROOT/.env" 2>/dev/null | cut -d= -f2- || true)"
  b="$(sudo grep -m1 -E '^[[:space:]]*ARMARIUM_EDGE_KEY[[:space:]]*=' /opt/armarium-repo/.env 2>/dev/null | cut -d= -f2- || true)"
  a="$(armarium_key_norm "$a")"; b="$(armarium_key_norm "$b")"
  [ -n "$a" ] || { echo "armarium: ARMARIUM_EDGE_KEY is not filled in $REPO_ROOT/.env"; return 1; }
  # A placeholder is 1 and not 2: "the panel has not been given Armarium's
  # key yet" is routed-but-not-installed, which is a warn, not drift.
  [ "$a" = 'REPLACE_ME' ] && { echo "armarium: $REPO_ROOT/.env still holds the REPLACE_ME placeholder — copy the value out of /opt/armarium-repo/.env"; return 1; }
  [ -n "$b" ] || { echo "armarium: no ARMARIUM_EDGE_KEY in /opt/armarium-repo/.env"; return 1; }
  [ "$a" != "$b" ] || return 0
  echo "armarium: the panel's ARMARIUM_EDGE_KEY and /opt/armarium-repo/.env disagree — every request 403s"
  return 2
}
# 0 ok, 1 not a managed script. Local mirror of common.sh's managed_script_check
# (and panel-do's checkManagedScript): this file sources only envload.sh, so
# the common.sh helper would be "command not found" here. The doctor below
# root-execs deploy/doctor.sh, so it gets the same anti-swap standard as
# every other root exec of a checkout script: regular executable file with a
# bash shebang, and the file, its directory, and every ancestor up to /
# neither group/other-writable nor owned by the panel user.
check_armarium_managed_script() { # <script>
  local script="$1" d mode uid first panel_uid
  panel_uid="$(id -u panel 2>/dev/null || true)" # absent user → owner checks skipped (Go: same)
  d="$(dirname -- "$script")"
  while :; do
    mode="$(stat -c '%a' -- "$d" 2>/dev/null || true)"
    if [[ -z "$mode" || ! -d "$d" ]]; then
      echo "managed-script: $d: cannot stat (missing, not a directory, or unreadable) — the checkout chain must be verifiable" >&2
      return 1
    fi
    if (( (8#$mode) & 8#022 )); then
      echo "managed-script: $d is group/other-writable (mode $mode) — the checkout must live somewhere only you (and root) can write" >&2
      return 1
    fi
    uid="$(stat -c '%u' -- "$d" 2>/dev/null || true)"
    if [[ -n "$panel_uid" && "$uid" == "$panel_uid" ]]; then
      echo "managed-script: $d is owned by the panel user" >&2
      return 1
    fi
    [[ "$d" == "/" ]] && break
    d="$(dirname -- "$d")"
  done
  if [[ -d "$script" ]]; then
    echo "managed-script: $script is a directory" >&2
    return 1
  elif [[ ! -f "$script" ]]; then
    echo "managed-script: $script is missing (or not a regular file)" >&2
    return 1
  fi
  mode="$(stat -c '%a' -- "$script" 2>/dev/null || true)"
  if [[ -z "$mode" ]]; then
    echo "managed-script: $script: cannot stat" >&2
    return 1
  fi
  if (( (8#$mode & 8#0111) == 0 )); then
    echo "managed-script: $script is not executable (mode $mode) — re-pull the repo (the exec bit is committed)" >&2
    return 1
  fi
  if (( (8#$mode) & 8#022 )); then
    echo "managed-script: $script is group/other-writable (mode $mode)" >&2
    return 1
  fi
  uid="$(stat -c '%u' -- "$script" 2>/dev/null || true)"
  if [[ -n "$panel_uid" && "$uid" == "$panel_uid" ]]; then
    echo "managed-script: $script is owned by the panel user" >&2
    return 1
  fi
  IFS= read -r first < "$script" || true
  first="${first%$'\r'}"
  if [[ "${first:-}" != "#!/usr/bin/env bash" ]]; then
    echo "managed-script: $script has no bash shebang (first line '${first:-}') — not a managed bash script" >&2
    return 1
  fi
  return 0
}
section "armarium (translation agent VM)"
armarium_route="$(grep -l 'armarium\.pietrasik\.top' \
    "$REPO_ROOT"/compose/traefik/dynamic/*.yml /opt/panel/traefik/dynamic/*.yml 2>/dev/null | sed -n '1p' || true)"
if [ -z "$armarium_route" ]; then
  skip "no armarium route in this stack (not installed here)"
else
  # Panel-owned facts first: allowed to be bad, because the fix lives in
  # this repo's files. One call yields both the sentence and the verdict
  # (do not call it twice, and do not pipe it into `head` — under
  # `pipefail` the writer dies of SIGPIPE and the substitution comes back
  # empty).
  armarium_key_msg="$(check_armarium_edge_key 2>&1)"
  armarium_key_rc=$?
  case "$armarium_key_rc" in
    0) ok "ARMARIUM_EDGE_KEY agrees between the panel and /opt/armarium-repo" ;;
    1) warn "armarium edge key unusable — $armarium_key_msg"
       hint "copy the value from /opt/armarium-repo/.env into this checkout's own .env (sudo grep '^ARMARIUM_EDGE_KEY=' /opt/armarium-repo/.env); it is Armarium's key — never generate one here" ;;
    *) bad "ARMARIUM_EDGE_KEY drift between the panel and the app — every armarium request 403s"
       hint "make the two .env files hold the SAME value, then make update" ;;
  esac
  # A panel-do binary older than the merge makes the panel's armarium
  # buttons 500 forever, and the only way to see that from the host is to
  # ask the binary. Capture the list once and test the string: do not write
  # `… --list | grep -q …`, because `grep -q` exits at the match, the
  # writer is still writing, and `pipefail` makes that 141 — so a registry
  # that HAS the action reads as NO MATCH, and here a `bad` rolls the fleet
  # back.
  armarium_panel_do="$(sudo -u panel sudo -n /usr/local/libexec/panel-do --list 2>/dev/null || true)"
  if [[ "$armarium_panel_do" == *'"name":"armarium-status"'* ]]; then
    ok "armarium-* actions present in the panel-do registry"
  else
    bad "panel-do registry missing armarium-status — the panel's armarium actions are dead"
    hint "make panel-do (the installed /usr/local/libexec/panel-do predates the armarium entries)"
  fi
  # Armarium's own facts: printed, never bad. `--host` because this runs on
  # the server with sudo: without the host half the containers, the libvirt
  # domain, the guest's rules, the published bindings and the state-
  # directory ownership are never asked.
  if [ ! -x /opt/armarium-repo/deploy/doctor.sh ]; then
    warn "armarium is routed here but /opt/armarium-repo/deploy/doctor.sh is not installed (run deploy/setup.sh)"
  elif ! check_armarium_managed_script /opt/armarium-repo/deploy/doctor.sh; then
    # Never root-exec an unvetted checkout script: a writable path in the
    # chain makes it replaceable. Warn, don't bad — the app doctor is
    # warn-only here by design, and the gate is the same one panel-do and
    # the update tail apply before their own execs.
    warn "armarium doctor.sh failed the managed-script check — not running it as root (chmod go-w the offending path, never chown panel)"
  else
    status=0
    ( cd /opt/armarium-repo && sudo -E ./deploy/doctor.sh --host ) || status=$?
    case "$status" in
      0) ok "armarium doctor" ;;
      1) warn "armarium doctor warned — see its lines above" ;;
      *) warn "armarium doctor FAILED — see its lines above (not a stack fault: re-run it, or panel → armarium-doctor)" ;;
    esac
  fi
fi

# ── panel-ddns ───────────────────────────────────────────────────────────────
section "panel-ddns (dynamic IP)"
if systemctl is-active --quiet panel-ddns.timer 2>/dev/null; then
  ok "systemd timer active"
else
  bad "panel-ddns.timer not active"; hint "make ddns (RUNBOOK → Dynamic IP)"
fi
# The reduced env file: must hold the NameSilo key and ONLY the keys its
# script reads (same discipline as .panel-api.env).
if [[ -f /opt/panel/.panel-ddns.env ]]; then
  env_mode="$(stat -c %a /opt/panel/.panel-ddns.env 2>/dev/null || true)"
  if [[ "$env_mode" == 600 ]]; then ok ".panel-ddns.env mode 600"; else
    warn ".panel-ddns.env mode ${env_mode:-unreadable} (want 600)"; hint "make ddns re-derives it root-owned"
  fi
  if sudo grep -qE '^[[:space:]]*NAMESILO_API_KEY[[:space:]]*=' /opt/panel/.panel-ddns.env; then
    ok ".panel-ddns.env holds NAMESILO_API_KEY"
  else
    bad ".panel-ddns.env missing NAMESILO_API_KEY"; hint "make ddns (re-derives from /opt/panel/.env)"
  fi
  ddns_allow="${panel_ddns_env_keys[*]}"; ddns_allow="${ddns_allow// /|}"
  if sudo grep -qEv "^[[:space:]]*(${ddns_allow})[[:space:]]*=" /opt/panel/.panel-ddns.env; then
    bad ".panel-ddns.env holds a key outside its allowed set (${panel_ddns_env_keys[*]})"
    hint "make ddns (re-derives it from /opt/panel/.env — never hand-edit)"
  else
    ok ".panel-ddns.env holds only its allowed keys"
  fi
else
  bad "/opt/panel/.panel-ddns.env missing"; hint "make ddns (derives it from /opt/panel/.env)"
fi
last="$(sudo journalctl -u panel-ddns.service -n 1 --no-pager -o cat 2>/dev/null | tail -1)"
if [[ -n "$last" ]]; then
  printf '      %slast reconcile: %s%s\n' "$C_D" "$last" "$C_0"
else
  skip "no journal yet (service hasn't run — make ddns)"
fi

# ── firewall ─────────────────────────────────────────────────────────────────
# UFW is REQUIRED on this host (no firewalld/iptables fallback).
section "firewall (ufw — required)"
if command -v ufw >/dev/null 2>&1; then
  ufw_status="$(sudo ufw status 2>/dev/null || true)"
  if grep -q "Status: active" <<<"$ufw_status"; then
    # ufw renders the multi-port rule as "80,443/tcp" (comma, no space); also
    # match a spaced form defensively.
    if grep -qE '80, ?443/tcp' <<<"$ufw_status"; then
      ok "80,443/tcp allowed"
    else
      warn "80,443/tcp rule missing"; hint "RUNBOOK → UFW (docker-published ports bypass ufw — belt-and-suspenders)"
    fi
    # `ufw status` renders the destination-scoped rule as "172.17.0.1 8010/tcp"
    # (no /32; no /tcp suffix without an explicit proto), so match "8010"
    # anywhere in the line, never ^8010.
    rules_8010="$(grep '8010' <<<"$ufw_status" || true)"
    if [[ -z "$rules_8010" ]]; then
      bad "no 8010 rule — container→host API calls will 502"; hint "RUNBOOK → UFW: derive the edge subnet and add the rule (required)"
    elif grep -q 'Anywhere' <<<"$rules_8010"; then
      bad "8010 rule not edge-scoped (From: Anywhere) — API is WAN-reachable"; hint "RUNBOOK → UFW: re-add it scoped to the edge subnet"
    elif edge_subnet="$(sudo docker network inspect edge -f '{{(index .IPAM.Config 0).Subnet}}' 2>/dev/null || true)" && [[ -n "$edge_subnet" ]]; then
      # A scoped rule exists — but scoped to WHICH subnet? `edge` is auto-subnetted
      # at creation (RUNBOOK: derive, don't hardcode — a fresh daemon picks
      # 172.18.0.0/16, a busy one something else), and a rule for a STALE subnet
      # reads "present and edge-scoped" while silently dropping every container→
      # API call (host curls stay green: local delivery bypasses INPUT). The
      # From column is the last field after the trailing "# comment"; a (v6)
      # mirror line carries the same IPv4 From, so strip the marker too.
      rule_sources="$(sed -E 's/#.*$//; s/\(v6\)//' <<<"$rules_8010" | awk 'NF {print $NF}' | sort -u)"
      if grep -qxF "$edge_subnet" <<<"$rule_sources"; then
        ok "8010 rule present and scoped to the live edge subnet ($edge_subnet)"
      else
        bad "8010 rule is scoped to $(paste -sd, <<<"$rule_sources") but the live edge network is $edge_subnet — container→API traffic is dropped (panel /api/* 502s)"
        hint "delete the stale rule (sudo ufw status numbered, sudo ufw delete <n>) and re-add it: sudo ufw allow from $edge_subnet to 172.17.0.1 port 8010 proto tcp (RUNBOOK → UFW)"
      fi
    else
      ok "8010 rule present and edge-scoped"
    fi
    # Break-glass: with UFW active and no SSH rule, standard-port SSH is
    # closed and break-glass is console-only. Non-verbose status renders the
    # app profile as "OpenSSH" (not 22/tcp), so accept both; the anchor is the
    # To column, so a source-scoped rule counts too. Only warned when
    # something actually listens on :22 (a custom SSH port legitimately has
    # no 22 rule). The deploy never adds SSH rules, so the hint points at the
    # operator.
    if ! grep -qE '^[[:space:]]*(22/tcp|OpenSSH)' <<<"$ufw_status" \
       && [[ $(ss -tln 'sport = :22' 2>/dev/null | tail -n +2 | grep -c .) -gt 0 ]]; then
      warn "no 22/tcp rule — something listens on :22 but SSH is closed while UFW is active (break-glass is console-only)"
      hint "allow your SSH port manually (the deploy never touches SSH rules): sudo ufw allow 22/tcp"
    fi
  else
    bad "UFW not active"; hint "enable it (sudo ufw enable), then RUNBOOK → UFW for the two rules"
  fi
else
  bad "UFW not installed"; hint "required on this host — pacman -S ufw && sudo ufw enable, then RUNBOOK → UFW for the two rules"
fi

# ── audit trail ──────────────────────────────────────────────────────────────
section "audit trail (journald)"
if [[ -d /var/log/journal ]]; then
  ok "persistent journald (/var/log/journal exists)"
else
  warn "journald is volatile — panel-do's audit trail is lost on reboot"
  hint "sudo mkdir -p /var/log/journal && sudo systemctl restart systemd-journald"
fi

# ── host maintenance ─────────────────────────────────────────────────────────
# CachyOS ships fstrim.timer enabled — this is the cross-distro catch-all.
section "host maintenance"
if systemctl is-active --quiet fstrim.timer 2>/dev/null; then
  ok "fstrim.timer active (weekly SSD trim)"
else
  warn "fstrim.timer not active — SSDs skip weekly TRIM"; hint "sudo systemctl enable --now fstrim.timer (RUNBOOK → Hardening)"
fi

# ── auto-update ──────────────────────────────────────────────────────────────
# The update state file (the dashboard's control plane) + the clone's
# auto-exec safety when the timer is enabled. Read-only — the lock probe
# takes and releases the flock immediately (it only READS who holds it).
# A held lock means either a live run (status in-progress, or this doctor's
# own run via PANEL_UPDATE_INSIDE) or a stale leftover (flagged).
section "auto-update (update state + timer)"
USTATE=/opt/panel/.update-state
if [[ -f $USTATE ]]; then
  if python3 -c 'import json,sys; json.load(open(sys.argv[1]))' "$USTATE" 2>/dev/null; then
    ok "update state file parses"
    # Stuck in-progress: either the update process died without finishing
    # (power loss, kill — snapshot + log survive, the fix is manual), or the
    # automatic rollback was only PARTIAL: a live run never carries the
    # `failure` field (the run's own state rewrites drop it — common.sh), so
    # in-progress WITH one is a DEAD run with unknown stack state. Flag it
    # NOW, not after the 2h stuck threshold: the next `make update` must
    # refuse to stack on unknown state. The remedy never deadlocks —
    # 09-rollback.sh has no doctor precondition, and the snapshots are intact.
    stuck="$(python3 -c '
import calendar, json, sys, time
try:
    d = json.load(open(sys.argv[1]))
    if d.get("status") != "in-progress":
        sys.exit(0)
    ts = (d.get("snapshot") or "")[:15]  # 20250107T012345 — UTC
    print(max(0, int(time.time() - calendar.timegm(time.strptime(ts, "%Y%m%dT%H%M%S")))))
except Exception:
    pass' "$USTATE" 2>/dev/null)"
    if [[ -n ${stuck:-} ]] && grep -q '"failure":' "$USTATE" 2>/dev/null; then
      bad "last update's automatic rollback was PARTIAL (state: in-progress + failure, ${stuck}s old)"
      hint "the run is dead (a live run never carries failure): sudo jq .failure /opt/panel/.update-state for what failed — re-run the rollback: make rollback (the panel's banner offers it too; the snapshots are intact)"
    elif [[ -n ${stuck:-} && $stuck -gt 7200 ]]; then
      bad "update stuck in-progress for ${stuck}s"
      hint "the update process died mid-run: sudo tail /opt/panel/.update-run.log, pgrep -af '08-update.sh|09-rollback.sh' — kill the leftover, then: make rollback (or re-run make update)"
    elif [[ ${stuck:-0} -gt 0 ]]; then
      ok "update in progress (${stuck}s in) — the gates + auto-rollback finish it"
    fi
    # A pre-snapshot failure (preflight/doctor gate) is a CLEAN terminal
    # status: the stack is exactly as it was — no stuck flag, nothing to
    # roll back. Warn here (non-fatal) so a pre-existing gate failure is
    # visible BEFORE the next update spends its minutes re-hitting it.
    if grep -q '"status": "failed"' "$USTATE" 2>/dev/null; then
      warn "last update failed at a pre-snapshot gate (state: failed — nothing was applied)"
      hint "the failing checks: sudo jq -r '.failure.detail' /opt/panel/.update-state (full gate output: sudo tail /opt/panel/.update-run.log) — fix it, then re-run: make update"
    fi
  else
    bad "update state file is corrupt"
    hint "sudo rm /opt/panel/.update-state and re-run: make update (it re-snapshots)"
  fi
  # A held lock with no in-progress status means a leftover process keeps the
  # fd open (flock releases on process exit). The probe only runs on the real
  # file — a fallback open (e.g. /dev/null) would make flock fail and
  # false-positive. 08/09 flip the status to in-progress immediately after
  # their flock, so the ONE remaining exception is the PANEL_UPDATE_INSIDE
  # marker (exported by update_acquire_lock): it covers the milliseconds
  # between the flock and the state write when this doctor runs as the run's
  # own pre-doctor gate. (The flock, not this probe, is the exclusion.)
  if [[ -f /opt/panel/.update.lock ]] && exec 8</opt/panel/.update.lock 2>/dev/null; then
    if ! flock -n 8 2>/dev/null; then
      exec 8>&-
      if grep -q '"status": "in-progress"' "$USTATE" 2>/dev/null; then
        : # a live run — the in-progress line above reports it
      elif [[ -n "${PANEL_UPDATE_INSIDE:-}" ]]; then
        ok "update lock held by this run itself (pre-snapshot doctor — expected)"
      else
        bad "update lock held with no in-progress update (leftover process?)"
        hint "holder: sudo fuser -v /opt/panel/.update.lock — kill it if it is a leftover from an interrupted run, then: make doctor"
      fi
    else
      exec 8>&-
    fi
  fi
  if systemctl is-enabled --quiet panel-autoupdate.timer 2>/dev/null; then
    # The oneshot's cgroup teardown (default KillMode=control-group) would
    # SIGTERM the detached update seconds after launch: every tick a clean,
    # fast success that applies nothing (setsid makes a new session, but the
    # kill is by cgroup membership). The repo's unit ships KillMode=process —
    # red-light an installed copy that lost it (stale install, hand edit).
    if ! systemctl cat panel-autoupdate.service 2>/dev/null | grep -q '^KillMode=process'; then
      bad "installed panel-autoupdate.service lacks KillMode=process (the default cgroup kill SIGTERMs the detached update on every tick)"
      hint "re-run: make autoupdate (after a git pull that has the fixed unit) — it reinstalls the unit and leaves the timer enabled; force a tick after: systemctl restart panel-autoupdate.timer"
    fi
    repo="$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1])).get("repo_root",""))' "$USTATE" 2>/dev/null)"
    if [[ -z $repo ]]; then
      bad "auto-update timer enabled but no repo_root registered in the state"
      hint "run: make update (from the server clone) once to register it"
    elif [[ $repo != /* ]]; then
      # panel-do's validUpdatePath rejects a non-absolute repo_root at runtime;
      # mirror it HERE too — the ancestor walk below would otherwise loop on a
      # relative path (dirname "x" → "." → "." …) if the dir exists. Only a
      # hand-edited state file can hold one (snapshot_stack always writes the
      # absolute REPO_ROOT).
      bad "update state holds a non-absolute repo_root ($repo) — the state was hand-edited"
      hint "sudo rm /opt/panel/.update-state, then: make update (it re-registers the clone)"
    elif [[ ! -d $repo ]]; then
      bad "registered clone $repo is gone"
      hint "re-clone, copy .env + compose/authelia/users_database.yml, run: make update (RUNBOOK → Auto-updates)"
    else
      # The SAME checks panel-do's update-run makes before EVERY auto-exec:
      # the script, its setup/ dir, and every ancestor directory up to / must
      # not be group/other-writable (a writable dir ANYWHERE in the chain =
      # delete-and-replace the clone or the script) and not be owned by the
      # panel user; 08/09 must be executable with the repo's bash shebang.
      #
      # NOTE: bash's file tests do NOT mean group/other-writable — [[ -g ]]
      # is the setgid bit and [[ -o ]]/"-o" means "owned by the effective
      # user" — so the writable check reads the octal mode bits directly
      # (stat -c %a), exactly like panel-do's Mode()&0o022.
      mode_gw_or_ow() { # arg: octal mode; true if the group- or other-write bit is set
        local m="$1"
        (( (8#${m: -2:1} & 2) || (8#${m: -1:1} & 2) ))
      }
      mode_any_exec() { # arg: octal mode; true if ANY execute bit is set
        local m="$1"
        (( (8#${m: -3:1} | 8#${m: -2:1} | 8#${m: -1:1}) & 1 ))
      }
      panel_uid="$(id -u panel 2>/dev/null)"
      clone_ok=1
      # Start at $repo/setup, not $repo: the script's own directory is part of
      # the chain (panel-do's checkDir(filepath.Dir(script)), common.sh's
      # managed_script_check) — a panel-writable setup/ swaps the scripts even
      # when $repo and every ancestor are private.
      d="$repo/setup"
      while :; do
        m="$(stat -c %a "$d" 2>/dev/null)"
        if [[ ! -d $d || -z $m ]] || mode_gw_or_ow "$m" \
           || [[ -n $panel_uid && "$(stat -c %u "$d" 2>/dev/null)" == "$panel_uid" ]]; then
          clone_ok=0; break
        fi
        [[ $d == / ]] && break
        d="$(dirname "$d")"
      done
      script_ok=1
      for s in 08-update.sh 09-rollback.sh; do
        p="$repo/setup/$s"
        m="$(stat -c %a "$p" 2>/dev/null)"
        if [[ ! -f $p || -z $m ]] || mode_gw_or_ow "$m" || ! mode_any_exec "$m" \
           || [[ -n $panel_uid && "$(stat -c %u "$p" 2>/dev/null)" == "$panel_uid" ]] \
           || [[ "$(head -n1 "$p" 2>/dev/null)" != "#!/usr/bin/env bash" ]]; then
          script_ok=0; break
        fi
      done
      if (( clone_ok )) && (( script_ok )); then
        ok "registered clone $repo is auto-update safe (private directory chain, scripts executable with the bash shebang)"
      else
        bad "registered clone $repo fails panel-do's auto-exec check"
        hint "the clone, its setup/, and every directory above them must be writable only by you (and root) and not owned by the panel user; 08/09-update.sh must be executable with the '#!/usr/bin/env bash' first line (both committed — re-pull the repo if missing)"
      fi
    fi
  else
    skip "auto-update timer not enabled (install: make autoupdate, then the panel's Settings or systemctl enable --now panel-autoupdate.timer)"
  fi
else
  skip "no update state yet (make update has never run on this host — nothing to check)"
fi

# ── summary ──────────────────────────────────────────────────────────────────
section "summary"
printf '  %d pass, %d fail, %d warn, %d skip\n' "$pass" "$fail" "$warnn" "$skipn"
if (( fail > 0 )); then
  printf '  %sfix the FAILs above, then re-run: make doctor%s\n' "$C_R" "$C_0"
  exit 1
fi
printf '  %sall good%s\n' "$C_G" "$C_0"
