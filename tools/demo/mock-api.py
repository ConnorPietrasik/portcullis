"""Demo mock of the panel-api — local screenshots of the UI with realistic data.

Stands in for panel-api on 127.0.0.1:8010 (where the Vite dev server proxies
/api). Stdlib only, no deps, no host access: every reading is a bounded random
walk around a snapshot of the live box (Threadripper + 7× AI PRO R9700, four
saturated chat cards, two idle gen slots, one reserved x8 card).

    python3 tools/demo/mock-api.py            # http://127.0.0.1:8010/api/...
    cd compose/panel-frontend && npm run dev  # http://localhost:5173

Nothing here touches auth (there is none) or the privileged path (panel-do is
never invoked) — it only serves the read shapes the UI polls, plus no-op
stubs for the mutation endpoints so clicking buttons doesn't raise errors.
"""

from __future__ import annotations

import base64
import hashlib
import json
import math
import random
import re
import struct
import sys
import threading
import time
import urllib.parse
import uuid
import zlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

# merge_settings is pure — the mock runs the real one, not a copy (validate
# stays a copy: it judges against the mock fleet, not the deployed one)
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "panel-api"))
import gen_jobs

HOST = "127.0.0.1"
PORT = 8010
NOW = time.time()

# ─────────────────────────── demo fleet data ───────────────────────────
# Display names / categories from compose/docker-compose.yml (panel.manage,
# panel.category labels); cards from the gpu-pool ledger. All values mirror a
# snapshot of the real box; the walks below keep the charts alive.

HOSTNAME = "omnissiah"
KERNEL = "7.3.5-2-cachyos"
CPU_MODEL = "AMD Ryzen Threadripper PRO 9965WX 24-Cores"
CORES = 48
UPTIME_BASE = 12 * 3600 + 33 * 60  # 12h 33m at server start

RADIANCE = "stilldeadcode/radiance:latest"
RADIANCE_LAB = "radiance:latest"  # the fork seat's locally built image (docker/build.sh tags it on every build)

# (display, service, image, state, status, category, private)
CONTAINERS = [
    ("Writer", "gpu-writer", RADIANCE, "running", "Up About an hour (healthy)", "LLM", False),
    ("LLM TP2 1", "gpu-tp2-1", RADIANCE, "running", "Up 2 hours (healthy)", "LLM", False),
    ("LLM TP2", "gpu-tp2", RADIANCE, "running", "Up 13 hours (healthy)", "LLM", False),
    ("LLM TP4", "gpu-tp4", RADIANCE, "exited", "Exited (0) 2 hours ago", "LLM", False),
    ("Fork TP4", "gpu-fork", RADIANCE_LAB, "exited", "Exited (0) About an hour ago", "LLM", False),
    ("Fork TP6", "gpu-fork-tp6", RADIANCE_LAB, "exited", "Exited (0) About an hour ago", "LLM", False),
    ("LLM TP2 2", "gpu-tp2-2", RADIANCE, "exited", "Exited (0) 2 hours ago", "LLM", False),
    ("panel-panel-web-1", "panel-panel-web", "panel-panel-web:local", "running", "Up 6 minutes (healthy)", "Panel", False),
    ("edge router", "traefik", "traefik:v3.3.12", "running", "Up 3 hours (healthy)", "Panel", False),
    ("panel-authelia-1", "authelia", "authelia/authelia:4.33.1", "running", "Up 3 hours (healthy)", "Panel", False),
    ("panel-portfolio-1", "portfolio", "nginx:stable-alpine", "running", "Up 13 hours (healthy)", "Web", False),
    ("Gen TP1-B", "gpu-gentp1b", RADIANCE, "running", "Up About an hour", "Gen", True),
    ("Gen TP1-A", "gpu-gentp1a", RADIANCE, "running", "Up About an hour", "Gen", True),
    ("Gen TP2", "gpu-gentp2", RADIANCE, "exited", "Exited (0) About an hour ago", "Gen", True),
    ("SearXNG", "searxng", "searxng/searxng:latest", "running", "Up 3 hours (healthy)", "Search", False),
]
# docker names for containerless rows (compose project name "panel")
CONTAINER_IDS = {
    "gpu-writer": "9f3c1a7d2e0b", "gpu-tp2-1": "4b8e2f9a6c1d", "gpu-tp2": "7d2a4c8e1f3b",
    "gpu-tp4": "c5e9f1a3b7d0", "gpu-tp2-2": "1a6b3d9e5c2f", "panel-panel-web": "8e4f2a6c1d9b",
    "gpu-fork": "b8f3c2a7d9e1",
    "gpu-fork-tp6": "c2d4e6f8a1b3",
    "traefik": "3c7d1e5f9a2b", "authelia": "6f2a8c4e1d7b", "portfolio": "a1d5e9f3c7b0",
    "gpu-gentp1b": "5b9c3e7f2a4d", "gpu-gentp1a": "e7a1f5c9d3b6", "gpu-gentp2": "2c6e0b4a8f1d",
    "searxng": "f4b8d2e6a0c3",
}

# (index, holder, reserved-for, reserved-note) — the pool ledger
POOL = [
    (0, "gpu-tp2", None, None),
    (1, "gpu-tp2", None, None),
    (2, "gpu-tp2-1", None, None),
    (3, "gpu-tp2-1", None, None),
    (4, "gpu-writer", "gpu-writer", "PICe5 x8"),
    (5, "gpu-gentp1a", None, None),
    (6, "gpu-gentp1b", None, None),
]

# name, display, cards_needed, assigned, holding, state, autostart
INSTANCES = [
    ("gpu-tp2", "LLM TP2", 2, [0, 1], [0, 1], "running", True),
    ("gpu-tp2-1", "LLM TP2 1", 2, [2, 3], [2, 3], "running", True),
    ("gpu-tp2-2", "LLM TP2 2", 2, [5, 6], None, "exited", False),
    ("gpu-tp4", "LLM TP4", 4, [2, 3, 5, 6], None, "exited", False),
    ("gpu-fork", "Fork TP4", 4, None, None, "exited", False),
    ("gpu-fork-tp6", "Fork TP6", 6, None, None, "exited", False),
    ("gpu-gentp1a", "Gen TP1-A", 1, [5], [5], "running", False),
    ("gpu-gentp1b", "Gen TP1-B", 1, [6], [6], "running", False),
    ("gpu-gentp2", "Gen TP2", 2, [5, 6], None, "exited", False),
    ("gpu-writer", "Writer", 1, [4], [4], "running", True),
]
# gpu.private=true instances (no public host → no dashboard link), same set
# as the CONTAINERS private flag
PRIVATE_INSTANCES = {n for _d, n, _i, _s, _st, _c, priv in CONTAINERS if n.startswith("gpu-") and priv}
HOST_ALIAS = {"gpu-fork-tp6": "fork"}

def host_of(service: str, private: bool = False) -> str:
    if private or not service.startswith("gpu-"):
        return ""
    return HOST_ALIAS.get(service, service[4:])

# The action registry, verbatim from panel-do/main.go (sorted, like --list).
ACTIONS = [
    ("autoupdate-toggle", "Enable (on) or disable (off) the daily auto-update timer", [r"^(on|off)$"], 30, True, "updates"),
    ("edge-ips", "edge-network endpoints: containerID → {Name, IPv4Address} (JSON on stdout)", [], 15, False, "containers"),
    ("gpu-apply", "(Re)create + start a gpu-* instance on the override's GPU set", [r"^gpu-[a-z0-9][a-z0-9-]{0,62}$"], 300, True, "gpu"),
    ("gpu-fleet", "Fleet instances + cards needed (JSON on stdout)", [], 20, False, "gpu"),
    ("gpu-live", "Live fleet containers: state + ROCR_VISIBLE_DEVICES holds (JSON on stdout)", [], 20, False, "gpu"),
    ("gpu-stop", "Stop a gpu-* instance (container kept, cards released)", [r"^gpu-[a-z0-9][a-z0-9-]{0,62}$"], 90, True, "gpu"),
    ("list-containers", "List all containers (JSON Lines on stdout)", [], 15, False, "containers"),
    ("list-services", "Deployed compose services with the panel.manage label (JSON on stdout)", [], 15, False, "services"),
    ("prune-docker", "Prune dangling images + build cache (never containers or networks)", [], 300, True, "containers"),
    ("restart-container", "Restart a container (12-hex ID)", [r"^[0-9a-f]{12}$"], 90, True, "containers"),
    ("restart-service", "Restart a systemd service", [r"^[a-zA-Z0-9][a-zA-Z0-9._@-]*\.service$"], 30, True, "services"),
    ("servitor-doctor", "Run the servitor deploy doctor (guest certification + firewall probes + live prompt + live search)", [], 600, False, "servitor"),
    ("servitor-status", "Servitor VM state + guest /healthz probe (read-only)", [], 30, False, "servitor"),
    ("servitor-sync", "Push the host checkout (config/lib/app + key slice) into the servitor VM; never blocks a run", [], 600, True, "servitor"),
    ("servitor-vm-restart", "Reboot the servitor VM (planned; boot reconciliation handles the unclean path)", [], 60, True, "servitor"),
    ("start-container", "Start a stopped container (12-hex ID)", [r"^[0-9a-f]{12}$"], 60, False, "containers"),
    ("start-service", "Create + start a deployed compose service (revives a pruned one)", [r"^[a-zA-Z0-9][a-zA-Z0-9._-]*$"], 300, True, "services"),
    ("stop-container", "Stop a running container (12-hex ID)", [r"^[0-9a-f]{12}$"], 60, True, "containers"),
    ("update-preview", "What the next update would apply: clone git facts + line files (JSON)", [], 30, False, "updates"),
    ("update-report", "Last update's before→after: state + live images + version labels + log tail (JSON)", [], 30, False, "updates"),
    ("update-rollback", "Full rollback to the last update's snapshot (detached; re-gated)", [], 300, True, "updates"),
    ("update-run", "Launch the gated stack update (detached; skips when the clone has uncommitted changes)", [], 300, True, "updates"),
    ("update-run-force", "Launch the gated stack update even with uncommitted clone changes (detached)", [], 300, True, "updates"),
]

# (name, summary, patterns, timeout, confirm, group) — group is the Actions
# view's section (panel-do's registry carries it; the view groups on it).

# 7.3.5-2-cachyos on the real box; repo head of the last update (invented)
REPO_HEAD = "9c41f7a2d0e85b3c6a1f9d2e4b7c8a0d1e3f5b7d"
SNAPSHOT = "20261122T050430Z"


# ─────────────────────────── random walks ───────────────────────────

class Walk:
    """A bounded random walk: keeps a sensor alive without a script."""

    def __init__(self, value: float, step: float, lo: float, hi: float):
        self.v = value
        self.step = step
        self.lo = lo
        self.hi = hi

    def next(self, rnd: random.Random) -> float:
        self.v += rnd.uniform(-self.step, self.step)
        if self.v < self.lo:
            self.v = self.lo + rnd.uniform(0, self.step)
        elif self.v > self.hi:
            self.v = self.hi - rnd.uniform(0, self.step)
        return self.v


def make_walks() -> dict:
    # (key, value, step, lo, hi)
    spec = {
        "cpu_use": (0.8, 0.4, 0.1, 6.0),
        "cpu_temp": (37.0, 0.25, 35.0, 39.0),
        "cpu_freq": (4640.0, 80.0, 4100.0, 5000.0),
        "load1": (0.10, 0.03, 0.02, 0.5),
        "load5": (0.13, 0.02, 0.02, 0.4),
        "load15": (0.09, 0.01, 0.02, 0.3),
        "ram_used": (155424.0, 250.0, 151000.0, 159000.0),
        "ram_cache": (6580.0, 120.0, 5200.0, 8200.0),
        "swap_used": (6.0, 1.0, 2.0, 24.0),
        "net_rx": (25000.0, 9000.0, 2000.0, 120000.0),
        "net_tx": (143000.0, 20000.0, 5000.0, 400000.0),
        "d0_used": (106496.0, 4.0, 106400.0, 106600.0),
        "d0_avail": (96256.0, 4.0, 96100.0, 96400.0),
        "d1_used": (326656.0, 6.0, 326400.0, 326900.0),
        "d1_avail": (1048800.0, 10.0, 1048600.0, 1049300.0),  # stays ≥ 1 TiB in mem()
        "d2_used": (388096.0, 8.0, 387800.0, 388400.0),
        "d2_avail": (1048800.0, 10.0, 1048600.0, 1049300.0),  # stays ≥ 1 TiB in mem()
    }
    w = {k: Walk(v, s, lo, hi) for k, (v, s, lo, hi) in spec.items()}
    # per-card walks: card → field → walk
    cards = {}
    for i in range(7):
        sat = i in (0, 1, 2, 3)
        c = {
            "util": Walk(100 if sat else 3, 1.2 if sat else 0.8, 91 if sat else 0, 100 if sat else 5),
            "clock": Walk({0: 2384, 1: 2405, 2: 2962, 3: 2904}.get(i, 41), 30 if sat else 3, 2000 if sat else 40, 3000 if sat else 60),
            "fan": Walk({0: 1076, 1: 1063, 2: 1067, 3: 1062, 4: 1077, 5: 1062, 6: 1069}[i], 10, 950, 1180),
            "power": Walk({0: 249.0, 1: 249.0, 2: 250.0, 3: 248.0, 4: 14.0, 5: 17.0, 6: 16.0}[i], 1.2 if sat else 0.6, 243 if sat else 12, 250 if sat else 19),
            "junction": Walk({0: 66.0, 1: 68.0, 2: 55.0, 3: 57.0, 4: 32.0, 5: 29.0, 6: 34.0}[i], 0.4, {0: 62, 1: 64, 2: 52, 3: 53, 4: 30, 5: 27, 6: 31}[i], {0: 71, 1: 73, 2: 58, 3: 60, 4: 34, 5: 32, 6: 37}[i]),
            "edge": Walk({0: 64.0, 1: 66.0, 2: 53.0, 3: 55.0, 4: 31.0, 5: 29.0, 6: 33.0}[i], 0.4, {0: 60, 1: 62, 2: 50, 3: 51, 4: 29, 5: 27, 6: 30}[i], {0: 69, 1: 71, 2: 56, 3: 59, 4: 33, 5: 31, 6: 36}[i]),
            "mem": Walk({0: 48.0, 1: 48.0, 2: 46.0, 3: 46.0, 4: 30.0, 5: 30.0, 6: 28.0}[i], 0.3, {0: 45, 1: 45, 2: 43, 3: 43, 4: 28, 5: 28, 6: 26}[i], {0: 50, 1: 50, 2: 48, 3: 48, 4: 32, 5: 32, 6: 30}[i]),
            "vram": Walk({0: 32517.0, 1: 32517.0, 2: 32513.0, 3: 32362.0, 4: 27763.0, 5: 23426.0, 6: 23426.0}[i], 40, {0: 32400, 1: 32400, 2: 32400, 3: 32300, 4: 27700, 5: 23380, 6: 23380}[i], {0: 32560, 1: 32560, 2: 32560, 3: 32420, 4: 27820, 5: 23470, 6: 23470}[i]),
        }
        cards[i] = c
    return {"host": w, "cards": cards}


W = make_walks()
RND = random.Random(42)
NET_SPICKY = 0  # polls until the next 5-min-window net spike (→ "peak 2.2 Mb/s")


def gpu_row(i: int) -> dict:
    c = W["cards"][i]
    sat = i in (0, 1, 2, 3)
    return {
        "card": f"card{i}",
        "rocr_index": i,
        "driver": "amdgpu",
        "pci_id": "1002:7551",
        "pci_slot": ["f3:00.0", "d3:00.0", "03:00.0", "23:00.0", "bc:00.0", "e3:00.0", "13:00.0"][i],
        "temp_edge_c": round(c["edge"].next(RND), 1),
        "temp_junction_c": round(c["junction"].next(RND), 1),
        "temp_mem_c": round(c["mem"].next(RND), 1),
        "util_pct": round(c["util"].next(RND)),
        "vram_used_mib": int(c["vram"].next(RND)),
        "vram_total_mib": 32768,
        "power_w": round(c["power"].next(RND), 1),
        "power_cap_w": 300 if i == 4 else 250,
        "fan_rpm": int(c["fan"].next(RND)),
        "clock_mhz": int(c["clock"].next(RND)),
        "mem_clock_mhz": 1258 if sat else 96,
        "reserved_for": "gpu-writer" if i == 4 else None,
        "reserved_note": "PICe5 x8" if i == 4 else None,
    }


def metrics() -> dict:
    global NET_SPICKY
    h = W["host"]
    rx = h["net_rx"].next(RND)
    tx = h["net_tx"].next(RND)
    # An occasional burst keeps a realistic peak in the 5-minute window.
    NET_SPICKY -= 1
    if NET_SPICKY <= 0:
        NET_SPICKY = 12 + RND.randrange(0, 8)  # ~30 s
        (rx, tx) = (2200000, tx) if RND.random() < 0.5 else (rx, 2200000)
    ram_used = int(h["ram_used"].next(RND))
    ram_cache = int(h["ram_cache"].next(RND))
    ram_total = 257000
    # btrfs-ish: / used + avail < total (reserved)
    d0_used = int(h["d0_used"].next(RND))
    d0_avail = int(h["d0_avail"].next(RND))
    d1_used = int(h["d1_used"].next(RND))
    d1_avail = int(h["d1_avail"].next(RND))
    d2_used = int(h["d2_used"].next(RND))
    d2_avail = int(h["d2_avail"].next(RND))
    dt = int(time.time())
    return {
        "ts": dt,
        "host": {"hostname": HOSTNAME, "kernel": KERNEL},
        "gpus": [gpu_row(i) for i in range(7)],
        "cpu": {
            "temp_c": round(h["cpu_temp"].next(RND), 1),
            "cores": CORES,
            "model": CPU_MODEL,
            "freq_mhz": int(h["cpu_freq"].next(RND)),
            "usage_pct": round(h["cpu_use"].next(RND), 1),
            "procs_running": 1 + RND.randrange(0, 4),
            "procs_blocked": 0,
        },
        "ram": {
            "total_mib": ram_total,
            "used_mib": ram_used,
            "avail_mib": ram_total - ram_used - ram_cache,
            "free_mib": ram_total - ram_used - ram_cache,
            "cache_mib": ram_cache,
        },
        "swap": {"total_mib": 257000, "used_mib": int(h["swap_used"].next(RND))},
        "disks": [
            {
                "mount": "/", "device": "nvme0n1p2", "fstype": "btrfs",
                "total_mib": 204800, "used_mib": d0_used, "avail_mib": d0_avail,
                "read_bytes_s": 0, "write_bytes_s": RND.choice([0, 0, 0, 4096, 12000]),
                "temp_c": 36,
            },
            {
                "mount": "/home", "device": "nvme0n1p3", "fstype": "ext4",
                "total_mib": 1666367, "used_mib": d1_used, "avail_mib": d1_avail,
                "read_bytes_s": 0, "write_bytes_s": 0,
                "temp_c": 36,
            },
            {
                "mount": "/models", "device": "nvme1n1p1", "fstype": "ext4",
                "total_mib": 1878258, "used_mib": d2_used, "avail_mib": d2_avail,
                "read_bytes_s": 0, "write_bytes_s": RND.choice([0, 0, 0, 0, 20480]),
                "temp_c": 37,
            },
        ],
        "load": [round(h["load1"].next(RND), 2), round(h["load5"].next(RND), 2), round(h["load15"].next(RND), 2)],
        "uptime_s": int(UPTIME_BASE + time.time() - NOW),
        "net": {
            "ifaces": ["enp52s0u8u5c2", "enp213s0f0np0", "enp213s0f1np1"],
            "rx_bits_s": int(rx),
            "tx_bits_s": int(tx),
        },
        # k10temp only — the board-sensors strip skips it, like on the real box
        "sensors": [{"chip": "k10temp", "device": "k10temp-isa-0000", "label": "Tctl", "temp_c": round(h["cpu_temp"].v, 1)}],
    }


def containers() -> dict:
    rows = []
    for display, service, image, state, status, category, private in CONTAINERS:
        rows.append({
            "id": CONTAINER_IDS[service],
            "name": display,
            "service": service,
            "category": category,
            "host": host_of(service, private),
            "private": private,
            "image": image,
            "state": state,
            "status": status,
        })
    return {"containers": rows}


# (pid, name, container, base cpu %, base rss MiB, threads) — a believable
# top on this box: the busy fleet workers, the edge stack, and the host's
# own daemons. The poll jitters each row around its base; cpu None renders
# the first-sample "—" state (a null cpu never sorts above a reading).
PROCS_BASE = [
    (813512, "radiance", "Gen TP1-A", 55.0, 28612, 41),
    (813788, "radiance", "Gen TP1-B", 54.0, 28430, 41),
    (812341, "radiance", "LLM TP2", 42.0, 31204, 44),
    (812901, "radiance", "LLM TP2 1", 41.0, 31177, 44),
    (611, "radiance", "Writer", 12.0, 27915, 39),
    (655, "dockerd", None, 2.2, 892, 28),
    (2201, "gunicorn", "SearXNG", 3.0, 312, 9),
    (903, "traefik", "edge router", 1.5, 88, 17),
    (978, "containerd-shim", None, 1.1, 38, 11),
    (988001, "kworker", None, None, 24, 2),  # null cpu — the "—" state
    (1042, "authelia", "panel-authelia-1", 0.8, 64, 6),
    (2450, "node", "panel-panel-web-1", 0.5, 96, 11),
    (412, "uvicorn", None, 0.6, 142, 5),  # panel-api itself
    (48021, "python3", None, 0.3, 45, 2),  # the DDNS timer's tick
    (1188, "nginx", "panel-portfolio-1", 0.2, 12, 4),
    (1, "systemd", None, 0.1, 12, 1),
    (1320, "sshd", None, 0.0, 8, 1),
]


def procs() -> dict:
    rows = []
    for pid, name, cont, cpu, rss, threads in PROCS_BASE:
        rows.append({
            "pid": pid,
            "name": name,
            "cpu_pct": None if cpu is None else round(max(0.0, cpu * RND.uniform(0.7, 1.3)), 1),
            "rss_mib": int(rss * RND.uniform(0.997, 1.003)),
            "threads": threads,
            "container": cont,
        })
    rows.sort(key=lambda r: (-r["rss_mib"], -(r["cpu_pct"] or 0.0)))
    return {"ts": int(time.time()), "procs": rows}


def stack_services() -> dict:
    rows = [
        {"name": s, "image": img, "display": disp, "restart": "unless-stopped", "category": cat}
        for disp, s, img, _state, _status, cat, _priv in sorted(CONTAINERS, key=lambda r: r[1])
    ]
    return {"services": rows}


def actions() -> dict:
    return {"actions": [
        {"name": n, "summary": s, "group": g, "arity": len(pats), "patterns": pats, "timeout_sec": t, "confirm": c}
        for n, s, pats, t, c, g in ACTIONS
    ]}


GPU_ORDER: list = []
GPU_NAME_RE = re.compile(r"^gpu-[a-z0-9][a-z0-9-]{0,62}$")  # mirror of main.py


def set_gpu_order(names) -> None:
    """Like /api/gpus/order: the real endpoint's codes — 422 for a missing
    or wrong-typed order (pydantic) or a non-string element, 400 on a bad
    name — deduped; names outside the demo fleet are dropped on write."""
    global GPU_ORDER
    if not isinstance(names, list):
        raise HttpError("order must be a list", 422)
    fleet = {row[0] for row in INSTANCES}
    seen: list = []
    for n in names:
        if not isinstance(n, str):
            raise HttpError("order elements must be strings", 422)
        if not GPU_NAME_RE.match(n):
            raise HttpError(f"bad instance name {n!r} (want gpu-<name>)")
        if n in fleet and n not in seen:
            seen.append(n)
    GPU_ORDER = seen


def gpus() -> dict:
    rank = {n: i for i, n in enumerate(GPU_ORDER)}
    ordered = sorted((row for row in INSTANCES if row[0] in rank), key=lambda row: rank[row[0]])
    rest = [row for row in INSTANCES if row[0] not in rank]
    return {
        "cards": 7,
        "pool": [
            {"index": i, "holder": holder, "reserved": ({"for": rfor, "note": rnote} if rfor else None)}
            for i, holder, rfor, rnote in POOL
        ],
        "instances": [
            {
                "name": n, "display": d, "host": host_of(n, n in PRIVATE_INSTANCES),
                "cards_needed": cn, "assigned": a, "holding": hld,
                "state": st, "running": st == "running", "autostart": auto,
                "private": n in PRIVATE_INSTANCES,
            }
            for n, d, cn, a, hld, st, auto in ordered + rest
        ],
        "autostart": [n for n, _d, _cn, _a, _h, _st, auto in INSTANCES if auto],
        "warnings": [],
    }


def llm_settings() -> dict:
    return {
        "order": ["gpu-tp2", "gpu-tp2-1", "gpu-tp2-2", "gpu-tp4", "gpu-fork"],
        "status": {"gpu-tp2": "up", "gpu-tp2-1": "up", "gpu-tp2-2": "down", "gpu-tp4": "down", "gpu-fork": "down"},
        "active": "gpu-tp2",
        "fleet": [
            {"name": n, "display": d, "state": st}
            for n, d, _cn, _a, _h, st, _auto in INSTANCES
        ],
        "probe_interval_s": 30,
    }


# ────────────────────── gen: jobs, queue, artifacts ──────────────────────
# A job store with a small state machine: a queued job really does walk
# enhancing → starting → running → completed while you watch the tab, and a
# finished one owns a generated artifact (SVG — the mock has no encoder) served
# under /gen/, the same URL space panel-web serves on the server.

def _P(text: str, json_reply: bool = False) -> dict:
    """One enhancement prompt entry — the settings file's shape (gen_jobs.coerce_prompt)."""
    return {"text": text, "json": json_reply}


GEN_SETTINGS: dict = {
    "purposes": {"image": "Krea2", "edit": "NoctQ-V4", "video": "Minimax-H3-T2V"},
    "enhance": {
        "enabled": True,
        # the real prompt sets (the settings file's shape: model → variant →
        # mode); the rewrite the simulation produces is canned, not modelled.
        # NoctQ-V4 carries the demo's named variant (uncensored) for both of
        # its modes — the composer's variant picker shows it. Minimax-H3-T2V
        # has one instruction per conditioning mode plus a second set that
        # covers only two of them — the picker appears for i2v and v2v only.
        "prompts": {
            "Minimax-H3-T2V": {
                "default": {
                    "video": _P("Rewrite as a cinematic video prompt: name the subject, its motion and the environment; add camera move, lens and framing, lighting and time of day, and the soundscape (ambient + foley). Keep the user's intent and subject exactly; expand only detail the 24 fps timeline can show. Plain prose, no lists, no negative phrasing."),
                    "i2v": _P("The clip STARTS on the given picture: plan the motion that leaves it, not a new opening frame. Keep everything the picture already fixes (subject, framing, light, palette) and add only what can change over the timeline — the subject's movement, the camera's move off its current position, what the light does — plus the soundscape. Say nothing about the picture's own composition. Plain prose, no lists."),
                    "fl2v": _P("The clip runs FROM the first picture TO the last: plan the path between them and nothing else. Name what the subject does to get from one composition to the other, the camera move that connects the two positions, and what stays fixed; do not invent a third state or move past the second picture. Add the soundscape. Plain prose, no lists."),
                    "ref2v": _P("The pictures are REFERENCE only — the clip borrows the subject, its materials and the look, and pins no frame. Name what to take from them once, then plan a clip the references do not contain: the action, the camera move, the environment around the subject, the soundscape. Never say 'as shown in the picture'. Plain prose, no lists."),
                    "v2v": _P("This is a RE-RENDER of the given clip: keep its shot, its motion and its timing, and change only what the user's words name. Say what stays (framing, movement, pacing) in one clause, then what becomes otherwise — material, weather, light, the subject's appearance — and add the soundscape. Plain prose, no lists."),
                },
                "documentary": {
                    "i2v": _P("From the given picture, plan one continuous observational take: the subject's own movement, a handheld camera that follows it slightly late, available light only, real room tone and foley. No flourishes, no cuts, no new geography. Keep what the picture fixes. Plain prose, one sentence."),
                    "v2v": _P("Re-render the given clip as documentary: keep its framing, motion and timing exactly, and strip everything stylised — replace graded light with available light, replace staged motion with the subject's own, keep the soundscape diegetic. Plain prose, one sentence."),
                },
            },
            # a model that was undeployed — the settings view must still show it
            # (a PUT is all-or-nothing, so a stale key blocks the save until the
            # operator copies it somewhere or drops it)
            "SDXL-Turbo": {
                "default": {"image": _P("Expand into a photoreal image prompt: subject, lens, light, grade.")},
            },
            # Krea2's set asks for the {positive, negative} reply (flag on) —
            # the demo's split path
            "Krea2": {
                "default": {
                    "image": _P(
                        'Expand into a photographic image prompt: subject and its material detail, framing and '
                        'lens, lighting and time of day, colour grade, and one mood word. Keep the user\'s '
                        'subject; add craft, not new objects. Answer with ONLY a JSON object: {"positive": '
                        '"<the prompt, one sentence>", "negative": "<what this subject must not show: extra '
                        'limbs, text, watermark, oversaturation>"}',
                        True,
                    ),
                },
            },
            # an EDIT model gets an INSTRUCTION for its edit mode, not a scene
            # description (the picture already carries the subject, so the text
            # says what changes) — and its own prompt as an IMAGE model
            "NoctQ-V4": {
                "default": {
                    "image": _P("Expand into a photographic image prompt: subject and its material detail, framing and lens, lighting and time of day, colour grade. Keep the user's subject; add craft, not new objects. One sentence, no lists."),
                    "edit": _P("Rewrite as one editing instruction for a single picture: name the part to change and what it becomes in the picture's own terms (material, colour, light, position), and leave the rest untouched. Keep the user's intent exactly; invent no new subjects. One imperative sentence, no lists, no negative phrasing."),
                },
                "uncensored": {
                    "image": _P("Expand into a photographic image prompt, keeping the user's subject and wording unfiltered and unsoftened; add material detail, framing, lens, lighting and grade only. One sentence, no lists."),
                    "edit": _P("Rewrite as one direct editing instruction: name the part to change and what it becomes, keep the user's wording unfiltered, leave the rest untouched. One imperative sentence, no lists."),
                },
            },
        },
        "instance": "gpu-writer",
        "model": "Uncensored",
    },
    # the post-pass: on for the demo (the real default is OFF — an upgrade must
    # not spend the writer's card on its own), so the composer's checkbox and
    # the seeded rows both show the feature
    "autotag": {"enabled": True, "instance": "gpu-writer", "model": "Uncensored"},
    # the demo's NoctQ-V4 is unguided (a Qwen-Image 2.1 finetune) — the
    # composer's negative field stays hidden for it; SDXL-Turbo left the
    # fleet (like its stale prompt entry) — its flag shows as stale and
    # blocks the save until copied over or dropped
    "negative": {"NoctQ-V4": False, "SDXL-Turbo": False},
    "gc_days": 14,
}

VIDEO = "Minimax-H3-T2V"
IMAGE = "Krea2"
EDIT = "NoctQ-V4"
MOSS = "Moss"
# model name → kind, the mock's deployment (the real gen_jobs' known_models).
# The image models are PARKING PARTNERS on each tp1 card.
KNOWN_MODELS = {IMAGE: "image", EDIT: "image", MOSS: "image", VIDEO: "video"}
# radiance's /v1/models capabilities answer for each (the mock ships the
# answer the real panel would probe).
PURPOSE_KEYS = ("image", "video", "edit")
EDITS = {IMAGE: False, EDIT: True, MOSS: False, VIDEO: None}
# the slot configs' image-gen-max-pixels (the real gen_jobs.known_models'
# max_px): each model file's own largest image, in pixels
MAX_PX = {IMAGE: 4194304, EDIT: 4300800, MOSS: 4194304, VIDEO: 0}
# THE ROW MODEL — gen_jobs' constants, mirrored.
ROW_PX = 16
REF_ROWS = 4600
PROMPT_ROWS = 256
# max-model-len PER SLOT: the same model is bound differently where it is
# served (tighter on the tp1 cards), so a job's row cost picks its slot — the
# routing the tab shows.
SLOT_MLEN = {
    "gpu-gentp1a": {IMAGE: 0, EDIT: 9500, MOSS: 20480},
    "gpu-gentp1b": {IMAGE: 0, EDIT: 9500, MOSS: 20480},
    "gpu-gentp2": {VIDEO: 0, EDIT: 30000},
}
# which entry lives on which slot (the parking partners on each)
SLOT_MODELS = {s: {n: KNOWN_MODELS[n] for n in b} for s, b in SLOT_MLEN.items()}


def size_rows(size) -> int | None:
    """WxH → latent rows, or None when the size is not two numbers (an unknown
    size is an unknown cost and routes unconstrained)."""
    if not isinstance(size, str):
        return None
    m = re.match(r"^\s*(\d+)\s*[x*]\s*(\d+)\s*$", size, re.I)
    if not m:
        return None
    return (int(m.group(1)) // ROW_PX) * (int(m.group(2)) // ROW_PX)


def pass_rows(kind: str, params: dict, refs: int = 0) -> int | None:
    """What one pass costs (None = no constraint: a video job, or a size that
    cannot be costed) — gen_jobs.pass_rows."""
    if kind != "image":
        return None
    rows = size_rows((params or {}).get("size"))
    return None if rows is None else rows + max(0, refs) * REF_ROWS + PROMPT_ROWS


def slot_bound(slot: str, model: str) -> int:
    return int(SLOT_MLEN.get(slot, {}).get(model) or 0)


# the grid a fitted frame's sides land on (gen_jobs.FIT_MULT) — 32 is a
# multiple of every current arch's size_multiple
FIT_MULT = 32


def fit_size(dims, bound: int, refs: int, max_px: int = 0):
    """gen_jobs.fit_size, mirrored: the LARGEST frame a `bound`-row pass takes
    at the source's aspect, sides on the FIT_MULT grid and inside the shape
    gate (≤ SIZE_SIDE_MAX — a fit is a typed size), area clamped to min(the
    pass's frame budget, the model's own largest image)."""
    if not dims:
        return None
    w, h = dims
    if bound <= 0 or w <= 0 or h <= 0:
        return None
    cap_rows = bound - max(0, refs) * REF_ROWS - PROMPT_ROWS
    if cap_rows <= 0:
        return None
    cap = cap_rows * ROW_PX * ROW_PX
    if max_px:
        cap = min(cap, max_px)
    # gen_jobs.fit_size, mirrored (see there): scan DOWN from the safe upper
    # bound (the quadratic root, +2·FIT_MULT margin)
    gate = (SIZE_SIDE_MAX // FIT_MULT) * FIT_MULT
    top = (FIT_MULT * h + math.isqrt(FIT_MULT * FIT_MULT * h * h + 4 * w * cap * h)) // (2 * w) + 2 * FIT_MULT
    top = (min(top, gate) // FIT_MULT) * FIT_MULT
    hh_min = FIT_MULT * ((h + w - 1) // w)  # the smallest height with a legal width
    if hh_min > gate or ((hh_min * w // h) // FIT_MULT * FIT_MULT) * hh_min > cap:
        return None
    while top >= hh_min:
        ww = (top * w // h) // FIT_MULT * FIT_MULT
        if ww <= SIZE_SIDE_MAX and ww * top <= cap:
            return (ww, top)
        top -= FIT_MULT
    return None


def candidate_slots(model: str, kind: str, params: dict, refs: int = 0) -> list[str]:
    """The slots that host the model and whose pass covers the job, cheapest
    seat first — gen_jobs.job_candidates minus the running/load terms."""
    rows = pass_rows(kind, params, refs)
    out = []
    for slot, models in SLOT_MODELS.items():
        if model not in models:
            continue
        bound = slot_bound(slot, model)
        if bound > 0 and rows is not None and rows > bound:
            continue
        out.append(slot)
    return sorted(out, key=lambda s: slot_bound(s, model) or 1 << 40)
# the real gen_jobs' shape regexes — submission is shape-checked the same way
SIZE_RE = re.compile(r"^\d{2,4}x\d{2,4}$")
# gen_jobs.SIZE_SIDE_MAX: a fitted size is a TYPED size — it must pass the gate
SIZE_SIDE_MAX = 9999
MODEL_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9-]{0,127}$")
DEFAULT_VARIANT = "default"
VARIANT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9-]{0,31}$")
PROMPT_MODES = ("image", "edit", "video", "i2v", "fl2v", "ref2v", "v2v")
IMAGE_PROMPT_MODES = ("image", "edit")
VIDEO_PROMPT_MODES = ("video", "i2v", "fl2v", "ref2v", "v2v")
# an edit's inputs — the real EDIT_INPUT_MIMES / EDIT_MAX_IMAGES / size caps
EDIT_MIME_EXT = {"image/png": "png", "image/jpeg": "jpg", "image/webp": "webp"}
# a mask is the alpha-having subset (a jpeg mask would repaint nothing)
EDIT_MASK_MIMES = frozenset({"image/png", "image/webp"})
EDIT_MAX_IMAGES = 10
EDIT_MAX_BYTES = 16 * 1024 * 1024
# radiance's decoded-source cap, the real gen_jobs.EDIT_MAX_SOURCE_PIXELS
EDIT_MAX_SOURCE_PIXELS = 1 << 26
# mime → the extension the bytes are stored under (the magic decides both)
MIME_EXT = {**EDIT_MIME_EXT, "video/mp4": "mp4", "video/webm": "webm"}
# the real gen_jobs.VIDEO_MODES / VIDEO_MODE_MEDIA / VIDEO_TASK, mirrored whole
VIDEO_MODES = ("t2v", "i2v", "fl2v", "ref2v", "v2v")
VIDEO_TASK = {"i2v": "i2va", "fl2v": "fl2va", "ref2v": "ref2va", "v2v": "ref2va"}
VIDEO_MODE_MEDIA = {
    "t2v": ((0, 0), (0, 0)),
    "i2v": ((1, 1), (0, 0)),
    "fl2v": ((2, 2), (0, 0)),
    "ref2v": ((1, 9), (0, 0)),
    "v2v": ((0, 9), (1, 3)),
}
# a source clip (v2v): the real CLIP_MIMES / CLIP_MAX_BYTES
CLIP_MIMES = ("video/mp4", "video/webm")
CLIP_MAX_BYTES = 32 * 1024 * 1024


def video_parts(mode: str, pictures: int, clips: int) -> list[str]:
    """The real gen_jobs.video_parts: the radiance part of each media item, and
    the refusal of media the mode does not read."""
    if mode not in VIDEO_MODE_MEDIA:
        raise ValueError(f"mode: {mode!r} is not a video mode ({', '.join(VIDEO_MODES)})")
    (p_lo, p_hi), (c_lo, c_hi) = VIDEO_MODE_MEDIA[mode]
    if not p_lo <= pictures <= p_hi or not c_lo <= clips <= c_hi:
        want = f"{p_lo}–{p_hi} pictures" if p_lo != p_hi else f"{p_lo} picture" if p_lo else "no pictures"
        want += ", and "
        want += f"{c_lo}–{c_hi} clips" if c_lo != c_hi else f"{c_lo} clip" if c_lo else "no clip"
        raise ValueError(f"mode {mode!r} takes {want} — got {pictures} picture(s) and {clips} clip(s)")
    if mode in ("i2v", "fl2v"):
        return ["first_frame", "last_frame"][: pictures or 1]
    return [f"ref_image_{i + 1}" for i in range(pictures)] + [f"ref_video_{i + 1}" for i in range(clips)]


def image_size(data: bytes):
    """(w, h) from the file's header — png / webp / jpeg — or None. The real
    gen_jobs.image_size, mirrored."""
    try:
        if data[:8] == b"\x89PNG\r\n\x1a\n":
            w, h = struct.unpack(">II", data[16:24])
            return (w, h) if w and h else None
        if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
            if len(data) < 30:  # shorter than any chunk's header + dimension bytes
                return None
            chunk = data[12:16]
            if chunk == b"VP8 ":  # lossy: 3-byte frame tag + 3-byte start code, then 14-bit w/h
                w = int.from_bytes(data[26:28], "little") & 0x3FFF
                h = int.from_bytes(data[28:30], "little") & 0x3FFF
                return (w, h) if w and h else None
            if chunk == b"VP8L":
                b0 = int.from_bytes(data[21:25], "little")
                return ((b0 & 0x3FFF) + 1, ((b0 >> 14) & 0x3FFF) + 1)
            if chunk == b"VP8X":  # extended: 1 flag byte + 3 reserved, then 24-bit (w-1) / 24-bit (h-1)
                w = int.from_bytes(data[24:27], "little") + 1
                h = int.from_bytes(data[27:30], "little") + 1
                return (w, h) if w and h else None
            return None
        if data[:2] == b"\xff\xd8":
            i, n = 2, len(data)
            while i + 4 <= n:
                while i < n and data[i] == 0xFF:
                    i += 1
                if i >= n:
                    return None
                marker = data[i]
                i += 1
                if marker == 0xD9 or marker == 0x01 or 0xD0 <= marker <= 0xD8:
                    continue
                seglen = int.from_bytes(data[i : i + 2], "big")
                if marker in (0xC0, 0xC1, 0xC2, 0xC3, 0xC9, 0xCB, 0xCC, 0xCD, 0xCE, 0xCF):
                    if i + 7 > n:
                        return None
                    h = int.from_bytes(data[i + 3 : i + 5], "big")
                    w = int.from_bytes(data[i + 5 : i + 7], "big")
                    return (w, h) if w and h else None
                if seglen < 2:
                    return None
                i += seglen
            return None
    except (IndexError, struct.error, ValueError):
        return None
    return None


DATA_URL_RE = re.compile(r"\Adata:([-.+a-zA-Z0-9]+/[-.+a-zA-Z0-9]+)?(;base64)?,(.*)\z", re.S)
GEN_LOCK = threading.Lock()
JOBS: dict[str, dict] = {}
ORDER: list[str] = []
ARTS: dict[str, tuple[bytes, str]] = {}  # filename → (bytes, mime)
STAGE: dict[str, float] = {}  # job id → when it entered its current state
GEN_SPAN = {"video": 150.0, "image": 25.0}  # a render's simulated seconds, by kind
SEQ = 0


def art(seed: int, w: int, h: int) -> bytes:
    """A generated picture: a deterministic landscape in a random palette. A
    placeholder that renders in an <img> at any size, no binary assets here."""
    r = random.Random(seed)
    h1, h2 = r.randrange(360), (r.randrange(360) + r.randrange(40, 150)) % 360
    sx, sy = r.randrange(int(w * 0.15), int(w * 0.85)), r.randrange(int(h * 0.12), int(h * 0.4))
    sr = r.randrange(int(w * 0.04), int(w * 0.11))

    def ridge(base: float, amp: float) -> str:
        pts = [(0, h), (w, h)]
        step = max(1, w // 9)
        for x in range(w, -1, -step):
            pts.append((x, int(h * (base + r.uniform(-amp, amp)))))
        return " ".join(f"{x},{y}" for x, y in pts)

    return (
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{w}" height="{h}" viewBox="0 0 {w} {h}">'
        f'<defs><linearGradient id="s" x1="0" y1="0" x2="0" y2="1">'
        f'<stop offset="0" stop-color="hsl({h1},62%,26%)"/><stop offset="1" stop-color="hsl({h2},58%,62%)"/>'
        f'</linearGradient></defs>'
        f'<rect width="{w}" height="{h}" fill="url(#s)"/>'
        f'<circle cx="{sx}" cy="{sy}" r="{sr}" fill="hsl({(h1 + 40) % 360},88%,78%)" opacity="0.92"/>'
        f'<polygon points="{ridge(0.62, 0.09)}" fill="hsl({h2},34%,24%)" opacity="0.75"/>'
        f'<polygon points="{ridge(0.78, 0.06)}" fill="hsl({(h2 + 20) % 360},30%,14%)"/>'
        f'<rect y="{int(h * 0.92)}" width="{w}" height="{int(h * 0.08)}" fill="hsl({h2},24%,9%)"/>'
        f"</svg>"
    ).encode()


def _slug(prompt: str) -> str:
    return prompt.split(",")[0][:44].lower()


def mkjob(
    model: str,
    prompt: str,
    *,
    state: str,
    ago: float,
    enhanced: str | None = None,
    negative: str | None = None,
    enhanced_negative: str | None = None,
    params: dict | None = None,
    slot: str | None = None,
    error: str | None = None,
    progress: int | None = None,
    enhance: bool = True,
    enhance_variant: str | None = None,
    user: str = "piet",
    edit: tuple[int, bool] | None = None,
    cond: tuple[str, int] | tuple[str, int, int] | None = None,
    saved: bool = False,
    tags: list[str] | None = None,
    autotag: bool = False,
    autotag_done: list[str] | None = None,
    sweep: dict | None = None,
) -> dict:
    global SEQ
    SEQ += 1
    jid = f"job-{SEQ:06d}"
    kind = "video" if model == VIDEO else "image"
    created = NOW - ago
    started = created + 4
    took = 480 if kind == "video" else 14
    j = {
        "id": jid,
        "model": model,
        "kind": kind,
        "prompt": prompt,
        "negative_prompt": negative,
        "enhance": enhance,
        "enhance_variant": enhance_variant,
        "params": params if params is not None else {"size": "1344x768", "seed": 1234},
        # set for an edit: (pictures, mask) — the source files are written
        # beside the result below; a conditioned video gets (mode, pictures)
        "edit": None,
        "cond": None,
        "user": user,
        "state": state,
        "slot": slot,
        "enhanced_prompt": enhanced,
        "enhanced_negative": enhanced_negative,
        "progress": progress,
        "error": error,
        "artifact": None,
        "radiance_video_id": f"video_{SEQ:08x}" if kind == "video" and state in ("running", "completed", "canceled") else None,
        "created_at": created,
        "started_at": started if state not in ("queued", "enhancing") else None,
        "finished_at": started + took if state in ("completed", "failed", "canceled") else None,
        "saved": saved,
        "tags": list(dict.fromkeys([*(tags or []), *(autotag_done or [])])),
        # the post-pass this job asked for (None = never marked: no backfill)
        "autotag": (
            gen_jobs._new_autotag()
            if autotag
            else (
                {**gen_jobs._new_autotag(gen_jobs.AUTOTAG_DONE), "model": "Uncensored",
                 "at": started + took, "added": list(autotag_done)}
                if autotag_done is not None
                else None
            )
        ),
        # the fan-out this record is one row of (None = queued on its own)
        "sweep": sweep,
    }
    if edit:
        j["edit"] = put_inputs(jid, edit[0], edit[1], seed=SEQ)
    if cond:
        j["cond"] = put_cond(jid, cond[0], cond[1], cond[2] if len(cond) > 2 else None, seed=SEQ)
    if state == "completed":
        j["artifact"] = put_artifact(j)
    # a seeded live job keeps its wall-clock position — the progress bar
    # continues where it is, it does not restart at zero on the first poll
    if state in ("starting", "running") and j["started_at"] is not None:
        STAGE[jid] = j["started_at"]
    JOBS[jid] = j
    ORDER.append(jid)
    return j


def mp4_bytes(seed: int) -> bytes:
    """A short clip's worth of inert bytes (not decodable — the demo's <video>
    takes the documented error→poster path, like an artifact the age GC took),
    sized like a real render so the record matches the file."""
    return random.Random(seed * 7919 + 1).randbytes(4_200_000 + seed % 3_000_000)


def _pad_svg(svg: bytes, size: int) -> bytes:
    """Grow a placeholder to its recorded size (a dot comment before the root
    close) — the file is what the record says it is, so the download link and
    the archive pack exactly the selection's MiB total."""
    if len(svg) >= size:
        return svg
    return svg[:-6] + b"<!--" + b"." * (size - len(svg) - 7) + b"--></svg>"


def _png(w: int, h: int, seed: int, mask: bool = False) -> bytes:
    """REAL png bytes (zlib + struct, no deps) — the seeded edit sources must
    decode under the record's mime, because the remix re-posts them as
    `data:image/png;base64,…` and a browser will not draw svg bytes under a png
    mime. A mask is alpha-correct: transparent where the picture may change."""
    r = random.Random(seed)
    top = (r.randrange(20, 80), r.randrange(40, 110), r.randrange(90, 160))
    bot = (r.randrange(140, 210), r.randrange(110, 180), r.randrange(90, 150))
    cx, cy = r.randrange(int(w * 0.32), int(w * 0.68)), r.randrange(int(h * 0.3), int(h * 0.7))
    rx, ry = int(w * 0.26), int(h * 0.2)
    rows = []
    for y in range(h):
        t = y / max(1, h - 1)
        if mask:
            # opaque black = comes back as it was, transparent = what the model may repaint (radiance reads the alpha)
            row = bytearray(b"\x00" + b"\x00\x00\x00\xff" * w)
            if abs(y - cy) <= ry:
                dx = int(rx * (1 - ((y - cy) / ry) ** 2) ** 0.5)
                a, b = max(0, cx - dx), min(w, cx + dx + 1)
                row[1 + 4 * a : 1 + 4 * b] = b"\x00\x00\x00\x00" * (b - a)
            rows.append(bytes(row))
        else:
            sky = bytes(int(top[i] + (bot[i] - top[i]) * t) for i in range(3))
            row = bytearray(b"\x00" + sky * w)
            if abs(y - cy) <= ry:
                dx = int(rx * (1 - ((y - cy) / ry) ** 2) ** 0.5)
                a, b = max(0, cx - dx), min(w, cx + dx + 1)
                row[1 + 3 * a : 1 + 3 * b] = b"\xe0\x7a\x24" * (b - a)
            rows.append(bytes(row))
    raw = b"".join(rows)

    def chunk(tag: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)

    ihdr = struct.pack(">IIBBBBB", w, h, 8, 6 if mask else 2, 0, 0, 0)
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr) + chunk(b"IDAT", zlib.compress(raw, 6)) + chunk(b"IEND", b"")


def put_thumb(name: str, seed: int, w: int, h: int) -> str:
    """The picture's thumb, stored the way panel-api stores one: a small webp
    named `<name>-thumb.webp` beside it. A downscaled placeholder here (the
    mock has no image library — stdlib only), the same picture the full file
    shows. Returns the URL the record carries."""
    ARTS[f"{name}-thumb.webp"] = (art(seed, max(16, w // 4), max(16, h // 4)), "image/svg+xml")
    return f"/gen/{name}-thumb.webp"


def put_inputs(jid: str, n: int = 1, mask: bool = False, seed: int = 0, w: int = 1024, h: int = 1024) -> dict:
    """The EDIT block for a seeded job: the pictures an edit worked FROM, under
    the real names (`-in0…`, `-mask`) in the same served map as its result.
    (A created job's inputs come from the request instead — see gen_create.)"""
    images = []
    for i in range(n):
        blob = _png(w, h, seed * 31 + i * 977)
        name = f"{jid}-in{i}"
        ARTS[f"{name}.png"] = (blob, "image/png")
        images.append(
            {"url": f"/gen/{name}.png", "mime": "image/png", "size": len(blob), "thumb": put_thumb(name, seed * 31 + i * 977, w, h)}
        )
    m = None
    if mask:
        blob = _png(w, h, seed + 7, mask=True)
        ARTS[f"{jid}-mask.png"] = (blob, "image/png")
        m = {
            "url": f"/gen/{jid}-mask.png",
            "mime": "image/png",
            "size": len(blob),
            "thumb": put_thumb(f"{jid}-mask", seed + 7, w, h),
        }
    return {"images": images, "mask": m}


def put_cond(jid: str, mode: str, npics: int, nclips: int | None = None, seed: int = 0, w: int = 1024, h: int = 1024) -> dict:
    """A conditioned video's media, the way the real create stores it: job-named
    files, one row per radiance part (the pictures, then the clips in v2v)."""
    parts = video_parts(mode, npics, 1 if (nclips is None and mode == "v2v") else (nclips or 0))
    rows = []
    for i, part in enumerate(parts):
        if part.startswith("ref_video"):
            # not decodable (see mp4_bytes) — the demo's <video> takes the same
            # error path a GC'd artifact does, with sizes the record can show
            blob, mime = mp4_bytes(seed + i), "video/mp4"
        else:
            blob, mime = _png(w, h, seed + i), "image/png"
        fname = f"{jid}-in{i}.{MIME_EXT[mime]}"
        ARTS[fname] = (blob, mime)
        rows.append(
            {
                "part": part,
                "url": f"/gen/{fname}",
                "mime": mime,
                "size": len(blob),
                "thumb": put_thumb(f"{jid}-in{i}", seed + i, w, h) if mime.startswith("image/") else None,
            }
        )
    return {"mode": mode, "parts": rows}


def put_artifact(j: dict) -> dict:
    """Write the job's artifact (and its thumb — every kind gets one) into the
    served map — same names, same URLs the real panel uses. The bytes are
    placeholders grown to their recorded size (see mp4_bytes / _pad_svg), so
    the download link and the archive pack exactly what the record says."""
    w, h = (int(x) for x in str(j["params"].get("size", "1024x1024")).split("x"))
    seed = abs(hash(j["id"] + j["prompt"])) % 100000
    if j["kind"] == "video":
        blob = mp4_bytes(seed)
        ARTS[f"{j['id']}.mp4"] = (blob, "video/mp4")
        thumb = None
        if "nothumb" not in j["prompt"]:  # one row keeps the no-thumbnail path visible
            thumb = put_thumb(j["id"], seed, w, h)
        return {"url": f"/gen/{j['id']}.mp4", "mime": "video/mp4", "size": len(blob), "thumb": thumb}
    svg = _pad_svg(art(seed, w, h), 380_000 + seed % 900_000)
    ext, mime = (".jpg", "image/jpeg") if seed % 3 == 0 else (".png", "image/png")
    ARTS[f"{j['id']}{ext}"] = (svg, "image/svg+xml")
    # the same nothumb door as a video's — a picture row keeps the
    # no-thumbnail fallback (the UI reading the full file) demoed too
    thumb = None if "nothumb" in j["prompt"] else put_thumb(j["id"], seed, w, h)
    return {"url": f"/gen/{j['id']}{ext}", "mime": mime, "size": len(svg), "thumb": thumb}


FOX = "a red fox in fresh snow, morning light"
PINE = "a red fox trotting through a snowy pine forest, snow crunching underfoot"


def gen_models() -> dict:
    """model → {kind, slots, edits, mlen, mlen_min, max_px} — the real
    known_models for the mock's fleet, capabilities included. mlen/mlen_min:
    the longest and shortest BOUNDED pass any slot gives the model. max_px:
    the model's own largest image (the fit's area clamp; 0 = not declared,
    the fit then clamps to the row budget only)."""
    out = {}
    for name in KNOWN_MODELS:
        host = [sl for sl, ms in SLOT_MODELS.items() if name in ms]
        bounds = [slot_bound(sl, name) for sl in host]
        bounded = [b for b in bounds if b > 0]
        out[name] = {
            "kind": KNOWN_MODELS[name],
            "slots": sorted(host),
            "edits": EDITS[name],
            "mlen": max(bounds) if bounds else 0,
            "mlen_min": min(bounded) if bounded else 0,
            "max_px": MAX_PX.get(name, 0),
        }
    return out


def mock_enhance_prompt(model: str, variant: str | None, mode: str) -> tuple[str, bool]:
    """gen_jobs.enhance_prompt against the mock settings (strict, blank =
    unset) — (the instruction, its reply is the {positive, negative} JSON)."""
    sets = (GEN_SETTINGS["enhance"].get("prompts") or {}).get(model) or {}
    p = (sets.get(variant or DEFAULT_VARIANT) or {}).get(mode)
    if isinstance(p, str):  # the pre-split shape
        return p.strip(), False
    if not isinstance(p, dict):
        return "", False
    return (p.get("text") or "").strip(), p.get("json") is True


def mock_enhance_instruction(model: str, variant: str | None, mode: str) -> str:
    return mock_enhance_prompt(model, variant, mode)[0]


def mock_resolve_model(model: str) -> tuple[str, str, str | None]:
    """The real gen_jobs.resolve_model against the mock's entries — same
    purpose-key / exact-name semantics, same error shapes, same third value
    (which purpose key named it, or None)."""
    model = (model or "").strip()
    if model in PURPOSE_KEYS:
        target = (GEN_SETTINGS.get("purposes") or {}).get(model)
        if not target:
            raise ValueError(f"purpose {model!r} is not configured (Gen settings)")
        if target not in KNOWN_MODELS:
            raise ValueError(f"purpose {model!r} points at unknown model {target!r}")
        return target, KNOWN_MODELS[target], model
    if not model:
        raise ValueError("model is required (a purpose key like 'image' or an exact model name)")
    if model not in KNOWN_MODELS:
        avail = ", ".join(sorted(KNOWN_MODELS))
        raise ValueError(f"unknown model {model!r} (known: {avail})")
    return model, KNOWN_MODELS[model], None


def mock_validate_params(kind: str, params: dict) -> dict:
    """The real _gen_validate_params, shape-only: radiance stays the authority
    on ranges (an out-of-range seconds lands in the job record, not here)."""
    out: dict = {}
    allowed = {"size", "seed"} if kind == "image" else {"latent_upscale", "seconds", "size", "seed"}
    for k, v in (params or {}).items():
        if k not in allowed:
            raise ValueError(f"params.{k}: not a field for a {kind} job (allowed: {', '.join(sorted(allowed))})")
        if k == "size":
            if v == "fit":
                # the edit's auto-frame — resolved to a literal at create
                if kind != "image":
                    raise ValueError(
                        'params.size "fit" belongs to an image edit (it fits a frame to a source picture)'
                    )
            elif not isinstance(v, str) or not SIZE_RE.match(v):
                raise ValueError('params.size: want "WIDTHxHEIGHT" like 1344x768')
            out["size"] = v
        elif k == "seed":
            if not isinstance(v, int) or isinstance(v, bool) or v < -1:
                raise ValueError("params.seed: want an integer ≥ -1 (-1 = random)")
            out["seed"] = v
        elif k == "seconds":
            if isinstance(v, bool) or not isinstance(v, (int, float)) or not float(v) > 0:
                raise ValueError("params.seconds: want a positive number of seconds")
            out["seconds"] = float(v)
        elif k == "latent_upscale":
            if isinstance(v, bool) or not isinstance(v, (int, float)) or not float(v) > 0:
                raise ValueError("params.latent_upscale: want a positive number (the upscale factor)")
            out["latent_upscale"] = float(v)
    return out


def mock_validate_settings(s: dict) -> tuple[dict, list[str]]:
    """The real gen_jobs.validate_settings against the mock fleet — atomic
    (errors non-empty → nothing applied). A PUT is the whole file; the UI's
    save is a PATCH over it (gen_jobs.merge_settings), which lands here as the
    merged document."""
    errors: list[str] = []
    out = {
        "purposes": {},
        "enhance": {"enabled": True, "prompts": {}, "instance": "gpu-writer", "model": "Writer"},
        "autotag": {"enabled": True, "instance": "gpu-writer", "model": "Uncensored"},
        "negative": {},
        "gc_days": 14,
    }
    if not isinstance(s, dict):
        return out, ["settings must be a JSON object"]
    purp_in = s.get("purposes", {})
    if not isinstance(purp_in, dict):
        errors.append("purposes must be an object")
    else:
        for k, v in purp_in.items():
            if k not in PURPOSE_KEYS:
                errors.append(f"unknown purpose {k!r} (want one of: {', '.join(PURPOSE_KEYS)})")
                continue
            if not isinstance(v, str) or not MODEL_NAME_RE.match(v):
                errors.append(f"purposes.{k}: bad model name {v!r}")
                continue
            if v in PURPOSE_KEYS:
                errors.append(f"purposes.{k}: {v!r} is a reserved purpose key, not a model name")
                continue
            if v not in KNOWN_MODELS:
                errors.append(f"purposes.{k}: unknown model {v!r} (not hosted by any gen slot)")
                continue
            want = "video" if k == "video" else "image"
            if KNOWN_MODELS[v] != want:
                errors.append(f"purposes.{k}: {v!r} is a {KNOWN_MODELS[v]} model, not a {want} model")
                continue
            # the edit purpose names a model that must READ pictures — the real
            # server checks radiance's answer, unprobed (None) stays allowed
            if k == "edit" and EDITS.get(v) is False:
                errors.append(f"purposes.edit: {v!r} refuses /v1/images/edits (radiance says it reads no pictures) — pick an edit-capable model")
                continue
            out["purposes"][k] = v
    enh_in = s.get("enhance", {})
    if not isinstance(enh_in, dict):
        errors.append("enhance must be an object")
    else:
        out["enhance"]["enabled"] = bool(enh_in.get("enabled", out["enhance"]["enabled"]))
        prompts_in = enh_in.get("prompts", {})
        if not isinstance(prompts_in, dict):
            errors.append("enhance.prompts must be an object (model → variant → mode → instruction)")
        else:
            for k, v in prompts_in.items():
                if k not in KNOWN_MODELS:
                    errors.append(
                        f"enhance.prompts: unknown gen model {k!r} (matches no deployed gen model — copy or delete it in the Gen tab's enhancement prompts)"
                    )
                    continue
                if not isinstance(v, dict):
                    errors.append(f"enhance.prompts.{k}: must be an object (variant → mode → instruction)")
                    continue
                modes_ok = IMAGE_PROMPT_MODES if KNOWN_MODELS[k] == "image" else VIDEO_PROMPT_MODES
                variants: dict[str, dict[str, dict]] = {}
                for vn, vm in v.items():
                    if not isinstance(vn, str) or not VARIANT_RE.match(vn):
                        errors.append(f"enhance.prompts.{k}: bad variant name {vn!r} (letters, digits, hyphens; ≤32)")
                        continue
                    if not isinstance(vm, dict):
                        errors.append(f"enhance.prompts.{k}.{vn}: must be an object (mode → instruction)")
                        continue
                    modes: dict[str, dict] = {}
                    for mk, mv in vm.items():
                        if mk not in modes_ok:
                            errors.append(
                                f"enhance.prompts.{k}.{vn}: mode {mk!r} is not one of a {KNOWN_MODELS[k]} model's modes ({', '.join(modes_ok)})"
                            )
                            continue
                        # both stored shapes (gen_jobs.parse_prompt_entry): a bare string is the pre-split one
                        if isinstance(mv, dict) and not isinstance(mv.get("text"), str):
                            errors.append(f"enhance.prompts.{k}.{vn}.{mk}.text: must be a string")
                            continue
                        if isinstance(mv, dict) and not isinstance(mv.get("json", False), bool):
                            errors.append(f"enhance.prompts.{k}.{vn}.{mk}.json: must be true or false")
                            continue
                        text = mv["text"] if isinstance(mv, dict) else mv
                        if not isinstance(text, str):
                            errors.append(f"enhance.prompts.{k}.{vn}.{mk}: must be a non-blank string or a {{text, json}} object")
                            continue
                        if not text.strip():
                            errors.append(f"enhance.prompts.{k}.{vn}.{mk}: must be a non-blank string (clear the field to unset)")
                            continue
                        modes[mk] = {"text": text, "json": isinstance(mv, dict) and mv.get("json") is True}
                    if modes:
                        variants[vn] = modes
                if variants:
                    out["enhance"]["prompts"][k] = variants
        inst = enh_in.get("instance", out["enhance"]["instance"])
        mdl = enh_in.get("model", out["enhance"]["model"])
        # the mock's one instance (the real thing: any deployed gpu-* with the named llm entry)
        if not isinstance(inst, str) or inst != "gpu-writer":
            errors.append(f"enhance.instance: {inst!r} is not a deployed gpu-* instance")
        elif not isinstance(mdl, str) or mdl not in ("Writer", "Uncensored"):
            errors.append(
                f"enhance.model: {inst!r} hosts no llm model {mdl!r} (its llm entries: Writer, Uncensored)"
            )
        else:
            out["enhance"]["instance"] = inst
            out["enhance"]["model"] = mdl
    at_in = s.get("autotag", {})
    if not isinstance(at_in, dict):
        errors.append("autotag must be an object")
    else:
        out["autotag"]["enabled"] = bool(at_in.get("enabled", out["autotag"]["enabled"]))
        inst = at_in.get("instance", out["autotag"]["instance"])
        mdl = at_in.get("model", out["autotag"]["model"])
        if not isinstance(inst, str) or inst != "gpu-writer":
            errors.append(f"autotag.instance: {inst!r} is not a deployed gpu-* instance")
        elif not isinstance(mdl, str) or mdl not in ("Writer", "Uncensored"):
            errors.append(f"autotag.model: {inst!r} hosts no llm model {mdl!r} (its llm entries: Writer, Uncensored)")
        else:
            out["autotag"]["instance"] = inst
            out["autotag"]["model"] = mdl
    neg_in = s.get("negative", out["negative"])
    if not isinstance(neg_in, dict):
        errors.append("negative must be an object (model name → true/false)")
    else:
        for k, v in neg_in.items():
            if k not in KNOWN_MODELS:
                errors.append(f"negative: unknown gen model {k!r} (matches no deployed gen model)")
                continue
            if not isinstance(v, bool):
                errors.append(f"negative.{k}: must be a boolean")
                continue
            out["negative"][k] = v
    gc = s.get("gc_days", out["gc_days"])
    if not isinstance(gc, int) or isinstance(gc, bool) or not 1 <= gc <= 365:
        errors.append("gc_days must be an integer 1-365")
    else:
        out["gc_days"] = gc
    return out, errors


def gen_seed() -> None:
    mkjob(IMAGE, "a lighthouse at dusk, oil painting", state="completed", ago=86400 * 3 + 900,
          enhanced="a lighthouse at dusk seen from the seawall, oil painting, impasto waves, warm lamp cutting cold blue haze, 35 mm, golden hour",
          params={"size": "1024x1024", "seed": 7}, saved=True, tags=["landscape", "golden-hour"],
          # the post-pass already ran on it: the vocabulary it selected is on
          # the record, and `added` says which names IT contributed (the chips
          # wear the auto mark)
          autotag_done=["landscape", "golden-hour"])
    mkjob(VIDEO, PINE, state="completed", ago=86400 * 2 + 120, tags=["fox", "snow"],
          enhanced="a red fox trots through a snowy pine forest, low morning sun raking the trunks, snow spraying under its paws, handheld tracking shot at fox height, 35 mm, shallow depth of field; soundscape: wind in the branches, snow crunching, distant jays",
          params={"size": "1344x768", "seconds": 5, "seed": 21})
    mkjob(IMAGE, FOX, state="completed", ago=86400 * 2 + 3000, params={"size": "1024x1024", "seed": -1})
    mkjob(VIDEO, "a lighthouse beam sweeping over a storm sea, nothumb", state="completed", ago=86400 + 400,
          enhanced="a lighthouse beam sweeps a storm sea at night, spray tearing off the breakwater, locked-off wide shot, 24 mm, cold moonlight, the lamp warm; soundscape: surf, wind, gulls",
          params={"size": "1344x768", "seconds": 8, "seed": 404})
    mkjob(IMAGE, "a cubist guitar on a velvet table", state="failed", ago=86400 + 60,
          error="image generation failed: HTTP 400: size 2400x2400 exceeds the model's 2048x2048 (16384 latent tokens)",
          params={"size": "2400x2400", "seed": 9}, enhance=False)
    mkjob(IMAGE, "a copper teapot, product shot, softbox light", state="completed", ago=3600 * 20,
          params={"size": "1536x1024", "seed": 500}, enhance=False, tags=["product"],
          autotag_done=["product", "cinematic"])
    mkjob(VIDEO, PINE + " (vertical)", state="canceled", ago=3600 * 6,
          error="canceled", params={"size": "768x1344", "seconds": 10, "seed": 12})
    mkjob(IMAGE, "a workshop bench at 6 am, dust in the light", state="completed", ago=3600 * 5,
          tags=["interior"],
          enhanced="a carpenter's workshop bench at 6 am, hand tools laid out, dust motes in a low window shaft of light, 50 mm, natural light, muted warm grade, quiet",
          params={"size": "1536x1024", "seed": 88})
    mkjob(IMAGE, "an aurora over a frozen lake, reflections", state="completed", ago=3600 * 4,
          saved=True, tags=["landscape", "night"], autotag_done=["landscape", "night"],
          enhanced="an aurora over a frozen lake, green and violet curtains mirrored in clear ice, foreground of cracked ice, 14 mm, long exposure, deep blue night, crisp",
          params={"size": "1344x768", "seed": 31337})
    # a pass that FAILED — the reply was not a list, so nothing was stored and
    # the record says why (re-marking is the only retry: there is no automatic
    # one, the picture is already generated)
    failed_pass = mkjob(IMAGE, "a fisherman mending a net at the harbour wall", state="completed", ago=3600 * 7,
                        params={"size": "1344x768", "seed": 606}, autotag=True)
    failed_pass["autotag"] = {
        **gen_jobs._new_autotag(gen_jobs.AUTOTAG_FAILED),
        "model": "Uncensored",
        "at": NOW - 3600 * 6,
        "error": "tag reply is not a list of tag names (reply: 'a weathered fisherman mends a net, warm light')",
    }
    # the EDIT rows: each record carries the picture it read (before/after,
    # archive) under the real names
    mkjob(EDIT, "put a red knitted scarf on the fox", state="completed", ago=3600 * 3 + 900,
          saved=True, tags=["fox"],
          enhanced="put a red knitted scarf on the fox, wrapped once around its neck, wool texture matching the snow light, leave the snow, the pose and the fur unchanged",
          params={"size": "896x896", "seed": 4100}, edit=(1, True))
    # frames that FIT the tp1 pass once a reference is paid for
    # (~4600 + the prompt) — the seeded rows stay physically possible.
    mkjob(EDIT, "make it night and add a full moon", state="completed", ago=3600 * 2 + 45,
          enhanced="make the scene night under a low full moon, cool blue key light from the upper right, keep the subject, framing and materials unchanged",
          params={"size": "1024x768", "seed": -1}, edit=(1, False))
    # a pass no tp1 card holds (14072 rows — past the tp1 line): routed to the long-pass
    # seat by its row cost
    mkjob(EDIT, "relight this bench as a rainy night scene, keep the composition", state="completed",
          ago=3600 * 2 + 900,
          enhanced="a wet park bench under streetlight on a rainy night, sodium and LED sources, puddle mirrors, keep the framing and the bench unchanged, 35 mm",
          params={"size": "1536x1536", "seed": 707}, edit=(1, False), slot="gpu-gentp2")
    # a failed edit — and NOT a budget one (over-long passes are refused at the
    # door now): a slot-side failure at submit
    mkjob(EDIT, "swap the teapot for a copper one", state="failed", ago=3600 * 2,
          error="image edit failed: HTTP 500: vae decode on gpu-gentp2 died mid-pass (the slot restarted) — queue it again",
          params={"size": "1536x1024", "seed": 88}, edit=(1, False), slot="gpu-gentp2")
    # a conditioned video: the record carries the media its mode read under the
    # real part names
    mkjob(VIDEO, "same fox, now trotting toward the camera through the drifts", state="completed",
          ago=3600 * 1 + 900,
          enhanced="the red fox trots toward the camera through knee-deep drifts, snow spraying with each step, "
                   "low tracking shot, 50 mm, morning light raking the fur; soundscape: crunching snow, breath, wind",
          params={"size": "1344x768", "seconds": 5, "seed": 21}, cond=("i2v", 1))
    mkjob(VIDEO, "the fox reaches the pine at the end of the clearing and looks up", state="completed",
          ago=3600 * 1 + 300,
          enhanced="the fox reaches a snow-laden pine at the end of the clearing and tilts its head up, snow "
                   "shaking loose from the branch; 35 mm, golden hour; soundscape: branch creak, snow falling, birds",
          params={"size": "1344x768", "seconds": 6, "seed": 5}, cond=("fl2v", 2))
    mkjob(VIDEO, "the same fox, re-rendered in a blizzard", state="completed", ago=3600 * 1 + 120,
          params={"size": "1344x768", "seconds": 5, "seed": 99}, cond=("v2v", 1), slot="gpu-gentp2")
    # the machine-namespace job: the servitor queued it through /machine/gen —
    # the card carries the machine badge (the machine door sees only this job;
    # the operator's view sees everything, including it)
    mkjob(EDIT, "desaturate the sea and warm the sky, keep everything else", state="completed",
          ago=3600 * 2 + 300, user="machine",
          params={"size": "1344x768", "seed": -1}, edit=(1, False))
    mkjob(IMAGE, "a robot barista mid-pour, cinematic", state="completed", ago=3600 * 3,
          enhanced="a robot barista mid-pour in a small café, steam curling over the cup, 85 mm macro, rim light, shallow depth of field, cinematic teal grade, cosy",
          # Krea2's set replies {positive, negative} — the rendered negative is the rewrite's, not the typed one
          negative="cartoonish, clutter", enhanced_negative="extra limbs, text, watermark, oversaturated colour",
          params={"size": "1024x1024", "seed": 2024}, tags=["product", "cinematic"])
    mkjob(VIDEO, "a paper boat drifting down a rain-filled gutter", state="completed", ago=3600 * 2,
          enhanced="a paper boat drifts down a rain-filled gutter past fallen leaves, low water-level follow shot, 50 mm, overcast light, grey city bokeh; soundscape: steady rain, traffic hum, a passing bicycle",
          params={"size": "1344x768", "seconds": 5, "seed": 6})
    # more conditioned videos: a pinned frame, a pair of them, a source clip
    # beside a reference picture
    mkjob(VIDEO, "same fox, now trotting toward the camera through the drifts", state="completed",
          ago=3600 * 2 - 600,
          enhanced="the red fox trots toward the camera through knee-deep drifts, snow spraying with each step, "
                   "low tracking shot, 50 mm, morning light raking the fur; soundscape: crunching snow, breath, wind",
          params={"size": "1344x768", "seconds": 5, "seed": 21}, cond=("i2v", 1))
    mkjob(VIDEO, "the fox reaches the pine at the end of the clearing and looks up", state="completed",
          ago=3600 * 2 - 1200,
          enhanced="the fox reaches a snow-laden pine at the end of the clearing and tilts its head up, snow shaking "
                   "loose from the branch; 35 mm, golden hour; soundscape: branch creak, falling snow, distant birds",
          params={"size": "1344x768", "seconds": 6, "seed": 5}, cond=("fl2v", 2))
    mkjob(VIDEO, "the same clip re-rendered as a paper cutout animation", state="completed",
          ago=3600 * 2 - 1800,
          enhanced="the same walk re-rendered as layered paper cutouts, joints of folded card, hard shadows from a "
                   "single bulb; soundscape: card rustling, stop-motion clicks",
          params={"size": "1344x768", "seconds": 5, "seed": 99}, cond=("v2v", 1, 2), slot="gpu-gentp2")
    # a queued i2v: the mode's frame is already attached and waiting for a slot
    mkjob(VIDEO, "the camera follows the fox to the frozen lake", state="queued", ago=4,
          params={"size": "1344x768", "seconds": 5, "seed": -1}, cond=("i2v", 1))
    # — the live end: one rendering, one enhancing, two queued
    mkjob(VIDEO, "a train of cargo containers climbing a mountain pass at dawn", state="running", ago=90,
          enhanced="a freight train of stacked cargo containers climbs a mountain pass at dawn, slow aerial parallel tracking shot, 70 mm, low golden sun along the viaduct, mist in the valley; soundscape: diesel rhythm, rail joints, wind",
          params={"size": "1344x768", "seconds": 8, "seed": 77},
          slot="gpu-gentp2", progress=57)
    mkjob(IMAGE, "a bowl of blood oranges on marble", state="queued", ago=70,
          negative="mould, flies, plastic fruit",
          params={"size": "1024x1024", "seed": 900}, autotag=True)
    enh = mkjob(IMAGE, "a crow on a snow-covered fence, winter morning", state="enhancing", ago=25,
                params={"size": "1344x768", "seed": -1})
    STAGE[enh["id"]] = time.time() - 1.0  # mid-rewrite when the first poll lands
    mkjob(VIDEO, "waves breaking on a black-sand beach from behind", state="queued", ago=6,
          params={"size": "1344x768", "seconds": 5, "seed": -1})
    mkjob(IMAGE, FOX + ", 35 mm", state="queued", ago=2, params={"size": "1024x1024", "seed": -1})
    # a queued edit: the slot it lands on has to park Krea 2 out first (one
    # model per card at a time)
    mkjob(EDIT, "remove the power lines from the roofline", state="queued", ago=1,
          params={"size": "1024x768", "seed": -1}, edit=(1, True))


def enhance_of(j: dict) -> str:
    """The canned rewrite — the shape is what the tab needs, not the words."""
    if j["kind"] == "video":
        return (
            f"{j['prompt'].rstrip('.')}, low tracking shot at ground level, 35 mm, shallow depth of field, "
            "golden-hour light raking across the frame; soundscape: ambient wind, foley of every footfall, "
            "distant birdsong, no music"
        )
    if j["model"] == EDIT:
        return (
            f"{j['prompt'].rstrip('.')}, keeping the picture's framing, subject and lighting exactly as they are"
        )
    return (
        f"{j['prompt'].rstrip('.')}, editorial product photography, 90 mm macro, single soft window light, "
        "shallow depth of field, muted natural palette"
    )


def enhance_negative_of(j: dict) -> str | None:
    """The negative the JSON-mode rewrite brings back — only for a prompt set
    whose flag is on (gen_jobs.parse_enhance_reply's split, canned here)."""
    if not mock_enhance_prompt(j["model"], j.get("enhance_variant"), j_mode_of(j))[1]:
        return None
    return "extra limbs, warped paws, text, watermark, oversaturated colour, HDR halo"


def prompt_mode_of(kind: str, editing: bool, vmode: str = "t2v") -> str:
    """gen_jobs.prompt_mode: a video job IS its conditioning mode (t2v spells it
    `video`); an image job that reads pictures is an `edit`."""
    if kind == "video":
        return "video" if vmode == "t2v" else vmode
    return "edit" if editing else kind


def j_mode_of(j: dict) -> str:
    """gen_jobs.job_mode — the prompt mode off the record."""
    if j.get("edit"):
        return "edit"
    return prompt_mode_of(j["kind"], False, (j.get("cond") or {}).get("mode") or "t2v")


def _claim(j: dict) -> None:
    # the real scheduler's two rules: the ROW COST picks the slots that can
    # take the pass (cheapest seat first), and ONE MODEL PER SLOT says whether
    # that seat is free right now
    refs = len(((j.get("edit") or {}).get("images")) or [])
    cands = candidate_slots(j["model"], j["kind"], j.get("params") or {}, refs)
    free = [
        s
        for s in cands
        if not any(
            o["slot"] == s and o["state"] in ("starting", "loading", "running") and o["model"] != j["model"]
            for o in JOBS.values()
        )
    ]
    if not free:
        # the one-model rule: the flights drain, the model switches once, the
        # job runs — the normal queue, no say-so
        return
    j["error"] = None
    j["slot"] = free[int(j["id"][4:]) % len(free)]
    j["state"] = "starting"
    STAGE[j["id"]] = time.time()


def gen_eta(j: dict) -> float | None:
    """The mock's stand-in for the tail's estimate, on the in-flight rows only
    (gen_jobs' note — a card never carries one): the simulated span's
    remaining share. An image has no progress to stand on, like a real one."""
    p = j.get("progress")
    if j["state"] != "running" or j["kind"] != "video" or p is None:
        return None
    return round(max(0.0, GEN_SPAN["video"] * (1 - p / 100.0)), 1)


def gen_advance() -> None:
    """Advance every non-terminal job by wall-clock time (the tab's poll drives
    it — no threads, and the mock never needs an idle tick)."""
    now = time.time()
    for j in list(JOBS.values()):
        st = j["state"]
        t = STAGE.get(j["id"], now)
        if st in ("completed", "failed", "canceled"):
            continue
        if st == "queued":
            if now - j["created_at"] < 4:
                continue
            if j["enhance"] and not j["enhanced_prompt"]:
                j["state"] = "enhancing"
                STAGE[j["id"]] = now
            else:
                _claim(j)
        elif st == "enhancing":
            if now - t < 6:
                continue
            j["enhanced_prompt"] = enhance_of(j)
            # the JSON-mode rewrite splits a negative out of the reply
            j["enhanced_negative"] = enhance_negative_of(j)
            _claim(j)
        elif st == "starting":
            if now - t < 4:
                continue
            j["state"] = "running"
            j["started_at"] = now
            j["progress"] = 0 if j["kind"] == "video" else None
            STAGE[j["id"]] = now
        elif st == "running":
            span = GEN_SPAN[j["kind"]]
            p = (now - t) / span * 100
            if p >= 100:
                j["progress"] = None
                j["state"] = "completed"
                j["finished_at"] = now
                j["error"] = None
                j["artifact"] = put_artifact(j)
                STAGE.pop(j["id"], None)
            elif j["kind"] == "video":
                j["progress"] = max(0, int(p))


def mock_tag_select(j: dict, vocab: dict) -> list[str]:
    """The canned selection — SELECT-ONLY, like the real parse_tag_reply: names
    out of the store's own vocabulary, and only the ones the prompt actually
    mentions (a pass that finds nothing adds nothing, which is what the real
    instruction asks for). The words are canned here; the real pass asks the
    target and normalizes whatever comes back through the same rule."""
    have = tag_list(j)
    text = j["prompt"].lower()
    hits = [t for t in vocab if t not in have and (t in text or t.replace("-", " ") in text)]
    return hits[:3]


def gen_autotag_pass(now: float, vocab: dict) -> None:
    """The post-pass, simulated: a MARKED picture waits a beat (the runner's own
    clock — it never runs while something is in flight, and the demo's queue is
    never idle), then the selection lands on the record. The job keeps its
    `completed` state throughout: a pass writes curation, not run state."""
    for j in JOBS.values():
        at = j.get("autotag")
        if not gen_jobs.autotag_due(j) or now - (j.get("finished_at") or now) < 4:
            continue
        names = mock_tag_select(j, vocab)
        keep = tag_list(j) + [n for n in names if n not in tag_list(j)]
        j["tags"] = keep
        at.update(state=gen_jobs.AUTOTAG_DONE, model=GEN_SETTINGS["autotag"]["model"], at=now, added=names, error=None)


def gen_view() -> dict:
    now = time.time()
    with GEN_LOCK:
        gen_advance()
        jobs = [JOBS[i] for i in ORDER if i in JOBS]
        active = [{**j, "eta_s": gen_eta(j)} for j in jobs if j["state"] not in ("completed", "failed", "canceled")]
        counts = {
            "all": len(jobs),
            "active": len(active),
            "image": sum(1 for j in jobs if j["kind"] == "image"),
            "video": sum(1 for j in jobs if j["kind"] == "video"),
            "edit": sum(1 for j in jobs if j.get("edit")),
            "failed": sum(1 for j in jobs if j["state"] in ("failed", "canceled")),
            "saved": sum(1 for j in jobs if j.get("saved")),
            "saved_bytes": sum(((j.get("artifact") or {}).get("size") or 0) for j in jobs if j.get("saved")),
        }
        vocab: dict[str, int] = {}
        for j in jobs:
            for t in tag_list(j):
                vocab[t] = vocab.get(t, 0) + 1
        gen_autotag_pass(now, dict(sorted(vocab.items(), key=lambda kv: (-kv[1], kv[0]))))
        busy = {j["slot"] for j in JOBS.values() if j["state"] in ("starting", "loading", "running")}
    # a down instance has no live container — the real instance rows carry
    # container=None + ip="" in that case (the ip comes from the container)
    t2_up = "gpu-gentp2" in busy
    slots = [
        {
            "name": "gpu-gentp1a", "display": "Gen TP1-A", "cards": 1,
            "assigned": [5], "holding": [5], "running": True,
            "container": CONTAINER_IDS["gpu-gentp1a"], "ip": "172.18.0.7",
            # the parking pair on one card
            "models": SLOT_MODELS["gpu-gentp1a"], "mlens": SLOT_MLEN["gpu-gentp1a"],
            "status": {"state": "running", "stops": [], "blockers": [], "busy": "gpu-gentp1a" in busy},
        },
        {
            "name": "gpu-gentp1b", "display": "Gen TP1-B", "cards": 1,
            "assigned": [6], "holding": [6], "running": True,
            "container": CONTAINER_IDS["gpu-gentp1b"], "ip": "172.18.0.8",
            "models": SLOT_MODELS["gpu-gentp1b"], "mlens": SLOT_MLEN["gpu-gentp1b"],
            "status": {"state": "running", "stops": [], "blockers": [], "busy": "gpu-gentp1b" in busy},
        },
        {
            "name": "gpu-gentp2", "display": "Gen TP2", "cards": 2,
            "assigned": [5, 6], "holding": [5, 6] if t2_up else None,
            "running": t2_up,
            "container": CONTAINER_IDS["gpu-gentp2"] if t2_up else None,
            "ip": "172.18.0.9" if t2_up else "",
            # the LONG-PASS seat: the video model + NoctQ-V4 at tp 2 (the bound
            # mirrors the config), for the passes a tp1 card cannot hold
            "models": SLOT_MODELS["gpu-gentp2"], "mlens": SLOT_MLEN["gpu-gentp2"],
            "status": {
                "state": "running" if t2_up else "down-idle-stops",
                "stops": [] if t2_up else ["gpu-gentp1a", "gpu-gentp1b"],
                "blockers": [],
                "busy": t2_up,
            },
        },
    ]
    return {
        "slots": slots,
        "instances": [
            # the writer's instance row, the real build_instances shape
            {"name": "gpu-writer", "display": "Writer", "cards": 1,
             "assigned": [4], "holding": [4], "running": True,
             "container": CONTAINER_IDS["gpu-writer"], "ip": "172.18.0.6",
             "models": {}, "llms": ["Writer", "Uncensored"]},
        ],
        "enhance_target": {
            "instance": GEN_SETTINGS["enhance"]["instance"], "model": GEN_SETTINGS["enhance"]["model"],
            "running": True, "ip": "172.18.0.6", "ok": True, "reason": "",
        },
        "autotag_target": {
            "instance": GEN_SETTINGS["autotag"]["instance"], "model": GEN_SETTINGS["autotag"]["model"],
            "running": True, "ip": "172.18.0.6", "ok": True, "reason": "",
        },
        "active": active,
        "counts": counts,
        "models": gen_models(),
        # the row model the chips price a frame with — gen_jobs' constants
        "row_model": {"row_px": ROW_PX, "ref_rows": REF_ROWS, "prompt_rows": PROMPT_ROWS},
        "purposes": GEN_SETTINGS["purposes"],
        "enhance": GEN_SETTINGS["enhance"],
        "autotag": GEN_SETTINGS["autotag"],
        "negative": GEN_SETTINGS["negative"],
        "gc_days": GEN_SETTINGS["gc_days"],
        "tags": dict(sorted(vocab.items(), key=lambda kv: (-kv[1], kv[0]))[:GEN_TAG_VOCAB]),
    }


class HttpError(ValueError):
    """A ValueError carrying the real endpoint's status (413 for the picture
    size door, 422 for a body field of the wrong type, 400 for the rest) —
    the demo shows the real code."""

    def __init__(self, detail: str, status: int = 400) -> None:
        super().__init__(detail)
        self.status = status


def picture_magic(data: bytes):
    """The real _picture_magic, as the sniffed mime: png / jpeg / webp else
    None — the stored extension and the browser's <img> both follow the bytes."""
    if data[:4] == b"\x89PNG":
        return "image/png"
    if data[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return None


def clip_magic(data: bytes):
    """The real _clip_magic: matroska/webm or an ISO base-media `ftyp` box."""
    if data[:4] == b"\x1a\x45\xdf\xa3":
        return "video/webm"
    if len(data) >= 12 and data[4:8] == b"ftyp":
        return "video/mp4"
    return None


# The doors' wording per media kind: (allowed mimes, magic, format phrase,
# over-cap phrase, wrong-bytes phrase) — mirrors the real endpoint's
PIC_OVER = (
    f"an edit's picture is at most {EDIT_MAX_BYTES // 1048576} MiB "
    "(the model resamples it to its 1024x1024 reference area anyway)"
)
PIC_WRONG = "a png, jpeg or webp picture"
MEDIA_DOORS = {
    "pic": (frozenset(EDIT_MIME_EXT), picture_magic, "an edit format", PIC_OVER, PIC_WRONG),
    "mask": (EDIT_MASK_MIMES, picture_magic, "a mask format", PIC_OVER, PIC_WRONG),
    "clip": (
        frozenset({"video/mp4", "video/webm"}),
        clip_magic,
        "a clip format",
        f"a source clip is at most {CLIP_MAX_BYTES // 1048576} MiB (the model resamples it to 256 px and 289 frames anyway)",
        "an mp4 or webm clip",
    ),
}


def mock_media_parse(images, mask, clips=None):
    """The real create endpoint's media doors, in its order (a bad picture is
    reported before an over-budget pass). Nothing is stored yet — the real
    endpoint writes the files only once every check has passed. Returns
    (pictures, mask, clips) as (bytes, sniffed-mime) pairs."""
    pairs = [(f"images[{i}]", ref, "pic") for i, ref in enumerate(images or [])]
    if mask:
        pairs.append(("mask", mask, "mask"))
    for i, ref in enumerate(clips or []):
        pairs.append((f"clips[{i}]", ref, "clip"))

    def one(ref, field, kind_of):
        # the real _gen_read_data_url / _gen_read_clip's wording, field name included
        allowed, magic, kind_word, over, wrong = MEDIA_DOORS[kind_of]
        if not isinstance(ref, str) or not ref:
            raise ValueError(f"{field}: want a data: URL")
        m = DATA_URL_RE.match(ref)
        if not m:
            raise ValueError(f"{field}: want a data:image/…;base64,… URL")
        mime = (m.group(1) or "").lower()
        if mime not in allowed:
            raise ValueError(f"{field}: {mime or 'no mime'} is not {kind_word} (want: {', '.join(sorted(allowed))})")
        if not m.group(2):
            raise ValueError(f"{field}: the data URL must be base64")
        try:
            raw = base64.b64decode(m.group(3), validate=True)
        except Exception:  # bad base64 is one user-facing error
            raise ValueError(f"{field}: bad base64") from None
        if not raw:
            raise ValueError(f"{field}: empty file")
        if len(raw) > (CLIP_MAX_BYTES if kind_of == "clip" else EDIT_MAX_BYTES):
            raise HttpError(f"{field}: {len(raw) / 1048576:.1f} MiB — {over}", 413)
        stored = magic(raw)
        if stored is None:
            raise ValueError(f"{field}: these bytes are not {wrong}")
        # the stored mime/extension come from the bytes' magic, like the real door
        return raw, stored

    imgs = [one(ref, f"images[{i}]", "pic") for i, ref in enumerate(images or [])]
    m = one(mask, "mask", "mask") if mask else None
    c = [one(ref, f"clips[{i}]", "clip") for i, ref in enumerate(clips or [])]
    return imgs, m, c


def mock_media_store(jid: str, block: str, parsed, parts: list[str]) -> dict:
    """The real create endpoint's store step — after every check has passed, the
    bytes land beside the queued job under the job's own names (a refused job
    never leaves files behind). An edit gets {images, mask}; a video mode gets
    {mode, parts}, each row naming the radiance part it is sent as."""
    imgs_parsed, mask_parsed, clips_parsed = parsed

    def put(name: str, raw_mime) -> dict:
        raw, mime = raw_mime
        fname = f"{name}.{MIME_EXT[mime]}"
        ARTS[fname] = (raw, mime)
        # no thumb: the mock has no image library to shrink the browser's bytes with
        return {"url": f"/gen/{fname}", "mime": mime, "size": len(raw), "thumb": None}

    if block == "edit":
        return {
            "images": [put(f"{jid}-in{i}", p) for i, p in enumerate(imgs_parsed)],
            "mask": put(f"{jid}-mask", mask_parsed) if mask_parsed else None,
        }
    files = [*imgs_parsed, *clips_parsed]
    return {
        "mode": block,
        "parts": [
            {**put(f"{jid}-in{i}", p), "part": part}
            for i, (p, part) in enumerate(zip(files, parts, strict=True))
        ],
    }


def mock_edit_store(jid: str, parsed) -> dict:
    """The edit block's store step."""
    return mock_media_store(jid, "edit", parsed, [])


SLOT_DISPLAY = {"gpu-gentp1a": "Gen TP1-A", "gpu-gentp1b": "Gen TP1-B", "gpu-gentp2": "Gen TP2"}


def gen_create(body: dict) -> dict:
    """Like the real POST /api/gen/jobs: everything validated before anything
    is queued (the real endpoint's statuses and messages — a body field of
    the wrong type is its Pydantic door's 422, the rest 400s); an EDIT (a
    request that brings `images`) is gated the same way."""
    prompt_in = body.get("prompt")
    if prompt_in is not None and not isinstance(prompt_in, str):
        raise HttpError("prompt: must be a string", 422)
    prompt = (prompt_in or "").strip()
    if not prompt:
        raise ValueError("prompt is required")
    # blank/absent stores None, like the real API
    neg_in = body.get("negative_prompt")
    if neg_in is not None and not isinstance(neg_in, str):
        raise HttpError("negative_prompt: must be a string", 422)
    negative = (neg_in or "").strip() or None
    model, kind, purpose = mock_resolve_model(body.get("model"))
    enhance_in = body.get("enhance")
    enhance = bool(enhance_in) if enhance_in is not None else bool(GEN_SETTINGS["enhance"]["enabled"])
    variant = (body.get("enhance_variant") or "").strip() or None
    if variant and not VARIANT_RE.match(variant):
        raise ValueError(f"enhance_variant: bad name {variant!r} (letters, digits, hyphens; ≤32)")
    tags, tag_err = coerce_tags(body.get("tags") or [])
    if tag_err:
        raise ValueError(tag_err)
    # the auto-tag ask: absent → the settings' default, an explicit true on a
    # video is a 400 (the settings' default just skips)
    autotag_in = body.get("autotag")
    autotag = bool(autotag_in) if autotag_in is not None else bool(GEN_SETTINGS["autotag"]["enabled"])
    if autotag and kind != "image":
        if autotag_in is True:
            raise ValueError(f"autotag: {model!r} is a video model — auto-tagging reads a picture")
        autotag = False
    saved = body.get("saved") is True
    # the media door, in the real endpoint's order (cond_parts is stored on the record)
    vmode = (body.get("mode") or "t2v").strip().lower()
    if vmode not in VIDEO_MODES:
        raise ValueError(f"mode: not a video mode ({', '.join(VIDEO_MODES)}); omit it for t2v")
    if vmode != "t2v" and kind != "video":
        raise ValueError(f"mode {vmode!r}: {model!r} is an image model — a mode conditions a video")
    clips_in = body.get("clips") or []
    if not isinstance(clips_in, list):
        raise ValueError("clips: must be a list")
    if clips_in and kind != "video":
        raise ValueError(f"clips: a source clip goes to a video model ({model!r} is {kind})")
    if body.get("mask") is not None and kind != "image":
        raise ValueError(f"mask: it belongs to an image edit's first picture ({model!r} is {kind})")
    imgs_in, mask_in = body.get("images") or [], body.get("mask")
    if not isinstance(imgs_in, list):
        raise ValueError("images: must be a list")
    # an image model's pictures are its edit's sources — the mode table gates a
    # video job's conditioning only
    try:
        cond_parts = (
            video_parts(vmode, len(imgs_in), len(clips_in)) if kind == "video" else []
        )
    except ValueError as e:
        raise ValueError(str(e)) from None
    cond = bool(cond_parts)
    editing = kind == "image" and (bool(imgs_in) or purpose == "edit")
    mode = prompt_mode_of(kind, editing, vmode)
    if enhance and not mock_enhance_instruction(model, variant, mode):
        if enhance_in is True:
            raise ValueError(
                f"no enhancement prompt configured for {model!r} (variant {variant or DEFAULT_VARIANT}, {mode}) — Gen settings"
            )
        enhance = False  # the settings' default is on, no prompt: skip (the plan's rule)
    params = mock_validate_params(kind, body.get("params") or {})
    # the real create endpoint's order and wording: count, then the mask's
    # anchor, then the purpose, then its capability
    if len(imgs_in) > EDIT_MAX_IMAGES:
        raise ValueError(f"images: a job takes at most {EDIT_MAX_IMAGES} pictures")
    if mask_in is not None and not imgs_in:
        raise ValueError("mask: a mask belongs to the first picture — send that picture too")
    if purpose == "edit" and not imgs_in:
        raise ValueError(f"purpose 'edit' needs at least one source picture (model {model!r})")
    if editing and imgs_in and EDITS.get(model) is False:
        raise ValueError(f"{model!r} reads no pictures — radiance answers 501 on /v1/images/edits for it")
    # the real endpoint decodes the media here, before the routing check: a bad
    # picture is named before an over-budget pass
    parsed = mock_media_parse(imgs_in, mask_in, clips_in) if (imgs_in or mask_in or clips_in) else None
    # the two doors radiance would only answer at submit (on the decoded
    # bytes): the mask-vs-first-picture size, and the 64 MP decode budget
    if parsed:
        imgs_parsed, mask_parsed, _clips_parsed = parsed
        door_items = [(f"images[{i}]", p) for i, p in enumerate(imgs_parsed)]
        if mask_parsed is not None:
            m_dims, f_dims = image_size(mask_parsed[0]), image_size(imgs_parsed[0][0])
            if m_dims and f_dims and m_dims != f_dims:
                raise ValueError(
                    f"mask: it must be the first picture's size ({m_dims[0]}x{m_dims[1]} ≠ {f_dims[0]}x{f_dims[1]}) — "
                    "radiance compares them, it does not resample"
                )
            door_items.append(("mask", mask_parsed))
        for which, item in door_items:
            dims = image_size(item[0])
            if dims and dims[0] * dims[1] > EDIT_MAX_SOURCE_PIXELS:
                raise ValueError(
                    f"{which}: {dims[0]}x{dims[1]} is {dims[0] * dims[1]:,} pixels — radiance decodes a "
                    f"source picture at most {EDIT_MAX_SOURCE_PIXELS:,} (64 MP)"
                )
    # params.size "fit" — the real endpoint's resolution to a literal
    # (the routing check and the record price it like a typed size)
    first_dims = image_size(imgs_parsed[0][0]) if imgs_in else None
    size_origin = "explicit" if "size" in params else "source"
    if params.get("size") == "fit":
        if not editing:
            raise ValueError('params.size "fit" needs a source picture (an image edit)')
        if mask_in is not None:
            raise ValueError(
                "params.size \"fit\" and a mask don't mix: a masked edit resizes the picture to the "
                "output size, so another size stretches it — downscale the picture and the mask together"
            )
        if not first_dims:
            raise ValueError("params.size \"fit\": the first picture's size cannot be read from its header — send a size")
        bounds = [slot_bound(sl, model) for sl, ms in SLOT_MODELS.items() if model in ms]
        longest = max(bounds)
        if longest <= 0:
            raise ValueError('params.size "fit": no slot bounds this model (max-model-len) — send a size')
        fit = fit_size(first_dims, longest, len(imgs_in), MAX_PX.get(model, 0))
        if not fit:
            raise ValueError(
                f'params.size "fit": {len(imgs_in)} reference picture(s) + the prompt leave no frame for a '
                f"{longest}-row pass — fewer pictures or a typed size"
            )
        params = {**params, "size": f"{fit[0]}x{fit[1]}"}
        size_origin = "fit"
    # a size-less edit defaults to the FIRST picture's own size (the real
    # endpoint's edit_default_size, mirrored line for line): header-only, an
    # explicit size always wins, and a size the shape gate would refuse typed
    # stays radiance's auto. When the source's own pass fits NO seat — or the
    # source outruns the model's own largest image — the default is the FIT
    # instead; when NO grid frame at the source's aspect fits the longest
    # pass, the source's own size stands anyway (the routing check 400s it
    # at the door when no seat takes it — never DROPPED: a size-less job
    # would slip past that check and spend a slot start on a radiance 400).
    # With a mask the fit stands down (any other size stretches the picture).
    if editing and parsed and "size" not in params:
        size, origin = None, "source"
        if first_dims:
            cand = f"{first_dims[0]}x{first_dims[1]}"
            if SIZE_RE.match(cand):
                if mask_in is not None:
                    size = cand  # the only size that maps the picture 1:1
                else:
                    rows = pass_rows("image", {"size": cand}, len(imgs_in))
                    if rows is not None:
                        bounds = [slot_bound(sl, model) for sl, ms in SLOT_MODELS.items() if model in ms]
                        longest = max(bounds, default=0)
                        max_px = MAX_PX.get(model, 0)
                        if longest > 0 and (rows > longest or (max_px and first_dims[0] * first_dims[1] > max_px)):
                            fit = fit_size(first_dims, longest, len(imgs_in), max_px)
                            if fit:
                                size, origin = f"{fit[0]}x{fit[1]}", "fit"
                        if size is None:
                            size = cand  # fits a seat, or no frame fits: the routing check decides
        if size is not None:
            params = {**params, "size": size}
            if origin == "fit":
                size_origin = "fit"
    # the tab's auto-fit's claim (the real endpoint's, mirrored): honored only
    # when the size IS the fit this server would compute for the same source
    if (
        body.get("fit")
        and size_origin == "explicit"
        and kind == "image"
        and parsed
        and mask_in is None
        and first_dims is not None
    ):
        bounds = [slot_bound(sl, model) for sl, ms in SLOT_MODELS.items() if model in ms]
        longest = max(bounds, default=0)
        fit = fit_size(first_dims, longest, len(imgs_in), MAX_PX.get(model, 0))
        if fit and params.get("size") == f"{fit[0]}x{fit[1]}":
            size_origin = "fit"
    # THE ROUTING CHECK (the real endpoint's): refuse the shape no seat can
    # take, before a slot start is spent on it.
    rows = pass_rows(kind, params, len(imgs_in))
    if rows is not None:
        seats = [slot_bound(sl, model) for sl, ms in SLOT_MODELS.items() if model in ms]
        if seats and all(b > 0 and rows > b for b in seats):
            longest = max(seats)
            where = "/".join(SLOT_DISPLAY[sl] for sl in sorted(SLOT_MODELS) if model in SLOT_MODELS[sl] and slot_bound(sl, model) == longest)
            if mask_in is not None:
                fix = (
                    " (a masked edit can't be re-sized — the picture would stretch; "
                    "downscale the picture and the mask together)"
                )
            else:
                fit = (
                    fit_size(image_size(imgs_parsed[0][0]) if parsed else None, longest, len(imgs_in), MAX_PX.get(model, 0))
                    if parsed
                    else None
                )
                fix = f" — {fit[0]}x{fit[1]} fits {where}" if fit else ""
            raise ValueError(
                f"{params.get('size') or 'this size'} + {len(imgs_in)} reference picture(s) is a "
                f"{rows}-row pass; the longest {model} gets anywhere is {longest} ({where}) — "
                f"a smaller frame or one fewer picture fits{fix}"
            )
    with GEN_LOCK:
        # the bytes land with the record (mkjob is asked for a plain generation,
        # so its placeholder writer never overwrites the -inN/-mask files)
        seq = SEQ + 1
        j = mkjob(
            model,
            prompt,
            state="queued",
            ago=0,
            negative=negative,
            params=params,
            enhance=enhance,
            enhance_variant=variant,
            saved=saved,
            tags=tags,
            autotag=autotag,
            sweep=body.get("sweep"),
        )
        if parsed:
            j["edit" if not cond else "cond"] = mock_media_store(
                f"job-{seq:06d}", "edit" if not cond else vmode, parsed, cond_parts
            )
            block = j["edit" if not cond else "cond"]
            if not cond:
                if first_dims is not None:
                    block["source_size"] = [first_dims[0], first_dims[1]]
                if size_origin == "fit":
                    block["size_origin"] = "fit"
        j["created_at"] = time.time()
        STAGE[j["id"]] = time.time()
        return j


def gen_sweep(body: dict) -> dict:
    """Like the real POST /api/gen/sweep: ONE prompt fanned out over every
    image model, `shots` samples each. There is no sweep state — each row is a
    gen_create with the model swapped, so a refusal is a ROW (the real endpoint
    catches the create door's HTTPException the same way) and a sweep that
    queued nothing is a 400."""
    shots = body.get("shots", 2)
    if not isinstance(shots, int) or isinstance(shots, bool):
        raise HttpError("shots: must be an integer", 422)
    if shots < 1:
        raise ValueError(f"shots: want at least 1 (got {shots} — nothing to sweep)")
    asked = [m.strip() for m in (body.get("models") or []) if isinstance(m, str) and m.strip()]
    known = gen_models()
    models = list(dict.fromkeys(asked)) or sorted(n for n, m in known.items() if m["kind"] == "image")
    for m in models:
        if m not in known:
            raise ValueError(f"models: unknown model {m!r} (known: {', '.join(sorted(known))})")
        if known[m]["kind"] != "image":
            raise ValueError(f"models: {m!r} is a video model — a sweep is image models only")
    if not models:
        raise ValueError("no image model to sweep (no gen slot hosts one)")
    sweep_id = uuid.uuid4().hex[:8]
    results: list[dict] = []
    idx = 0
    for m in models:
        for _ in range(shots):
            idx += 1
            block = {"id": sweep_id, "models": models, "shots": shots, "idx": idx, "n": len(models) * shots}
            try:
                j = gen_create({**body, "model": m, "sweep": block})
            except ValueError as e:  # HttpError is one — a row either way
                results.append({"model": m, "ok": False, "error": str(e)})
            else:
                results.append({"model": m, "ok": True, "job": j})
    if not any(r["ok"] for r in results):
        raise ValueError("; ".join(f"{r['model']}: {r['error']}" for r in results))
    return {"sweep": sweep_id, "models": models, "shots": shots, "results": results}


def gen_mark(ids: list[str], saved: bool | None, add: list[str], remove: list[str]) -> list[dict]:
    """The pin and the tag edit, the real endpoints' per-id contract: every id
    gets an answer, an unknown one fails per id, and the tag edit answers with
    the job's WHOLE list after it (the card re-renders from it)."""
    out: list[dict] = []
    with GEN_LOCK:
        for jid in ids:
            j = JOBS.get(jid)
            if not j:
                out.append({"id": jid, "ok": False, "error": "no such job"})
                continue
            if saved is not None:
                j["saved"] = saved
                out.append({"id": jid, "ok": True, "saved": saved})
                continue
            keep = [t for t in tag_list(j) if t not in remove]
            keep += [t for t in add if t not in keep]
            j["tags"] = keep
            out.append({"id": jid, "ok": True, "tags": keep})
    return out


def gen_autotag_mark(ids: list[str]) -> list[dict]:
    """The marking batch — the only way an OLD picture is ever tagged (the
    settings' toggle decides what NEW jobs are stamped with, and nothing else).
    A queued or in-flight job is markable — it simply isn't due until it
    completes, like the real autotag_due; a failed or canceled one is refused."""
    out: list[dict] = []
    with GEN_LOCK:
        for jid in ids:
            j = JOBS.get(jid)
            if not j:
                out.append({"id": jid, "ok": False, "error": "no such job"})
                continue
            if j.get("kind") != "image":
                out.append({"id": jid, "ok": False,
                            "error": f"autotag: {j.get('model')!r} is a video model — auto-tagging reads a picture"})
                continue
            if j.get("state") in ("failed", "canceled"):
                out.append({"id": jid, "ok": False,
                            "error": f"autotag: the job {j.get('state')} — auto-tagging reads a finished picture"})
                continue
            j["autotag"] = gen_jobs.mark_autotag(j)
            out.append({"id": jid, "ok": True, "autotag": j["autotag"]})
    return out


def gen_remove(jid: str) -> str:
    with GEN_LOCK:
        j = JOBS.get(jid)
        if not j:
            raise ValueError("no such job")
        if j["state"] in ("completed", "failed", "canceled"):
            del JOBS[jid]
            if jid in ORDER:
                ORDER.remove(jid)
            for name in list(ARTS):
                if name.startswith(jid):
                    del ARTS[name]
            return "deleted"
        j.update({"state": "canceled", "error": "canceled", "finished_at": time.time(), "progress": None})
        gen_jobs.drop_pending_autotag(j)  # no picture is coming to tag
        STAGE.pop(jid, None)
        return "canceled"


def gen_archive(ids: list[str]) -> bytes:
    import io
    import zipfile

    buf = io.BytesIO()
    manifest = []
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_STORED) as zf:
        for jid in ids:
            j = JOBS.get(jid) or {}
            url = ((j.get("artifact") or {}).get("url")) or ""
            name = url.rsplit("/", 1)[-1]
            if name in ARTS:
                zf.writestr(name, ARTS[name][0])
                # the job's own inputs ride along too (an edit's pictures, a
                # conditioned video's media)
                edit, cond = j.get("edit") or {}, j.get("cond") or {}
                for ref in [
                    *(edit.get("images") or []),
                    edit.get("mask"),
                    *(cond.get("parts") or []),
                ]:
                    n2 = ((ref or {}).get("url") or "").rsplit("/", 1)[-1]
                    if n2 in ARTS:
                        zf.writestr(n2, ARTS[n2][0])
                # the real manifest, line for line (the prompts.txt a folder of
                # pictures carries with it)
                when = time.strftime("%Y-%m-%d %H:%M", time.localtime(j.get("created_at") or 0))
                nsrc = len(edit.get("images") or [])
                manifest.append(
                    f"[{jid}] {j.get('model')} ({cond.get('mode') or ('edit' if nsrc else j.get('kind'))}) — {when}\n"
                    f"  prompt:   {j.get('prompt')}\n"
                    + (f"  negative: {j.get('negative_prompt')}\n" if j.get("negative_prompt") else "")
                    + (f"  enhanced: {j['enhanced_prompt']}\n" if j.get("enhanced_prompt") else "")
                    + (
                        f"  enhanced negative: {j.get('enhanced_negative')}\n"
                        if j.get("enhanced_negative")
                        else ""
                    )
                    + (
                        f"  sources:  {nsrc} picture(s){' + mask' if edit.get('mask') else ''} "
                        f"({', '.join((r or {}).get('url', '').rsplit('/', 1)[-1] for r in edit.get('images') or [])})\n"
                        if nsrc
                        else ""
                    )
                    + (
                        f"  media:    {len(cond.get('parts') or [])} file(s) "
                        f"({', '.join(f"{p.get('part')}={str(p.get('url', '')).rsplit('/', 1)[-1]}" for p in cond.get('parts') or [])})\n"
                        if cond.get("parts")
                        else ""
                    )
                    + f"  params:   {json.dumps(j.get('params') or {}, sort_keys=True)}\n"
                )
        if not manifest:
            raise ValueError("no artifacts to download (nothing selected has one on disk)")
        zf.writestr("prompts.txt", "\n".join(manifest))
    return buf.getvalue()


# ── the gallery's curation shapes: gen_jobs' own, not copies ─────────────────
# (merge_settings' reason — a mirrored grammar drifts, and the search is the
# part with a parser in it)
TAG_RE = gen_jobs.TAG_RE
GEN_TAG_VOCAB = 100  # the overview's wire cap (main.GEN_TAG_VOCAB)
norm_tag = gen_jobs.norm_tag
coerce_tags = gen_jobs.coerce_tags
tag_list = gen_jobs.tag_list

GEN_CARD_TEXT_CHARS = 200
# mirrors gen_jobs.JOB_CARD_HIDDEN (an allowlist there, a drop list here)
GEN_CARD_DROP = ("params", "radiance_video_id", "enhanced_prompt", "enhanced_negative", "progress")


def gen_card(j: dict) -> dict:
    """The page projection — mirrors the real _gen_card: the GEN_CARD_DROP
    fields out, the remaining long text clipped. The modal and the remix fetch
    the full record by id for a terminal job (the single-job GET stays full
    here, like there).
    """
    c = {k: v for k, v in j.items() if k not in GEN_CARD_DROP}
    for k in ("prompt", "negative_prompt", "error"):
        v = c.get(k)
        if isinstance(v, str) and len(v) > GEN_CARD_TEXT_CHARS:
            c[k] = v[: GEN_CARD_TEXT_CHARS - 1] + "…"
    return c


def gen_page(limit: int, cursor: int, q: str, flt: str, since: float = 0.0) -> dict:
    """One window of the history (newest first) — mirrors /api/gen/jobs: the same
    cursor (seq of the record to start BEFORE), the same `q` (the real parser,
    run against the FULL record before the projection), the same `filter`, the
    same `since` (epoch seconds — a lower bound on created_at) and the same
    `next` (the seq of the last job on the page when it is full — resume before
    it — or None at the end). The records are card projections.
    """

    def matches(j: dict) -> bool:
        if flt == "active" and j["state"] in ("completed", "failed", "canceled"):
            return False
        if flt == "image" and j["kind"] != "image":
            return False
        if flt == "video" and j["kind"] != "video":
            return False
        if flt == "edit" and not j.get("edit"):
            return False
        if flt == "failed" and j["state"] not in ("failed", "canceled"):
            return False
        if flt == "saved" and not j.get("saved"):
            return False
        if since and (j.get("created_at") or 0) < since:
            return False
        return gen_jobs.query_matches(j, expr)

    expr, q_err = gen_jobs.parse_query(q)
    if q_err:
        raise ValueError(q_err)
    with GEN_LOCK:
        gen_advance()
        rows: list[dict] = []
        last: int | None = None  # seq of the last job on this page
        for jid in reversed(ORDER):
            j = JOBS.get(jid)
            if not j:
                continue
            s = int(jid.rsplit("-", 1)[1])
            if cursor > 0 and s >= cursor:
                continue
            if not matches(j):
                continue
            if len(rows) == limit:
                # a full page with an older match: resume BEFORE the last job
                # shown — never the first match past the page (the `>=` skip
                # would drop it and it would never surface)
                return {"jobs": rows, "next": last}
            rows.append(gen_card(j))
            last = s
    return {"jobs": rows, "next": None}


def gen() -> dict:
    return gen_view()


# The Actions console reads better with real shapes than with a stub, so the
# read-only actions answer with their own JSON (the write ones stay no-ops).
def action_output(name: str, args: list[str]) -> str:
    if name == "gpu-fleet":
        return json.dumps([{"service": n, "cards": cn} for n, _d, cn, _a, _h, _st, _x in INSTANCES], indent=2)
    if name == "gpu-live":
        return json.dumps(
            [{"service": n, "state": st, "holds": h} for n, _d, _cn, _a, h, st, _x in INSTANCES if h], indent=2
        )
    if name == "edge-ips":
        return json.dumps({CONTAINER_IDS[s]: {"Name": f"panel-{s}-1", "IPv4Address": f"172.18.0.{i + 4}"}
                           for i, s in enumerate(CONTAINER_IDS)}, indent=2)
    if name == "list-services":
        return json.dumps([{"name": s, "image": img, "display": d} for d, s, img, _1, _2, _3, _4 in sorted(CONTAINERS, key=lambda r: r[1])], indent=2)
    if name == "list-containers":
        return "\n".join(json.dumps(r) for r in containers()["containers"])
    if name == "update-preview":
        return json.dumps(update_preview(), indent=2)
    if name == "update-report":
        return json.dumps(update_report(), indent=2)
    if name == "servitor-status":
        return json.dumps({"domain": "servitor", "state": "running", "healthz": {"ok": True, "uptime_s": 5210},
                           "gpu_pick": "gpu-tp2"}, indent=2)
    return f"(demo) {name}{' ' + ' '.join(args) if args else ''}: no-op — mock API\n"


def update_report() -> dict:
    svc = (
        ("authelia", "authelia/authelia:4.32.0", "authelia/authelia:4.33.1", "running", "minor"),
        ("panel-panel-web", "panel-panel-web:local", "panel-panel-web:local", "running", "rebuilt"),
        ("portfolio", "nginx:stable-alpine", "nginx:stable-alpine", "running", "unchanged"),
        ("searxng", "searxng/searxng:latest", "searxng/searxng:latest", "running", "moved"),
        ("traefik", "traefik:v3.3.11", "traefik:v3.3.12", "running", "minor"),
        ("gpu-fork", RADIANCE_LAB, RADIANCE_LAB, "exited", "unchanged"),
    )
    return {
        "state": {
            "snapshot": SNAPSHOT,
            "status": "updated",
            "repo_root": "/opt/panel",
            "repo_head": REPO_HEAD,
            "services": {n: {"image_id": f"sha256:{i:064x}", "rollback_image": pre, "image_tags": post} for i, (n, pre, post, _s, _c) in enumerate(svc)},
        },
        "timer_enabled": True,
        "services": [
            {
                "service": n, "pre_image": pre, "pre_tags": pre.split(":")[-1], "pre_version": pre.rsplit(":", 1)[-1],
                "post_image": post, "post_version": post.rsplit(":", 1)[-1], "state": s, "change": c,
            }
            for n, pre, post, s, c in svc
        ],
        "log_tail": (
            "==> update: clone clean (head " + REPO_HEAD[:7] + ") — applying\n"
            "==> update: docker compose up -d (no-pull for pinned lines)\n"
            "==> health: 14/14 containers healthy (96 s)\n"
            "==> doctor: PASS (37 checks, 0 warn)\n"
            "==> update: done — 4 changed, 2 unchanged, 0 failed\n"
        ),
    }


def update_preview() -> dict:
    return {
        "repo_root": "/opt/panel",
        "deployed_head": REPO_HEAD,
        "clone_head": REPO_HEAD,
        "deployed_at": "2026-11-22T05:04:30Z",
        "status": "clean",
        "commits": [],
        "commit_count": 0,
        "dirty": [],
        "git_error": None,
        "changes": [],
    }


# ─────────────────────────── HTTP ───────────────────────────

class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt: str, *args) -> None:  # quiet
        pass

    def _json(self, obj, code: int = 200, headers: dict | None = None) -> None:
        body = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def _json_conditional(self, obj) -> None:
        """The gen polls' ETag/304 — mirrors the real _gen_conditional: the
        etag is the body hash, so an unchanged store (the idle ticks — the
        walk only moves while a job is live) answers 304, headers only. The
        304 carries no body and echoes the etag so the client can
        refresh its copy; Cache-Control: no-cache forces the revalidation
        every poll, never a stale body.
        """
        body = json.dumps(obj, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode()
        etag = '"' + hashlib.sha256(body).hexdigest() + '"'
        # weak comparison; `*` always matches — there is always a body
        if any(c.strip() == "*" or c.strip().removeprefix("W/") == etag
               for c in (self.headers.get("If-None-Match") or "").split(",")):
            self.send_response(304)
            self.send_header("ETag", etag)
            self.send_header("Cache-Control", "no-cache")
            self.end_headers()
            return
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("ETag", etag)
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:
        p, _q, query = self.path.partition("?")
        params = dict(urllib.parse.parse_qsl(query))
        routes = {
            "/api/metrics": metrics,
            "/api/health": lambda: {"ok": True, "dev": False, "ts": int(time.time())},
            "/api/containers": containers,
            "/api/procs": procs,
            "/api/stack-services": stack_services,
            "/api/actions": actions,
            "/api/gpus": gpus,
            "/api/gen/settings": lambda: {"settings": GEN_SETTINGS, "models": gen_models()},
            "/api/settings/llm": llm_settings,
            "/api/update": update_report,
            "/api/update/preview": update_preview,
        }
        if p.startswith("/gen/"):
            self._artifact(p[len("/gen/"):])
            return
        if p == "/api/gen":
            # the tab's overview poll — ETag/304'd, like the real endpoint
            self._json_conditional(gen())
            return
        if p == "/api/gen/jobs":
            # the gallery's page — same params + semantics as the real endpoint
            # (card records, ETag/304'd)
            flt = params.get("filter", "all")
            if flt not in ("all", "active", "image", "video", "edit", "failed", "saved"):
                self._json({"detail": "filter: one of all, active, image, video, edit, failed, saved"}, 400)
                return
            try:
                limit = max(1, min(int(params.get("limit", "50")), 200))
                cursor = max(0, int(params.get("cursor", "0")))
                since = float(params.get("since", "0"))
            except ValueError:
                self._json({"detail": "bad limit/cursor/since"}, 400)
                return
            try:
                page = gen_page(limit, cursor, params.get("q", ""), flt, since)
            except ValueError as e:
                self._json({"detail": str(e)}, 400)  # the real endpoint refuses before it scans
                return
            self._json_conditional(page)
            return
        if p.startswith("/api/gen/jobs/"):
            # the single-job GET (the real endpoint 404s on an unknown id) —
            # advances the walk like the other gen routes, so polling ONLY
            # this route still drives the state machine. Like the real
            # endpoint: not conditional (no ETag), but no-cache (a stale
            # copy of a deleted record must not be served from cache)
            with GEN_LOCK:
                gen_advance()
                j = JOBS.get(p[len("/api/gen/jobs/"):])
            if not j:
                self._json({"detail": "no such job"}, 404)
                return
            self._json(j, headers={"Cache-Control": "no-cache"})
            return
        if p in routes:
            self._json(routes[p]())
        else:
            self._json({"detail": f"not found (demo): {p}"}, 404)

    def _artifact(self, name: str) -> None:
        """The artifacts the mock generated (a real deploy serves the files from
        /models/gen-output through panel-web's nginx). The MP4 is inert bytes —
        undecodable, so the UI's <video> falls back to its poster, like it does
        for an artifact the age GC took; the download link and the archive pack
        the bytes for real (see mp4_bytes)."""
        found = ARTS.get(name)
        if not found:
            self._json({"detail": f"no artifact {name} (demo)"}, 404)
            return
        body, mime = found
        self.send_response(200)
        self.send_header("Content-Type", mime)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self) -> None:
        p = self.path.split("?", 1)[0]
        body = self._read_body()
        try:
            if p == "/api/gen/jobs":
                self._json(gen_create(body), 201)
            elif p == "/api/gen/sweep":
                self._json(gen_sweep(body), 201)
            elif p in ("/api/gen/jobs/save", "/api/gen/jobs/tags"):
                ids = list(dict.fromkeys(body.get("ids", [])))
                if not ids:
                    raise ValueError("no job ids")
                if p.endswith("/save"):
                    # the real endpoint's body coerces to bool or 422s — a
                    # non-boolean here must not silently read as "pin it"
                    saved = body.get("saved", True)
                    if not isinstance(saved, bool):
                        raise ValueError("saved: want a boolean")
                    out = gen_mark(ids, saved, [], [])
                else:
                    add, add_err = coerce_tags(body.get("add") or [])
                    if add_err:
                        raise ValueError(add_err)
                    drop, drop_err = coerce_tags(body.get("remove") or [])
                    if drop_err:
                        raise ValueError(drop_err)
                    if not add and not drop:
                        raise ValueError("nothing to do: send add and/or remove")
                    out = gen_mark(ids, None, add, drop)
                self._json({"results": out})
            elif p == "/api/gen/jobs/autotag":
                ids = list(dict.fromkeys(body.get("ids", [])))
                if not ids:
                    raise ValueError("no job ids")
                self._json({"results": gen_autotag_mark(ids)})
            elif p == "/api/gen/jobs/remove":
                # like the real endpoint: every id gets an answer (unknown
                # ones fail per id) — nothing is dropped silently
                ids = list(dict.fromkeys(body.get("ids", [])))
                if not ids:
                    raise ValueError("no job ids")
                out = []
                for jid in ids:
                    try:
                        out.append({"id": jid, "ok": True, "action": gen_remove(jid)})
                    except ValueError as e:
                        out.append({"id": jid, "ok": False, "error": str(e)})
                self._json({"results": out})
            elif p == "/api/gen/jobs/archive":
                ids = list(dict.fromkeys(body.get("ids", [])))
                if not ids:
                    raise ValueError("no job ids")
                try:
                    blob = gen_archive(ids)
                except ValueError as e:
                    self._json({"detail": str(e)}, 404)
                    return
                self.send_response(200)
                self.send_header("Content-Type", "application/zip")
                self.send_header("Content-Disposition", 'attachment; filename="panel-gen-demo.zip"')
                self.send_header("Content-Length", str(len(blob)))
                self.end_headers()
                self.wfile.write(blob)
            elif p in ("/api/update", "/api/update/rollback"):
                self._json({"ok": True, "exit_code": 0, "stdout": "(demo) no-op — mock API", "stderr": ""})
            elif p.startswith("/api/action/"):
                name = p[len("/api/action/"):]
                self._json({"ok": True, "exit_code": 0, "stdout": action_output(name, body.get("args", [])), "stderr": ""})
            elif p.startswith("/api/containers/") and p.count("/") >= 4:
                self._json({"ok": True})
            elif p in ("/api/gpus/start", "/api/gpus/stop", "/api/gpus/assign",
                       "/api/gpus/autostart", "/api/gpus/reserve", "/api/gpus/unreserve"):
                self._json(gpus())
            elif p == "/api/gpus/order":
                set_gpu_order(body.get("order"))  # missing key → None → 422 (pydantic-required)
                self._json(gpus())
            else:
                self._json({"ok": True})
        except HttpError as e:
            self._json({"detail": str(e)}, e.status)
        except ValueError as e:
            self._json({"detail": str(e)}, 400)

    def do_PUT(self) -> None:
        body = self._read_body()
        if self.path.split("?", 1)[0] == "/api/gen/settings":
            # like the real endpoint: full validation, atomic (an error applies
            # nothing), rebuild-from-body (a PUT is the whole file, not a patch)
            clean, errors = mock_validate_settings(body)
            if errors:
                self._json({"detail": "; ".join(errors[:5])}, 400)
                return
            with GEN_LOCK:
                GEN_SETTINGS.clear()
                GEN_SETTINGS.update(clean)
            self._json({"settings": GEN_SETTINGS})
            return
        self._json({"ok": True})

    def do_PATCH(self) -> None:
        body = self._read_body()
        if self.path.split("?", 1)[0] == "/api/gen/settings":
            # the real endpoint's two steps: merge the patch into the stored
            # document, then validate the whole thing (atomic)
            merged, errors = gen_jobs.merge_settings(GEN_SETTINGS, body)
            if not errors:
                clean, errors = mock_validate_settings(merged)
            if errors:
                self._json({"detail": "; ".join(errors[:5])}, 400)
                return
            with GEN_LOCK:
                GEN_SETTINGS.clear()
                GEN_SETTINGS.update(clean)
            self._json({"settings": GEN_SETTINGS})
            return
        self._json({"ok": True})

    def do_DELETE(self) -> None:
        self._read_body()
        p = self.path.split("?", 1)[0]
        if p.startswith("/api/gen/jobs/"):
            try:
                self._json({"ok": True, "action": gen_remove(p[len("/api/gen/jobs/"):])})
            except ValueError as e:
                self._json({"detail": str(e)}, 404)
            return
        self._json({"ok": True})

    def _read_body(self) -> dict:
        n = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(n) if n else b""
        if not raw:
            return {}
        try:
            data = json.loads(raw)
            return data if isinstance(data, dict) else {}
        except json.JSONDecodeError:
            return {}


if __name__ == "__main__":
    port = int(sys.argv[1]) if len(sys.argv) > 1 else PORT
    gen_seed()
    print(f"demo mock api on http://{HOST}:{port} (serves the panel-api read shapes + {len(JOBS)} gen jobs)")
    ThreadingHTTPServer((HOST, port), Handler).serve_forever()
