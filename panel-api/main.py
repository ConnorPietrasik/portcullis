"""Panel API — host-side FastAPI service behind panel.pietrasik.top/api.

Traefik (Authelia forward-auth + injected X-Panel-Token) is the outer gate;
this service re-verifies both independently. All privileged work goes through
`sudo -n panel-do`; only sysfs//proc metric reads bypass it.

Binds 172.17.0.1:8010 (docker0 gateway: the edge network, not the internet).
PANEL_DEV=1 skips the panel auth checks — local development only, never the
/v1/* key gate; the systemd unit never sets it.
"""

from __future__ import annotations

import asyncio
import base64
import glob
import hashlib
import json
import math
import mimetypes
import os
import re
import resource
import secrets
import subprocess
import tempfile
import threading
import time
import zipfile
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Callable, Optional

import httpx
from fastapi import APIRouter, Depends, FastAPI, Header, HTTPException, Query, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, Response, StreamingResponse
from pydantic import BaseModel, ConfigDict, Field
from starlette.background import BackgroundTask

import drm
import gen_jobs
import gpu_pool
import schemas

PANEL_TOKEN = os.environ.get("PANEL_TOKEN", "")
PANEL_DO = "/usr/local/libexec/panel-do"
DEV_MODE = os.environ.get("PANEL_DEV") == "1"
# Filesystems the Overview shows a storage row for (comma-separated; .env: PANEL_DISK_MOUNTS).
DISK_MOUNTS = [m.strip() for m in os.environ.get("PANEL_DISK_MOUNTS", "/").split(",") if m.strip()]

# LLM fallback router (llm.pietrasik.top → this service): gated by LLM_API_KEY;
# the priority order lives in LLM_SETTINGS_PATH. See the LLM section below.
LLM_API_KEY = os.environ.get("LLM_API_KEY", "")
# dev mode keeps the settings file in the checkout, not /opt
LLM_SETTINGS_PATH = Path(
    "llm-settings.json" if DEV_MODE else "/opt/panel-api/settings.json"
)

MANAGE_LABEL = "panel.manage"
CATEGORY_LABEL = "panel.category"  # Services view group (collapsible); absent → "Other"
PRIVATE_LABEL = "gpu.private"  # fleet instance with NO public host (value "true")
HOST_LABEL = "gpu.host"  # public subdomain label override (shared hosts, e.g. fork)
CONTAINER_VERBS = frozenset({"start", "stop", "restart"})
CID_RE = re.compile(r"^[0-9a-f]{12}$")  # mirrors panel-do's containerIDRe
ARG_RE = re.compile(r"^[ -~]{1,128}$")  # mirrors panel-do's base arg validation
ACTION_NAME_RE = re.compile(r"^[a-zA-Z0-9_-]{1,64}$")
GROUP_SPLIT_RE = re.compile(r"[,\s]+")
LIST_CACHE_TTL = 60.0
CONTAINERS_CACHE_TTL = 3.0  # the UI polls ~2s

if DEV_MODE:
    print("!!! PANEL_DEV=1 — AUTH CHECKS DISABLED (local development only) !!!", flush=True)

@asynccontextmanager
async def lifespan(_app: FastAPI):
    global _gen_http, _llm_http
    # Seed the pool's state files in case install (setup/02/03) never ran or
    # a file was hand-removed.
    gpu_pool.ensure_state_files()
    # No read/write deadline: work runs as long as it takes — a request that
    # never returns is a cancel away (the drop retires the work on radiance's
    # side), not a timeout. connect=5.0 keeps failover and probes fast.
    _llm_http = httpx.AsyncClient(timeout=httpx.Timeout(None, connect=5.0, pool=5.0))
    _gen_http = httpx.AsyncClient(timeout=httpx.Timeout(None, connect=5.0, pool=5.0))
    _gen_reap_stale()
    probe = asyncio.create_task(_llm_probe_loop())
    gen_engine = asyncio.create_task(_gen_engine_loop())
    tagger = asyncio.create_task(_gen_tag_runner())
    try:
        yield
    finally:
        probe.cancel()
        gen_engine.cancel()
        tagger.cancel()
        for t in (probe, gen_engine, tagger):
            try:
                await t  # let the in-flight cycle finish cancelling before closing its client
            except asyncio.CancelledError:
                pass
        await _llm_http.aclose()
        await _gen_http.aclose()


app = FastAPI(title="panel-api", docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan)


def _doc(
    body: type[BaseModel] | dict[str, object],
    *refusals: dict[int, dict[str, object]],
    status: int = 200,
) -> dict[int, dict[str, object]]:
    """A route's documented responses: the success body (a model at `status`,
    or a raw entry for the byte paths), then the refusals it answers. Docs only
    — see schemas.py for why not `response_model=`."""
    out: dict[int, dict[str, object]] = {status: body if isinstance(body, dict) else {"model": body}}
    for refusal in refusals:
        if clash := out.keys() & refusal.keys():
            raise ValueError(f"status {sorted(clash)} is documented twice — one entry would silently drop the other")
        out.update(refusal)
    return out


# ───────────────────────────── auth ─────────────────────────────

def require_admin(
    x_panel_token: Optional[str] = Header(default=None),
    remote_user: Optional[str] = Header(default=None),
    remote_groups: Optional[str] = Header(default=None),
) -> Optional[str]:
    """Re-check the Traefik-injected token + Authelia identity; returns the
    username for the audit line (None in dev mode)."""
    if DEV_MODE:
        return None
    if not PANEL_TOKEN or not x_panel_token or not secrets.compare_digest(
        x_panel_token.encode(), PANEL_TOKEN.encode()
    ):
        raise HTTPException(401, "bad or missing X-Panel-Token")
    if not remote_user:
        raise HTTPException(401, "missing Remote-User (forward-auth bypass attempt?)")
    if "admins" not in set(GROUP_SPLIT_RE.split(remote_groups or "")):
        raise HTTPException(403, "admins only")
    return remote_user


# ──────────────────────────── metrics ────────────────────────────
# /sys + /proc reads only — no privileges, no subprocess. Rates are deltas
# between polls, so the first sample of a counter is null (the UI's 2 s poll
# fills it). Nothing here raises: an unreadable metric is null/absent
# (rendered "—"), never a 500.

def _rd(path: str | Path, cast: Callable[[str], Any] = str, default: Any = None) -> Any:
    try:
        return cast(Path(path).read_text().strip())
    except (OSError, ValueError, IndexError):
        return default


def _hwrd(hw: Optional[str], name: str, cast: Callable[[str], Any] = str, default: Any = None) -> Any:
    if hw is None:
        return default
    return _rd(f"{hw}/{name}", cast, default)


def _natural_key(s: str) -> list[Any]:
    return [int(t) if t.isdigit() else t.lower() for t in re.split(r"(\d+)", s)]


def _temp(path: Optional[str]) -> Optional[float]:
    """Millidegree-Celsius sysfs value → degrees Celsius."""
    if path is None:
        return None
    v = _rd(path, cast=lambda x: int(x) / 1000)
    return v if isinstance(v, float) else None


# Monotonic counters (jiffies, bytes, sectors) for _rate(). The lock guards
# the dict itself; a racy read is a wrong rate, not a crash.
_counters: dict[str, tuple[float, float]] = {}
_counter_lock = threading.Lock()


def _rate(key: str, value: float) -> Optional[float]:
    """Per-second rate of a monotonic counter; None on the first sample or
    after a reset (the counter went backwards)."""
    now = time.monotonic()
    with _counter_lock:
        prev = _counters.get(key)
        _counters[key] = (value, now)
    if prev is None or value < prev[0]:
        return None
    dt = now - prev[1]
    return (value - prev[0]) / dt if dt > 0 else None


KFD_NODES_DIR = "/sys/class/kfd/kfd/topology/nodes"


def _bdf_of(path: str) -> Optional[str]:
    """A drm sysfs path → its PCI BDF (the component above 'drm/'); None for
    a virtual device or an unresolvable path."""
    parts = os.path.realpath(path).split("/")
    i = parts.index("drm") if "drm" in parts else -1
    return parts[i - 1] if i >= 1 and ":" in parts[i - 1] else None


def _rocr_indexes(cards: list[str]) -> Optional[dict[str, int]]:
    """card name → ROCR device index from the KFD topology sysfs, or None to
    fall back to card-number order.

    ROCR device i is the (i+1)-th GPU in KFD node-id order — the host CPU
    occupies a node too (vendor_id 0, always first). The ROCm runtime reads
    these same files, so this is the enumeration itself, not a proxy. A node
    maps to its card via unique_id or drm_render_minor. None when the
    topology is absent/unreadable or any node can't be placed — a half
    mapping is worse than the fallback.
    """
    nodes = sorted(
        (p for p in glob.glob(f"{KFD_NODES_DIR}/*") if os.path.basename(p).isdigit()),
        key=lambda p: int(os.path.basename(p)),
    )
    if not nodes:
        return None
    card_by_uid: dict[int, str] = {}
    card_by_bdf: dict[str, str] = {}
    for card in drm.card_dirs():
        name = os.path.basename(card)
        try:
            card_by_uid[int(_rd(f"{card}/device/unique_id", default=""), 16)] = name
        except ValueError:
            pass
        bdf = _bdf_of(card)
        if bdf:
            card_by_bdf[bdf] = name
    mapping: dict[str, int] = {}
    i = -1
    for node in nodes:
        props: dict[str, int] = {}
        for line in _rd(f"{node}/properties", default="").splitlines():
            key, _, val = line.partition(" ")
            try:
                props[key] = int(val)
            except ValueError:
                pass
        if not props.get("vendor_id"):
            continue  # the CPU node (vendor 0) — or unreadable properties
        i += 1
        card = card_by_uid.get(props["unique_id"]) if props.get("unique_id") else None
        if card is None and props.get("drm_render_minor"):
            bdf = _bdf_of(f"{drm.DRM_CLASS_DIR}/renderD{props['drm_render_minor']}")
            card = card_by_bdf.get(bdf) if bdf else None
        if card is None:
            return None  # a GPU node we can't place: don't trust the mapping
        mapping[card] = i
    return mapping if set(mapping) == set(cards) else None


def amd_gpus() -> list[dict[str, Any]]:
    """AMD GPU stats from sysfs (no ROCm / amd-smi).

    Each entry's `rocr_index` is what ROCR_VISIBLE_DEVICES (and the GPU
    pool's tile indices) count in — the sysfs card NUMBER is not: a non-GPU
    drm device can take a card slot, so the two disagree. Exact KFD order
    when fully mappable, else card-number (probe) order (see
    _rocr_indexes). The list stays in card-number order; the pool view joins
    on rocr_index.
    """
    out: list[dict[str, Any]] = []
    for card in drm.card_dirs():
        name = os.path.basename(card)
        if not drm.is_amd_gpu(card):
            continue  # non-GPU drm devices (USB-C display adapters, framebuffers, …)
        dev = f"{card}/device"
        hwmons = sorted(glob.glob(f"{dev}/hwmon/hwmon*"), key=_natural_key)
        hw = hwmons[0] if hwmons else None
        # PCI id + slot: what makes two identical cards distinguishable.
        uevent = _rd(f"{dev}/uevent", default="") or ""
        ue = dict(
            line.split("=", 1) for line in uevent.splitlines() if "=" in line
        )
        out.append(
            {
                "card": name,
                "rocr_index": None,  # assigned in the KFD-order pass below
                "driver": ue.get("DRIVER", ""),
                "pci_id": ue.get("PCI_ID", ""),
                "pci_slot": ue.get("PCI_SLOT_NAME", ""),
                "temp_edge_c": _temp(f"{hw}/temp1_input" if hw else None),
                "temp_junction_c": _temp(f"{hw}/temp2_input" if hw else None),
                "temp_mem_c": _temp(f"{hw}/temp3_input" if hw else None),
                "util_pct": _rd(f"{dev}/gpu_busy_percent", int),
                "vram_used_mib": _rd(f"{dev}/mem_info_vram_used", lambda v: int(v) // 2**20),
                "vram_total_mib": _rd(f"{dev}/mem_info_vram_total", lambda v: int(v) // 2**20),
                "power_w": _hwrd(hw, "power1_average", lambda v: round(int(v) / 1e6, 1)),
                # the card's power limit (some firmware only exposes the ceiling)
                "power_cap_w": _hwrd(hw, "power1_cap", lambda v: round(int(v) / 1e6, 1))
                or _hwrd(hw, "power1_cap_max", lambda v: round(int(v) / 1e6, 1)),
                "fan_rpm": _hwrd(hw, "fan1_input", int),
                "clock_mhz": _hwrd(hw, "freq1_input", lambda v: int(v) // 10**6),
                "mem_clock_mhz": _hwrd(hw, "freq2_input", lambda v: int(v) // 10**6),
            }
        )
    # rocr_index: exact KFD order when fully mappable, else card-number order.
    rocr = _rocr_indexes([e["card"] for e in out])
    if rocr is None:
        rocr = {e["card"]: i for i, e in enumerate(out)}
    for e in out:
        e["rocr_index"] = rocr[e["card"]]
    return out


def cpu_temp_c() -> Optional[float]:
    for hm in sorted(glob.glob("/sys/class/hwmon/hwmon*"), key=_natural_key):
        if _rd(f"{hm}/name", default="") in ("k10temp", "zenpower", "coretemp", "cpu_thermal"):
            return _temp(f"{hm}/temp1_input")
    return None


def _cpu_cores() -> int:
    try:
        return len(os.sched_getaffinity(0)) or 1
    except (AttributeError, OSError):
        return os.cpu_count() or 1


_cpu_model_cache = ""


def _cpu_model() -> str:
    """/proc/cpuinfo 'model name' — constant, so read once."""
    global _cpu_model_cache
    if _cpu_model_cache:
        return _cpu_model_cache
    model = ""
    try:
        for line in Path("/proc/cpuinfo").read_text().splitlines():
            key, _, val = line.partition(":")
            if key.strip() == "model name":
                model = val.strip()
                break
    except OSError:
        pass
    _cpu_model_cache = model
    return model


def _cpu_freq_mhz() -> Optional[float]:
    # amd-pstate exposes the current clock under cpufreq/policyN, intel-pstate
    # under cpuN/cpufreq — whichever the driver is, one of these exists.
    for p in (
        "/sys/devices/system/cpu/cpu0/cpufreq/scaling_cur_freq",
        "/sys/devices/system/cpu/cpufreq/policy0/scaling_cur_freq",
    ):
        v = _rd(p, cast=lambda x: round(int(x) / 1000))  # kHz → MHz
        if v is not None:
            return v
    return None


def cpu_block() -> dict[str, Any]:
    """CPU temp, utilisation (Δ of /proc/stat's aggregate line), clock, task counts."""
    out: dict[str, Any] = {
        "temp_c": cpu_temp_c(),
        "cores": _cpu_cores(),
        "model": _cpu_model(),
        "freq_mhz": _cpu_freq_mhz(),
        "usage_pct": None,
        "procs_running": None,
        "procs_blocked": None,
    }
    try:
        lines = Path("/proc/stat").read_text().splitlines()
    except OSError:
        return out
    for line in lines:
        key, _, val = line.partition(" ")
        if key == "cpu":
            # Fields user..steal only: guest/guest_nice are already counted in
            # user/nice, so summing them twice would understate utilisation.
            f = val.split()
            try:
                nums = [int(x) for x in f[:8]]
            except ValueError:
                continue
            if len(nums) >= 5:
                idle = nums[3] + nums[4]
                dtot = _rate("cpu:total", float(sum(nums)))
                didle = _rate("cpu:idle", float(idle))
                if dtot and didle is not None and dtot > 0:
                    out["usage_pct"] = round(max(0.0, min(100.0, 100.0 * (1 - didle / dtot))), 1)
        elif key in ("procs_running", "procs_blocked"):
            try:
                out[key] = int(val.strip())
            except ValueError:
                pass
    return out


def _meminfo() -> dict[str, int]:
    """/proc/meminfo as key → kB (empty if unreadable)."""
    info: dict[str, int] = {}
    try:
        for line in Path("/proc/meminfo").read_text().splitlines():
            key, _, val = line.partition(":")
            try:
                info[key] = int(val.strip().split()[0])  # kB
            except (ValueError, IndexError):
                continue
    except OSError:
        pass
    return info


def ram(mi: dict[str, int]) -> dict[str, int]:
    """RAM so the segments add up: 'used' = total − MemAvailable (the memory
    the kernel can't hand back), 'cache' = reclaimable page cache, 'free' =
    untouched."""
    total = mi.get("MemTotal", 0) // 1024
    if total <= 0:
        return {}
    avail = mi.get("MemAvailable", 0) // 1024
    free = mi.get("MemFree", 0) // 1024
    used = max(0, total - avail)
    return {
        "total_mib": total,
        "used_mib": used,
        "avail_mib": avail,
        "free_mib": free,
        "cache_mib": max(0, total - used - free),
    }


def swap(mi: dict[str, int]) -> dict[str, int]:
    """{} when there is no swap configured (then the Overview shows no tile)."""
    total = mi.get("SwapTotal", 0) // 1024
    if total <= 0:
        return {}
    return {"total_mib": total, "used_mib": max(0, total - mi.get("SwapFree", 0) // 1024)}


# Virtual interfaces (plumbing, bridges, stacked devices — the lower_*
# symlink check) would double-count the physical NICs.
NET_VIRTUAL_RE = re.compile(
    r"^(lo|docker|veth|br|virbr|vnet|tap|tun|wg|zt|kube|flannel|cali|cni|lxc|"
    r"nerd|dummy|ifb|gre|gretap|ip6gre|sit|ppp)"
)


def net_rates() -> dict[str, Any]:
    """Bits/s in and out over the physical interfaces (Δ of their byte counters)."""
    names: list[str] = []
    rx = tx = 0
    for path in sorted(glob.glob("/sys/class/net/*"), key=_natural_key):
        name = os.path.basename(path)
        if NET_VIRTUAL_RE.match(name) or glob.glob(f"{path}/lower_*"):
            continue
        r, t = _rd(f"{path}/statistics/rx_bytes", int), _rd(f"{path}/statistics/tx_bytes", int)
        if r is None or t is None:
            continue
        names.append(name)
        rx += r
        tx += t
    if not names:
        return {}
    key = "net:" + ",".join(names)  # interface set changed → restart the delta
    out: dict[str, Any] = {"ifaces": names}
    for field, suffix, total in (("rx_bits_s", "rx", rx), ("tx_bits_s", "tx", tx)):
        v = _rate(f"{key}:{suffix}", float(total))
        if v is not None:
            out[field] = max(0.0, v * 8)
    return out


def _block_name(maj_min: str) -> str:
    """'259:3' → 'nvme0n1p3' — the kernel name, i.e. the /proc/diskstats key."""
    try:
        return os.path.basename(os.readlink(f"/sys/dev/block/{maj_min}"))
    except OSError:
        return ""


def sensors() -> list[dict[str, Any]]:
    """Every hwmon chip and its hottest sensor, raw — the Overview decides
    what to show."""
    out: list[dict[str, Any]] = []
    for hm in sorted(glob.glob("/sys/class/hwmon/hwmon*"), key=_natural_key):
        chip = _rd(f"{hm}/name", default="") or ""
        try:
            # .../nvme/nvme1 → nvme1, .../27-0050 → 27-0050: what identifies the chip.
            device = os.path.basename(os.path.realpath(f"{hm}/device"))
        except OSError:
            device = ""
        readings: list[tuple[float, str]] = []
        for inp in sorted(glob.glob(f"{hm}/temp*_input"), key=_natural_key):
            key = os.path.basename(inp)[: -len("_input")]
            t = _temp(inp)
            if t is not None:
                readings.append((t, _rd(f"{hm}/{key}_label", default="") or ""))
        if not readings:
            continue
        temp, label = max(readings)
        out.append({"chip": chip, "device": device, "label": label, "temp_c": temp})
    return out


def nvme_temps() -> dict[str, float]:
    """nvme controller (nvme1) → drive temperature, for the storage rows."""
    return {s["device"]: s["temp_c"] for s in sensors() if s["chip"] == "nvme" and s["device"].startswith("nvme")}


def _mountinfo() -> dict[str, dict[str, str]]:
    """mountpoint → {device, fstype, block} from /proc/self/mountinfo; the
    last entry for a mountpoint wins (the most specific)."""
    out: dict[str, dict[str, str]] = {}
    try:
        lines = Path("/proc/self/mountinfo").read_text().splitlines()
    except OSError:
        return out
    for line in lines:
        f = line.split()
        try:
            sep = f.index("-")  # fields before it are optional, this one is the divider
        except ValueError:
            continue
        if sep < 6 or len(f) < sep + 3:
            continue
        out[f[4]] = {"device": f[sep + 2], "fstype": f[sep + 1], "block": _block_name(f[2])}
    return out


def _diskstats() -> dict[str, tuple[int, int]]:
    """block device → (bytes read, bytes written); sectors are always 512 bytes."""
    out: dict[str, tuple[int, int]] = {}
    try:
        for line in Path("/proc/diskstats").read_text().splitlines():
            f = line.split()
            if len(f) < 10:
                continue
            try:
                out[f[2]] = (int(f[5]) * 512, int(f[9]) * 512)
            except ValueError:
                continue
    except OSError:
        pass
    return out


def disks() -> list[dict[str, Any]]:
    """Usage per mount in DISK_MOUNTS. Every configured mount gets an entry —
    stats or an explicit error: an unmounted mountpoint makes statvfs report
    the *containing* filesystem, so a silent skip would lie."""
    try:
        root_dev: Optional[int] = os.stat("/").st_dev
    except OSError:
        root_dev = None
    mounts, io_stats = _mountinfo(), _diskstats()
    temps = nvme_temps()
    out: list[dict[str, Any]] = []
    for mount in DISK_MOUNTS:
        info = mounts.get(mount, {})
        entry: dict[str, Any] = {
            "mount": mount,
            "device": info.get("block") or os.path.basename(info.get("device", "")),
            "fstype": info.get("fstype", ""),
        }
        # the drive's own temp, next to its mount
        drive = re.match(r"^(nvme\d+)", entry["device"] or "")
        if drive and drive.group(1) in temps:
            entry["temp_c"] = temps[drive.group(1)]
        blk = info.get("block", "")
        if blk in io_stats:
            rd = _rate(f"io:{blk}:r", float(io_stats[blk][0]))
            wr = _rate(f"io:{blk}:w", float(io_stats[blk][1]))
            if rd is not None:
                entry["read_bytes_s"] = max(0.0, rd)
            if wr is not None:
                entry["write_bytes_s"] = max(0.0, wr)
        try:
            st = os.statvfs(mount)
            dev = os.stat(mount).st_dev
        except OSError:
            out.append({**entry, "error": "path does not exist"})
            print(f"panel-api: disk: {mount} unavailable (stat failed)", flush=True)
            continue
        if st.f_blocks == 0:
            out.append({**entry, "error": "not a mountable filesystem (no blocks)"})
            print(f"panel-api: disk: {mount} reports no blocks (pseudo-fs?)", flush=True)
            continue
        if mount != "/" and root_dev is not None and dev == root_dev:
            out.append({**entry, "error": "NOT MOUNTED — partition failed to mount?"})
            print(f"panel-api: disk: {mount} is on /'s device — not mounted", flush=True)
            continue
        total = st.f_blocks * st.f_frsize
        free = st.f_bfree * st.f_frsize
        avail = st.f_bavail * st.f_frsize  # usable by non-root (excludes reserved)
        out.append(
            {
                **entry,
                "total_mib": total // 2**20,
                "used_mib": max(0, total - free) // 2**20,
                "avail_mib": avail // 2**20,
            }
        )
    return out


def load_avg() -> list[float]:
    parts = (_rd("/proc/loadavg") or "").split()
    try:
        return [float(x) for x in parts[:3]]
    except ValueError:
        return []


def uptime_s() -> Optional[float]:
    v = _rd("/proc/uptime")
    if not v:
        return None
    try:
        return float(v.split()[0])
    except (ValueError, IndexError):
        return None


@app.get("/api/metrics", tags=["admin"], responses=_doc(schemas.Metrics, schemas.ADMIN_DOOR_REFUSALS))
def metrics(_admin: Optional[str] = Depends(require_admin)) -> dict[str, Any]:
    mi = _meminfo()
    uname = os.uname()
    gpus = amd_gpus()
    # Unlocked on purpose: save_ledger is an atomic tmp+rename, so the read
    # only sees a complete file, and the poll never queues behind a flock.
    reserved = gpu_pool.load_ledger()["reserved"]
    for e in gpus:
        r = reserved.get(e["rocr_index"])
        e["reserved_for"] = r["for"] if r else None
        e["reserved_note"] = r["note"] if r else None
    return {
        "ts": int(time.time()),
        "host": {"hostname": uname.nodename, "kernel": uname.release},
        "gpus": gpus,
        "cpu": cpu_block(),
        "ram": ram(mi),
        "swap": swap(mi),
        "disks": disks(),
        "load": load_avg(),
        "uptime_s": uptime_s(),
        "net": net_rates(),
        "sensors": sensors(),
    }


@app.get("/api/health", tags=["public"], responses=_doc(schemas.Health))
def health() -> dict[str, Any]:
    # Deliberately UNauthenticated (liveness-probe pattern): fixed minimal
    # body, no state, no privileges, and the docker0 bind is only reachable
    # from this host's containers. Verify auth against /api/metrics instead.
    return {"ok": True, "dev": DEV_MODE, "ts": int(time.time())}


# ───────────────────────── containers ────────────────────────────
# Container control goes through panel-do actions — no second privileged path.

_containers_cache: dict[str, Any] = {"data": None, "at": 0.0}


def _sudo_panel_do(action: str, args: list[str], timeout: float) -> subprocess.CompletedProcess:
    # errors='replace': panel-do output is mostly ours but embeds script
    # output — an invalid byte must surface as U+FFFD, not a decode 500
    # that loses the failure detail.
    return subprocess.run(
        ["sudo", "-n", PANEL_DO, action, *args],
        capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=timeout,
    )


def _cli_label_get(labels: str, key: str) -> Optional[str]:
    """docker ps --format json encodes Labels as a comma-joined string."""
    for part in (labels or "").split(","):
        k, _, v = part.partition("=")
        if k == key:
            return v
    return None


def _container_view(x: dict[str, Any]) -> dict[str, Any]:
    cid = (x.get("ID") or "")[:12]
    raw_names = x.get("Names") or ""
    name = ((raw_names[0] if isinstance(raw_names, list) else raw_names) or "").lstrip("/")
    display = _cli_label_get(x.get("Labels") or "", MANAGE_LABEL)
    service = _cli_label_get(x.get("Labels") or "", "com.docker.compose.service")
    private = _cli_label_get(x.get("Labels") or "", PRIVATE_LABEL) == "true"
    host = ""
    if not private and service and GPU_NAME_RE.match(service):
        host = _cli_label_get(x.get("Labels") or "", HOST_LABEL) or service[4:]
    return {
        "id": cid,
        "name": display if display and display != "true" else (name or cid),
        # compose service name — the UI joins this against /api/stack-services
        "service": service,
        # Services view group; None/"" render as "Other"
        "category": _cli_label_get(x.get("Labels") or "", CATEGORY_LABEL),
        # public subdomain label; "" for non-fleet/private containers
        "host": host,
        # gpu.private=true — no public host, so no dashboard link
        "private": private,
        "image": x.get("Image", ""),
        "state": x.get("State", "unknown"),
        "status": x.get("Status", ""),
    }


def _containers_fetch() -> list[dict[str, Any]]:
    try:
        proc = _sudo_panel_do("list-containers", [], 20.0)
    except (OSError, subprocess.TimeoutExpired) as e:
        raise HTTPException(500, f"panel-do list-containers: {e}") from e
    if proc.returncode != 0:
        raise HTTPException(500, f"list-containers failed: {proc.stderr.strip()[-300:]}")
    out: list[dict[str, Any]] = []
    for line in proc.stdout.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            out.append(json.loads(line))
        except json.JSONDecodeError as e:
            raise HTTPException(502, f"list-containers: bad JSON line: {e}") from e
    return out


def containers_cached() -> list[dict[str, Any]]:
    """Full `docker ps -a` objects (panel-do list-containers JSON), 3 s TTL.
    Raw on purpose: /api/containers filters on Labels and the LLM router's
    fleet view needs the raw form."""
    now = time.monotonic()
    if _containers_cache["data"] is not None and now - _containers_cache["at"] < CONTAINERS_CACHE_TTL:
        return _containers_cache["data"]
    data = _containers_fetch()
    _containers_cache["data"] = data
    _containers_cache["at"] = now
    return data


def invalidate_containers_cache() -> None:
    _containers_cache["data"] = None
    _proc_names_cache["data"] = None


def _err_detail(proc: subprocess.CompletedProcess) -> str:
    """One-line failure detail: last stderr line, or the exit code."""
    err_lines = proc.stderr.strip().splitlines()
    return err_lines[-1] if err_lines else f"exit {proc.returncode}"


def _audit(user: Optional[str], action: str, args: list[str], result: int | str, err: str = "") -> None:
    """One journal line per privileged call (stdout → journald): sudo's log
    only says *panel* ran it — this records the Authelia user + outcome."""
    line = (
        f"panel-api: audit user={user or 'dev'} action={action} "
        f"args={args!r} result={result}"
    )
    if err:
        line += f" err={err[:500]}"
    print(line, flush=True)


@app.get("/api/containers", tags=["admin"], responses=_doc(schemas.Containers, schemas.ADMIN_DOOR_REFUSALS, schemas.host_faults(500, 502)))
def containers(_admin: Optional[str] = Depends(require_admin)) -> dict[str, Any]:
    managed = [
        _container_view(x)
        for x in containers_cached()
        if _cli_label_get(x.get("Labels") or "", MANAGE_LABEL) is not None
    ]
    return {"containers": managed}


# ──────────────────────────── top processes ────────────────────────────
# The /proc-only top: RSS per pid, CPU% as the Δ of utime+stime between
# polls (null on the first sample — the same rate rule as everything else
# here). Network is deliberately absent: the kernel keeps no per-process
# byte counters, and attributing one would mean a privileged capture daemon
# — a new privileged path for a nice-to-have.
#
# The endpoint is polled ONLY while the Overview's table is expanded (the
# UI mounts the poll when the section opens), so an idle panel never pays
# for it.

PROCS_TOP_N = 50  # rows per metric; the response is their union (deduped by pid)

try:
    _PROC_HZ = float(os.sysconf("SC_CLK_TCK"))
except (ValueError, OSError):
    _PROC_HZ = 100.0
_PROC_PAGE_MIB = resource.getpagesize() / 2**20

# pid → (utime+stime jiffies, monotonic, starttime), for the CPU% delta.
# starttime (stat field 22) identifies the process INSTANCE, so a pid the
# kernel reused between polls doesn't report a bogus rate. Replaced wholesale
# per poll so dead pids drop out; concurrent callers can race it, and a race
# is a wrong rate, not a crash (same policy as _counters).
_proc_prev: dict[int, tuple[float, float, float]] = {}

# the 64-hex id after "docker/" (cgroupfs driver) or "docker-" (systemd driver)
_CONTAINER_ID_RE = re.compile(r"docker[/-]([0-9a-f]{64})")


def _container_id(cgroup_text: str) -> Optional[str]:
    """The docker container id a /proc/<pid>/cgroup text names, or None for a
    host process (a bare 64-hex could be any cgroup subsystem's id)."""
    m = _CONTAINER_ID_RE.search(cgroup_text)
    return m.group(1) if m else None


# Container names change rarely, and each fetch costs a sudo panel-do
# subprocess — the 3 s containers cache only caches successes, so it won't
# throttle a failing docker. Fetch at most once per PROCS_NAMES_TTL; while
# docker is unreachable, once per PROCS_NAMES_FAIL_TTL (short, so attribution
# comes back quickly once docker does).
_PROCS_NAMES_TTL = 60.0
_PROCS_NAMES_FAIL_TTL = 10.0
_proc_names_cache: dict[str, Any] = {"data": None, "at": 0.0, "ttl": _PROCS_NAMES_TTL}


def _proc_container_names() -> dict[str, str]:
    """12-hex short id → display name, best-effort: {} when docker is
    unreachable — the table just loses its attribution, never the rows.
    `docker ps` IDs are short while cgroups name the full id, so the join is
    on the 12-char prefix."""
    now = time.monotonic()
    if _proc_names_cache["data"] is not None and now - _proc_names_cache["at"] < _proc_names_cache["ttl"]:
        return _proc_names_cache["data"]
    try:
        raw = containers_cached()
    except HTTPException:
        _proc_names_cache["data"], _proc_names_cache["at"] = {}, now
        _proc_names_cache["ttl"] = _PROCS_NAMES_FAIL_TTL
        return {}
    names = {x["ID"][:12]: _container_view(x)["name"] for x in raw if x.get("ID")}
    _proc_names_cache["data"], _proc_names_cache["at"] = names, now
    _proc_names_cache["ttl"] = _PROCS_NAMES_TTL
    return names


def _proc_samples(root: str = "/proc") -> list[tuple[int, str, float, float, int, Optional[str], float, float]]:
    """(pid, name, jiffies, rss_mib, threads, container_id, monotonic, starttime)
    for every readable pid — a pid that exits mid-read is skipped, never raised.
    `root` exists for the tests (a fixture /proc tree)."""
    now = time.monotonic()
    try:
        entries = [d for d in os.listdir(root) if d.isdigit()]
    except OSError:
        return []
    out = []
    for entry in entries:
        try:
            stat = Path(f"{root}/{entry}/stat").read_text()
            # comm can contain spaces and parens — the fields start after the LAST ')'
            close = stat.rindex(")")
            name = stat[stat.index("(") + 1 : close]
            f = stat[close + 2 :].split()
            jiffies = float(int(f[11]) + int(f[12]))  # utime + stime (field 3 = f[0])
            threads = int(f[17])
            starttime = int(f[19])  # field 22 — identifies the process instance
            resident = int(Path(f"{root}/{entry}/statm").read_text().split()[1])
        except (OSError, ValueError, IndexError):
            continue
        cid = _container_id(_rd(f"{root}/{entry}/cgroup", default="") or "")
        out.append((int(entry), name, jiffies, round(resident * _PROC_PAGE_MIB), threads, cid, now, starttime))
    return out


def _proc_rows(
    samples: list[tuple[int, str, float, float, int, Optional[str], float, float]],
    prev: dict[int, tuple[float, float, float]],
    names: dict[str, str],
) -> list[dict[str, Any]]:
    """Samples + the previous poll → response rows. A pid the kernel reused
    between polls (starttime changed, or jiffies went backwards) reports null,
    like a first sample — never a bogus rate. A window under 1 s does too:
    two callers polling close together (each poll replaces the shared
    baseline) would otherwise yield a dt-tiny rate spike."""
    out: list[dict[str, Any]] = []
    for pid, name, jiffies, rss_mib, threads, cid, now, starttime in samples:
        cpu_pct: Optional[float] = None
        p = prev.get(pid)
        if p is not None and p[2] == starttime and jiffies >= p[0] and now - p[1] >= 1.0:
            cpu_pct = round((jiffies - p[0]) / _PROC_HZ / (now - p[1]) * 100.0, 1)
        out.append({
            "pid": pid,
            "name": name,
            "cpu_pct": cpu_pct,
            "rss_mib": rss_mib,
            "threads": threads,
            "container": names.get(cid[:12]) if cid else None,
        })
    return out


def _proc_union(rows: list[dict[str, Any]], limit: int) -> list[dict[str, Any]]:
    """Top-N per metric, deduped by pid: the response is bounded by BOTH sorts,
    so a busy box never ships its whole process table. The UI re-sorts."""
    by_rss = sorted(rows, key=lambda r: r["rss_mib"], reverse=True)[:limit]
    by_cpu = sorted(
        (r for r in rows if r["cpu_pct"] is not None),
        key=lambda r: r["cpu_pct"],  # non-null, filtered above
        reverse=True,
    )[:limit]
    return sorted({r["pid"]: r for r in by_rss + by_cpu}.values(), key=lambda r: (-r["rss_mib"], -(r["cpu_pct"] or 0.0)))


def _procs_top() -> list[dict[str, Any]]:
    samples = _proc_samples()
    global _proc_prev
    rows = _proc_rows(samples, _proc_prev, _proc_container_names())
    _proc_prev = {s[0]: (s[2], s[6], s[7]) for s in samples}
    return _proc_union(rows, PROCS_TOP_N)


@app.get("/api/procs", tags=["admin"], responses=_doc(schemas.Procs, schemas.ADMIN_DOOR_REFUSALS))
def procs(_admin: Optional[str] = Depends(require_admin)) -> dict[str, Any]:
    return {"ts": int(time.time()), "procs": _procs_top()}


_STACK_SERVICES_TTL = 15.0  # the defined set only changes via make update / deploy
_stack_services_cache: dict[str, Any] = {"data": None, "at": 0.0}


def _stack_services_fetch() -> list[dict[str, Any]]:
    try:
        proc = _sudo_panel_do("list-services", [], 20.0)
    except (OSError, subprocess.TimeoutExpired) as e:
        raise HTTPException(500, f"panel-do list-services: {e}") from e
    if proc.returncode != 0:
        raise HTTPException(500, f"list-services failed: {proc.stderr.strip()[-300:]}")
    try:
        data = json.loads(proc.stdout)
    except json.JSONDecodeError as e:
        raise HTTPException(502, f"list-services: bad JSON: {e}") from e
    if not isinstance(data, list):
        raise HTTPException(502, "list-services: expected a JSON array")
    return data


def stack_services_cached() -> list[dict[str, Any]]:
    """Deployed compose services carrying panel.manage (panel-do list-services
    JSON), 15 s TTL. The Services view diffs this against the container list:
    defined-but-container-less services get a create+start button (the
    panel-do start-service action)."""
    now = time.monotonic()
    if (
        _stack_services_cache["data"] is not None
        and now - _stack_services_cache["at"] < _STACK_SERVICES_TTL
    ):
        return _stack_services_cache["data"]
    data = _stack_services_fetch()
    _stack_services_cache["data"] = data
    _stack_services_cache["at"] = now
    return data


@app.get(
    "/api/stack-services",
    tags=["admin"],
    responses=_doc(schemas.StackServices, schemas.ADMIN_DOOR_REFUSALS, schemas.host_faults(500, 502)),
)
def stack_services(_admin: Optional[str] = Depends(require_admin)) -> dict[str, Any]:
    return {"services": stack_services_cached()}


@app.post(
    "/api/containers/{cid}/{action}",
    tags=["admin"],
    responses=_doc(schemas.ContainerAction, schemas.ADMIN_DOOR_REFUSALS, schemas.BAD_REQUEST, schemas.host_faults(500, 502, 504)),
)
def container_action(cid: str, action: str, _admin: Optional[str] = Depends(require_admin)) -> dict[str, Any]:
    if action not in CONTAINER_VERBS:
        raise HTTPException(400, f"action must be one of {sorted(CONTAINER_VERBS)}")
    if not CID_RE.match(cid):
        raise HTTPException(400, "bad container id")
    name = f"{action}-container"  # light checks here; panel-do re-validates
    meta = {a["name"]: a for a in panel_do_actions()}.get(name)
    timeout = min(int(meta.get("timeout_sec", 60)) + 10, 660) if meta else 70.0
    try:
        proc = _sudo_panel_do(name, [cid], timeout)
    except subprocess.TimeoutExpired as e:
        _audit(_admin, name, [cid], "timeout")
        raise HTTPException(504, "action timed out") from e
    except OSError as e:
        _audit(_admin, name, [cid], "spawn-error")
        raise HTTPException(500, f"sudo failed: {e}") from e
    finally:
        invalidate_containers_cache()
    if proc.returncode == 0:
        _audit(_admin, name, [cid], 0)
        return {"ok": True}
    detail = _err_detail(proc)
    _audit(_admin, name, [cid], proc.returncode, detail)
    raise HTTPException(502, detail)


# ──────────────────────── privileged actions ─────────────────────

_actions_cache: dict[str, Any] = {"data": None, "at": 0.0}


def panel_do_actions() -> list[dict[str, Any]]:
    """The action registry from `panel-do --list`, cached ~60 s — the UI can
    never drift from what the binary enforces."""
    now = time.monotonic()
    if _actions_cache["data"] is not None and now - _actions_cache["at"] < LIST_CACHE_TTL:
        return _actions_cache["data"]
    try:
        proc = _sudo_panel_do("--list", [], 10.0)
    except (OSError, subprocess.TimeoutExpired) as e:
        raise HTTPException(500, f"panel-do --list: {e}") from e
    if proc.returncode != 0:
        raise HTTPException(500, f"panel-do --list failed: {proc.stderr.strip()[:300]}")
    try:
        data = json.loads(proc.stdout)
    except json.JSONDecodeError as e:
        raise HTTPException(500, f"panel-do --list: bad JSON: {e}") from e
    _actions_cache["data"] = data
    _actions_cache["at"] = now
    return data


@app.get("/api/actions", tags=["admin"], responses=_doc(schemas.Actions, schemas.ADMIN_DOOR_REFUSALS, schemas.host_faults(500)))
def actions(_admin: Optional[str] = Depends(require_admin)) -> dict[str, Any]:
    return {"actions": panel_do_actions()}


class ActionBody(BaseModel):
    args: list[str] = []


@app.post(
    "/api/action/{name}",
    tags=["admin"],
    responses=_doc(
        schemas.ActionResult, schemas.ADMIN_DOOR_REFUSALS, schemas.BAD_REQUEST, schemas.host_faults(500, 504),
        schemas.not_found("No such action."),
    ),
)
def run_action(name: str, body: ActionBody, _admin: Optional[str] = Depends(require_admin)) -> dict[str, Any]:
    # Light sanity checks (panel-do re-validates authoritatively).
    if not ACTION_NAME_RE.match(name):
        raise HTTPException(400, "bad action name")
    registry = {a["name"]: a for a in panel_do_actions()}
    meta = registry.get(name)
    if meta is None:
        raise HTTPException(404, f"unknown action {name!r}")
    for i, arg in enumerate(body.args):
        if not ARG_RE.match(arg) or arg.startswith("-"):
            raise HTTPException(400, f"arg {i}: invalid")

    timeout = min(int(meta.get("timeout_sec", 60)) + 10, 660)
    try:
        proc = _sudo_panel_do(name, body.args, timeout)
    except subprocess.TimeoutExpired as e:
        _audit(_admin, name, body.args, "timeout")
        raise HTTPException(504, "action timed out") from e
    except OSError as e:
        _audit(_admin, name, body.args, "spawn-error")
        raise HTTPException(500, f"sudo failed: {e}") from e
    err = _err_detail(proc) if proc.returncode else ""
    _audit(_admin, name, body.args, proc.returncode, err)
    invalidate_containers_cache()  # e.g. a container action may have changed the fleet
    return {
        "ok": proc.returncode == 0,
        "exit_code": proc.returncode,
        "stdout": proc.stdout[-8000:],
        "stderr": proc.stderr[-8000:],
    }


# ─────────────────────────────── updates ────────────────────────────
# The lifecycle lives in panel-do (update-run / -force / -report / -preview /
# -rollback); this section is the HTTP shape + the MAJOR classification the
# dashboard badges off. The long work is detached INSIDE the update script
# (its step 6 restarts THIS service — the trigger must not be in its process
# tree), so every call here returns in seconds.


def _first_int(s: Optional[str]) -> Optional[int]:
    """First digit run of a version-ish string ('3.7.9'→3, 'v3'→3,
    '22-alpine'→22); None for lines with no major to compare (`latest`,
    `stable-alpine`)."""
    if not s:
        return None
    m = re.search(r"\d+", s)
    return int(m.group(0)) if m else None


def _classify_change(old: str, new: str) -> str:
    """major / minor / changed / unchanged for a version pair: major = the
    leading integer moved, minor = same major, changed = no comparable
    integer on one side."""
    if old == new:
        return "unchanged"
    if not old or not new:
        return "changed"
    po, pn = _first_int(old), _first_int(new)
    if po is None or pn is None:
        return "changed"
    return "major" if po != pn else "minor"


def _image_tag(ref: str) -> str:
    """'traefik:v3' → 'v3' — the comparable part (the registry host carries no version)."""
    return ref.rsplit(":", 1)[1] if ":" in ref else ""


def _read_text_or_empty(p: str) -> str:
    try:
        return Path(p).read_text()
    except OSError:
        return ""


def _parse_compose_images(text: str) -> dict[str, str]:
    """service → image ref from a compose file. Line-based (the file is
    hand-kept at 2/4-indent); an explicit `image:` wins, a `<<: *anchor` merge
    resolves to the anchor's image (the x-gpu-base pattern — gpu-* fleet
    instances carry no image line of their own)."""
    anchors: dict[str, str] = {}
    images: dict[str, str] = {}
    svc_anchor: dict[str, str] = {}
    section = None
    service = None
    for raw in text.splitlines():
        # inline comments stripped (compose allows `value # comment`) —
        # the radiance line depends on it
        line = raw.split(" #", 1)[0].rstrip()
        if not line.strip():
            continue
        indent = len(line) - len(line.lstrip(" "))
        key = line.strip()
        if indent == 0:
            section, service = None, None
            m = re.match(r"^x-([A-Za-z0-9_-]*):\s*&([A-Za-z0-9_-]+)\s*$", key)
            if m:
                section = f"anchor:{m.group(2)}"
                anchors[m.group(2)] = ""
            elif key.endswith(":"):
                section = "services" if key.rstrip(":") == "services" else "other"
        elif section == "services" and indent == 2 and key.endswith(":"):
            service = key[:-1].strip()
            svc_anchor.setdefault(service, "")
        elif section and section.startswith("anchor:") and indent == 2:
            if key.startswith("image:"):
                anchors[section[7:]] = key.split(":", 1)[1].strip()
        elif section == "services" and indent == 4 and service is not None:
            if key.startswith("image:"):
                images[service] = key.split(":", 1)[1].strip()
            elif key.startswith("<<:"):
                m = re.search(r"\*([A-Za-z0-9_-]+)", key)
                if m:
                    svc_anchor[service] = m.group(1)
    for service, alias in svc_anchor.items():
        if service not in images and anchors.get(alias):
            images[service] = anchors[alias]
    return images


def _parse_froms(text: str) -> list[str]:
    """FROM bases of a Dockerfile, in stage order."""
    out = []
    for line in text.splitlines():
        m = re.match(r"^\s*FROM\s+(\S+)", line, re.IGNORECASE)
        if m:
            out.append(m.group(1))
    return out


def _parse_ranges(text: str) -> dict[str, str]:
    """name → declared range from a requirements.txt line set."""
    out: dict[str, str] = {}
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        m = re.match(r"^([A-Za-z0-9._-]+)\s*(\S.*)$", line)
        if m:
            out[m.group(1)] = m.group(2)
    return out


def _npm_deps(text: str) -> dict[str, str]:
    try:
        d = json.loads(text)
    except (ValueError, TypeError):
        return {}
    if not isinstance(d, dict):
        return {}
    return {**d.get("dependencies", {}), **d.get("devDependencies", {})}


def _classify_update_row(s: dict[str, Any], images: dict[str, str]) -> str:
    """One update-report row's classification: removed (no container after
    the update) / unchanged (byte-identical image) / rebuilt (locally built —
    the build IS the version) / major (leading version integer moved) / minor
    / moved (a registry image without a comparable label, e.g. `latest`).
    images = the deployed compose's service → image refs, parsed once by the
    caller."""
    if s.get("post_image") is None:
        return "removed"
    if s["post_image"] == s.get("pre_image"):
        return "unchanged"
    if s["service"] not in images:
        return "rebuilt"
    if s.get("pre_version") is None or s.get("post_version") is None:
        return "moved"
    return _classify_change(s["pre_version"], s["post_version"])


def _preview_changes(data: dict[str, Any]) -> list[dict[str, str]]:
    """What the next update would move: the clone's line files (from panel-do
    — the clone is NOT panel-readable: its users_database.yml holds argon2
    hashes) vs the deployed copies (readable here: the sync keeps them 0644).
    One row per changed line; the dashboard highlights every `major`."""
    files = data.get("files") or {}
    changes: list[dict[str, str]] = []

    dep = _parse_compose_images(_read_text_or_empty("/opt/panel/docker-compose.yml"))
    new = _parse_compose_images(files.get("compose") or "")
    for svc in sorted(set(dep) | set(new)):
        old, nw = dep.get(svc, ""), new.get(svc, "")
        if old != nw:
            changes.append({"kind": "image", "name": svc, "old": old, "new": nw,
                            "change": _classify_change(_image_tag(old), _image_tag(nw))})

    depf = _parse_froms(_read_text_or_empty("/opt/panel/panel-frontend/Dockerfile"))
    newf = _parse_froms(files.get("dockerfile") or "")
    for i in range(max(len(depf), len(newf))):
        old = depf[i] if i < len(depf) else ""
        nw = newf[i] if i < len(newf) else ""
        if old != nw:
            changes.append({"kind": "base", "name": f"panel-web FROM #{i + 1}", "old": old, "new": nw,
                            "change": _classify_change(_image_tag(old), _image_tag(nw))})

    depn = _npm_deps(_read_text_or_empty("/opt/panel/panel-frontend/package.json"))
    newn = _npm_deps(files.get("package_json") or "")
    for pkg in sorted(set(depn) | set(newn)):
        old, nw = depn.get(pkg, ""), newn.get(pkg, "")
        if old != nw:
            changes.append({"kind": "npm", "name": pkg, "old": old, "new": nw,
                            "change": _classify_change(old, nw)})

    depp = _parse_ranges(_read_text_or_empty("/opt/panel-api/requirements.txt"))
    newp = _parse_ranges(files.get("requirements") or "")
    for pkg in sorted(set(depp) | set(newp)):
        old, nw = depp.get(pkg, ""), newp.get(pkg, "")
        if old != nw:
            changes.append({"kind": "pip", "name": pkg, "old": old, "new": nw,
                            "change": _classify_change(old, nw)})
    return changes


def _update_fetch(name: str) -> dict[str, Any]:
    try:
        proc = _sudo_panel_do(name, [], 60.0)
    except (subprocess.TimeoutExpired, OSError) as e:
        raise HTTPException(500, f"panel-do {name}: {e}") from e
    if proc.returncode != 0:
        raise HTTPException(500, f"{name} failed: {proc.stderr.strip()[-300:]}")
    try:
        data = json.loads(proc.stdout)
    except json.JSONDecodeError as e:
        raise HTTPException(502, f"{name}: bad JSON: {e}") from e
    if not isinstance(data, dict):
        raise HTTPException(502, f"{name}: expected a JSON object")
    return data


def _update_action(name: str, user: Optional[str], timeout: float) -> dict[str, Any]:
    """Run a fast (detached-launch) update action. Expected skips (dirty
    clone, already running — panel-do exit 75, EX_TEMPFAIL) come back as
    ok:false with the skip message, not a 5xx: the UI renders them, they are
    not server faults. (The timer's unit maps 75 → clean exit via
    SuccessExitStatus.)"""
    try:
        proc = _sudo_panel_do(name, [], timeout)
    except subprocess.TimeoutExpired as e:
        _audit(user, name, [], "timeout")
        raise HTTPException(504, f"{name} timed out") from e
    except OSError as e:
        _audit(user, name, [], "spawn-error")
        raise HTTPException(500, f"sudo failed: {e}") from e
    err = _err_detail(proc) if proc.returncode else ""
    _audit(user, name, [], proc.returncode, err)
    return {
        "ok": proc.returncode == 0,
        "exit_code": proc.returncode,
        "stdout": proc.stdout[-4000:],
        "stderr": proc.stderr[-4000:],
    }


class UpdateRunBody(BaseModel):
    # force = the panel's "run anyway" (dirty clone): panel-do update-run-force.
    force: bool = False


@app.post("/api/update", tags=["admin"], responses=_doc(schemas.ActionResult, schemas.ADMIN_DOOR_REFUSALS, schemas.host_faults(500, 504)))
def update_run(body: UpdateRunBody, _admin: Optional[str] = Depends(require_admin)) -> dict[str, Any]:
    # Returns in seconds: the action launches the script DETACHED (the update
    # restarts this service — the trigger cannot be in its process tree).
    name = "update-run-force" if body.force else "update-run"
    return _update_action(name, _admin, 120.0)


@app.post(
    "/api/update/rollback",
    tags=["admin"],
    responses=_doc(schemas.ActionResult, schemas.ADMIN_DOOR_REFUSALS, schemas.host_faults(500, 504)),
)
def update_rollback(_admin: Optional[str] = Depends(require_admin)) -> dict[str, Any]:
    return _update_action("update-rollback", _admin, 120.0)


@app.get("/api/update", tags=["admin"], responses=_doc(schemas.UpdateReport, schemas.ADMIN_DOOR_REFUSALS, schemas.host_faults(500, 502)))
def update_status(_admin: Optional[str] = Depends(require_admin)) -> dict[str, Any]:
    # The dashboard's control-plane poll; rows are classified here (panel-do
    # emits raw facts).
    data = _update_fetch("update-report")
    images = _parse_compose_images(_read_text_or_empty("/opt/panel/docker-compose.yml"))
    for row in data.get("services", []):
        row["change"] = _classify_update_row(row, images)
    return data


@app.get(
    "/api/update/preview",
    tags=["admin"],
    responses=_doc(schemas.UpdatePreview, schemas.ADMIN_DOOR_REFUSALS, schemas.host_faults(500, 502)),
)
def update_preview(_admin: Optional[str] = Depends(require_admin)) -> dict[str, Any]:
    data = _update_fetch("update-preview")
    data["changes"] = _preview_changes(data)
    # `files` is the raw diff input (~20 KB) — not dashboard data.
    data.pop("files", None)
    return data


# ─────────────────────────── LLM fallback router ─────────────────────────────
# llm.pietrasik.top → this service (router in traefik/dynamic/llm.yml). Routes
# OpenAI-style /v1/* to the FIRST up instance in the admin-configured order
# (panel Settings) — strictly single-active, never load-split.
#
# Gate: Bearer LLM_API_KEY, same as the per-instance subdomains. No Authelia
# (API clients, not browsers); NOT bypassed by PANEL_DEV=1 (local dev of the
# router needs LLM_API_KEY set to any non-empty value).
#
# The order holds compose service names, validated against the live gpu-*
# containers and resolved to edge IPs server-side — no arbitrary host, so no
# SSRF surface beyond the fleet.

LLM_PROBE_INTERVAL_S = 30.0  # background /health refresh per instance
LLM_PROBE_TIMEOUT_S = 3.0  # /health budget (connect+read)
LLM_STALE_AFTER_S = 90.0  # a cached "up" older than this forces an on-demand re-probe
LLM_MAX_ORDER = 8
# Hard cap on /v1 request bodies (bytes). Buffering is intrinsic to the
# fallback router (the instance is picked per request, and a 5xx must fall
# through to the next), so the whole body sits in RAM before any forward —
# this caps a leaked-key/buggy-client memory attack on an internet-facing
# endpoint. 64 MB covers coding-agent workloads (base64 images inflate ~33%,
# one request can carry several multi-MB crops).
LLM_MAX_BODY = 64 * 1024 * 1024
GPU_NAME_RE = re.compile(r"^gpu-[a-z0-9][a-z0-9-]{0,62}$")

# Stripped in both directions: RFC 7230 hop-by-hop + content-length
# (recomputed by starlette) + accept-encoding (forced identity, so upstream
# bytes pass through untransmuted).
HOP_BY_HOP = frozenset(
    {
        "connection",
        "keep-alive",
        "proxy-authenticate",
        "proxy-authorization",
        "te",
        "trailer",
        "transfer-encoding",
        "upgrade",
        "host",
        "content-length",
        "accept-encoding",
    }
)

_llm_http: Optional[httpx.AsyncClient] = None  # created in lifespan
_llm_health: dict[str, dict[str, Any]] = {}  # name → {"up": bool, "at": float, "err": str}
_edge_ips_cache: dict[str, Any] = {"data": None, "at": 0.0}
EDGE_IPS_TTL = 5.0  # IPs only change when a container is (re)created


def _llm_load() -> list[str]:
    """The priority order from disk (small file; re-read per use, no lock)."""
    try:
        data = json.loads(LLM_SETTINGS_PATH.read_text())
    except (OSError, json.JSONDecodeError):
        return []
    order = data.get("order")
    return [n for n in order if isinstance(n, str)] if isinstance(order, list) else []


def _llm_save(order: list[str]) -> None:
    LLM_SETTINGS_PATH.parent.mkdir(parents=True, exist_ok=True)
    # Unique tmp per writer: a shared name lets a concurrent PUT's os.replace
    # 500 on the path the winner already renamed. mkstemp: 0600, same dir.
    fd, tmp = tempfile.mkstemp(
        prefix=LLM_SETTINGS_PATH.name + ".", suffix=".tmp", dir=LLM_SETTINGS_PATH.parent
    )
    try:
        with os.fdopen(fd, "w") as f:
            f.write(json.dumps({"order": order}, indent=2) + "\n")
        os.replace(tmp, LLM_SETTINGS_PATH)
    except BaseException:
        os.unlink(tmp)
        raise


def _edge_ips() -> dict[str, str]:
    """Container name → edge-network IPv4 (panel-do edge-ips, 5 s cache);
    empty on failure (e.g. the edge network was deleted) — instances then
    simply report down, never a wrong IP."""
    now = time.monotonic()
    if _edge_ips_cache["data"] is not None and now - _edge_ips_cache["at"] < EDGE_IPS_TTL:
        return _edge_ips_cache["data"]
    out: dict[str, str] = {}
    try:
        proc = _sudo_panel_do("edge-ips", [], 20.0)
        if proc.returncode == 0:
            data = json.loads(proc.stdout or "{}")
            # docker renders an empty .Containers map as null on some versions
            if isinstance(data, dict):
                for ep in data.values():
                    name = (ep.get("Name") or "").lstrip("/")
                    ip = (ep.get("IPv4Address") or "").partition("/")[0]
                    if name and ip:
                        out[name] = ip
    except (OSError, subprocess.TimeoutExpired, json.JSONDecodeError):
        pass
    _edge_ips_cache["data"] = out
    _edge_ips_cache["at"] = now
    return out


def _llm_mark(name: str, up: bool, err: str = "") -> None:
    _llm_health[name] = {"up": up, "at": time.monotonic(), "err": err}


def _llm_fresh_down(name: str) -> bool:
    """Knows it's down, recently — skip it (avoids connect hangs on a wedged
    instance). Once stale, the proxy tries it anyway (connection-refused
    fails in ms), so a dead probe loop can't wedge failover."""
    h = _llm_health.get(name)
    now = time.monotonic()
    return bool(h and not h["up"] and now - h["at"] < LLM_PROBE_INTERVAL_S)


async def _llm_probe(client: httpx.AsyncClient, name: str, ip: str) -> None:
    try:
        r = await client.get(f"http://{ip}:8000/health", timeout=LLM_PROBE_TIMEOUT_S)
        _llm_mark(name, r.status_code == 200, "" if r.status_code == 200 else f"/health → {r.status_code}")
    except httpx.HTTPError as e:
        _llm_mark(name, False, type(e).__name__)


async def _llm_probe_loop() -> None:
    while True:
        await asyncio.sleep(LLM_PROBE_INTERVAL_S)
        if _llm_http is None:
            continue
        try:
            order = await asyncio.to_thread(_llm_load)
            ips = await asyncio.to_thread(_edge_ips)
            fleet = await asyncio.to_thread(_gpu_fleet)
        except Exception:  # a probe-cycle hiccup is not fatal
            continue
        ip_by_name = _gpu_ip_by_name(fleet, ips)

        async def one(name: str) -> None:
            ip = ip_by_name.get(name, "")  # noqa: B023 — gathered this same iteration, so ip_by_name can't rebind
            if ip:
                await _llm_probe(_llm_http, name, ip)
            else:
                _llm_mark(name, False, "container not on the edge network")

        await asyncio.gather(*(one(n) for n in order), return_exceptions=True)
        # forget names removed from the order (keeps the status map clean)
        for name in [n for n in _llm_health if n not in order]:
            del _llm_health[name]


def _gpu_fleet() -> list[dict[str, str]]:
    """All gpu-* containers (running or stopped) as {name, container, display,
    state}. `name` is the compose SERVICE name (what the order, the traefik
    rules and `make rollback` use) when the label is present, else the
    container name (a hand-`docker run`-ed gpu-*); `container` is the docker
    name _edge_ips() maps to an IP — compose prefixes it (panel-gpu-tp2), so
    keying on it would find nothing on the deployed stack."""
    out: list[dict[str, str]] = []
    for x in containers_cached():
        raw_names = x.get("Names") or ""
        container = str(raw_names[0] if isinstance(raw_names, list) else raw_names or "").lstrip("/")
        svc = _cli_label_get(x.get("Labels") or "", "com.docker.compose.service")
        name = svc if svc and GPU_NAME_RE.match(svc) else container
        if not name.startswith("gpu-"):
            continue
        state = x.get("State", "unknown")
        # a recreated service leaves its old container in `ps -a` — two rows
        # may claim one name; keep the running one
        for i, f in enumerate(out):
            if f["name"] == name:
                if not (f["state"] == "running" and state != "running"):
                    out.pop(i)
                break
        # a bare `panel.manage=true` label is a marker, not a display name
        display = _cli_label_get(x.get("Labels") or "", MANAGE_LABEL)
        out.append(
            {
                "name": name,
                "container": container,
                "display": display if display and display != "true" else name,
                "state": state,
            }
        )
    return sorted(out, key=lambda f: f["name"])


def _gpu_fleet_view() -> list[dict[str, str]]:
    """All gpu-* containers (running or stopped): the UI's add-list."""
    return [{"name": f["name"], "display": f["display"], "state": f["state"]} for f in _gpu_fleet()]


def _gpu_ip_by_name(fleet: list[dict[str, str]], ips: dict[str, str]) -> dict[str, str]:
    """Order name → edge-network IP ("" = no container row or no IP)."""
    return {f["name"]: ips.get(f["container"], "") for f in fleet}


def _llm_status_view(order: list[str]) -> tuple[dict[str, str], Optional[str]]:
    """(status per name, active name) — active mirrors the proxy's first
    candidate: anything not freshly parked."""
    status: dict[str, str] = {}
    active: Optional[str] = None
    for name in order:
        h = _llm_health.get(name)
        if h is not None and time.monotonic() - h["at"] < LLM_STALE_AFTER_S:
            status[name] = "up" if h["up"] else "down"
        else:
            status[name] = "unknown"
        if active is None and not _llm_fresh_down(name):
            active = name
    return status, active


async def _llm_stream(upstream: httpx.Response) -> StreamingResponse:
    # location stripped too: a 3xx would carry an internal http://<edge-ip>
    # Location — never forward an internal address to the client.
    headers = {
        k: v
        for k, v in upstream.headers.items()
        if k.lower() not in HOP_BY_HOP and k.lower() != "location"
    }

    async def body():
        try:
            async for chunk in upstream.aiter_raw():
                yield chunk
        finally:
            await upstream.aclose()  # client disconnect → finally → close upstream

    return StreamingResponse(body(), status_code=upstream.status_code, headers=headers)


def require_forward_auth_admin(
    remote_user: Optional[str] = Header(default=None),
    remote_groups: Optional[str] = Header(default=None),
) -> Optional[str]:
    """require_admin minus X-Panel-Token, for the fleet-open router (a browser
    can't hold the panel token). On the routed path Traefik strips
    client-supplied Remote-* headers, so their presence proves the request
    passed forward-auth. Caveat: the 172.17.0.1 bind is reachable from any
    edge container, where the headers are NOT stripped — a spoofed
    Remote-User gets the key; accepted (docs/ARCHITECTURE.md), since such an
    attacker already sits on the fleet's own network. Admins-only is enforced
    here, as in the panel."""
    if DEV_MODE:
        return None
    if not remote_user:
        raise HTTPException(401, "missing Remote-User (direct bind hit?)")
    if "admins" not in set(GROUP_SPLIT_RE.split(remote_groups or "")):
        raise HTTPException(403, "admins only")
    return remote_user


@app.get("/open", include_in_schema=False)
def llm_dashboard_open(_admin: Optional[str] = Depends(require_forward_auth_admin)):
    """Key bootstrap for the radiance dashboards: https://<sub>.pietrasik.top/open.
    The dashboard HTML is public on every instance host, but its data calls
    need the bearer key and the page only reads it from its OWN origin's
    localStorage — no URL param, and a panel page can't write cross-origin.
    This one-line page, served on the instance's own origin by this service
    (which holds LLM_API_KEY), writes it and bounces to /.
    no-store: the key must never sit in a browser cache (localStorage is
    exactly where typing it into the header field would put it)."""
    if not LLM_API_KEY:
        raise HTTPException(503, "LLM_API_KEY not configured (fleet not set up)")
    # </script> in the key would close the inline script early in the browser
    key_json = json.dumps(LLM_API_KEY).replace("<", "\\u003c")
    html = (
        "<!doctype html><meta charset=utf-8><title>opening radiance…</title>"
        f"<script>try{{localStorage.setItem('radiance.key',{key_json});location.replace('/')}}"
        "catch(e){document.title='radiance: key not set — open / and use the API key field in the header'}</script>"
        "<noscript>JavaScript is required. Open <code>/</code> and type the API key into the "
        "field in the header.</noscript>"
    )
    return HTMLResponse(html, headers={"Cache-Control": "no-store"})


# ─────────────────────────── search gate (forwardAuth) ──────────────────────
# /gate/search — Traefik forwardAuth target for search.pietrasik.top. Answers
# EXACTLY 200/401/503, never 3xx: forwardAuth copies any other status + body
# to the client verbatim (a 3xx would arrive as a redirect the client
# follows). 503 = LLM_API_KEY not configured (fleet never set up).
#
# Key reuse is an owner decision: the gate authenticates with the SAME
# LLM_API_KEY as /v1 (trade-offs in docs/ARCHITECTURE.md — rotating the key
# re-creates the gpu-* containers; a leaked key grants search too). Bearer
# AND Basic (username ignored, constant-time on the key bytes) — Basic
# exists for mcp-searxng, which is Basic-only. open_metrics must never be
# set to this key (see compose/searxng/settings.yml) — the doctor's
# /metrics→404 probe makes that structural.
#
# Placement: ROOT, never /api. This handler deliberately carries NO
# require_admin (it is a key checker) — under /api it would ride the
# panel-api router, whose panel-secret middleware auto-injects the token for
# whatever Authelia session arrives. At root, nothing on the panel host
# forwards to it: the panel-web router serves the SPA, and only
# PathPrefix(/api) hits panel-api — the gate is internet-unreachable except
# via search.'s forwardAuth. The doctor pins the negative: panel-host
# /gate/search must answer Authelia/panel-web, never gate JSON.
#
# Reads ONLY Authorization; never consults Remote-*; NOT bypassed by
# PANEL_DEV=1 (the /v1 precedent).


def _search_key_ok(authorization: str | None) -> bool:
    """True iff authorization carries LLM_API_KEY (Bearer or Basic password)."""
    scheme, _, token = (authorization or "").partition(" ")
    if not LLM_API_KEY:
        return False
    t = token.strip()
    if scheme.lower() == "bearer":
        # compare_digest(str, str) raises TypeError on non-ASCII — a 500
        # where a 401 belongs (hence the .encode() pairs throughout).
        return secrets.compare_digest(t.encode(), LLM_API_KEY.encode())
    if scheme.lower() == "basic":
        try:
            user_pass = base64.b64decode(t).decode()
        except Exception:  # an undecodable token is a 401, not a crash
            return False
        password = user_pass.partition(":")[2]
        return secrets.compare_digest(password.encode(), LLM_API_KEY.encode())
    return False


@app.api_route(
    "/gate/search",
    methods=["GET", "POST", "PUT", "PATCH", "DELETE", "HEAD"],
    include_in_schema=False,
)
def search_gate(request: Request):
    if not LLM_API_KEY:
        return JSONResponse({"error": "LLM_API_KEY not configured"}, status_code=503)
    if _search_key_ok(request.headers.get("authorization")):
        return Response(status_code=200)
    return JSONResponse({"error": "invalid api key"}, status_code=401)


@app.get("/", tags=["public"], responses=_doc(schemas.Root))
def root() -> dict[str, str]:
    # Direct bind only: the llm.pietrasik.top router is scoped to /v1 and
    # panel.pietrasik.top serves / from panel-web. Handy for a sanity curl.
    return {
        "service": "panel-api",
        "llm": "https://llm.pietrasik.top/v1",
        "panel": "https://panel.pietrasik.top/api (Authelia admins)",
        "machine": "/machine/gen (edge segment + fleet key — no public route; make doctor)",
    }


# Out of the exported contract (tools/export_openapi.py): a passthrough to an
# OpenAI-compatible backend, whose contract is that API and not this route — and
# one route across six methods exports six operations sharing one operationId.
@app.api_route(
    "/v1/{path:path}",
    methods=["GET", "POST", "PUT", "PATCH", "DELETE", "HEAD"],
    include_in_schema=False,
)
async def llm_proxy(path: str, request: Request):
    # Same gate as the per-instance subdomains — the key, not Authelia.
    scheme, _, token = (request.headers.get("authorization") or "").partition(" ")
    if not (
        LLM_API_KEY
        and scheme.lower() == "bearer"
        and secrets.compare_digest(token.strip().encode(), LLM_API_KEY.encode())
    ):
        return JSONResponse(
            {"error": {"message": "Invalid API key.", "type": "invalid_request_error", "code": "invalid_api_key"}},
            status_code=401,
        )
    # Stream-cap: stop reading at LLM_MAX_BODY (a full buffer makes the cap
    # decorative).
    body = bytearray()
    async for chunk in request.stream():
        body += chunk
        if len(body) > LLM_MAX_BODY:
            return JSONResponse(
                {"error": {"message": "Request body too large.", "type": "invalid_request_error", "code": "body_too_large"}},
                status_code=413,
            )
    body = bytes(body)
    headers = {k: v for k, v in request.headers.items() if k.lower() not in HOP_BY_HOP}
    headers["accept-encoding"] = "identity"

    order = await asyncio.to_thread(_llm_load)
    ips = await asyncio.to_thread(_edge_ips)
    try:
        fleet = await asyncio.to_thread(_gpu_fleet)
    except HTTPException:
        fleet = []  # panel-do down: degrade to 503-with-reasons, not a 500
    ip_by_name = _gpu_ip_by_name(fleet, ips)
    names_in_fleet = {f["name"] for f in fleet}
    reasons = []
    for name in order:
        if _llm_fresh_down(name):
            reasons.append(f"{name}: down ({_llm_health[name]['err']})")
            continue
        if name not in names_in_fleet:
            reasons.append(f"{name}: container not found (stale order entry?)")
            continue
        ip = ip_by_name.get(name, "")
        if not ip:
            reasons.append(f"{name}: not on the edge network")
            continue
        try:
            upstream = await _llm_http.send(
                _llm_http.build_request(
                    request.method, f"http://{ip}:8000/v1/{path}", headers=headers, content=body
                ),
                stream=True,
            )
        except httpx.HTTPError as e:
            _llm_mark(name, False, type(e).__name__)
            reasons.append(f"{name}: {type(e).__name__}")
            continue
        if upstream.status_code >= 500:
            # 5xx = the instance answered but didn't process the request —
            # park it and fall through to the next rather than bounce the
            # client.
            await upstream.aclose()
            _llm_mark(name, False, f"HTTP {upstream.status_code}")
            reasons.append(f"{name}: HTTP {upstream.status_code}")
            continue
        return await _llm_stream(upstream)
    msg = (
        f"No LLM instance is up — {'; '.join(reasons)}"
        if reasons
        else "No LLM instance configured (set the order in the panel Settings)"
    )
    return JSONResponse(
        {"error": {"message": msg, "type": "server_error", "code": "no_instance_up"}},
        status_code=503,
    )


class LLMSettingsBody(BaseModel):
    order: list[str] = []


@app.get(
    "/api/settings/llm",
    tags=["admin"],
    responses=_doc(schemas.LlmSettings, schemas.ADMIN_DOOR_REFUSALS, schemas.host_faults(500, 502)),
)
def llm_settings_get(_admin: Optional[str] = Depends(require_admin)) -> dict[str, Any]:
    order = _llm_load()
    status, active = _llm_status_view(order)
    return {
        "order": order,
        "status": status,
        "active": active,
        "fleet": _gpu_fleet_view(),
        "probe_interval_s": LLM_PROBE_INTERVAL_S,
    }


@app.put(
    "/api/settings/llm",
    tags=["admin"],
    responses=_doc(schemas.LlmSettingsSaved, schemas.ADMIN_DOOR_REFUSALS, schemas.BAD_REQUEST, schemas.host_faults(500, 502)),
)
def llm_settings_put(body: LLMSettingsBody, _admin: Optional[str] = Depends(require_admin)) -> dict[str, Any]:
    known = {f["name"] for f in _gpu_fleet_view()}
    order: list[str] = []
    for name in body.order:
        if not GPU_NAME_RE.match(name):
            raise HTTPException(400, f"bad instance name {name!r} (want gpu-<name>)")
        if name not in known:
            raise HTTPException(400, f"unknown instance {name!r} (not a gpu-* container)")
        if name not in order:
            order.append(name)
    if len(order) > LLM_MAX_ORDER:
        raise HTTPException(400, f"at most {LLM_MAX_ORDER} instances in the order")
    _llm_save(order)
    _audit(_admin, "llm-settings-put", order, 0)
    status, active = _llm_status_view(order)
    return {"order": order, "status": status, "active": active}


# ─────────────────────────── GPU pool ────────────────────────────────────────
# The GPU view: which cards each fleet instance runs on, the pool's
# free/held per card, auto-grab, autostart, and card reservations.
#
# State split: the LEDGER (gpu_pool.py / gpu-pool.json) is intent — written
# by panel-api + the boot oneshot under gpu_pool.gpu_lock(). The OVERRIDE
# (gpu-pool-override.yml) is its compose projection (ROCR_VISIBLE_DEVICES per
# instance); every compose render that can create/recreate a fleet container
# includes it so `make update` recreates keep the assignment.
# LIVE holds come from the containers themselves (panel-do gpu-live) — the
# ledger is never consulted for "what is up". Privileged work is panel-do
# (gpu-fleet / gpu-live / gpu-apply / gpu-stop); this section only computes
# + persists state.


def _panel_do_json(action: str, timeout: float) -> Any:
    """panel-do action → parsed JSON (500/502 on the way, like list-services)."""
    try:
        proc = _sudo_panel_do(action, [], timeout)
    except (OSError, subprocess.TimeoutExpired) as e:
        raise HTTPException(500, f"panel-do {action}: {e}") from e
    if proc.returncode != 0:
        raise HTTPException(500, f"{action} failed: {proc.stderr.strip()[-300:]}")
    try:
        return json.loads(proc.stdout)
    except json.JSONDecodeError as e:
        raise HTTPException(502, f"{action}: bad JSON: {e}") from e


def _fleet_defs() -> list[dict[str, Any]]:
    """The fleet's static half (panel-do gpu-fleet). Fresh, not cached —
    it feeds the override PRUNE, and a stale fleet set would let a removed
    service's entry linger in the override (a phantom service with no image
    would break every compose render)."""
    data = _panel_do_json("gpu-fleet", 25.0)
    if not isinstance(data, list):
        raise HTTPException(502, "gpu-fleet: expected a JSON array")
    return data


def _live_fleet() -> list[dict[str, Any]]:
    """The fleet's live half (panel-do gpu-live): {service, container, state,
    gpus}. Empty on failure → the pool simply shows nothing held."""
    data = _panel_do_json("gpu-live", 25.0)
    return data if isinstance(data, list) else []


def _gpu_pool_view(
    gpus: list[dict[str, Any]],
    defs: list[dict[str, Any]],
    live: list[dict[str, Any]],
    ledger: dict[str, Any],
) -> dict[str, Any]:
    """The GPU view's shape: pool (live holds + reservations) + instances
    (ledger ∪ live). `assigned` (ledger) and `holding` (live) are shown
    separately — drift between them means an apply failed or a hand-run
    compose diverged."""
    cards_total = len(gpus)
    bdf_by_index = {
        e["rocr_index"]: e["pci_slot"]
        for e in gpus
        if e.get("rocr_index") is not None and e.get("pci_slot")
    }
    holds = gpu_pool.live_holds(live)
    state_by_service: dict[str, str] = {}
    for row in live:
        svc, st = row.get("service"), row.get("state", "unknown")
        if not isinstance(svc, str) or not isinstance(st, str):
            continue
        # a recreated service leaves its old container in `ps -a` — prefer
        # the holding state, same rule as _gpu_fleet()
        cur = state_by_service.get(svc)
        if cur is None or (st in gpu_pool.HOLDING_STATES and cur not in gpu_pool.HOLDING_STATES):
            state_by_service[svc] = st
    instances: list[dict[str, Any]] = []
    for d in defs:
        name = d.get("name")
        if not isinstance(name, str):
            continue
        st = state_by_service.get(name, "absent")
        assigned = ledger["allocations"].get(name)
        private = bool(d.get("private"))
        host = d.get("host")
        if not isinstance(host, str) or not host:
            host = "" if private else name[4:]
        if private:
            host = ""
        instances.append(
            {
                "name": name,
                "display": d.get("display") or name,
                "host": host,
                "cards_needed": int(d.get("cards") or 1),
                "assigned": sorted(assigned) if assigned else None,
                "holding": gpu_pool.holding_of(live, name) or None,
                "state": st,
                "running": st in gpu_pool.HOLDING_STATES,
                "autostart": name in ledger["autostart"],
                "private": private,
            }
        )
    by_name = {i["name"]: i for i in instances}
    instances = [by_name[n] for n in gpu_pool.apply_instance_order(list(by_name), ledger["order"])]
    reserved = ledger["reserved"]
    return {
        "cards": cards_total,
        "pool": [
            {
                "index": c,
                "holder": holds.get(c),
                "reserved": (
                    {"for": r["for"], "note": r["note"]} if (r := reserved.get(c)) else None
                ),
            }
            for c in range(cards_total)
        ],
        "instances": instances,
        "autostart": list(ledger["autostart"]),
        "warnings": (
            gpu_pool.autostart_warnings(ledger)
            + gpu_pool.assignment_warnings(defs, ledger)
            + gpu_pool.reservation_warnings(defs, ledger, cards_total, holds, bdf_by_index)
        ),
    }


def _gpu_pool_now() -> dict[str, Any]:
    """Fresh view after a mutation — self-consistent response, no second
    round-trip."""
    defs = _fleet_defs()
    live = _live_fleet()
    with gpu_pool.gpu_lock():
        ledger = gpu_pool.load_ledger()
        gpu_pool.sync_override(ledger, {d["name"] for d in defs if isinstance(d.get("name"), str)})
    return _gpu_pool_view(amd_gpus(), defs, live, ledger)


def _panel_do_checked(name: str, args: list[str], user: Optional[str]) -> None:
    """Run a panel-do action; audit + raise on failure (the GPU endpoints'
    shared privileged tail)."""
    meta = {a["name"]: a for a in panel_do_actions()}.get(name)
    timeout = min(int(meta.get("timeout_sec", 60)) + 10, 660) if meta else 330
    try:
        proc = _sudo_panel_do(name, args, timeout)
    except subprocess.TimeoutExpired:
        _audit(user, name, args, "timeout")
        raise HTTPException(504, f"{name} timed out") from None
    except OSError as e:
        _audit(user, name, args, "spawn-error")
        raise HTTPException(500, f"sudo failed: {e}") from e
    if proc.returncode != 0:
        detail = _err_detail(proc)
        _audit(user, name, args, proc.returncode, detail)
        raise HTTPException(502, f"{name} failed: {detail}")
    _audit(user, name, args, 0)
    invalidate_containers_cache()  # the fleet just changed


def _check_gpu_name(service: str) -> None:
    if not GPU_NAME_RE.match(service):
        raise HTTPException(400, f"bad instance name {service!r} (want gpu-<name>)")


def _gpus_plan_start_checked(service: str) -> tuple[dict[str, Any], list[int]]:
    """The locked plan + save + override-sync of a GPU-aware start (the shared
    core of gpus_start and its idle-stop retry). Raises ValueError
    (user-ready) on conflict, like gpu_pool.plan_start."""
    with gpu_pool.gpu_lock():
        ledger = gpu_pool.load_ledger()
        defs = _fleet_defs()
        live = _live_fleet()
        ledger, gpus = gpu_pool.plan_start(ledger, defs, live, len(amd_gpus()), service)
        gpu_pool.save_ledger(ledger)
        gpu_pool.sync_override(ledger, {d["name"] for d in defs if isinstance(d.get("name"), str)})
    return ledger, gpus


def _gen_idle_conflict_stops(
    defs: list[dict[str, Any]],
    live: list[dict[str, Any]],
    ledger: dict[str, Any],
    cards_total: int,
    service: str,
) -> list[str]:
    """The IDLE gen slots whose cards would block this start — the Gen
    section's lazy-stop rule applied to an admin's explicit start, on the
    same lane the engine's tick yields (a queued job's start takes the same
    set). A drained gen slot yields; a busy slot or any LLM instance never
    does (the start fails as before — the shortage named, the holders in the
    GPUs view). The stops come back only when they would actually cover the
    lane (slot_status down-idle-stops) — a lane the yield can't cover (a
    busy holder, a fenced card, a pool short even after the yield) is NOT
    stopped into.

    The lane: for a gen slot, slot_status's — the saved set when usable,
    else the FREE-GRAB lane (an unassigned slot yields its idle neighbours
    too, instead of failing on a pool the yield would cover). For any other
    instance (an LLM), start_preference's set — the saved set when it is
    shape-valid, EVEN while held (stopping those holders is exactly what
    makes plan_start take the saved set back), else the free set (its cards
    are free by construction and hold nothing stoppable)."""
    if gpu_pool.is_running(live, service):
        return []
    if gpu_pool.cards_needed(defs, service) is None:
        return []  # not a fleet instance — nothing to stop (plan_start would say so)
    holds = gpu_pool.live_holds(live)
    slots = gen_jobs.build_slots(gen_jobs.build_instances(defs, live, ledger, {}))
    if service in slots:
        st = gen_jobs.slot_status(
            slots, gen_jobs.load_jobs()["jobs"], holds, cards_total, ledger["reserved"]
        ).get(service)
        if st is None or st["state"] != "down-idle-stops":
            return []
        return list(st["stops"])
    target = gpu_pool.start_preference(ledger, defs, live, cards_total, service)
    jobs = gen_jobs.load_jobs()["jobs"]
    out: list[str] = []
    for c in target:
        holder = holds.get(c)
        if holder and holder in slots and not gen_jobs.flights_on_slot(jobs, holder) and holder not in out:
            out.append(holder)
    return sorted(out)


@app.get("/api/gpus", tags=["admin"], responses=_doc(schemas.GpuPool, schemas.ADMIN_DOOR_REFUSALS, schemas.host_faults(500, 502)))
def gpus_view(_admin: Optional[str] = Depends(require_admin)) -> dict[str, Any]:
    defs = _fleet_defs()
    live = _live_fleet()
    with gpu_pool.gpu_lock():
        # reload under the lock + converge the ledger and the override —
        # prune entries for removed services, no-op writes when in sync.
        ledger = gpu_pool.load_ledger()
        fleet = {d["name"] for d in defs if isinstance(d.get("name"), str)}
        ledger, changed = gpu_pool.prune_ledger(ledger, fleet)
        if changed:
            gpu_pool.save_ledger(ledger)
        gpu_pool.sync_override(ledger, fleet)
    return _gpu_pool_view(amd_gpus(), defs, live, ledger)


class GpuAssignBody(BaseModel):
    service: str
    gpus: str = "auto"  # "auto" (lowest free set) or "0,1" (explicit)


@app.post(
    "/api/gpus/assign",
    tags=["admin"],
    responses=_doc(schemas.GpuPool, schemas.ADMIN_DOOR_REFUSALS, schemas.BAD_REQUEST, schemas.host_faults(500, 502, 504)),
)
def gpus_assign(body: GpuAssignBody, _admin: Optional[str] = Depends(require_admin)) -> dict[str, Any]:
    """Assign cards and (re)create the instance on them — GPU env only exists
    at container creation, so "set cards" and "run on them" are one
    operation. Running instance → brief downtime (the model reloads)."""
    _check_gpu_name(body.service)
    spec = body.gpus.strip()
    if spec != "auto":
        try:
            gpu_pool.parse_cards(spec)
        except ValueError as e:
            raise HTTPException(400, str(e)) from e
    user = _admin
    with gpu_pool.gpu_lock():
        ledger = gpu_pool.load_ledger()
        defs = _fleet_defs()
        live = _live_fleet()
        try:
            ledger, gpus = gpu_pool.allocate(ledger, defs, live, len(amd_gpus()), body.service, spec)
        except ValueError as e:
            raise HTTPException(400, str(e)) from e
        gpu_pool.save_ledger(ledger)
        gpu_pool.sync_override(ledger, {d["name"] for d in defs if isinstance(d.get("name"), str)})
    _panel_do_checked("gpu-apply", [body.service], user)
    _audit(user, "gpu-assign", [body.service, spec, ",".join(map(str, gpus))], 0)
    return _gpu_pool_now()


class GpuServiceBody(BaseModel):
    service: str


@app.post(
    "/api/gpus/start",
    tags=["admin"],
    responses=_doc(schemas.GpuPool, schemas.ADMIN_DOOR_REFUSALS, schemas.BAD_REQUEST, schemas.host_faults(500, 502, 504)),
)
def gpus_start(body: GpuServiceBody, _admin: Optional[str] = Depends(require_admin)) -> dict[str, Any]:
    """GPU-aware start (also the create+start path for a container-less
    instance): the saved set when it is free, else the lowest free set —
    never a raw `docker start`, which would reuse the create-time env and
    could resurrect cards another instance now owns. A conflict with an IDLE
    gen slot yields to the start (that slot is stopped — it is idle, nothing
    in flight); a lane the yield can't cover (a busy holder, an LLM occupant,
    a fenced card, a short pool) is not stopped into — the start fails with
    the shortage named."""
    _check_gpu_name(body.service)
    user = _admin
    stopped: list[str] = []
    for attempt in range(2):  # at most one idle-gen-stop + re-plan
        try:
            _ledger, gpus = _gpus_plan_start_checked(body.service)
            break
        except ValueError as e:
            # Conflict path: if the yield covers the lane (every blocking
            # card held by an IDLE gen slot), stop them and re-plan once.
            # Each stop is fresh-rechecked — a claim can land on a still-idle
            # holder in the window; a busy holder is left up and the re-plan
            # is the arbiter.
            with gpu_pool.gpu_lock():
                ledger = gpu_pool.load_ledger()
                defs = _fleet_defs()
                live = _live_fleet()
            stops = _gen_idle_conflict_stops(defs, live, ledger, len(amd_gpus()), body.service)
            if not stops or attempt == 1:
                raise HTTPException(400, str(e)) from e
            for st in stops:
                if gen_jobs.flights_on_slot(gen_jobs.load_jobs()["jobs"], st):
                    continue  # went busy since the snapshot — the re-plan is the arbiter
                _panel_do_checked("gpu-stop", [st], user)  # audited as the admin's start
                if st not in stopped:
                    stopped.append(st)
    _panel_do_checked("gpu-apply", [body.service], user)
    _audit(user, "gpu-start", [body.service, ",".join(map(str, gpus))] + [f"stopped-idle-gen:{s}" for s in stopped], 0)
    return _gpu_pool_now()


@app.post(
    "/api/gpus/stop",
    tags=["admin"],
    responses=_doc(schemas.GpuPool, schemas.ADMIN_DOOR_REFUSALS, schemas.BAD_REQUEST, schemas.host_faults(500, 502, 504)),
)
def gpus_stop(body: GpuServiceBody, _admin: Optional[str] = Depends(require_admin)) -> dict[str, Any]:
    """Stop (container kept — the panel starts it again; cards free on exit).
    The ledger's assignment is untouched: a later start re-uses it when free."""
    _check_gpu_name(body.service)
    _panel_do_checked("gpu-stop", [body.service], _admin)
    return _gpu_pool_now()


class GpuAutostartBody(BaseModel):
    service: str
    enabled: bool


@app.post(
    "/api/gpus/autostart",
    tags=["admin"],
    responses=_doc(schemas.GpuPool, schemas.ADMIN_DOOR_REFUSALS, schemas.BAD_REQUEST, schemas.host_faults(500, 502)),
)
def gpus_autostart(body: GpuAutostartBody, _admin: Optional[str] = Depends(require_admin)) -> dict[str, Any]:
    """Toggle the boot-autostart list (applied by gpu-autostart.service on
    boot, in list order; overlaps are resolved there by re-grabbing)."""
    _check_gpu_name(body.service)
    with gpu_pool.gpu_lock():
        ledger = gpu_pool.load_ledger()
        auto = ledger["autostart"]
        if body.enabled and body.service not in auto:
            auto.append(body.service)
        elif not body.enabled:
            auto[:] = [s for s in auto if s != body.service]
        ledger["autostart"] = auto
        gpu_pool.save_ledger(ledger)
    _audit(_admin, "gpu-autostart", [body.service, "on" if body.enabled else "off"], 0)
    return _gpu_pool_now()


class GpuOrderBody(BaseModel):
    order: list[str]


@app.post(
    "/api/gpus/order",
    tags=["admin"],
    responses=_doc(schemas.GpuPool, schemas.ADMIN_DOOR_REFUSALS, schemas.BAD_REQUEST, schemas.host_faults(500, 502)),
)
def gpus_order(body: GpuOrderBody, _admin: Optional[str] = Depends(require_admin)) -> dict[str, Any]:
    """Persist the instances' display order (drag-reorder on the GPUs page) —
    presentation only; names outside the current fleet are dropped on write."""
    fleet = {d["name"] for d in _fleet_defs() if isinstance(d.get("name"), str)}
    seen: list[str] = []
    for name in body.order:
        _check_gpu_name(name)
        if name in fleet and name not in seen:
            seen.append(name)
    with gpu_pool.gpu_lock():
        ledger = gpu_pool.load_ledger()
        ledger["order"] = seen
        gpu_pool.save_ledger(ledger)
    _audit(_admin, "gpu-order", seen, 0)
    return _gpu_pool_now()


class GpuReserveBody(BaseModel):
    """Dedicate a card to one instance (the physically-odd card — e.g. the
    PCIe5 x8 one — that must never be mixed into the others' pool): the
    auto-grab never hands it out, another instance's explicit assign is
    refused, and the owner's own grab lands on it first. ``for`` is an
    alias (reserved word)."""

    model_config = ConfigDict(populate_by_name=True)

    card: int
    for_service: str = Field(alias="for")
    note: str = ""


@app.post(
    "/api/gpus/reserve",
    tags=["admin"],
    responses=_doc(schemas.GpuPool, schemas.ADMIN_DOOR_REFUSALS, schemas.BAD_REQUEST, schemas.host_faults(500, 502)),
)
def gpus_reserve(body: GpuReserveBody, _admin: Optional[str] = Depends(require_admin)) -> dict[str, Any]:
    """Reserve a card. The BDF is captured at reserve time: the view WARNS
    when the tile's BDF later moves — a card add/remove renumbers the tiles,
    so an un-warned reservation could point at the wrong physical card.
    Re-reserving the same owner re-records it."""
    _check_gpu_name(body.for_service)
    note = body.note.strip()[:200]
    gpus = amd_gpus()
    if not (0 <= body.card < len(gpus)):
        raise HTTPException(400, f"card {body.card} is out of range (the pool is 0-{len(gpus) - 1})")
    with gpu_pool.gpu_lock():
        ledger = gpu_pool.load_ledger()
        holder = gpu_pool.live_holds(_live_fleet()).get(body.card)
        # reserving the card the owner already runs on is the natural
        # "make it official" case; a card held by ANYONE ELSE is not
        # reserved out from under it — stop the holder first.
        if holder and holder != body.for_service:
            raise HTTPException(400, f"card {body.card} is held by {holder} — stop it first")
        cur = ledger["reserved"].get(body.card)
        if cur and cur["for"] != body.for_service:
            raise HTTPException(400, f"card {body.card} is reserved for {cur['for']} — unreserve it first")
        bdf = next(
            (e["pci_slot"] for e in gpus if e.get("rocr_index") == body.card and e.get("pci_slot")),
            None,
        )
        ledger["reserved"][body.card] = {"for": body.for_service, "note": note, "bdf": bdf}
        gpu_pool.save_ledger(ledger)
    _audit(_admin, "gpu-reserve", [str(body.card), body.for_service, note], 0)
    return _gpu_pool_now()


class GpuUnreserveBody(BaseModel):
    card: int


@app.post(
    "/api/gpus/unreserve",
    tags=["admin"],
    responses=_doc(schemas.GpuPool, schemas.ADMIN_DOOR_REFUSALS, schemas.BAD_REQUEST, schemas.host_faults(500, 502)),
)
def gpus_unreserve(body: GpuUnreserveBody, _admin: Optional[str] = Depends(require_admin)) -> dict[str, Any]:
    """Remove a reservation — the card rejoins the auto-grab pool for everyone."""
    with gpu_pool.gpu_lock():
        ledger = gpu_pool.load_ledger()
        cur = ledger["reserved"].get(body.card)
        if cur is None:
            raise HTTPException(400, f"card {body.card} is not reserved")
        del ledger["reserved"][body.card]
        gpu_pool.save_ledger(ledger)
    _audit(_admin, "gpu-unreserve", [str(body.card), cur["for"]], 0)
    return _gpu_pool_now()


# ───────────────────────────── Gen (image/video) ─────────────────────────────
# The panel's Gen section: one FIFO of jobs, served by the GEN SLOTS — the
# gpu.private instances (no public host; make doctor asserts it), discovered
# from the deployed radiance configs, reached by container IP like the LLM
# router. Each slot is gen-ONLY; its entries are PARKING partners (radiance
# keeps one resident per card and swaps the rest in — the engine enforces one
# model per slot at a time, gen_jobs.admission). Prompt ENHANCEMENT runs
# off-slot, on the settings' enhance target (default: the gpu-writer instance's
# "Writer" entry), which the engine starts via the same panel-do gpu-apply when
# needed.
#
# Every /api/gen endpoint rides the admin double gate; the SAME handler set
# is re-exposed on /machine/gen/* behind the LLM bearer key (never
# dev-bypassed) — no second queue.
#
# The engine is one background task (~2 s tick, the single scheduler) + one
# task per in-flight job. Every state transition goes through gen_jobs
# (flock + atomic file), so a panel-api restart loses nothing: a video with a
# radiance id re-attaches to its poll (radiance kept the job); a pre-request
# flight (starting/enhancing/loading — the gen request never reached the
# slot) is re-queued and resumes; only a RUNNING request in flight (an image,
# or a video whose id was never recorded) fails.
#
# Radiance contract (upstream, ref/radiance): images — sync
# POST /v1/images/generations, response_format b64_json ONLY (url is refused);
# an EDIT — sync POST /v1/images/edits, the same fields plus the source
# pictures as JSON data URLs — served by the models that read pictures,
# answered 501 by the ones that don't (which is why the panel ASKS radiance
# which is which — _gen_probe_caps — rather than keep a table of its own);
# videos — POST /v1/videos → {id, status}, GET /v1/videos/{id} →
# status(queued|in_progress|completed|failed) + progress(0-100),
# GET /v1/videos/{id}/content → the MP4 (?variant=thumbnail → first frame),
# DELETE /v1/videos/{id} → cancel. Cancel has a second, connection-level
# path: an abnormally closed response sets the ticket's cancel flag (the same
# flag the video DELETE sets), so dropping an in-flight request retires the
# render at the next pass boundary — _gen_await_request uses this for the
# synchronous calls. Auth: Bearer LLM_API_KEY (the slots' and the writer's
# RADIANCE_API_KEY is the same fleet key).
#
# `negative_prompt` is sent only when the job has one (_gen_negative): a
# guidance-distilled video model REFUSES the field (a guided image model falls
# back to its card's own negative when it is absent).
#
# Admission (the caps + the one-model rule — see gen_jobs). Enhancement runs
# BEFORE the slot phase and OFF-SLOT (a different card): a queued job enhances
# as soon as there is enhance headroom, without a slot being claimed or
# started.
#
# What a model can do is radiance's answer, not a table here: the capability
# pass reads `capabilities.image_edit` off each running slot's /v1/models into
# gen-capabilities.json (the UI offers the EDIT path on true, "text only" on
# false, unverified on null).


def require_machine(
    authorization: Optional[str] = Header(default=None),
) -> str:
    """The machine door: Bearer LLM_API_KEY, compare_digest — the
    servitor is an agent, not a browser, so no Authelia. NEVER dev-bypassed
    (PANEL_DEV opens the admin door only; the /v1 router sets the precedent):
    a dev env without a fleet key gets 503 here until it sets one. 503 = the
    fleet was never stood up; 401 = wrong or absent key. Returns "machine"
    for the audit line."""
    if not LLM_API_KEY:
        raise HTTPException(503, "LLM_API_KEY not configured (fleet not set up)")
    scheme, _, token = (authorization or "").partition(" ")
    if not (
        scheme.lower() == "bearer"
        and secrets.compare_digest(token.strip().encode(), LLM_API_KEY.encode())
    ):
        raise HTTPException(401, "invalid api key")
    return "machine"


GEN_ARTIFACT_DIR = Path(
    "gen-output" if DEV_MODE else "/models/gen-output"
)
GEN_GC_INTERVAL_S = 6 * 3600  # artifact age-GC pass (the age itself: gc_days)
GEN_THUMB_BACKFILL = 60  # stored pictures thumb'd per GC window
GEN_CONTENT_VARIANTS = ("full", "thumbnail")  # the content route's ?variant=
# Picture URLs make_thumb refused — the file behind one is immutable (only
# this service writes it), so re-reading it in every GC window would decode
# the same un-decodable bytes forever. Bounded: a backfill pass drops the
# refusals whose record left the store (deleted, trimmed by the count cap).
_GEN_THUMB_FAILED: set[str] = set()
GEN_SLOT_START_TIMEOUT_S = 600.0  # container start + engine boot budget per job
GEN_VIDEO_POLL_S = 5.0
GEN_CANCEL_POLL_S = 2.0  # how fast an in-flight radiance request notices a cancel (drop → the slot's ticket cancel)
# A running video's ETA. Radiance counts its denoise steps and reports the
# count beside `progress` (GET /v1/videos/{id}: steps_done/steps_total), so
# the remainder is arithmetic on its own counters — `progress` alone maps 0-90
# onto the steps and the last 10 onto the frames' decode (videos.cpp), which
# is not linear in time.
GEN_ETA_WINDOW = 5  # polls the rate is taken over (~25 s at GEN_VIDEO_POLL_S)
GEN_ETA_KEEP = 24  # polls kept: the window's fallback needs a longer history than the window
GEN_ETA_MAX_S = 6 * 3600  # a slower "rate" than this is noise, not an estimate
GEN_PROGRESS_DECODE = 90  # radiance's steps/frames split of `progress`
# job id → seconds left, written by the tail that renders it, read by the
# overview's `active` rows. Never the store: a derived figure, re-derived
# within one poll after a restart and dropped when the tail returns.
_GEN_ETA: dict[str, float] = {}
# The batch endpoints (remove/archive) take the whole selection: no id or
# size cap. The admin double gate is the authorization, one operator is the
# audience, and the selection itself comes from the windowed gallery (a page
# of history + the in-flight set), so a limit would only make a big explicit
# selection fail or silently shrink.


GEN_ZIP_PREFIX = "panel-gen-zip-"  # the temp archive's name (the sweep's key)
_GEN_ZIP_INFLIGHT: set[str] = set()  # names being written/served right now
_GEN_ZIP_SWEEP_GRACE_S = 300.0  # never reap a file this young (mkstemp→add span)
_GEN_ZIP_SWEEP_MAX_AGE_S = 86400.0  # even an in-flight name: a day of streaming is over


def _gen_unlink(path: str) -> None:
    """Post-response cleanup of the temp archive (FileResponse background)."""
    try:
        os.unlink(path)
    except OSError:
        pass


def _gen_archive_done(tmp: str) -> None:
    """Post-response cleanup: unlink the temp archive and release its hold."""
    _GEN_ZIP_INFLIGHT.discard(os.path.basename(tmp))  # the set holds names, not paths
    _gen_unlink(tmp)


def _gen_sweep_zips() -> list[str]:
    """Reap the temp archives whose response never finished (a hard kill) or
    whose write died without cleanup — the age GC skips non-job-* names on
    purpose, so the leftovers get their own pass. Only the archive endpoint
    writes a GEN_ZIP_PREFIX name, and it holds every live one in
    _GEN_ZIP_INFLIGHT until the response is done: an unreferenced file past
    the grace is a leak, a referenced one past the hard cap is a stuck
    response (a truncated download beats a permanent file). The grace and the
    cap keep this sweep from racing the endpoint: that mkstemp→add span and
    this listdir run in different threads and share no lock."""
    now = time.time()
    removed: list[str] = []
    try:
        entries = list(GEN_ARTIFACT_DIR.iterdir())
    except OSError:
        return removed
    for p in entries:
        if not p.name.startswith(GEN_ZIP_PREFIX):
            continue
        limit = _GEN_ZIP_SWEEP_GRACE_S if p.name not in _GEN_ZIP_INFLIGHT else _GEN_ZIP_SWEEP_MAX_AGE_S
        try:
            if now - p.stat().st_mtime < limit:
                continue
            p.unlink()
            removed.append(p.name)
        except OSError:
            continue
    return removed

_gen_http: Optional[httpx.AsyncClient] = None  # created in lifespan
_gen_tasks: dict[str, asyncio.Task] = {}  # job id → in-flight task
_gen_orphan_log_at: Optional[float] = None  # the orphan sweep's failure print, rate-limited (the tick is 2 s); None = never logged
_gen_gc_at: float = 0.0
_gen_caps_at: float = 0.0
_gen_dev_logged: bool = False


class _GenError(Exception):
    """User-ready job failure — the message lands in the job record."""


class _JobCanceled(Exception):
    """The job was canceled (or deleted) while its radiance request was in
    flight — the request task was dropped. Not a failure: the record is
    already canceled (terminal-sticky); the video tail — the only caller that
    holds a radiance id to retire — does its own cleanup."""


def _gen_auth() -> dict[str, str]:
    return {"authorization": f"Bearer {LLM_API_KEY}"} if LLM_API_KEY else {}


def _gen_world() -> dict[str, Any]:
    """defs + live + ledger + ips + instances + slots + jobs + holds +
    per-slot status + the enhance target, in one pass. Sync (panel-do
    spawns) — endpoints run in the threadpool, the engine awaits it via
    asyncio.to_thread.

    DEV_MODE has no panel-do: defs come from the repo's compose file (the
    same gpu.cards/labels/config panel-do gpu-fleet reads on the server),
    live and ips are empty — slots show down/unreachable and the engine stays off,
    so the endpoints + state files are fully exercisable locally."""
    if DEV_MODE:
        defs, live, ips = _fleet_defs_dev(), [], {}
    else:
        defs = _fleet_defs()
        live = _live_fleet()
        ips = _edge_ips()
    with gpu_pool.gpu_lock():
        ledger = gpu_pool.load_ledger()
    instances = gen_jobs.build_instances(defs, live, ledger, ips)
    slots = gen_jobs.build_slots(instances)
    store = gen_jobs.load_jobs()
    settings = gen_jobs.load_settings()
    holds = gpu_pool.live_holds(live)
    # Lane math: pool size (0 in dev — no /sys, engine off) + the reservation
    # fence (a card reserved for another service is not free — the free-grab
    # lane mirrors gpu_pool.free_cards, fence AND own-first ordering).
    cards_total = 0 if DEV_MODE else len(amd_gpus())
    return {
        "defs": defs,
        "live": live,
        "ledger": ledger,
        "ips": ips,
        "instances": instances,
        "slots": slots,
        "store": store,
        "jobs": store["jobs"],
        "holds": holds,
        "status": gen_jobs.slot_status(slots, store["jobs"], holds, cards_total, ledger["reserved"]),
        "enhance_target": _gen_enhance_target(settings, instances),
        "autotag_target": _gen_autotag_target(settings, instances),
    }


def _gen_enhance_target(settings: dict[str, Any], instances: dict[str, Any]) -> dict[str, Any]:
    """The settings' enhance target resolved against the current fleet
    (default: gpu-writer's "Writer" entry). ``ok`` False carries a user-ready
    reason — create 400s on it, and a queued enhance job rides it as its
    structural wait reason (a config drift, like a vanished model)."""
    e = settings.get("enhance") or {}
    inst = e.get("instance") or "gpu-writer"
    model = e.get("model") or "Writer"
    out: dict[str, Any] = {"instance": inst, "model": model, "running": False, "ip": "", "ok": False, "reason": ""}
    row = instances.get(inst)
    if row is None:
        out["reason"] = f"enhance target {inst!r} is not a deployed gpu-* instance (Gen settings)"
        return out
    out["running"], out["ip"] = row["running"], row["ip"]
    if model not in row["llms"]:
        hosted = ", ".join(row["llms"]) or "none"
        out["reason"] = f"{inst} hosts no llm model {model!r} (its llm entries: {hosted} — Gen settings)"
        return out
    out["ok"] = True
    return out


def _gen_autotag_target(settings: dict[str, Any], instances: dict[str, Any]) -> dict[str, Any]:
    """The settings' auto-tag target resolved against the current fleet (default:
    gpu-writer's "Uncensored" entry) — the enhance target's rule, its own
    settings pair. ``ok`` False carries a user-ready reason: an explicit
    ``autotag: true`` 400s at the door on it."""
    a = settings.get("autotag") or {}
    inst = a.get("instance") or "gpu-writer"
    model = a.get("model") or "Uncensored"
    out: dict[str, Any] = {"instance": inst, "model": model, "running": False, "ip": "", "ok": False, "reason": ""}
    row = instances.get(inst)
    if row is None:
        out["reason"] = f"auto-tag target {inst!r} is not a deployed gpu-* instance (Gen settings)"
        return out
    out["running"], out["ip"] = row["running"], row["ip"]
    if model not in row["llms"]:
        hosted = ", ".join(row["llms"]) or "none"
        out["reason"] = f"{inst} hosts no llm model {model!r} (its llm entries: {hosted} — Gen settings)"
        return out
    out["ok"] = True
    return out


def _fleet_defs_dev() -> list[dict[str, Any]]:
    """DEV_MODE fleet defs from the repo's compose file (name + gpu.cards +
    panel.manage + gpu.private + the mounted config) — the local stand-in
    for panel-do gpu-fleet (which needs the server's sudo)."""
    import re as _re

    try:
        text = Path("compose/docker-compose.yml").read_text()
    except OSError:
        return []
    out: list[dict[str, Any]] = []
    for m in _re.finditer(r"^  (gpu-[a-z0-9][a-z0-9-]*):\n((?:^    .*(?:\n|$))*)", text, _re.M):
        name, block = m.group(1), m.group(2)
        cards = _re.search(r"gpu\.cards=(\d+)", block)
        manage = _re.search(r"panel\.manage=([^\n#]+)", block)
        cfg = _re.search(r"\./gpu-configs/([a-z0-9._-]+\.yaml)", block)
        private = "gpu.private=true" in block
        host = ""
        hm = _re.search(r"gpu\.host=([^\s#]+)", block)
        if hm and _re.fullmatch(r"[a-z0-9][a-z0-9-]{0,62}", hm.group(1)):
            host = hm.group(1)
        if private:
            host = ""
        elif not host:
            host = name[4:]
        out.append(
            {
                "name": name,
                "cards": int(cards.group(1)) if cards else 1,
                "display": manage.group(1).strip() if manage else name,
                "config": cfg.group(1) if cfg else "",
                "private": private,
                "host": host,
            }
        )
    return out


async def _gen_mark(jid: str, **fields: Any) -> Optional[dict[str, Any]]:
    """Set fields on a job. Terminal states are sticky — a late task can't
    overwrite canceled/completed/failed. Async: the state file is sync file
    IO — the engine's tasks never touch it on the event loop (the endpoints
    do, running in the threadpool)."""

    def _m(job: dict[str, Any]) -> None:
        if job["state"] in gen_jobs.TERMINAL_STATES:
            return
        job.update(fields)
        if job["state"] in (gen_jobs.FAILED, gen_jobs.CANCELED):
            gen_jobs.drop_pending_autotag(job)  # no picture is coming to tag

    return await asyncio.to_thread(gen_jobs.update_job, jid, _m)


def _gen_requeue(jid: str, reason: str) -> None:
    """Back to QUEUED without its slot claim — the slot start conflicted (a
    card got held between the tick's claim and this attempt): a lane
    condition, not a job fault, so the next tick re-evaluates. The reason
    rides the record's error field so the job row says why it waits.
    Terminal-sticky like _gen_mark."""

    def _m(job: dict[str, Any]) -> None:
        if job["state"] in gen_jobs.TERMINAL_STATES:
            return
        job["state"] = gen_jobs.QUEUED
        job["slot"] = None  # the next tick re-picks a candidate (another slot may host the model)
        job["started_at"] = None
        job["error"] = reason

    gen_jobs.update_job(jid, _m)


def _gen_reap_stale() -> None:
    """Startup: no in-flight tasks exist in this process — every in-flight
    record is orphaned (the arms are gen_jobs.reconcile_taskless, shared
    with the tick's orphan sweep). A tag pass in flight is re-queued the same
    way (gen_jobs.reconcile_autotag): its barrier's tasks died with the
    process and a pass writes no artifact."""
    now = time.time()
    with gen_jobs.gen_lock():
        store = gen_jobs.load_jobs()
        changed = gen_jobs.reconcile_taskless(
            store["jobs"],
            frozenset(),
            now,
            "panel-api restarted mid-job",
            "panel-api restarted before the gen request — re-queued",
        )
        changed = gen_jobs.reconcile_autotag(store["jobs"]) or changed
        if changed:
            gen_jobs.save_jobs(store)


def _gen_reconcile_orphans(live_ids: frozenset[str]) -> None:
    """The tick's live reconciliation: an in-flight record with no live task
    is orphaned — a state write failed on the task's exit path (a full disk:
    the failed write never reaches the rename, the store still loads with
    the record in flight), or the store was hand-edited. Same arms as the
    boot reaper (gen_jobs.reconcile_taskless); the freed seat is claimable
    in this same tick (the sweep runs before the claims) — without this pass
    only a restart freed it. A failure of THIS write is printed (rate-limited)
    and retried next tick, never raised (it must not eat this tick's claims).
    Call via to_thread like the tick's other store work; ``live_ids`` is
    snapshotted by the caller on the loop thread, where only the tick and
    the tasks' finallys mutate _gen_tasks.
    """
    global _gen_orphan_log_at
    try:
        with gen_jobs.gen_lock():
            store = gen_jobs.load_jobs()
            if gen_jobs.reconcile_taskless(
                store["jobs"],
                live_ids,
                time.time(),
                "the job's task died mid-run (a state write failed) — a render may have finished on the slot unseen",
                "the job's task died before its gen request (a state write failed) — re-queued",
            ):
                gen_jobs.save_jobs(store)
    except Exception as e:
        if _gen_orphan_log_at is None or time.monotonic() - _gen_orphan_log_at >= 60.0:
            _gen_orphan_log_at = time.monotonic()
            print(f"gen orphan sweep failed: {type(e).__name__}: {e}", flush=True)


# ── instance start (engine-driven, the GPU view's start without the admin) ──


def _gen_start_instance(service: str) -> None:
    """GPU-aware start of ANY gpu-* instance the engine needs — a gen slot
    (its lane cards) or the enhance target: the saved set when free, else
    the lowest free — then gpu-apply (idempotent: a no-op on an already-up
    container, so the admin/engine race can't double-start). Raises
    RuntimeError (user-ready) on conflict — the job records it."""
    try:
        _gpus_plan_start_checked(service)
    except ValueError as e:
        raise RuntimeError(str(e)) from e
    try:
        _panel_do_checked("gpu-apply", [service], "gen-engine")  # audited as the engine
    except HTTPException as e:
        raise RuntimeError(str(e.detail)) from e


def _gen_instance_up(name: str) -> tuple[bool, str]:
    """(running, edge IP) for ONE instance — the health-wait's poll. One
    panel-do spawn + the cached edge-ips, not the full world: a cold-load
    wait polls this every 3 s, and N concurrent waiters would N× the tick's
    two-spawn world build."""
    row = next(
        (
            r
            for r in _live_fleet()
            if r.get("service") == name and r.get("state") in gpu_pool.HOLDING_STATES
        ),
        None,
    )
    if row is None:
        return False, ""
    return True, _edge_ips().get(row.get("container") or "", "")


async def _gen_wait_instance_health(name: str, jid: str, budget_s: float) -> str:
    """Poll a fleet instance's /health until up; returns its edge IP.
    RuntimeError (user-ready) on budget exhaustion — the job fails with it.
    Returns "" when the job left in-flight while waiting (canceled/deleted)
    — the caller drops out; a canceled job shouldn't pay out the full budget.
    """
    deadline = time.monotonic() + budget_s
    last = "waiting for the container"
    while time.monotonic() < deadline:
        running, ip = await asyncio.to_thread(_gen_instance_up, name)
        job = await asyncio.to_thread(gen_jobs.get_job, jid)
        if job is None or job["state"] in gen_jobs.TERMINAL_STATES:
            return ""
        if running and ip:
            try:
                r = await _gen_http.get(f"http://{ip}:8000/health", timeout=5.0)
                if r.status_code == 200:
                    return ip
                last = f"/health → {r.status_code}"
            except httpx.HTTPError as e:
                last = type(e).__name__
        await asyncio.sleep(3.0)
    raise RuntimeError(f"{name} did not become healthy in {budget_s:.0f}s ({last})")


async def _gen_free_slot(sname: str) -> bool:
    """Stop the IDLE gen slots holding ``sname``'s lane cards (the lazy-stop
    rule — the holder is idle, nothing in flight is lost), then re-verify the
    slot is startable. The lane is slot_status's: the slot's saved set, or
    the FREE-GRAB lane when it has no usable one (an unassigned slot still
    yields its idle neighbours — the queued job needs the cards the grab
    would take). The stop is the engine's one preemption, and it only ever
    touches gen slots with no in-flight job — re-checked against a FRESH read
    at stop time, because the caller's world is a snapshot from before this
    tick's own claims: an earlier claim in the same tick may have just
    landed a job on a holder that looked idle. (gpus_start does the same
    per-holder fresh check.)
    """
    w = await asyncio.to_thread(_gen_world)
    st = w["status"].get(sname)
    if st is None:
        return False
    if st["state"] == "down-idle-stops":
        for holder in st["stops"]:
            if gen_jobs.flights_on_slot((await asyncio.to_thread(gen_jobs.load_jobs))["jobs"], holder):
                return False  # busy now — the next tick picks it up once drained
            try:
                await asyncio.to_thread(_panel_do_checked, "gpu-stop", [holder], "gen-engine")
            except HTTPException:
                return False  # failed — the next tick retries
    # a fresh world again: the stops (or an admin) may have moved the lane
    w2 = await asyncio.to_thread(_gen_world)
    row = w2["slots"].get(sname)
    st2 = w2["status"].get(sname)
    if row is None or st2 is None:
        return False
    return bool(row["running"] and row["ip"]) or st2["state"] == "down"


# ── radiance calls (the slot's HTTP surface, bearer LLM_API_KEY) ──


async def _gen_await_request(coro, jid: str) -> Any:
    """Await a long radiance request, dropping it when the job is canceled or
    deleted in the meantime (re-checked every GEN_CANCEL_POLL_S — the record
    read hops to a thread, like the poll loops). The drop closes the
    connection, and radiance treats an abnormally closed response as a cancel
    (the ticket's flag), so the slot retires the render at its next pass
    boundary instead of burning it out. Raises _JobCanceled on the drop; the
    request's own errors propagate unchanged (the caller's terminal-sticky
    mark makes them no-ops after a racing cancel).

    NOT used for the video submit: the tail's poll loop DELETEs the radiance
    side within GEN_VIDEO_POLL_S of a cancel — dropping the submit itself
    would orphan a video radiance registered before the connection dropped
    (its id would never be known). A canceled submit simply lands, records
    its id, and the next poll tick retires it.
    """
    task = asyncio.ensure_future(coro)
    try:
        while True:
            await asyncio.wait({task}, timeout=GEN_CANCEL_POLL_S)
            if task.done():
                return task.result()
            job = await asyncio.to_thread(gen_jobs.get_job, jid)
            if job is None or job["state"] == gen_jobs.CANCELED:
                break  # dropped below; the raise after the finally is the drop's exit
    finally:
        if not task.done():
            task.cancel()
            try:
                await task  # let the connection teardown finish (no "destroyed pending" tasks)
            except BaseException:  # the drop (or our own cancel) IS the point
                pass
        elif not task.cancelled():
            task.exception()  # the done-with-error race: retrieve, so it isn't reported un-retrieved
    raise _JobCanceled()


def _gen_video_prompt(job: dict[str, Any], prompt: str) -> str:
    """The prompt as sent to the enhance LLM for a video job:
    ``"[5s video] {prompt}"`` when the job carries a length (``params.seconds``)
    — the rewriter plans scene timing against the target length. Its output is
    what the model gets (no tag). No length set (the model's default applies)
    → the prompt unchanged."""
    s = job["params"].get("seconds")
    if s is None:
        return prompt
    return f"[{s:g}s video] {prompt}"


async def _gen_enhance_call(
    base: str,
    model: str,
    user_prompt: str,
    instruction: str,
    images: Optional[list[str]] = None,
    videos: Optional[list[str]] = None,
    want_json: bool = False,
) -> tuple[str, Optional[str]]:
    """One non-streaming chat completion against the enhance target (the
    settings' instance + model). The per-gen-model ``instruction`` is the
    admin's enhancement prompt; the positive comes back to replace the user
    prompt for the gen request. The media a job reads rides along as parts
    beside the prompt text (data: URLs): ``images`` as ``image_url`` — the
    target's LLMs always read pictures — and ``videos`` (a v2v job's source
    clips) as ``video_url``, which radiance decodes and samples at the
    target's own rate. A target with no video encoder 501s the job. ``want_json``
    (the prompt's flag) splits the reply with gen_jobs.parse_enhance_reply — a
    reply that is not that object fails the job."""
    if not model:
        raise _GenError("no enhance model configured (Gen settings)")
    if images or videos:
        user: Any = [{"type": "image_url", "image_url": {"url": url}} for url in images or ()]
        user += [{"type": "video_url", "video_url": {"url": url}} for url in videos or ()]
        user.append({"type": "text", "text": user_prompt})
    else:
        user = user_prompt
    r = await _gen_http.post(
        f"{base}/v1/chat/completions",
        headers=_gen_auth(),
        json={
            "model": model,
            "messages": [
                {"role": "system", "content": instruction},
                {"role": "user", "content": user},
            ],
        },
    )
    out = _gen_chat_reply(r, "enhancement")
    if not want_json:
        return out, None
    try:
        return gen_jobs.parse_enhance_reply(out)
    except ValueError as e:
        raise _GenError(str(e)) from None


def _gen_chat_reply(r: httpx.Response, what: str) -> str:
    """The text of one non-streaming chat completion (the enhancer's and the
    tagger's answer the same shape), _GenError when there is none."""
    if r.status_code >= 400:
        raise _GenError(f"{what} failed: HTTP {r.status_code}: {r.text[:300]}")
    try:
        out = r.json()["choices"][0]["message"]["content"].strip()
    except (KeyError, IndexError, ValueError):
        raise _GenError(f"{what}: unexpected response shape") from None
    if not out:
        raise _GenError(f"{what}: empty response")
    return out


def _gen_negative(job: dict[str, Any]) -> Optional[str]:
    """The negative the gen request sends: the enhance phase's split, else
    what the user typed; None sends no `negative_prompt` field at all."""
    return job.get("enhanced_negative") or job.get("negative_prompt") or None


async def _gen_image_call(base: str, job: dict[str, Any], final_prompt: str) -> bytes:
    """The synchronous image POST — b64_json only (radiance refuses url). An
    EDIT job (record carries the `edit` block) goes to /v1/images/edits with
    its source pictures instead."""
    if job.get("edit"):
        return await _gen_edit_call(base, job, final_prompt)
    body: dict[str, Any] = {
        "model": job["model"],
        "prompt": final_prompt,
        "response_format": "b64_json",
    }
    if (neg := _gen_negative(job)):
        body["negative_prompt"] = neg
    if job["params"].get("size"):
        body["size"] = job["params"]["size"]
    if job["params"].get("seed") is not None:
        body["seed"] = job["params"]["seed"]
    r = await _gen_http.post(f"{base}/v1/images/generations", headers=_gen_auth(), json=body)
    if r.status_code >= 400:
        raise _GenError(f"image generation failed: HTTP {r.status_code}: {r.text[:300]}")
    return _gen_b64_picture(r)


async def _gen_edit_call(base: str, job: dict[str, Any], final_prompt: str) -> bytes:
    """The synchronous EDIT POST. The pictures go as JSON data URLs (radiance's
    /v1/images/edits takes them beside OpenAI's multipart) — one request shape,
    no multipart plumbing."""
    body: dict[str, Any] = {
        "model": job["model"],
        "prompt": final_prompt,
        "response_format": "b64_json",
        "images": [{"image_url": url} for url in await asyncio.to_thread(_gen_input_urls, job)],
    }
    mask = await asyncio.to_thread(_gen_input_url, job["edit"].get("mask"))
    if mask:
        body["mask"] = {"image_url": mask}
    if (neg := _gen_negative(job)):
        body["negative_prompt"] = neg
    if job["params"].get("size"):
        body["size"] = job["params"]["size"]
    if job["params"].get("seed") is not None:
        body["seed"] = job["params"]["seed"]
    r = await _gen_http.post(f"{base}/v1/images/edits", headers=_gen_auth(), json=body)
    if r.status_code >= 400:
        why = " (this model reads no pictures)" if r.status_code == 501 else ""
        raise _GenError(f"image edit failed{why}: HTTP {r.status_code}: {r.text[:300]}")
    return _gen_b64_picture(r)


def _gen_b64_picture(r: httpx.Response) -> bytes:
    """The one picture out of an images response (generations and edits share
    the shape)."""
    try:
        b64 = r.json()["data"][0]["b64_json"]
    except (KeyError, IndexError, ValueError):
        raise _GenError("image generation: unexpected response shape") from None
    try:
        return base64.b64decode(b64)
    except Exception as e:
        raise _GenError(f"image generation: bad b64 payload ({type(e).__name__})") from e


async def _gen_video_submit(base: str, job: dict[str, Any], final_prompt: str) -> str:
    body: dict[str, Any] = {"model": job["model"], "prompt": final_prompt}
    if (neg := _gen_negative(job)):
        body["negative_prompt"] = neg
    p = job["params"]
    if p.get("seconds") is not None:
        body["seconds"] = str(p["seconds"])
    if p.get("size"):
        body["size"] = p["size"]
    if p.get("seed") is not None:
        body["seed"] = p["seed"]
    # the latent upscaler: the early steps at size/factor, the last steps
    # refine at full size. 1 is the absence — omit it, not send it.
    if (up := p.get("latent_upscale")) is not None and up > 1:
        body["latent_upscale"] = up
    cond = job.get("cond") or {}
    if (task := gen_jobs.VIDEO_TASK.get(cond.get("mode") or "t2v")):
        body["task"] = task
    files = await asyncio.to_thread(_gen_cond_parts, job) if cond else []
    if files:
        # the media forces a form: radiance reads it as file parts only
        r = await _gen_http.post(f"{base}/v1/videos", headers=_gen_auth(), data=body, files=files)
    else:
        r = await _gen_http.post(f"{base}/v1/videos", headers=_gen_auth(), json=body)
    if r.status_code >= 400:
        raise _GenError(f"video submit failed: HTTP {r.status_code}: {r.text[:300]}")
    try:
        return r.json()["id"]
    except (KeyError, ValueError):
        raise _GenError("video submit: unexpected response shape") from None


async def _gen_video_status(base: str, vid: str) -> dict[str, Any]:
    r = await _gen_http.get(f"{base}/v1/videos/{vid}", headers=_gen_auth(), timeout=httpx.Timeout(30.0, connect=5.0, pool=5.0))
    if r.status_code >= 400:
        why = "radiance lost the job (slot restarted?)" if r.status_code == 404 else f"HTTP {r.status_code}"
        raise _GenError(f"video poll: {why}")
    d = r.json()
    return {
        "status": str(d.get("status", "unknown")),
        "progress": d.get("progress"),
        "steps_done": d.get("steps_done"),
        "steps_total": d.get("steps_total"),
        "error": d.get("error"),
    }


def _gen_finite(v: Any) -> Optional[float]:
    """A number radiance may report as ANY JSON value (progress, the step
    counters): a bool, a string or a non-finite float is junk — None."""
    return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v) else None


def _gen_eta_cap(sec: float) -> Optional[float]:
    return round(sec, 1) if 0.0 <= sec <= GEN_ETA_MAX_S else None


def _gen_slope(points: list[tuple[float, float]]) -> Optional[float]:
    """Units per second over the last GEN_ETA_WINDOW points, or over all of
    them when the window holds no advance (a slow step between two polls).
    None when even the whole history has nothing to stand on."""
    if len(points) < 2:
        return None
    for span in (points[-GEN_ETA_WINDOW:], points):
        (t0, v0), (t1, v1) = span[0], span[-1]
        if t1 > t0 and v1 > v0:
            return (v1 - v0) / (t1 - t0)
    return None


class _GenEta:
    """One running video's remaining seconds, fed its in_progress polls as
    they arrive (the tail owns one per job; nothing is stored — a restart
    re-derives it within one poll).

    While steps remain the answer is arithmetic on radiance's own counters at
    the recent rate (a WINDOW, not the mean since the first step: an upscaled
    video's small steps run faster than its full ones, so an old sample would
    misprice the rest); once they are done, the remaining `progress` points at
    the observed rate — the decode band, which is the only part of the render
    whose length nothing counts. The steps figure EXCLUDES that tail: it is
    unobservable before it starts, and the panel shows the number as "~".

    No estimate until a rate can stand on one (the first poll, a stall, junk
    from the slot): the panel shows a bar, and a wrong number is worse."""

    def __init__(self) -> None:
        self._samples: list[tuple[float, Optional[float], Optional[float], Optional[float]]] = []

    def push(self, t: float, prog: Optional[float], done: Optional[float], total: Optional[float]) -> Optional[float]:
        """One poll (monotonic seconds, progress, steps done, steps total —
        each already through _gen_finite); the estimate now."""
        self._samples.append((t, prog, done, total))
        del self._samples[:-GEN_ETA_KEEP]
        return self._value()

    def _value(self) -> Optional[float]:
        # the newest poll that still counts steps (a junk one must not blind
        # the render to what the previous poll knew)
        done = total = None
        for s in reversed(self._samples):
            if s[3] and s[2] is not None and s[2] >= 0:
                done, total = s[2], s[3]
                break
        if total is not None and done is not None and done < total:
            rate = _gen_slope([(s[0], s[2]) for s in self._samples if s[2] is not None and s[2] >= 0])
            if rate:
                return _gen_eta_cap((total - done) / rate)
        prog = self._samples[-1][1]
        if prog is None or prog >= 100:
            return None
        pts = [(s[0], s[1]) for s in self._samples if s[1] is not None and s[1] >= 0]
        rate = _gen_slope([q for q in pts if q[1] >= GEN_PROGRESS_DECODE]) or _gen_slope(pts)
        return _gen_eta_cap((100.0 - prog) / rate) if rate else None


async def _gen_video_content(base: str, vid: str) -> tuple[bytes, Optional[bytes]]:
    """(MP4, thumbnail) — the MP4 is required, the thumbnail best-effort
    (a failed thumb never fails the job)."""
    r = await _gen_http.get(f"{base}/v1/videos/{vid}/content", headers=_gen_auth())
    if r.status_code >= 400:
        raise _GenError(f"video download: HTTP {r.status_code}")
    mp4 = r.content
    thumb: Optional[bytes] = None
    try:
        t = await _gen_http.get(
            f"{base}/v1/videos/{vid}/content?variant=thumbnail", headers=_gen_auth(),
            timeout=httpx.Timeout(60.0, connect=5.0, pool=5.0),
        )
        if t.status_code == 200:
            thumb = t.content
    except httpx.HTTPError:
        pass
    return mp4, thumb


async def _gen_video_cancel(base: str, vid: str) -> None:
    try:
        await _gen_http.delete(f"{base}/v1/videos/{vid}", headers=_gen_auth(), timeout=httpx.Timeout(30.0, connect=5.0, pool=5.0))
    except httpx.HTTPError:
        pass  # best effort — the slot may already be gone


_DATA_URL_RE = re.compile(r"\Adata:([-.+a-zA-Z0-9]+/[-.+a-zA-Z0-9]+)?(;base64)?,(.*)\z", re.S)


def _picture_magic(data: bytes) -> bool:
    """png / jpeg / webp magic — the formats an edit's pictures come in."""
    return (
        data[:4] == b"\x89PNG"
        or data[:3] == b"\xff\xd8\xff"
        or (data[:4] == b"RIFF" and data[8:12] == b"WEBP")
    )


def _clip_magic(data: bytes) -> bool:
    """matroska (webm) or ISO base media (mp4) — sniff names an extension for both."""
    return data[:4] == b"\x1a\x45\xdf\xa3" or (len(data) >= 12 and data[4:8] == b"ftyp")


def _gen_data_bytes(
    field: str, value: Any, mimes: frozenset[str], kind: str
) -> tuple[bytes, str]:
    """One `data:` URL → (bytes, mime from its magic) — the shared front of every upload."""
    if not isinstance(value, str) or not value:
        raise HTTPException(400, f"{field}: want a data: URL")
    m = _DATA_URL_RE.match(value)
    if not m:
        raise HTTPException(400, f"{field}: want a data:image/…;base64,… URL")
    mime = (m.group(1) or "").lower()
    if mime not in mimes:
        want = ", ".join(sorted(mimes))
        raise HTTPException(400, f"{field}: {mime or 'no mime'} is not {kind} (want: {want})")
    if not m.group(2):
        raise HTTPException(400, f"{field}: the data URL must be base64")
    try:
        data = base64.b64decode(m.group(3), validate=True)
    except Exception:  # one user-facing message is enough
        raise HTTPException(400, f"{field}: bad base64") from None
    if not data:
        raise HTTPException(400, f"{field}: empty file")
    # The stored extension comes from the bytes' magic, not the declared mime:
    # panel-web's allowlist and the browser both read the name.
    return data, gen_jobs.sniff(data)[1]


def _gen_read_data_url(
    field: str,
    value: Any,
    mimes: frozenset[str] = gen_jobs.EDIT_INPUT_MIMES,
    kind: str = "an edit format",
) -> tuple[bytes, str]:
    """One `data:` URL of an edit's source pictures → (bytes, mime). Refused
    at submission: a bad or oversized picture would otherwise cost a slot start
    before failing. Formats are radiance's edit set (the mask gets its
    alpha-having subset); the size cap is gen_jobs.EDIT_INPUT_MAX_BYTES."""
    data, mime = _gen_data_bytes(field, value, mimes, kind)
    if len(data) > gen_jobs.EDIT_INPUT_MAX_BYTES:
        raise HTTPException(
            413,
            f"{field}: {len(data) / 1048576:.1f} MiB — an edit's picture is at most "
            f"{gen_jobs.EDIT_INPUT_MAX_BYTES // 1048576} MiB (the model resamples it to its "
            "1024x1024 reference area anyway)",
        )
    if not _picture_magic(data):
        raise HTTPException(400, f"{field}: these bytes are not a png, jpeg or webp picture")
    return data, mime


def _gen_read_clip(field: str, value: Any) -> tuple[bytes, str]:
    """One `data:` URL of a v2v job's source clip → (bytes, mime). Same door as
    a picture's, its own cap (gen_jobs.CLIP_MAX_BYTES)."""
    data, mime = _gen_data_bytes(field, value, gen_jobs.CLIP_MIMES, "a clip format")
    if len(data) > gen_jobs.CLIP_MAX_BYTES:
        raise HTTPException(
            413,
            f"{field}: {len(data) / 1048576:.1f} MiB — a source clip is at most "
            f"{gen_jobs.CLIP_MAX_BYTES // 1048576} MiB (the model resamples it to 256 px and "
            "289 frames anyway)",
        )
    if not _clip_magic(data):
        raise HTTPException(400, f"{field}: these bytes are not an mp4 or webm clip")
    return data, mime


def _gen_store_inputs(
    jid: str, items: list[tuple[str, tuple[bytes, str]]], thumbs: Optional[list[Optional[bytes]]] = None,
) -> list[dict[str, Any]]:
    """Write the job's inputs under GEN_ARTIFACT_DIR, one {url, mime, size}
    row each (+ its thumb when it is a picture). Same dir, 0644 pin and
    `job-*` naming as the artifacts, so the /gen/ allowlist, the age GC and
    the record's delete all reach them. `thumbs`: gen_jobs.make_thumb's bytes
    per item, precomputed OUTSIDE gen_lock by the caller (the decode + encode
    is the expensive part); made inline when not given. Sync — the caller
    holds gen_lock()."""
    GEN_ARTIFACT_DIR.mkdir(parents=True, exist_ok=True)
    written: list[Path] = []

    def row(i: int, name: str, payload: tuple[bytes, str]) -> dict[str, Any]:
        ext = gen_jobs.sniff(payload[0])[0]
        path = GEN_ARTIFACT_DIR / f"{name}{ext}"
        path.write_bytes(payload[0])
        path.chmod(0o644)
        written.append(path)
        out: dict[str, Any] = {"url": f"/gen/{path.name}", "mime": payload[1], "size": len(payload[0])}
        # A source picture is the page's heaviest file (a phone photo, up to
        # the 16 MiB cap) and the gallery shows it in a chip and a strip — the
        # thumb is what loads.
        small = thumbs[i] if thumbs is not None else gen_jobs.make_thumb(payload[0])
        if small is None and ext in gen_jobs.PICTURE_EXTS:
            _GEN_THUMB_FAILED.add(f"/gen/{path.name}")  # the backfill must not re-read these bytes
        out["thumb"] = _gen_put_thumb(name, small)
        return out

    try:
        return [row(i, name, payload) for i, (name, payload) in enumerate(items)]
    except OSError as e:
        for p in written:
            _gen_unlink(str(p))
            _gen_unlink(str(GEN_ARTIFACT_DIR / gen_jobs.thumb_name(p.stem)))  # a thumb that made it in goes too
        raise HTTPException(500, f"could not store the job's media: {type(e).__name__}: {e}") from e


def _gen_write_inputs(
    jid: str, images: list[tuple[bytes, str]], mask: Optional[tuple[bytes, str]],
    thumbs: Optional[list[Optional[bytes]]] = None,
) -> dict[str, Any]:
    """Store an edit's source pictures and return the record's EDIT block."""
    names, mask_name = gen_jobs.input_names(jid, len(images), mask is not None)
    items = list(zip(names, images, strict=True))
    if mask_name and mask:
        items.append((mask_name, mask))
    rows = _gen_store_inputs(jid, items, thumbs)
    return {"images": rows[: len(images)], "mask": rows[len(images)] if mask else None}


def _gen_write_cond(
    jid: str, mode: str, parts: list[str], items: list[tuple[bytes, str]],
    thumbs: Optional[list[Optional[bytes]]] = None,
) -> dict[str, Any]:
    """Store a conditioned video's media as the record's COND block — each file
    with the radiance part it is sent as, which the submit re-posts."""
    names = gen_jobs.input_names(jid, len(items), False)[0]
    rows = _gen_store_inputs(jid, list(zip(names, items, strict=True)), thumbs)
    return {
        "mode": mode,
        "parts": [{"part": p, **row} for p, row in zip(parts, rows, strict=True)],
    }


def _gen_pics(job: dict[str, Any]) -> list[dict[str, Any]]:
    """The job's stored pictures (an edit's sources, or a conditioned video's
    frames and references) — never its clip: a clip is its own part
    (``_gen_clips``)."""
    if job.get("edit"):
        return list(job["edit"].get("images") or [])
    return [
        p
        for p in (job.get("cond") or {}).get("parts") or []
        if str(p.get("mime") or "").startswith("image/")
    ]


def _gen_input_url(ref: Optional[dict[str, Any]]) -> Optional[str]:
    """A stored input's data: URL, read back for the edit request (None passes
    through — a job with no mask sends no mask)."""
    if not ref or not ref.get("url"):
        return None
    return f"data:{_gen_input_mime(ref)};base64,{base64.b64encode(_gen_input_bytes(ref)).decode('ascii')}"


def _gen_input_bytes(ref: dict[str, Any]) -> bytes:
    """A stored input's bytes (the video request posts them as a file part)."""
    name = ref["url"].rsplit("/", 1)[-1]
    path = GEN_ARTIFACT_DIR / name
    if not path.is_file():
        raise _GenError(f"job input {name} is gone (the age GC, or its record was deleted)")
    return path.read_bytes()


def _gen_input_mime(ref: dict[str, Any]) -> str:
    name = ref["url"].rsplit("/", 1)[-1]
    return ref.get("mime") or mimetypes.guess_type(name)[0] or "image/png"


def _gen_input_urls(job: dict[str, Any]) -> list[str]:
    refs = _gen_pics(job)
    if not refs:
        raise _GenError("this job carries no source pictures")
    return [_gen_input_url(r) for r in refs]


def _gen_clips(job: dict[str, Any]) -> list[dict[str, Any]]:
    """The job's source clips (a v2v job's conditioning) — the rows
    _gen_pics leaves out."""
    return [
        p
        for p in (job.get("cond") or {}).get("parts") or []
        if str(p.get("mime") or "").startswith("video/")
    ]


def _gen_pics_urls(job: dict[str, Any]) -> list[str]:
    """The job's stored pictures as data: URLs, [] when it reads none (the
    enhance phase's vision parts). Sync — the caller runs it in a thread."""
    return [u for u in (_gen_input_url(r) for r in _gen_pics(job)) if u]


def _gen_clips_urls(job: dict[str, Any]) -> list[str]:
    """The job's stored clips as data: URLs, [] when it reads none (the
    enhance phase's video parts). Sync — the caller runs it in a thread."""
    return [u for u in (_gen_input_url(r) for r in _gen_clips(job)) if u]


def _gen_cond_parts(job: dict[str, Any]) -> list[tuple[str, tuple[str, bytes, str]]]:
    """The record's COND block as httpx form files (the record's order). Sync."""
    return [
        (p["part"], (p["url"].rsplit("/", 1)[-1], _gen_input_bytes(p), _gen_input_mime(p)))
        for p in (job.get("cond") or {}).get("parts") or []
        if p.get("url")
    ]


def _gen_media(job: dict[str, Any]) -> list[dict[str, Any]]:
    """The record's stored-file rows: its artifact, an edit's source pictures
    and mask, a conditioned video's media. One walk for the two things that
    read a job's files by name without knowing which is which — the delete and
    the thumb backfill."""
    edit = job.get("edit") or {}
    return [
        r
        for r in (
            job.get("artifact"),
            *(edit.get("images") or []),
            edit.get("mask"),
            *((job.get("cond") or {}).get("parts") or []),
        )
        if isinstance(r, dict)
    ]


def _gen_put_thumb(stem: str, small: Optional[bytes]) -> Optional[str]:
    """Write an ALREADY-MADE thumb (gen_jobs.make_thumb's bytes) beside its
    picture and answer its /gen/ URL — or None when there is none to write (a
    clip, bytes no library could read) or the write fails. Best-effort both
    ways: a picture with no thumb still stands, the UI falls back to the full
    file, and a failed write never sinks the job. Sync (file IO); 0644 like
    every file here."""
    if not small:
        return None
    path = GEN_ARTIFACT_DIR / gen_jobs.thumb_name(stem)
    try:
        path.write_bytes(small)
        path.chmod(0o644)
    except OSError:
        return None
    return f"/gen/{path.name}"


def _gen_write_artifact(job: dict[str, Any], data: bytes, thumb: Optional[bytes]) -> dict[str, Any]:
    """Write under GEN_ARTIFACT_DIR (this host service's artifact dir, user
    panel; ro on panel-web at /gen — the UI's static URLs). Sync (file IO) —
    callers await it via asyncio.to_thread. Files are pinned 0644: panel-web
    reads them as a NON-panel user, so the mode must not ride panel's umask
    (a 077 umask would 403 every artifact in the UI).

    Every kind gets a thumb, because the gallery shows a page of these at once
    and a raw artifact is megabytes: an image is shrunk from its own bytes, a
    video's from radiance's first frame (which arrives full-resolution)."""

    def put(path: Path, payload: bytes) -> None:
        path.write_bytes(payload)
        path.chmod(0o644)

    GEN_ARTIFACT_DIR.mkdir(parents=True, exist_ok=True)
    if job["kind"] == "video":
        apath = GEN_ARTIFACT_DIR / f"{job['id']}.mp4"
        put(apath, data)
        small = _gen_put_thumb(job["id"], gen_jobs.make_thumb(thumb) if thumb else None)
        art: dict[str, Any] = {"url": f"/gen/{apath.name}", "mime": "video/mp4", "size": len(data), "thumb": small}
    else:
        ext, mime = gen_jobs.sniff(data)
        apath = GEN_ARTIFACT_DIR / f"{job['id']}{ext}"
        put(apath, data)
        small = gen_jobs.make_thumb(data)
        if small is None and ext in gen_jobs.PICTURE_EXTS:
            _GEN_THUMB_FAILED.add(f"/gen/{apath.name}")  # the backfill must not re-read these bytes
        art = {
            "url": f"/gen/{apath.name}", "mime": mime, "size": len(data),
            "thumb": _gen_put_thumb(job["id"], small),
        }
    return art


def _gen_delete_artifacts(job: dict[str, Any]) -> None:
    """The job's files on disk: its artifact, its thumbs, an edit's source
    pictures and a conditioned video's media — all job-named in one dir, so
    one rule drops them all."""
    for row in _gen_media(job):
        for key in ("url", "thumb"):
            u = row.get(key)
            if not isinstance(u, str) or not u:
                continue
            try:
                (GEN_ARTIFACT_DIR / u.rsplit("/", 1)[-1]).unlink()
            except OSError:
                pass


def _gen_thumb_backfill(limit: int = GEN_THUMB_BACKFILL) -> list[str]:
    """Thumb the pictures stored before thumbs existed — the jobs' artifacts
    and their source pictures — oldest job first, `limit` rows per call (the
    engine loop's GC window; the next window picks up where this stopped).
    Each thumb is written and recorded in one step, so a record the UI shows
    never points at a thumb that isn't there. Returns the thumb URLs (the
    audit line)."""
    jobs = gen_jobs.load_jobs()["jobs"]
    # Drop the refusals no row carries anymore — the store is the only place
    # a refused URL is ever revisited from, so the entries of gone records
    # would otherwise stand for the process's life
    alive: set[str] = set()
    for j in jobs.values():
        for row in _gen_media(j):
            u = row.get("url")
            if isinstance(u, str):
                alive.add(u)
    _GEN_THUMB_FAILED.intersection_update(alive)
    made: list[str] = []
    for jid in sorted(jobs, key=lambda j: jobs[j].get("created_at") or 0.0):
        if len(made) >= limit:
            break
        # The row URLs to record and the thumbs written for them — applied to a
        # FRESH load, so a record another writer moved in between keeps its own
        # state
        plan: dict[str, str] = {}
        written: list[str] = []
        for row in _gen_media(jobs[jid]):
            if len(made) + len(plan) >= limit:
                break  # the row budget is spent — the next window carries on
            url = row.get("url")
            if not isinstance(url, str) or not url or row.get("thumb"):
                continue
            path = GEN_ARTIFACT_DIR / url.rsplit("/", 1)[-1]
            if path.suffix.lower() not in gen_jobs.PICTURE_EXTS:
                continue  # a clip — nothing to shrink (its bytes are the biggest here)
            if url in _GEN_THUMB_FAILED:
                continue  # refused before, and the file can't have changed
            try:
                data = path.read_bytes()
            except OSError:
                continue  # GC'd — the row's own URL is dead already
            thumb = gen_jobs.make_thumb(data)
            if not thumb:
                _GEN_THUMB_FAILED.add(url)  # never re-read: the bytes are immutable
                continue
            # a failed write answers no thumb_url — not a refusal, the next window retries
            thumb_url = _gen_put_thumb(path.stem, thumb)
            if thumb_url:
                plan[url] = thumb_url
                written.append(thumb_url)
        if not plan:
            continue

        def apply(job: dict[str, Any], plan: dict[str, str] = plan) -> None:
            for row in _gen_media(job):
                if row.get("url") in plan:
                    row["thumb"] = plan[row["url"]]

        if gen_jobs.update_job(jid, apply) is None:
            for u in written:  # the record went mid-pass — nothing will point at these
                _gen_unlink(str(GEN_ARTIFACT_DIR / u.rsplit("/", 1)[-1]))
            continue
        made += written
    return made


# ── the job runner (one asyncio task per in-flight job) ──


async def _gen_video_tail(jid: str, base: str, final_prompt: str) -> None:
    """Submit (if not done) → poll → download → complete. Also the re-attach
    path after a restart (radiance_video_id already set → straight to the
    poll). Owns the job's ETA for its lifetime (_GEN_ETA — what the overview's
    in-flight rows read)."""
    job = await asyncio.to_thread(gen_jobs.get_job, jid)
    if job is None:
        return
    vid = job.get("radiance_video_id")
    if not vid:
        vid = await _gen_video_submit(base, job, final_prompt)
        await _gen_mark(jid, radiance_video_id=vid)
    eta = _GenEta()
    try:
        await _gen_video_poll(jid, base, vid, eta)
    finally:
        _GEN_ETA.pop(jid, None)  # the row leaves `active` either way


async def _gen_video_poll(jid: str, base: str, vid: str, eta: _GenEta) -> None:
    """The tail's body: poll the video radiance is rendering, then download it
    and complete the job. Split out so the ETA has one exit to clear at."""
    while True:
        job_now = await asyncio.to_thread(gen_jobs.get_job, jid)
        if job_now is None or job_now["state"] == gen_jobs.CANCELED:
            await _gen_video_cancel(base, vid)
            return
        try:
            v = await _gen_video_status(base, vid)
        except _GenError as e:
            await _gen_mark(jid, state=gen_jobs.FAILED, error=str(e)[:500], finished_at=time.time())
            return
        except httpx.HTTPError as e:
            # the slot itself died (connection refused/reset): the video lived
            # in radiance's memory — it's gone, and the job says so plainly
            await _gen_mark(
                jid,
                state=gen_jobs.FAILED,
                error=f"lost the slot mid-render ({type(e).__name__}) — the video was lost",
                finished_at=time.time(),
            )
            return
        if v["status"] == "completed":
            break
        if v["status"] == "failed":
            await _gen_mark(
                jid,
                state=gen_jobs.FAILED,
                error=f"render failed: {v.get('error') or 'radiance reported failure'}"[:500],
                finished_at=time.time(),
            )
            return
        # junk must not ride into the store (save_jobs refuses a bare NaN) and
        # fail the job — the mark is skipped, the record keeps its shape
        p = _gen_finite(v["progress"])
        if p is not None:
            await _gen_mark(jid, progress=p)
        if v["status"] == "in_progress":  # queued: radiance has not reached the steps yet
            e = eta.push(time.monotonic(), p, _gen_finite(v.get("steps_done")), _gen_finite(v.get("steps_total")))
            if e is None:
                _GEN_ETA.pop(jid, None)
            else:
                _GEN_ETA[jid] = e
        await asyncio.sleep(GEN_VIDEO_POLL_S)
    try:
        mp4, thumb = await _gen_await_request(_gen_video_content(base, vid), jid)
    except _JobCanceled:
        await _gen_video_cancel(base, vid)  # the render is done — retire it from radiance's store
        return
    job_now = await asyncio.to_thread(gen_jobs.get_job, jid)
    if job_now is None or job_now["state"] == gen_jobs.CANCELED:
        await _gen_video_cancel(base, vid)
        return
    art = await asyncio.to_thread(_gen_write_artifact, job_now, mp4, thumb)
    await _gen_mark(jid, state=gen_jobs.COMPLETED, artifact=art, finished_at=time.time())


async def _gen_enhance_phase(jid: str) -> None:
    """One job's ENHANCEMENT — off-slot, on the settings' enhance target:
    bring the target up if needed (part of this phase) → the rewrite → back
    to QUEUED with enhanced_prompt (and the split negative, when the prompt
    asked for the JSON reply) set — the gen phase then claims its slot in
    the next tick, in the job's own FIFO position. No slot is claimed or
    started: the target is a different card, so the enhancement neither waits
    for the lane nor holds one. A target lane condition (its card held, docker
    down) or a settings drift re-queues with the reason (the tick's structural
    check marks it again until fixed); a cancel while here is already terminal
    (the marks below are no-ops)."""
    try:
        job = await asyncio.to_thread(gen_jobs.get_job, jid)
        if job is None or job["state"] != gen_jobs.ENHANCING:
            return
        settings = await asyncio.to_thread(gen_jobs.load_settings)
        mode = gen_jobs.job_mode(job)
        instruction, want_json = gen_jobs.enhance_prompt(
            settings, job["model"], job.get("enhance_variant"), mode
        )
        if not instruction:
            # Settings drift since the claim — re-queue; the tick's
            # structural check marks the reason again until the prompt is
            # back.
            await asyncio.to_thread(
                _gen_requeue,
                jid,
                f"no enhancement prompt configured for {job['model']!r} "
                f"(variant {job.get('enhance_variant') or gen_jobs.DEFAULT_VARIANT}, {mode} — Gen settings)",
            )
            return
        w = await asyncio.to_thread(_gen_world)
        et = w["enhance_target"]
        if not et["ok"]:
            # The target drifted out of the fleet since the claim —
            # re-queue with the reason; the tick marks it again until the
            # settings are fixed.
            await asyncio.to_thread(_gen_requeue, jid, f"enhance target unavailable: {et['reason']}")
            return
        if not (et["running"] and et["ip"]):
            try:
                await asyncio.to_thread(_gen_start_instance, et["instance"])
            except RuntimeError as e:
                # A lane condition (card held, docker down), not a job
                # fault — re-queue; the next tick retries.
                await asyncio.to_thread(_gen_requeue, jid, f"waiting for the enhance target: {e}")
                return
        et_ip = await _gen_wait_instance_health(et["instance"], jid, GEN_SLOT_START_TIMEOUT_S)
        j = await asyncio.to_thread(gen_jobs.get_job, jid)
        if j is None or j["state"] in gen_jobs.TERMINAL_STATES:
            return  # canceled while the target came up — nothing to send
        if not et_ip:
            return
        # video jobs carry their length in the prompt ("[5s video] …") — the
        # rewriter plans scene timing against it (images: the helper is a
        # no-op); the media a job reads rides along — its pictures as image
        # parts, a v2v job's clips as video parts — so the rewriter sees what
        # it is working from (the gen phase re-sends it)
        user_prompt = _gen_video_prompt(job, job["prompt"])
        images = await asyncio.to_thread(_gen_pics_urls, job) or None
        videos = await asyncio.to_thread(_gen_clips_urls, job) or None
        final_prompt, final_negative = await _gen_await_request(
            _gen_enhance_call(
                f"http://{et_ip}:8000", et["model"], user_prompt, instruction, images, videos, want_json
            ),
            jid,
        )

        def _m(job2: dict[str, Any]) -> None:
            if job2["state"] in gen_jobs.TERMINAL_STATES:
                raise RuntimeError("terminal")
            job2["state"] = gen_jobs.QUEUED
            job2["slot"] = None  # the gen phase re-picks its slot
            job2["enhanced_prompt"] = final_prompt
            job2["enhanced_negative"] = final_negative
            job2["error"] = None  # any wait reason (a re-queue, a structural mark) is stale now

        try:
            await asyncio.to_thread(gen_jobs.update_job, jid, _m)
        except RuntimeError:
            return  # went terminal (a racing cancel) — the prompt is moot
    except _JobCanceled:
        return  # the record is already canceled — the dropped call is the point
    except _GenError as e:
        await _gen_mark(jid, state=gen_jobs.FAILED, error=str(e)[:500], finished_at=time.time())
    except Exception as e:  # a job failure, never a loop crash
        await _gen_mark(jid, state=gen_jobs.FAILED, error=f"internal: {type(e).__name__}: {e}"[:500], finished_at=time.time())
    finally:
        _gen_tasks.pop(jid, None)


async def _gen_run_job(jid: str, slot: str) -> None:
    """One job's gen-phase flight on ``slot``: (re)start the slot if needed
    → the gen request (with the enhanced prompt, if the enhance phase ran it)
    → the artifact. State is durable (gen_jobs); a failure lands in the
    record, never in this task's exit."""
    try:
        job = await asyncio.to_thread(gen_jobs.get_job, jid)
        if job is None:
            return
        # 1. the slot up + healthy (it may have come up since the claim — an
        #    admin start — in which case the start below is a no-op)
        w = await asyncio.to_thread(_gen_world)
        row = w["slots"].get(slot) or {}
        if not (row.get("running") and row.get("ip")):
            try:
                await asyncio.to_thread(_gen_start_instance, slot)
            except RuntimeError as e:
                w = await asyncio.to_thread(_gen_world)
                row = w["slots"].get(slot) or {}
                if not (row.get("running") and row.get("ip")):
                    # Start conflict (a card got held between the tick's claim
                    # and this attempt, or the lane is short) — not a job
                    # fault: re-queue it. The next tick re-evaluates through
                    # the slot status (blocked → wait; idle holder → stopped;
                    # free → it starts). A transient docker failure rides the
                    # same path and simply retries.
                    await asyncio.to_thread(_gen_requeue, jid, f"waiting for the lane: {e}")
                    return
        base_ip = await _gen_wait_instance_health(slot, jid, GEN_SLOT_START_TIMEOUT_S)
        if (j := await asyncio.to_thread(gen_jobs.get_job, jid)) is None or j["state"] in gen_jobs.TERMINAL_STATES:
            return  # canceled while the slot came up — no request to send
        if not base_ip:
            return
        base = f"http://{base_ip}:8000"
        await _gen_mark(jid, error=None)  # backstop — the claim already cleared the wait reason
        # 2. the prompt — the enhanced one, if the enhance phase ran it
        #    (that ran off-slot, on the settings' enhance target, before this
        #    phase)
        final_prompt = job.get("enhanced_prompt") or job["prompt"]
        # 3. the gen-phase seat (the per-slot cap; radiance sequences the
        #    model's work). Until admitted the flight stays STARTING and holds
        #    no counted seat. claim_gen_phase is the admit: one critical
        #    section, the admission re-checked against a fresh state read.
        while True:
            j = await asyncio.to_thread(gen_jobs.get_job, jid)
            if j is None or j["state"] != gen_jobs.STARTING:
                return  # left STARTING — canceled (done) or re-queued (the next tick re-claims)
            if (await asyncio.to_thread(gen_jobs.claim_gen_phase, jid, slot)) is not None:
                break
            await asyncio.sleep(2.0)
        _started = (await asyncio.to_thread(gen_jobs.get_job, jid) or {}).get("started_at")
        await _gen_mark(jid, state=gen_jobs.RUNNING, started_at=_started or time.time())
        # 4. the request + the artifact
        if job["kind"] == "image":
            try:
                data = await _gen_await_request(_gen_image_call(base, job, final_prompt), jid)
            except httpx.HTTPError as e:
                # the slot itself died (connection refused/reset): the image
                # lived in radiance's memory — it's gone, and the job says so
                # plainly (the video tail's poll has its own copy of this)
                raise _GenError(f"lost the slot mid-render ({type(e).__name__}) — the image was lost") from e
            if (j := await asyncio.to_thread(gen_jobs.get_job, jid)) is None or j["state"] == gen_jobs.CANCELED:
                return
            art = await asyncio.to_thread(_gen_write_artifact, j, data, None)
            await _gen_mark(jid, state=gen_jobs.COMPLETED, artifact=art, finished_at=time.time())
        else:
            await _gen_video_tail(jid, base, final_prompt)
    except _JobCanceled:
        return  # the record is already canceled — nothing to mark, no artifact to drop
    except _GenError as e:
        await _gen_mark(jid, state=gen_jobs.FAILED, error=str(e)[:500], finished_at=time.time())
    except Exception as e:  # a job failure, never a loop crash
        await _gen_mark(jid, state=gen_jobs.FAILED, error=f"internal: {type(e).__name__}: {e}"[:500], finished_at=time.time())
    finally:
        _gen_tasks.pop(jid, None)


async def _gen_resume_video(jid: str) -> None:
    """Re-attach to a video poll (radiance kept the
    job — its id is in the record). The slot must still be up: if it went
    down, the in-memory video is gone and the job says so."""
    try:
        job = await asyncio.to_thread(gen_jobs.get_job, jid)
        if job is None or not job.get("radiance_video_id"):
            return
        slot = job.get("slot") or ""
        w = await asyncio.to_thread(_gen_world)
        row = w["slots"].get(slot) or {}
        if not (row.get("running") and row.get("ip")):
            await _gen_mark(
                jid,
                state=gen_jobs.FAILED,
                error="the slot is down — the in-progress video was lost",
                finished_at=time.time(),
            )
            return
        await _gen_video_tail(jid, f"http://{row['ip']}:8000", job.get("enhanced_prompt") or job["prompt"])
    except Exception as e:
        await _gen_mark(jid, state=gen_jobs.FAILED, error=f"internal: {type(e).__name__}: {e}"[:500], finished_at=time.time())
    finally:
        _gen_tasks.pop(jid, None)


# ── the engine (the single scheduler) ──


async def _gen_tick() -> None:
    w = await asyncio.to_thread(_gen_world)
    slots, status = w["slots"], w["status"]
    # 1. re-attach orphaned video polls (radiance kept the videos)
    for jid, job in w["jobs"].items():
        if job.get("state") == gen_jobs.RUNNING and job.get("radiance_video_id") and jid not in _gen_tasks:
            _gen_tasks[jid] = asyncio.create_task(_gen_resume_video(jid))
    # 1b. the orphan sweep (a task died on a failed state write, or the store
    #     was hand-edited): after the re-attach (its polls are in _gen_tasks
    #     now, so the sweep spares them) and before the claims, so a freed
    #     seat can be claimed in this same tick
    await asyncio.to_thread(_gen_reconcile_orphans, frozenset(_gen_tasks))
    # 2. claim queued jobs (FIFO — the order list is oldest first). The
    # state view is reloaded PER JOB: a claim made earlier in this tick must
    # be visible to the next job's admission check, or a cap would be
    # over-admitted within one tick. Two phases per job: the enhancement
    # first (off-slot, the global enhance cap — no slot claimed or started),
    # then the gen phase (the slot's claim cap).
    settings = await asyncio.to_thread(gen_jobs.load_settings)
    for jid in w["store"]["order"]:
        jobs = (await asyncio.to_thread(gen_jobs.load_jobs))["jobs"]
        job = jobs.get(jid)
        if not job or job["state"] != gen_jobs.QUEUED or jid in _gen_tasks:
            continue
        # PHASE 1 — the enhancement (off-slot, before any slot is claimed or
        # started). A job that can't be enhanced right now (target broken,
        # or its prompt cleared) can't run at all — claiming it would just
        # re-queue in a flap: mark the structural reason up front and wait
        # for the settings.
        if job["enhance"] and not job.get("enhanced_prompt"):
            et = w["enhance_target"]
            jmode = gen_jobs.job_mode(job)
            reason = None
            if not et["ok"]:
                reason = (
                    f"the enhance target is unavailable: {et['reason'] or 'unknown'} "
                    f"(fix the enhance target in Gen settings, or queue the job without enhance)"
                )
            elif not gen_jobs.enhance_instruction(
                settings, job["model"], job.get("enhance_variant"), jmode
            ):
                reason = (
                    f"no enhancement prompt configured for {job['model']!r} "
                    f"(variant {job.get('enhance_variant') or gen_jobs.DEFAULT_VARIANT}, {jmode} "
                    f"— set it in Gen settings, or queue the job without enhance)"
                )
            else:
                ok, _why = gen_jobs.enhance_admission(jobs)
                if not ok:
                    continue  # the target is at its cap — the normal queue
                if (await asyncio.to_thread(gen_jobs.claim_enhance, jid)) is not None:
                    _gen_tasks[jid] = asyncio.create_task(_gen_enhance_phase(jid))
                continue  # claimed — or lost the claim (canceled in the window)
            _r = reason

            def _m(j, _r=_r):
                if j.get("state") == gen_jobs.QUEUED:
                    j["error"] = _r

            await asyncio.to_thread(gen_jobs.update_job, jid, _m)
            continue
        # PHASE 2 — the gen phase (the per-slot claim cap + one model per
        # slot: gen_jobs.claim_admission — a STARTING flight already holds a
        # claimed seat, so the queue, not the lane, absorbs a burst).
        for sname, _why in gen_jobs.job_candidates(jobs, slots, job):
            srow = slots[sname]
            ok, _why = gen_jobs.claim_admission(jobs, sname, jid)
            if not ok:
                continue
            st = status[sname]
            if not (srow["running"] and srow["ip"]):
                if st["state"] not in ("down", "down-idle-stops"):
                    continue  # blocked by something the engine must not touch
                if st["state"] == "down-idle-stops" and not await _gen_free_slot(sname):
                    continue  # a stop failed or the world moved — next tick
                ok, _why = gen_jobs.claim_admission((await asyncio.to_thread(gen_jobs.load_jobs))["jobs"], sname, jid)
                if not ok:
                    continue  # a stop freed nothing the admission wanted
            claimed = await asyncio.to_thread(gen_jobs.claim_job, jid, sname, gen_jobs.STARTING, True)
            if claimed is None:
                continue  # lost the claim (canceled between load and claim)
            _gen_tasks[jid] = asyncio.create_task(_gen_run_job(jid, sname))
            break
        else:
            # No candidate admitted it this tick. The transient reasons (caps,
            # a stop that didn't land, a slot parked on another model) are the
            # normal queue — no say-so. The waits that would otherwise run in
            # silence get marked on the record's error column (queued-only — a
            # later claim clears it): a config drift since the job was queued,
            # or a lane EVERY hosting slot is blocked on (structural — an admin
            # clears it). The enhance target's structural reasons are marked up
            # front in the enhance branch above — a pending-enhance job never
            # gets here.
            reason = gen_jobs.queue_wait_reason(job, slots, status)
            if reason:
                def _m(j, _r=reason):
                    if j.get("state") == gen_jobs.QUEUED:
                        j["error"] = _r

                await asyncio.to_thread(gen_jobs.update_job, jid, _m)


def _gen_caps_due(slots: dict[str, Any], caps: dict[str, Any]) -> list[str]:
    """RUNNING slots with at least one model whose capability answer is
    missing, on a different container path, or aged past GEN_CAPS_REFRESH_S.
    A fully probed fleet is an empty list."""
    due: list[str] = []
    now = time.time()
    for name, slot in slots.items():
        if not (slot["running"] and slot["ip"]):
            continue  # a down slot answers nothing (and must not be started for this)
        for model in slot["models"]:
            row = caps["models"].get(model)
            path = (slot.get("paths") or {}).get(model) or ""
            if row is None or row["path"] != path or now - float(row["at"]) > gen_jobs.GEN_CAPS_REFRESH_S:
                due.append(name)
                break
    return due


async def _gen_probe_caps(slots: dict[str, Any]) -> None:
    """Ask each due slot's ``/v1/models`` what its models can do and cache the
    answers (``capabilities.image_edit`` → the EDIT path in the UI). Only an
    OPEN entry carries its capabilities — a parked/cold one stays unknown
    (``edits: null`` = "radiance has not said no", never "cannot")."""
    caps = await asyncio.to_thread(gen_jobs.load_caps)
    for sname in _gen_caps_due(slots, caps):
        ip = slots[sname]["ip"]
        try:
            r = await _gen_http.get(f"http://{ip}:8000/v1/models", headers=_gen_auth(), timeout=httpx.Timeout(15.0, connect=5.0, pool=5.0))
            if r.status_code >= 400:
                continue  # a blip — the next pass asks again
            rows = (r.json() or {}).get("data") or []
        except (httpx.HTTPError, ValueError):
            continue
        for row in rows:
            if not isinstance(row, dict):
                continue
            model = row.get("id")
            # an adapter child (`base:adapter`) is not a config entry, and
            # neither is an alias: only the names the config lists get cached
            if not isinstance(model, str) or model not in slots[sname]["models"] or row.get("parent"):
                continue
            capsj = row.get("capabilities")
            if not isinstance(capsj, dict) or not isinstance(capsj.get("image_edit"), bool):
                continue
            path = (slots[sname].get("paths") or {}).get(model) or ""
            if await asyncio.to_thread(gen_jobs.caps_refresh, model, path, capsj["image_edit"]):
                print(f"gen: {model} image_edit={capsj['image_edit']} (radiance /v1/models)", flush=True)


async def _gen_engine_loop() -> None:
    """~2 s tick + the age-GC + the capability pass. Never dies — a bad tick is
    logged, not raised (a dead engine wedges every queued job)."""
    global _gen_gc_at, _gen_caps_at, _gen_dev_logged
    while True:
        await asyncio.sleep(2.0)
        if DEV_MODE:
            if not _gen_dev_logged:
                _gen_dev_logged = True
                print(
                    "gen engine: disabled (PANEL_DEV=1 — no panel-do): endpoints + state files work, jobs stay queued",
                    flush=True,
                )
            continue
        try:
            # Idle fast-path: a tick builds the fleet world (two panel-do
            # spawns) — with the queue empty and nothing in flight there is
            # nothing to claim, re-attach or sweep, so a local state-file
            # read skips the tick. In-flight counts even with an empty queue:
            # the re-attach and orphan-sweep passes run only in a tick.
            # Deliberately NOT a `continue` — the age-GC below runs on idle
            # ticks too: a drained queue is exactly when stale artifacts
            # would otherwise sit un-GC'd until the next job (or forever
            # once gen goes unused).
            if gen_jobs.has_work((await asyncio.to_thread(gen_jobs.load_jobs))["jobs"]):
                await _gen_tick()
        except Exception as e:  # logged, not fatal — the next loop retries
            print(f"gen engine tick failed: {type(e).__name__}: {e}", flush=True)
        now = time.monotonic()
        if now >= _gen_gc_at:
            _gen_gc_at = now + GEN_GC_INTERVAL_S
            try:
                days = (await asyncio.to_thread(gen_jobs.load_settings))["gc_days"]
                # Artifacts of jobs still in the store are KEPT: a record the
                # UI still shows must not point at a deleted file — those go
                # when the record is trimmed (the count cap) or deleted.
                keep = frozenset((await asyncio.to_thread(gen_jobs.load_jobs))["jobs"])
                removed = await asyncio.to_thread(gen_jobs.gc_old_artifacts, GEN_ARTIFACT_DIR, days, keep)
                if removed:
                    _audit(None, "gen-gc", [f"{len(removed)} file(s) older than {days}d"], 0, " ".join(removed)[:200])
                # The archive temps' own pass — the age GC above skips their
                # names on purpose (see _gen_sweep_zips).
                removed_zips = await asyncio.to_thread(_gen_sweep_zips)
                if removed_zips:
                    _audit(None, "gen-zip-sweep", removed_zips, 0, " ".join(removed_zips)[:200])
                # Thumbs for the pictures that predate them (a multi-MiB PNG on
                # every card of the gallery otherwise). Bounded per window —
                # the next one carries on where this stopped.
                made = await asyncio.to_thread(_gen_thumb_backfill)
                if made:
                    _audit(None, "gen-thumb-backfill", [f"{len(made)} thumbnail(s)"], 0, " ".join(made)[:200])
            except Exception as e:  # logged, not fatal — the next GC window retries
                print(f"gen artifact GC failed: {type(e).__name__}: {e}", flush=True)
        if now >= _gen_caps_at:
            _gen_caps_at = now + gen_jobs.GEN_CAPS_PROBE_S
            try:
                # Own world build — the tick's fast-path skips world-building on
                # an idle queue, exactly when capabilities are wanted.
                await _gen_probe_caps((await asyncio.to_thread(_gen_world))["slots"])
            except Exception as e:  # logged, not fatal — the next probe window retries
                print(f"gen capability pass failed: {type(e).__name__}: {e}", flush=True)


# ── auto-tagging (the post-pass) ──
# One long-lived task, not a per-job task with a shared cap: the barrier needs
# one owner. It stays OUT of _gen_tick on purpose — the tick is what the
# engine loop's idle fast-path protects, and a drained queue with tags pending
# would resurrect two panel-do spawns every 2 s. So the runner reads only the
# local state files until there is a batch to claim, and builds the world then.

_gen_tag_defer_at: float = 0.0  # earliest the next cycle may build the world after a target-state deferral
_gen_tag_log_at: float = 0.0
_gen_tag_cached: tuple[float, dict[str, Any]] = (0.0, {})  # (expiry, the resolved target)


async def _gen_tag_resolve() -> dict[str, Any]:
    """The auto-tag target, resolved at most once per GEN_TAG_TARGET_S: a busy
    target must not resurrect a world build (a panel-do spawn) every pass
    clock — the gate keeps probing the cached ip, and the expiry re-resolves
    it (an instance that came or went in between is answered at the next
    resolution, like every other deferral)."""
    global _gen_tag_cached
    now = time.time()
    if _gen_tag_cached[0] <= now:
        _gen_tag_cached = (now + gen_jobs.GEN_TAG_TARGET_S, (await asyncio.to_thread(_gen_world))["autotag_target"])
    return _gen_tag_cached[1]


def _gen_tag_log(msg: str) -> None:
    """A deferral's reason, a minute at most — a backlog waiting on the target
    is the operator's business, not a per-cycle stream."""
    global _gen_tag_log_at
    now = time.time()
    if now - _gen_tag_log_at >= 60.0:
        _gen_tag_log_at = now
        print(f"gen tag pass deferred: {msg}", flush=True)


def _gen_tag_gate(health: Any, text: str, model: str) -> tuple[bool, str]:
    """THE YIELD RULE, as a pure predicate over one /health body and one
    /metrics scrape: BUSY when an entry is loading (its own or a sibling's —
    the card is held either way), or when anything is running or waiting on the
    instance (radiance's own count — chat pinned to it, the router, an in-flight
    enhance all report there). A COLD target is not busy: the first request
    cold-loads it, which is a cost, not a conflict.

    What it is NOT protecting is swap thrash (radiance handles those); what it
    protects is HOLDING the instance while real work waits for the card."""
    states = health.get("models") if isinstance(health, dict) else None
    if isinstance(states, dict):
        if states.get(model) == "loading":
            return True, f"{model} is loading"
        if any(v == "loading" for v in states.values()):
            return True, "the target is loading another model"
    run, wait = gen_jobs.parse_busy_metrics(text)
    if run or wait:
        return True, f"{run} running + {wait} waiting on the target"
    return False, ""


async def _gen_tag_busy(ip: str, model: str) -> tuple[bool, str]:
    """The gate over the wire. A scrape that fails (the instance down or
    unreachable) means DO NOT CLAIM, never claim: the runner defers to the next
    clock tick."""
    t = httpx.Timeout(10.0, connect=5.0, pool=5.0)
    try:
        h = await _gen_http.get(f"http://{ip}:8000/health", timeout=t)
        m = await _gen_http.get(f"http://{ip}:8000/metrics", headers=_gen_auth(), timeout=t)
        if m.status_code >= 400:
            return True, f"the target's /metrics answered {m.status_code}"
        health: Any = None
        try:
            health = h.json()
        except ValueError:
            pass  # /health 503s while a model loads and still carries the body
    except (httpx.HTTPError, ValueError) as e:
        return True, f"the target did not answer ({type(e).__name__})"
    return _gen_tag_gate(health, m.text, model)


def _gen_tag_picture(job: dict[str, Any]) -> tuple[bytes, str]:
    """The picture the tagger is handed: the artifact's THUMB first (640 px
    webp — a fraction of a multi-MiB PNG and plenty to select names from), the
    full artifact when there is none. (b"", "") when neither is on disk: the age
    GC took it."""
    art = job.get("artifact") or {}
    for key, mime in (("thumb", "image/webp"), ("url", art.get("mime") or "application/octet-stream")):
        url = art.get(key)
        if not isinstance(url, str) or not url:
            continue
        try:
            return (GEN_ARTIFACT_DIR / url.rsplit("/", 1)[-1]).read_bytes(), mime
        except OSError:
            continue
    return b"", ""


async def _gen_tag_call(base: str, model: str, vocab: list[str], data: bytes, mime: str) -> str:
    """One non-streaming completion asking the target to SELECT from the
    vocabulary — the picture as a vision part, gen_jobs.AUTOTAG_INSTRUCTION as
    the system message. No timeout, on the same unbounded client as the
    enhancer's: radiance is slow, not stalled, and a timeout would fail good
    work. The reply is the raw text — gen_jobs.parse_tag_reply is the contract."""
    payload = f"data:{mime};base64,{base64.b64encode(data).decode('ascii')}"
    r = await _gen_http.post(
        f"{base}/v1/chat/completions",
        headers=_gen_auth(),
        json={
            "model": model,
            "messages": [
                {"role": "system", "content": gen_jobs.autotag_instruction(vocab)},
                {"role": "user", "content": [
                    {"type": "image_url", "image_url": {"url": payload}},
                    {"type": "text", "text": "select the tags that apply"},
                ]},
            ],
        },
    )
    return _gen_chat_reply(r, "tagging")


async def _gen_tag_one(jid: str, base: str, target: dict[str, Any], vocab: list[str]) -> None:
    """One batch member: read the picture → the selection → parse and write in
    ONE critical section (state, provenance and the names merged into ``tags``,
    filling the remaining slots and never evicting a hand-typed one).

    NO AUTOMATIC RETRY — the contrast with enhancement is deliberate: there a
    failure fails the job, here the picture is already generated, and a retry
    loop on a permanently bad reply would burn the target's card forever.
    Re-marking the job is the retry; a restart re-queues the pass."""
    model = target["model"]

    async def _fail(error: str) -> None:
        def _m(job: dict[str, Any]) -> None:
            at = job.get("autotag")
            if isinstance(at, dict) and at["state"] == gen_jobs.AUTOTAG_RUNNING:
                at.update(state=gen_jobs.AUTOTAG_FAILED, model=model, at=time.time(), error=error[:500])

        await asyncio.to_thread(gen_jobs.update_job, jid, _m)

    try:
        job = await asyncio.to_thread(gen_jobs.get_job, jid)
        if job is None:
            return  # deleted mid-batch
        data, mime = await asyncio.to_thread(_gen_tag_picture, job)
        if not data:
            await _fail("the picture is gone — the age GC took it, or it was never stored")
            return
        out = await _gen_await_request(_gen_tag_call(base, model, vocab, data, mime), jid)
        names, err = gen_jobs.parse_tag_reply(out, vocab)
        if err:
            await _fail(err)
            return

        def _m(job2: dict[str, Any]) -> None:
            at = job2.get("autotag")
            if not isinstance(at, dict) or at["state"] != gen_jobs.AUTOTAG_RUNNING:
                return
            have = gen_jobs.tag_list(job2)
            add = [n for n in names if n not in have]
            job2["tags"] = gen_jobs.apply_tag_delta(have, add, [])
            at["added"] = add
            at.update(state=gen_jobs.AUTOTAG_DONE, model=model, at=time.time(), error=None)

        await asyncio.to_thread(gen_jobs.update_job, jid, _m)
    except _JobCanceled:
        return  # the record was deleted — the dropped request is the point
    except _GenError as e:
        await _fail(str(e))
    except Exception as e:  # one bad picture never sinks the batch
        await _fail(f"internal: {type(e).__name__}: {e}")


async def _gen_tag_once() -> bool:
    """One cycle: claim a batch when there is one and the target is quiet, run it
    to the barrier, and answer whether it RAN — the runner's clock is that
    answer (a batch is followed by the quiet window, a deferral by the pass
    clock). Every deferral records nothing: a record waits for the target, it is
    never failed by one."""
    global _gen_tag_defer_at
    store = await asyncio.to_thread(gen_jobs.load_jobs)
    due = gen_jobs.tag_batch(store["jobs"], gen_jobs.GEN_AUTOTAG_CAP, store["order"])
    # everything up to the world below reads the local state files only: with
    # nothing pending (or nothing to select from) a cycle costs no panel-do spawn
    if not due:
        return False  # the settings' toggle is NOT read here — it only decides what a new job is stamped with
    vocab = list(_gen_tag_vocab(list(store["jobs"].values())))[:GEN_TAG_VOCAB]
    if not vocab:
        _gen_tag_log(f"{len(due)} marked records wait on an empty vocabulary")
        return False
    # a target that cannot take a batch (misconfigured, asleep) holds for
    # GEN_TAG_TARGET_S: its deferral would otherwise spawn panel-do every pass clock
    if time.time() < _gen_tag_defer_at:
        return False
    target = await _gen_tag_resolve()
    if not target["ok"]:
        _gen_tag_defer_at = time.time() + gen_jobs.GEN_TAG_TARGET_S
        _gen_tag_log(target["reason"])
        return False  # a settings drift — the clock tick past the hold retries
    if not (target["running"] and target["ip"]):
        # never STARTED for this: the enhance phase starts its own target because
        # a job is BLOCKED without it — tagging is not
        _gen_tag_defer_at = time.time() + gen_jobs.GEN_TAG_TARGET_S
        _gen_tag_log(f"{target['instance']} is not running — the runner never starts it")
        return False
    busy, why = await _gen_tag_busy(target["ip"], target["model"])
    if busy:
        _gen_tag_log(why or "the target is busy")
        return False  # something is running or waiting on the target — radiance has first claim
    claimed = [
        jid
        for jid in due
        if (await asyncio.to_thread(gen_jobs.claim_autotag, jid, target["model"])) is not None
    ]
    if not claimed:
        return False  # lost every claim (the records were deleted in the window)
    # the barrier: one task per record, gathered so a single failure lands on its
    # own record and never aborts the batch
    await asyncio.gather(*(_gen_tag_one(jid, f"http://{target['ip']}:8000", target, vocab) for jid in claimed))
    return True


async def _gen_tag_runner() -> None:
    """The auto-tag loop around gen_jobs' two clocks: a batch of up to
    GEN_AUTOTAG_CAP pending pictures, WAITED for, GEN_TAG_QUIET_S, then the gate
    again before the next one; a deferral rides GEN_TAG_PASS_S. Never dies — a
    bad cycle is logged, not raised.

    The gate is read at BATCH BOUNDARIES ONLY, which is also what makes a
    self-deadlock impossible: the runner's own requests can never gate the batch
    that is running."""
    while True:
        try:
            ran = await _gen_tag_once()
        except Exception as e:  # logged, not fatal — the next cycle retries
            print(f"gen tag pass failed: {type(e).__name__}: {e}", flush=True)
            ran = False
        await asyncio.sleep(gen_jobs.GEN_TAG_QUIET_S if ran else gen_jobs.GEN_TAG_PASS_S)


# ── endpoints (admin-gated like the rest of the panel) ──


class GenJobBody(BaseModel):
    model: str = Field(
        description="A purpose key (`image`/`video`/`edit`) or an exact model name — the key is "
        "what routes the job. `edit` is the picture-reading path: it needs at least one source "
        "picture and a model that reads pictures (radiance answers 501 for the rest)."
    )
    prompt: str
    negative_prompt: Optional[str] = None
    enhance: Optional[bool] = None  # None → the settings' global toggle
    # The named prompt set the enhance phase rewrites with (None = the
    # settings' "default" set). Validated against the model's prompts for
    # THIS job's mode at the door.
    enhance_variant: Optional[str] = None
    params: dict[str, Any] = Field(
        {},
        description="The model's knobs. Both classes take `size` (WIDTHxHEIGHT, e.g. "
        "1344x768 — the string fit, the auto-fit, is an image edit's) and `seed` (integer ≥ -1, "
        "-1 = random); a video job also takes `seconds` and `latent_upscale` (positive numbers — "
        "the model's own range is radiance's, and its refusal lands in the job record). A key the "
        "class doesn't take is a 400 naming the allowed set. On an edit, an omitted `size` "
        "defaults to the FIRST picture's size — or the fit when it outruns the seats or the "
        "model's largest image.",
    )
    images: list[str] = Field(
        [],
        description=f"The job's pictures, each a base64 `data:` URL with its mime declared "
        "png/jpeg/webp (the bytes' magic must be one of the three too; the stored format comes "
        f"from the bytes, not the declaration): at most {gen_jobs.EDIT_MAX_IMAGES} pictures, "
        f"{gen_jobs.EDIT_INPUT_MAX_BYTES // 1048576} MiB and 64 MP each. What they MEAN is the "
        "model's class: on an image model they are an EDIT's sources (the job goes to "
        "/v1/images/edits), on a video model they are the `mode`'s conditioning (i2v takes 1, "
        "fl2v 2, ref2v 1–9, v2v 0–9).",
    )
    mask: Optional[str] = Field(
        default=None,
        description="The FIRST picture's mask, in the same `data:` URL shape — declared "
        "png/webp (a jpeg mask decodes fully opaque and would change nothing). An image model "
        "only, and it needs that picture sent with it; its size must be the first picture's EXACTLY "
        "(radiance compares the two, it does not resample).",
    )
    mode: Optional[str] = Field(
        default=None,
        description="A video model's conditioning mode (one of `"
        + "`/`".join(gen_jobs.VIDEO_MODES)
        + "`; absent = t2v, text to video). The rest read media: i2v/fl2v take the first/last "
        "frame from `images`, ref2v reference pictures, v2v reference pictures plus `clips`. "
        "Nothing conditions an image model — a mode but t2v there is refused.",
    )
    clips: list[str] = Field(
        [],
        description="A v2v job's source clips as base64 `data:` URLs (mp4/webm, magic-checked; "
        f"{gen_jobs.CLIP_MAX_BYTES // 1048576} MiB each, 1–3 clips). A video model only.",
    )
    fit: Optional[bool] = Field(
        default=None,
        description="A mark that `params.size` came from a client's auto-fit — the LARGEST frame "
        "the longest pass takes at the first picture's aspect, the reference pictures' and the "
        "prompt's rows charged, clamped to the model's largest image when known. Ask for the "
        "frame itself by sending the string fit as `params.size` and the server computes it; this "
        "field is a CLAIM, honored only when the size sent IS that fit (then the record's "
        "`size_origin` is fit), so it carries no trust. An image edit only; ignored with a "
        "`mask`.",
    )
    saved: bool = Field(
        False,
        description="Pin the job for the gallery: a saved record is spared the store's count trim "
        "(so its artifact never orphans into the age GC) and outlives it. Toggle it later on any "
        "job — POST /api/gen/jobs/save.",
    )
    tags: list[str] = Field(
        [],
        description="Tag names for the gallery's filters — lowercase slugs (letters, digits and "
        "hyphens, ≤32; spaces fold to hyphens). Editable later through "
        "POST /api/gen/jobs/tags.",
    )
    autotag: Optional[bool] = Field(
        None,
        description="Ask for the auto-tag post-pass: after the picture exists, a vision model "
        "SELECTS tags from the store's own vocabulary and the record carries them (plus "
        "`autotag.added`, which names what the pass contributed). Absent → the settings' default; "
        "images only — an explicit true on a video is a 400, and so is one whose target is "
        "misconfigured. Old pictures are never tagged unless they are MARKED "
        "(POST /api/gen/jobs/autotag).",
    )


def _gen_validate_params(kind: str, params: dict[str, Any]) -> dict[str, Any]:
    """Param SHAPE checks only — radiance is the authority on what the model
    takes (its 400, e.g. an out-of-range seconds, lands in the job record).
    Malformed values are refused HERE, at submission, because a job that can
    never be valid would still cost a slot start the user didn't expect."""
    out: dict[str, Any] = {}
    allowed = {"size", "seed"} if kind == "image" else {"latent_upscale", "seconds", "size", "seed"}
    for k, v in (params or {}).items():
        if k not in allowed:
            raise HTTPException(
                400, f"params.{k}: not a field for a {kind} job (allowed: {', '.join(sorted(allowed))})"
            )
        if k == "size":
            if v == "fit":
                # the edit's auto-frame (the machine door's spelling of the
                # auto-fit): resolved to a literal against the seats at create
                if kind != "image":
                    raise HTTPException(
                        400,
                        'params.size "fit" belongs to an image edit (it fits a frame to a source picture)',
                    )
            elif not isinstance(v, str) or not gen_jobs.SIZE_RE.match(v):
                raise HTTPException(400, 'params.size: want "WIDTHxHEIGHT" like 1344x768')
            out["size"] = v
        elif k == "seed":
            if not isinstance(v, int) or isinstance(v, bool) or v < -1:
                raise HTTPException(400, "params.seed: want an integer ≥ -1 (-1 = random)")
            out["seed"] = v
        elif k == "seconds":
            # Shape only (a positive finite number — a non-finite one would ride
            # the record into the store and 500 the allow_nan=False polls); the
            # model's own range (its chunks) is radiance's: its 400 "between X
            # and Y seconds" is the failure the job records.
            if isinstance(v, bool) or not isinstance(v, (int, float)) or not 0 < float(v) < math.inf:
                raise HTTPException(400, "params.seconds: want a positive number of seconds")
            out["seconds"] = float(v)
        elif k == "latent_upscale":
            # Shape only — the model's own largest factor (its container's
            # upscaler) is radiance's: its 400 "expected a factor from 1 to 2"
            # is the failure the job records, as with seconds.
            if isinstance(v, bool) or not isinstance(v, (int, float)) or not 0 < float(v) < math.inf:
                raise HTTPException(400, "params.latent_upscale: want a positive number (the upscale factor)")
            out["latent_upscale"] = float(v)
    return out


# ── the wire budget (the tab polls from phones on metered lines) ──────────
# Two moves keep the two polls small, because NOTHING on the path would
# shrink them otherwise: /api never reaches panel-web's nginx (Traefik hands
# it to the host service directly), uvicorn doesn't compress (Traefik's
# `compress` middleware is the gzip — see traefik/dynamic/), and the page
# used to carry whole records whose prompt length is unbounded.
#
# (1) The gallery page carries CARD records, not full ones: the card renders
# a status chip, a line or two of the HUMAN prompts and a progress bar — the
# full text belongs to the single-job GET, which the modal and the remix
# fetch on demand for a terminal job. The ENHANCED prompts are dropped from
# the card outright, not clipped: the card previews what was typed, and the
# rewrites are usually machine text rather than prose (the Minimax ones read
# "integrated_multimodal_description: [Shot 1]…") — the modal shows them on
# select. Clipped, never dropped: the card's tooltip shows the clipped text,
# the modal never does. PROGRESS is hidden too (gen_jobs' note): the gallery's
# bar reads it from the overview's `active`, which stays FULL and is merged
# over the page.
#
# (2) The two polls are ETag/304'd: the body hash IS the etag, so an
# unchanged store (the idle ticks — nothing in flight, no card changing
# hands, no instance flapping) answers 304 — headers only — and the browser
# reuses the body it has. The page holds that through a render too, now that
# nothing on it moves within a state. Cache-Control: no-cache forces the
# revalidation every tick: the poll always reaches the server, it never
# serves a stale body.
GEN_CARD_TEXT_CHARS = 200
# The card field sets live in gen_jobs beside the record shape (the note
# there): the machine card is the admin's plus MACHINE_CARD_ADD.
_GEN_CARD_KEEP = gen_jobs.JOB_CARD_FIELDS
_MACHINE_CARD_KEEP = tuple(
    k for k in gen_jobs.JOB_CARD_FIELDS + gen_jobs.MACHINE_CARD_ADD if k not in gen_jobs.MACHINE_CARD_DROP
)


def _gen_card(j: dict[str, Any], keep: tuple[str, ...] = _GEN_CARD_KEEP) -> dict[str, Any]:
    """The page projection of a job record: the card's fields only (the
    modal-only ones out — see the note above), the remaining long text fields
    clipped (the full record is one GET away, by id)."""
    c = {k: v for k, v in j.items() if k in keep}
    for k in ("prompt", "negative_prompt", "error"):
        v = c.get(k)
        if isinstance(v, str) and len(v) > GEN_CARD_TEXT_CHARS:
            c[k] = v[: GEN_CARD_TEXT_CHARS - 1] + "…"
    return c


def _gen_conditional(inm: Optional[str], payload: dict[str, Any]) -> Response:
    """The ETag/304 for the gen polls (see the note above). The body is
    serialized HERE — the same options Starlette's JSONResponse uses — so the
    etag hashes exactly what the wire gets."""
    data = json.dumps(payload, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode()
    etag = '"' + hashlib.sha256(data).hexdigest() + '"'
    headers = {"ETag": etag, "Cache-Control": "no-cache"}
    for cand in (inm or "").split(","):
        # Weak comparison: the W/ marker is not part of the tag's identity.
        # `*` always matches — there is always a current body to be not-modified of.
        c = cand.strip()
        if c == "*" or c.removeprefix("W/") == etag:
            return Response(status_code=304, headers=headers)
    return Response(content=data, media_type="application/json", headers=headers)


# The overview payload's keys, classified for the two doors (the census in
# tests/test_main.py pins exact coverage — an unclassified new key, or a stale
# name in either set, fails make test): the machine door (the fleet key) gets
# the slots it prices against, its own live jobs and the counts; the operator
# STATE (the purpose map, the enhance prompts, the GC age), the tag vocabulary
# (the operator's curation — its own jobs' tags ride the machine's page anyway)
# and the fleet's llm-instance view (the enhance- and auto-tag targets' pick) stay admin-only.
MACHINE_OVERVIEW_KEYS = ("slots", "active", "counts", "models", "row_model")
ADMIN_ONLY_OVERVIEW_KEYS = (
    "purposes", "enhance", "negative", "gc_days", "instances",
    "enhance_target", "autotag", "autotag_target", "tags",
)

# The vocabulary's wire cap: tags are typed per job, so the list is bounded by
# the store rather than by anything here — but a hand-tagged store should not
# be able to grow the overview's body without limit (the page is the unit of
# transfer). Most-used first, so the cut keeps the vocabulary that matters.
GEN_TAG_VOCAB = 100


def _gen_tag_vocab(jobs: list[dict[str, Any]]) -> dict[str, int]:
    """name → how many records carry it, most used first. One derivation for
    both readers — the overview's vocabulary (what the tag input suggests) and
    the tagger's own (what the model is told to select from) — so there is no
    second list anyone keeps."""
    vocab: dict[str, int] = {}
    for j in jobs:
        for t in gen_jobs.tag_list(j):
            vocab[t] = vocab.get(t, 0) + 1
    return dict(sorted(vocab.items(), key=lambda kv: (-kv[1], kv[0])))


def _gen_overview_payload(
    w: dict[str, Any], settings: dict[str, Any], who: Optional[str]
) -> dict[str, Any]:
    """The overview payload (gen_overview's docstring), scoped by the caller's
    namespace: the machine door sees its own jobs only, the admin door
    everything."""
    jobs = [w["jobs"][i] for i in w["store"]["order"] if i in w["jobs"]]
    jobs = [j for j in jobs if gen_jobs.job_visible(j, who)]
    saved = [j for j in jobs if j.get("saved")]
    vocab = _gen_tag_vocab(jobs)
    # `eta_s` is DERIVED, not stored (the render tail's estimate, in memory):
    # the in-flight rows carry it, the cards and the single-job GETs never do
    active = [
        {**j, "eta_s": _GEN_ETA.get(j["id"])} for j in jobs if j["state"] not in gen_jobs.TERMINAL_STATES
    ]
    return {
        # `paths` stays server-side (the capability probe reads the world
        # in-process; the tab uses none of it).
        "slots": [
            {k: v for k, v in row.items() if k != "paths"} | {"status": w["status"][row["name"]]}
            for row in sorted(w["slots"].values(), key=lambda r: r["name"])
        ],
        # the whole fleet (the settings' enhance-target picks an instance +
        # one of its llm models from here)
        "instances": [
            {k: v for k, v in row.items() if k != "paths"} for row in w["instances"].values() if row["llms"]
        ],
        "enhance_target": w["enhance_target"],
        "autotag_target": w["autotag_target"],
        "active": active,
        # whole-store counts (the gallery's filter tabs) — counting is cheap,
        # the records are not what the wire needs
        "counts": {
            "all": len(jobs),
            "active": len(active),
            "image": sum(1 for j in jobs if j["kind"] == "image"),
            "video": sum(1 for j in jobs if j["kind"] == "video"),
            "edit": sum(1 for j in jobs if j.get("edit")),
            "failed": sum(1 for j in jobs if j["state"] in (gen_jobs.FAILED, gen_jobs.CANCELED)),
            "saved": len(saved),
            # what the pin costs on disk — the age GC and the trim are both
            # lifted for these, so a saved set is bounded by curation alone
            "saved_bytes": sum(((j.get("artifact") or {}).get("size") or 0) for j in saved),
        },
        "tags": dict(list(vocab.items())[:GEN_TAG_VOCAB]),
        "models": gen_jobs.known_models(w["slots"]),
        # the row model both sides price a pass with — one home, so the
        # chips and the routing can never disagree
        "row_model": {
            "row_px": gen_jobs.LATENT_ROW_PX,
            "ref_rows": gen_jobs.EDIT_REF_ROWS,
            "prompt_rows": gen_jobs.PROMPT_ROWS,
        },
        "purposes": settings["purposes"],
        "enhance": settings["enhance"],
        "autotag": settings["autotag"],
        "negative": settings["negative"],
        "gc_days": settings["gc_days"],
    }


@app.get(
    "/api/gen",
    tags=["admin"],
    responses=_doc(schemas.GenOverview, schemas.ADMIN_DOOR_REFUSALS, schemas.host_faults(500, 502), schemas.NOT_MODIFIED),
)
def gen_overview(
    who: Optional[str] = Depends(require_admin),
    # Declared so the export carries the parameter the 304 is conditional on
    if_none_match: Optional[str] = Header(default=None),
) -> Response:
    """The tab's small half: slots, settings, counts and the in-flight set.
    Never the whole store — the history is a windowed /api/gen/jobs (the tab
    polls from phones on metered lines, so the page, not the store, is the
    unit of transfer). The in-flight set is the queue (whatever the operator
    queued — the create path is deliberately uncapped) plus the in-flight
    jobs, which the admission caps bound (GEN_CAP per slot + GEN_ENHANCE_CAP
    system-wide). The gallery
    merges it into whatever page it is showing, subject to that page's
    filter/search.

    `active` is FULL records, not the page's card projection (the note above
    explains why), and the reply is ETag/304'd (an idle tick costs headers
    only)."""
    payload = _gen_overview_payload(_gen_world(), gen_jobs.load_settings(), who)
    if who == "machine":
        # The curated surface — an allowlist: a new payload key stays
        # admin-only until named in MACHINE_OVERVIEW_KEYS (the note there).
        payload = {k: v for k, v in payload.items() if k in MACHINE_OVERVIEW_KEYS}
    return _gen_conditional(if_none_match, payload)


def _gen_media_door(kind: str, model: str, body: GenJobBody) -> tuple[str, list[str]]:
    """On an image model `images` are an edit's sources, on a video model its
    conditioning (video_parts bounds them and names the radiance part each file
    goes to). Returns (mode, parts); ValueError is a 400."""
    vmode = (body.mode or "t2v").strip().lower()
    if vmode not in gen_jobs.VIDEO_MODES:
        raise ValueError(f"mode: not a video mode ({', '.join(gen_jobs.VIDEO_MODES)}); omit it for t2v")
    if vmode != "t2v" and kind != "video":
        raise ValueError(f"mode {vmode!r}: {model!r} is an image model — a mode conditions a video")
    if body.clips and kind != "video":
        raise ValueError(f"clips: a source clip goes to a video model ({model!r} is {kind})")
    if body.mask is not None and kind != "image":
        raise ValueError(f"mask: it belongs to an image edit's first picture ({model!r} is {kind})")
    if kind != "video":
        return vmode, []
    return vmode, gen_jobs.video_parts(vmode, len(body.images), len(body.clips))


def _gen_fit_door(editing: bool, masked: bool, dims: Optional[tuple[int, int]]) -> None:
    """The three doors `params.size == "fit"` refuses at — one home, because a
    sweep's rows would answer them identically and the fan-out asks once."""
    if not editing:
        raise HTTPException(400, 'params.size "fit" needs a source picture (an image edit)')
    if masked:
        raise HTTPException(
            400,
            "params.size \"fit\" and a mask don't mix: a masked edit resizes the picture to the "
            "output size, so another size stretches it — downscale the picture and the mask together",
        )
    if not dims:
        raise HTTPException(
            400,
            "params.size \"fit\": the first picture's size cannot be read from its header — send a size",
        )


@app.post(
    "/api/gen/jobs", status_code=201,
    tags=["admin"],
    responses=_doc(
        schemas.GenJob, schemas.ADMIN_DOOR_REFUSALS, schemas.BAD_REQUEST, schemas.TOO_LARGE,
        schemas.host_faults(500, 502), status=201,
    ),
)
def gen_job_create(body: GenJobBody, who: Optional[str] = Depends(require_admin)) -> dict[str, Any]:
    """One create path for both doors. What the request CARRIES decides the way
    to the model: pictures on an image model are an edit's sources, the same
    pictures on a video model are the mode's conditioning, and clips only a
    v2v. Every file rides as a base64 data: URL and is checked before a slot
    is spent — format by magic, size, dimensions where the header reads — so a
    job that could never run answers here rather than at submit."""
    return _gen_create(body, who)


def _gen_create(
    body: GenJobBody, who: Optional[str] = None, sweep: Optional[dict[str, Any]] = None
) -> dict[str, Any]:
    """The create path itself, off the route: the sweep calls it once per model
    (``sweep`` stamps the block each record is born with), so there is one door
    and one set of refusals for a single job and a fan-out of them alike."""
    prompt = (body.prompt or "").strip()
    if not prompt:
        raise HTTPException(400, "prompt is required")
    tags, tag_err = gen_jobs.coerce_tags(body.tags)
    if tag_err:
        raise HTTPException(400, tag_err)
    # No length cap: the per-model token cap is radiance's, and its
    # submit-time 400 is the "too big" mark the job records.
    w = _gen_world()
    slots = w["slots"]
    settings = gen_jobs.load_settings()
    try:
        model, kind, purpose = gen_jobs.resolve_model(body.model, settings, slots)
    except ValueError as e:
        raise HTTPException(400, str(e)) from e
    variant = (body.enhance_variant or "").strip() or None
    if variant and not gen_jobs.VARIANT_RE.match(variant):
        raise HTTPException(400, f"enhance_variant: bad name {variant!r} (letters, digits, hyphens; ≤32)")
    try:
        vmode, cond_parts = _gen_media_door(kind, model, body)
    except ValueError as e:
        raise HTTPException(400, str(e)) from e
    cond = bool(cond_parts)
    editing = kind == "image" and (bool(body.images) or purpose == "edit")
    mode = gen_jobs.prompt_mode(kind, editing, vmode)
    enhance = body.enhance if body.enhance is not None else settings["enhance"]["enabled"]
    if enhance and not gen_jobs.enhance_instruction(settings, model, variant, mode):
        if body.enhance is True:
            raise HTTPException(
                400,
                f"no enhancement prompt configured for {model!r} (variant {variant or gen_jobs.DEFAULT_VARIANT}, {mode}) — Gen settings",
            )
        enhance = False  # the settings' default is on, no prompt: skip (the plan's rule)
    et = w["enhance_target"]
    if enhance and not et["ok"]:
        raise HTTPException(400, et["reason"])
    # the same two rules for the auto-tag post-pass: a job that asks for it gets
    # a 400 when it cannot have it (a video has no picture to read tags from, a
    # broken target would fail the pass), while the settings' default just skips.
    # What is honored is STAMPED on the record here, so the toggle's later state
    # neither erases it nor marks old jobs.
    autotag = body.autotag if body.autotag is not None else settings["autotag"]["enabled"]
    at = w["autotag_target"]
    if autotag and kind != "image":
        if body.autotag is True:
            raise HTTPException(400, f"autotag: {model!r} is a video model — auto-tagging reads a picture")
        autotag = False
    elif autotag and not at["ok"]:
        if body.autotag is True:
            raise HTTPException(400, at["reason"])
        autotag = False
    params = _gen_validate_params(kind, body.params)
    # The rest of the door: formats and sizes, plus the two checks radiance
    # would only answer at submit. All runs before a byte is written, and
    # record + files land in one critical section.
    if len(body.images) > gen_jobs.EDIT_MAX_IMAGES:
        raise HTTPException(400, f"images: a job takes at most {gen_jobs.EDIT_MAX_IMAGES} pictures")
    if body.mask is not None and not body.images:
        raise HTTPException(400, "mask: a mask belongs to the first picture — send that picture too")
    if purpose == "edit" and not body.images:
        raise HTTPException(400, f"purpose 'edit' needs at least one source picture (model {model!r})")
    km = gen_jobs.known_models(slots)
    if editing and body.images and km.get(model, {}).get("edits") is False:
        raise HTTPException(
            400, f"{model!r} reads no pictures — radiance answers 501 on /v1/images/edits for it"
        )
    images = [_gen_read_data_url(f"images[{i}]", u) for i, u in enumerate(body.images)]
    mask = (
        _gen_read_data_url("mask", body.mask, mimes=gen_jobs.EDIT_MASK_MIMES, kind="a mask format")
        if body.mask is not None
        else None
    )
    clips = [_gen_read_clip(f"clips[{i}]", u) for i, u in enumerate(body.clips)]
    # Two doors radiance would only answer at submit (a slot start would be
    # spent to 400): the mask must be the first picture's size (radiance never
    # resamples), and no picture may pass radiance's 64 MP decode budget. An
    # unreadable header stands down — radiance's own decode answers in the job.
    if mask is not None:
        m_dims, f_dims = gen_jobs.image_size(mask[0]), gen_jobs.image_size(images[0][0])
        if m_dims and f_dims and m_dims != f_dims:
            raise HTTPException(
                400,
                f"mask: it must be the first picture's size ({m_dims[0]}x{m_dims[1]} ≠ {f_dims[0]}x{f_dims[1]}) — "
                "radiance compares them, it does not resample",
            )
    door_items = [(f"images[{i}]", p) for i, p in enumerate(images)]
    if mask is not None:
        door_items.append(("mask", mask))
    for which, item in door_items:
        dims = gen_jobs.image_size(item[0])
        if dims and dims[0] * dims[1] > gen_jobs.EDIT_MAX_SOURCE_PIXELS:
            raise HTTPException(
                400,
                f"{which}: {dims[0]}x{dims[1]} is {dims[0] * dims[1]:,} pixels — radiance decodes a "
                f"source picture at most {gen_jobs.EDIT_MAX_SOURCE_PIXELS:,} (64 MP)",
            )
    # params.size "fit": the machine door's spelling of the auto-fit — the
    # LARGEST frame the longest pass takes at the FIRST picture's aspect
    # (clamped to the model's own largest image). Resolved to a literal HERE
    # so the routing check and the record price it like any typed size; the
    # refusals are the doors' job, not radiance's submit.
    size_origin = "explicit" if "size" in params else "source"
    if params.get("size") == "fit":
        first_dims = gen_jobs.image_size(images[0][0]) if images else None
        _gen_fit_door(editing, mask is not None, first_dims)
        longest, _ = gen_jobs.longest_pass(slots, model)
        if longest <= 0:
            raise HTTPException(
                400,
                'params.size "fit": no slot bounds this model (max-model-len) — send a size',
            )
        fit = gen_jobs.fit_size(first_dims, longest, len(images), km.get(model, {}).get("max_px", 0))
        if not fit:
            raise HTTPException(
                400,
                f'params.size "fit": {len(images)} reference picture(s) + the prompt leave no frame for a '
                f"{longest}-row pass — fewer pictures or a typed size",
            )
        params = {**params, "size": f"{fit[0]}x{fit[1]}"}
        size_origin = "fit"
    # A size-less edit defaults to the FIRST picture's own size: "edit this
    # picture" means "give me THIS picture back, edited", and radiance's auto
    # would answer the model's DEFAULT AREA at the picture's aspect (bigger —
    # a pass that fits fewer seats). Header-only, like the doors above: an
    # unreadable header leaves the size unset (radiance's auto answers, as it
    # does for any unparsable size), and so does a size the shape gate would
    # refuse typed (SIZE_RE is 2-4 digits — a 10000-px side is under the 64
    # MP door, so the gate, not the door, says no). When the source's own
    # pass fits NO seat — or the source outruns the model's own largest image
    # (the config's image-gen-max-pixels) — the default is the FIT instead
    # (edit_default_size): the LARGEST frame the longest pass takes at the
    # source's aspect — the phone photo comes back at its max size, not a 400
    # that spent a slot start to learn the rows. With a mask the fit stands
    # down: the source size is the only one that maps the picture 1:1 onto
    # the canvas (a masked edit resizes the first picture to the output size,
    # so any other size would stretch it rather than extend it), and an
    # over-max masked edit gets the routing 400 naming the rows. An explicit
    # params.size always wins.
    first_dims = gen_jobs.image_size(images[0][0]) if images else None
    # The tab's auto-fit sends its size with fit=true (the machine door spells
    # the same thing params.size "fit", resolved above): honor the claim only
    # when the size IS the fit this server would compute for the same source —
    # the record's "fitted to" note stays true on the client side as well.
    if (
        body.fit
        and size_origin == "explicit"
        and kind == "image"
        and images
        and mask is None
        and first_dims is not None
    ):
        longest, _ = gen_jobs.longest_pass(slots, model)
        fit = gen_jobs.fit_size(first_dims, longest, len(images), km.get(model, {}).get("max_px", 0))
        if fit and params.get("size") == f"{fit[0]}x{fit[1]}":
            size_origin = "fit"
    if editing and "size" not in params:
        if mask is None:
            size, size_origin = gen_jobs.edit_default_size(
                first_dims, len(images), model, slots, km.get(model, {}).get("max_px", 0)
            )
        else:
            size = f"{first_dims[0]}x{first_dims[1]}" if first_dims else None
            if size is not None and not gen_jobs.SIZE_RE.match(size):
                size = None
        if size is not None:
            params = {**params, "size": size}
    # THE ROUTING CHECK. The same model can be bound differently per slot, and
    # job_candidates hands the job to a slot whose pass covers it. If NO slot
    # covers it, saying so here costs nothing (queueing it would spend a slot
    # start to be told the same by radiance). An unparsable size routes
    # unconstrained — radiance answers for it.
    rows = gen_jobs.pass_rows(kind, params, len(images))
    if rows is not None:
        seats = [gen_jobs.slot_pass(s, model) for s in slots.values() if model in s["models"]]
        if seats and all(b > 0 and rows > b for b in seats):
            longest = max(seats)
            where = "/".join(
                s["display"]
                for s in sorted(slots.values(), key=lambda x: x["name"])
                if model in s["models"] and gen_jobs.slot_pass(s, model) == longest
            )
            if mask is not None:
                fix = (
                    " (a masked edit can't be re-sized — the picture would stretch; "
                    "downscale the picture and the mask together)"
                )
            else:
                fit = (
                    gen_jobs.fit_size(first_dims, longest, len(images), km.get(model, {}).get("max_px", 0))
                    if images
                    else None
                )
                fix = f" — {fit[0]}x{fit[1]} fits {where}" if fit else ""
            raise HTTPException(
                400,
                f"{params.get('size') or 'this size'} + {len(images)} reference picture(s) is a "
                f"{rows}-row pass; the longest {model} gets anywhere is {longest} ({where}) — "
                f"a smaller frame or one fewer picture fits{fix}",
            )
    # Input thumbs are the expensive part of storing media (a PIL decode +
    # webp encode per multi-MiB picture, up to a dozen of them) — made HERE,
    # outside the lock, so gen_lock holds the file writes only. A clip's bytes
    # answer None (make_thumb never shrinks a video).
    thumb_bytes: Optional[list[Optional[bytes]]] = None
    if cond or images or mask:
        payloads = [p for p, _ in ((images + clips) if cond else [*images, *([mask] if mask is not None else [])])]
        thumb_bytes = [gen_jobs.make_thumb(p) for p in payloads]
    with gen_jobs.gen_lock():
        job = gen_jobs.create_job(
            model, kind, prompt, enhance, params, who, variant, body.negative_prompt, body.saved, tags, autotag,
            sweep,
        )
        key = "cond" if cond else "edit"
        if cond or images or mask:
            try:
                if cond:
                    block = _gen_write_cond(job["id"], vmode, cond_parts, images + clips, thumb_bytes)
                else:
                    block = _gen_write_inputs(job["id"], images, mask, thumb_bytes)
                    if first_dims is not None:
                        block["source_size"] = [first_dims[0], first_dims[1]]
                    if size_origin == "fit":
                        block["size_origin"] = "fit"
            except Exception:
                # the record must not outlive its media: a queued job whose
                # files never landed would fail at the slot, not here
                state = gen_jobs.load_jobs()
                gen_jobs.remove_job_locked(state, job["id"])
                gen_jobs.save_jobs(state)
                raise
            state = gen_jobs.load_jobs()
            state["jobs"][job["id"]][key] = block
            job[key] = block
            gen_jobs.save_jobs(state)
    _audit(
        who,
        "gen-job-create",
        [job["id"], model, kind]
        + ([f"cond:{vmode}:{len(cond_parts)}"] if cond else [f"edit:{len(images)}p"] if images else []),
        0,
    )
    return job


class GenSweepBody(GenJobBody):
    """One job's payload, fanned out. Everything a single create takes is here
    (the prompt, the frame, the pictures, the curation) — the model is the one
    field a sweep does not get, because the model IS the list."""

    models: list[str] = Field(
        [],
        description="The image models to sweep, by exact name — empty = every model of "
        "kind `image` the gen slots host. A video model is never in the set (naming one "
        "is a 400, not a skipped row).",
    )
    shots: int = Field(
        2,
        description="Samples per model (≥ 1): one render cannot tell a weak model from an unlucky "
        "seed. NO CAP, like the create path this fans out of — the queue is uncapped and the "
        "admission parks what the cards cannot take. Seeds are NOT aligned across models (a seed "
        "reproduces within one model's latent space only), so `params.seed` is sent to every row "
        "as typed — unset is the fair default.",
    )
    model: str = Field("", description="Ignored by a sweep — its own `models` list decides.")


@app.post(
    "/api/gen/sweep", status_code=201,
    tags=["admin"],
    responses=_doc(
        schemas.GenSweepResults, schemas.ADMIN_DOOR_REFUSALS, schemas.BAD_REQUEST, schemas.host_faults(500, 502),
        status=201,
    ),
)
def gen_sweep(body: GenSweepBody, who: Optional[str] = Depends(require_admin)) -> dict[str, Any]:
    """The image-model sweep: ONE prompt, every image model, `shots` samples
    each — which model a prompt suits. There is no sweep state and no engine
    path: this is the create path called once per (model, shot), so a single
    job's refusals are a row's here, the engine's own admission parks them (one
    model in flight per slot, so a model's samples spread over the slots and
    each slot swaps its entry once per model) and the machine door gets the same
    handler over its own key.

    What makes the comparison honest is the FRAME. A typed `params.size` goes to
    every model as typed; one that is absent or "fit" is resolved ONCE, against
    the seat and the image cap the SELECTED models share — a per-model fit would
    hand the roomiest model a bigger frame and answer "which size" rather than
    "which model". With no pictures and no typed size there is no aspect to fit,
    so the size stays unset and each model draws its own default.

    Per-model refusals (a model that reads no pictures, a pass no seat takes) are
    ROWS, not a 400: one awkward model does not cancel the sweep. Nothing at all
    created is a 400 — a sweep that queued nothing is not a 201.

    NO CAP on the fan-out, for the reason the create path and the batches have
    none: the ask is the operator's, the queue is uncapped, the admission parks
    what the cards cannot take and the store's trim bounds the history. `shots`
    is validated as "at least 1" and nothing else."""
    prompt = (body.prompt or "").strip()
    if not prompt:
        raise HTTPException(400, "prompt is required")
    if body.shots < 1:
        raise HTTPException(400, f"shots: want at least 1 (got {body.shots} — nothing to sweep)")
    # The refusals that would be IDENTICAL on every row answer once, here.
    vmode = (body.mode or "t2v").strip().lower()
    if vmode != "t2v":
        raise HTTPException(400, f"mode {vmode!r}: a sweep runs image models — a mode conditions a video")
    if body.clips:
        raise HTTPException(400, "clips: a sweep runs image models — a source clip goes to a video model")
    _tags, tag_err = gen_jobs.coerce_tags(body.tags)
    if tag_err:
        raise HTTPException(400, tag_err)
    w = _gen_world()
    slots = w["slots"]
    known = gen_jobs.known_models(slots)
    models = list(dict.fromkeys(m.strip() for m in body.models if m.strip())) or sorted(
        n for n, m in known.items() if m["kind"] == "image"
    )
    for m in models:
        if m not in known:
            avail = ", ".join(sorted(known)) or "(none — no gen slot is up in compose)"
            raise HTTPException(400, f"models: unknown model {m!r} (known: {avail})")
        if known[m]["kind"] != "image":
            raise HTTPException(400, f"models: {m!r} is a video model — a sweep is image models only")
    if not models:
        raise HTTPException(400, "no image model to sweep (no gen slot hosts one)")
    if len(body.images) > gen_jobs.EDIT_MAX_IMAGES:
        raise HTTPException(400, f"images: a job takes at most {gen_jobs.EDIT_MAX_IMAGES} pictures")
    if body.mask is not None and not body.images:
        raise HTTPException(400, "mask: a mask belongs to the first picture — send that picture too")
    # THE FRAME, RESOLVED ONCE (the docstring's rule). The pictures' bytes are
    # read for the header only — every row's own door re-reads them. A masked
    # edit keeps its source size (1:1 on the canvas) on every row alike, so
    # there is no shared frame to resolve for it.
    params = _gen_validate_params("image", body.params or {})
    typed = str(params.get("size") or "").strip()
    if typed == "fit" or (not typed and body.mask is None):
        dims = None
        if body.images:
            data, _mime = _gen_data_bytes("images[0]", body.images[0], gen_jobs.EDIT_INPUT_MIMES, "an edit format")
            dims = gen_jobs.image_size(data)
        # The two figures a frame is priced against, SHARED by the list: the
        # smallest longest pass (0 = a model no seat bounds, so the smallest of
        # the ones that do) and the smallest declared image cap (0 = not every
        # model declares one — known_models' own rule).
        bounds = [gen_jobs.longest_pass(slots, m)[0] for m in models]
        bounded = [b for b in bounds if b > 0]
        px = [known[m]["max_px"] for m in models]
        shared_px = min(px) if px and all(v > 0 for v in px) else 0
        shared_bound = min(bounded) if bounded else 0
        if typed == "fit":
            # create's fit door and its two refusals, answered once for the
            # list against the shared figures: a row's refusal would be N
            # copies of one message
            _gen_fit_door(bool(body.images), body.mask is not None, dims)
            if shared_bound <= 0:
                raise HTTPException(400, 'params.size "fit": no selected model is bounded (max-model-len) — send a size')
            fit = gen_jobs.fit_size(dims, shared_bound, len(body.images), shared_px)
            if not fit:
                raise HTTPException(
                    400,
                    f'params.size "fit": {len(body.images)} reference picture(s) + the prompt leave no frame for a '
                    f"{shared_bound}-row pass — fewer pictures or a typed size",
                )
            params = {**params, "size": f"{fit[0]}x{fit[1]}"}
        elif dims:
            # The size-less edit default, once: the model argument goes inert
            # under the shared bound (it is only there for the signature's sake)
            size, _origin = gen_jobs.edit_default_size(dims, len(body.images), models[0], slots, shared_px, shared_bound)
            if size:
                params = {**params, "size": size}
    sweep_id = gen_jobs.new_sweep_id()
    results: list[dict[str, Any]] = []
    idx = 0
    for m in models:
        for _ in range(body.shots):
            idx += 1
            row = body.model_copy(update={"model": m, "params": params})
            try:
                job = _gen_create(row, who, gen_jobs.sweep_block(sweep_id, models, body.shots, idx))
            except HTTPException as e:
                results.append({"model": m, "ok": False, "error": str(e.detail)})
            except Exception as e:
                # a fault on ONE row (a write that failed, a bug) must not 500
                # the fan-out and strand its queued rows un-audited
                results.append({"model": m, "ok": False, "error": f"{type(e).__name__}: {e}"})
            else:
                results.append({"model": m, "ok": True, "job": job})
    ok = [r["model"] for r in results if r["ok"]]
    bad = "; ".join(f"{r['model']}: {r['error']}" for r in results if not r["ok"])
    if not ok:
        raise HTTPException(400, bad)
    _audit(who, "gen-sweep", [sweep_id, f"{len(models)}x{body.shots}"] + ok, 0, bad)
    return {"sweep": sweep_id, "models": models, "shots": body.shots, "results": results}


GEN_JOB_FILTERS = ("all", "active", "image", "video", "edit", "failed", "saved")


def _gen_born(j: dict[str, Any]) -> Optional[float]:
    """A record's created_at as a float, or None when the store's copy is junk
    (a hand-edited file) — the same treatment _gen_job_seq gives an id that
    carries no seq: the recency line can't place it, so a `since` window skips
    it."""
    born = j.get("created_at")
    return born if isinstance(born, (int, float)) and not isinstance(born, bool) else None


def _gen_job_seq(jid: str) -> Optional[int]:
    """The store sequence a job id carries (job-000123 → 123) — the page
    cursor: ids are minted in order, so seq order IS history order. None for
    a non-minted id (a hand-edited store file): the page skips it — it has no
    place on the seq line the cursor walks — the single-job GET still reaches
    it by name."""
    try:
        return int(jid.rsplit("-", 1)[1])
    except ValueError:
        return None


@app.get(
    "/api/gen/jobs",
    tags=["admin"],
    responses=_doc(schemas.GenPage, schemas.ADMIN_DOOR_REFUSALS, schemas.BAD_REQUEST, schemas.NOT_MODIFIED),
)
def gen_jobs_list(
    limit: int = 50,
    cursor: int = 0,
    q: str = "",
    filter: str = "all",  # query param named after the UI's filter tabs
    since: Optional[float] = None,  # epoch seconds — the unit created_at is in
    who: Optional[str] = Depends(require_admin),
    if_none_match: Optional[str] = Header(default=None),  # documented, see gen_overview
) -> Response:
    """One window of the job history, newest first — the gallery's page.
    `cursor` resumes BEFORE the record with that seq (the previous page's
    `next`). `q` is the gallery's SEARCH — a small boolean expression (gen_jobs.parse_query)
    whose DEFAULT IS THE TAGS: a bare word is a name in the record's vocabulary
    (`fox`), QUOTES reach the whole record's text — id, model, either prompt
    (typed or rewritten), its negative, its tags — so `"lighthouse"` is a text
    term and `"a red fox"` a phrase in it, and `model:`/`state:`/`user:` scope to
    one field. `-` negates, a term beside another ANDs (explicitly with `&`),
    `|` ORs and `( )` groups; `-` binds to the term beside it, so the exclusion
    over a whole expression is `(fox | city) -"at night"`. A malformed
    expression is a 400 naming the position rather than a page.
    `filter` is one of GEN_JOB_FILTERS (active = anything not terminal, failed
    includes canceled — the UI's tab semantics; saved = the pinned jobs,
    whatever their state); `since` drops what was queued at or before that
    instant. EPOCH SECONDS, the unit created_at is already in, so a client's
    "past week" is `now - 604800` and any window — not just a day/week/month
    bucket — is one subtraction; omit it for all history. It bounds created_at,
    not finished_at: the queue's own line, which is also the order the seq
    cursor walks (finished_at is not monotone with it — a slow render finishes
    out of order).

    The records are CARD projections (`_gen_card`; gen_jobs classifies the
    fields): the page is the gallery's window and the card its unit — the search
    still matches the FULL text (it runs against the store, before the
    projection), but the wire carries the clipped one, and the enhanced prompts
    are dropped outright (the card previews the human ones; the rewrites are the
    modal's); the modal and the remix take the full record from the single-job
    GET, per id, for a terminal job. The reply is ETag/304'd — a tick that
    changes no card field costs headers only: the idle ticks, and a render in
    flight too (PROGRESS is off the card — gen_jobs' note)."""
    limit = max(1, min(limit, 200))
    cursor = max(0, cursor)
    if filter not in GEN_JOB_FILTERS:
        raise HTTPException(400, f"filter: one of {', '.join(GEN_JOB_FILTERS)}")
    expr, q_err = gen_jobs.parse_query(q)
    if q_err:
        raise HTTPException(400, q_err)
    store = gen_jobs.load_jobs()

    def matches(j: dict[str, Any]) -> bool:
        if filter == "active" and j["state"] in gen_jobs.TERMINAL_STATES:
            return False
        if filter == "saved" and not j.get("saved"):
            return False
        if filter == "image" and j["kind"] != "image":
            return False
        if filter == "video" and j["kind"] != "video":
            return False
        # an edit is a modifier, not a kind (its artifact is a picture too)
        if filter == "edit" and not j.get("edit"):
            return False
        if filter == "failed" and j["state"] not in (gen_jobs.FAILED, gen_jobs.CANCELED):
            return False
        if since is not None:
            born = _gen_born(j)
            if born is None or born < since:
                return False
        return gen_jobs.query_matches(j, expr)

    out: list[dict[str, Any]] = []
    last: Optional[int] = None  # seq of the last job on this page
    keep = _MACHINE_CARD_KEEP if who == "machine" else _GEN_CARD_KEEP

    def reply(next_cursor: Optional[int]) -> Response:
        return _gen_conditional(if_none_match, {"jobs": [_gen_card(j, keep) for j in out], "next": next_cursor})

    for jid in reversed(store["order"]):
        j = store["jobs"].get(jid)
        if not j:
            continue
        if not gen_jobs.job_visible(j, who):
            continue  # the machine namespace: the machine door lists its own jobs only
        s = _gen_job_seq(jid)
        if s is None:
            continue
        if cursor > 0 and s >= cursor:
            continue
        if not matches(j):
            continue
        if len(out) == limit:
            # A full page with an older match: the next cursor is the seq of
            # the LAST job returned — resume BEFORE it: the `>=` skip then
            # drops exactly this page's records (the cursor names one of
            # them), so the next page starts at the older match — no dupes,
            # no gaps. (A cursor naming a match BEYOND the page would skip
            # that match next pass and it would never surface.) The scan
            # stops at a full page — there is no match between the cursor
            # and the page's end to look for.
            return reply(last)
        out.append(j)
        last = s
    return reply(None)


@app.get("/api/gen/jobs/{jid}", tags=["admin"], responses=_doc(schemas.GenJob, schemas.ADMIN_DOOR_REFUSALS, schemas.JOB_NOT_FOUND))
def gen_job_get(jid: str, who: Optional[str] = Depends(require_admin)) -> Response:
    """The FULL record — the page's card projection's other half: the modal
    and the remix fetch it per id for a terminal job (a clipped prompt is
    exactly what they must never show). Not _gen_conditional: nothing
    revalidates it (no ETag), but no-cache — an aggressive cache must not
    serve a stale copy of a record the store has since deleted. 404 also
    answers a job OUTSIDE the caller's namespace (the machine door sees its
    own jobs only) — never 403: ids are guessable, so no existence leak."""
    job = gen_jobs.get_job(jid)
    if not job or not gen_jobs.job_visible(job, who):
        raise HTTPException(404, "no such job")
    return JSONResponse(job, headers={"Cache-Control": "no-cache"})


@app.delete("/api/gen/jobs/{jid}", tags=["admin"], responses=_doc(schemas.GenRemoved, schemas.ADMIN_DOOR_REFUSALS, schemas.JOB_NOT_FOUND))
def gen_job_delete(jid: str, who: Optional[str] = Depends(require_admin)) -> dict[str, Any]:
    return {"ok": True, "action": _gen_remove(jid, who)}


def _gen_remove(jid: str, user: Optional[str]) -> str:
    """One job, the DELETE semantics in one place (this endpoint and the batch
    one share it): cancellable → marked canceled (the record stays as
    history), terminal → record + artifact files gone. Returns "canceled",
    "deleted" or "done" (it finished while the cancel was in flight); 404
    when the job is unknown — or OUTSIDE the caller's namespace (the machine
    door can't cancel or delete the operator's jobs; never 403: no
    existence leak)."""
    job = gen_jobs.get_job(jid)
    if not job or not gen_jobs.job_visible(job, user):
        raise HTTPException(404, "no such job")
    if job["state"] in gen_jobs.CANCELLABLE_STATES:
        # Queued or in flight: mark canceled — the task (when one exists)
        # checks the state at every checkpoint (≤5 s between poll ticks) and
        # cancels the radiance video when it holds an id; a queued job has no
        # task — the mark is the whole cancel. Either way the record stays
        # (history) until deleted.
        # The check lives INSIDE the mutation (one critical section): a
        # terminal transition (a finish, or a first cancel) that lands between
        # the read above and this mark wins — the job is simply done (its
        # artifact, if any, stands) and the UI's re-poll shows it; a raw
        # overwrite would turn a completed job into a canceled one. A
        # re-queue in that window does NOT drop the cancel — queued is still
        # cancellable, so the mark applies.
        def _m(j: dict[str, Any]) -> None:
            if j["state"] in gen_jobs.TERMINAL_STATES:
                raise RuntimeError(f"{jid} is {j['state']}, terminal")
            j.update({"state": gen_jobs.CANCELED, "error": "canceled", "finished_at": time.time()})
            gen_jobs.drop_pending_autotag(j)  # no picture is coming to tag

        try:
            gen_jobs.update_job(jid, _m)
        except RuntimeError:
            return "done"  # went terminal while canceling — nothing to cancel
        _audit(user, "gen-job-cancel", [jid], 0)
        return "canceled"
    # Terminal: delete the record + its artifact files (the GC would take
    # them by age anyway; this is the "clear from history" path).
    gen_jobs.remove_job(jid)
    _gen_delete_artifacts(job)
    _audit(user, "gen-job-delete", [jid], 0)
    return "deleted"


def _gen_set_saved(jid: str, user: Optional[str], saved: bool) -> bool:
    """One job's pin (this endpoint and the card's ★ share it): the mark, or a
    404 for an unknown id / one outside the caller's namespace (never 403 — no
    existence leak, as everywhere else here).

    Pinning is what takes a job past the store's count trim (create_job spares
    it) and therefore past the age GC — its files are in the sweep's keep-set
    for as long as the record stands. Unpinning hands it back: the record stays
    history."""
    job = gen_jobs.get_job(jid)
    if not job or not gen_jobs.job_visible(job, user):
        raise HTTPException(404, "no such job")
    gen_jobs.update_job(jid, lambda j: j.update(saved=bool(saved)))
    _audit(user, "gen-job-save", [jid, "on" if saved else "off"], 0)
    return bool(saved)


class GenSaveBody(BaseModel):
    ids: list[str] = []
    saved: bool = True  # the ★ and the selbar's button both mean "keep this"


@app.post(
    "/api/gen/jobs/save",
    tags=["admin"],
    responses=_doc(schemas.GenSavedResults, schemas.ADMIN_DOOR_REFUSALS, schemas.BAD_REQUEST),
)
def gen_jobs_save(body: GenSaveBody, who: Optional[str] = Depends(require_admin)) -> dict[str, Any]:
    """Batch pin/unpin — the gallery's "keep this". Every id gets an answer and
    one bad id never aborts the rest (the batch contract, as remove)."""
    ids = list(dict.fromkeys(body.ids))
    if not ids:
        raise HTTPException(400, "no job ids")
    results = []
    for jid in ids:
        try:
            results.append({"id": jid, "ok": True, "saved": _gen_set_saved(jid, who, body.saved)})
        except HTTPException as e:
            results.append({"id": jid, "ok": False, "error": str(e.detail)})
    return {"results": results}


def _gen_retag(jid: str, user: Optional[str], add: list[str], remove: list[str]) -> list[str]:
    """One job's tag edit: the record's own tags plus/minus the request's (a
    name the job does not carry is a no-op to REMOVE, not a failure — a stale
    chip's ✕ must not 400)."""
    job = gen_jobs.get_job(jid)
    if not job or not gen_jobs.job_visible(job, user):
        raise HTTPException(404, "no such job")
    tags = gen_jobs.apply_tag_delta(gen_jobs.tag_list(job), add, remove)
    gen_jobs.update_job(jid, lambda j: j.update(tags=tags))
    _audit(user, "gen-job-tags", [jid, "+" + (",".join(add) or "-"), "-" + (",".join(remove) or "-")], 0)
    return tags


class GenTagsBody(BaseModel):
    ids: list[str] = []
    add: list[str] = []
    remove: list[str] = []


@app.post(
    "/api/gen/jobs/tags",
    tags=["admin"],
    responses=_doc(schemas.GenTaggedResults, schemas.ADMIN_DOOR_REFUSALS, schemas.BAD_REQUEST),
)
def gen_jobs_tags(body: GenTagsBody, who: Optional[str] = Depends(require_admin)) -> dict[str, Any]:
    """Batch tag edit — the gallery's vocabulary is typed by hand (a tag is a
    name someone chose, not something the panel invents), applied to every id
    in one call so retro-tagging a page is one action. Names are normalized the
    way a typed one is (gen_jobs.norm_tag) and a bad one is the REQUEST's 400:
    it is the same mistake on every id, not one job's condition."""
    ids = list(dict.fromkeys(body.ids))
    if not ids:
        raise HTTPException(400, "no job ids")
    add, add_err = gen_jobs.coerce_tags(body.add)
    if add_err:
        raise HTTPException(400, add_err)
    drop, drop_err = gen_jobs.coerce_tags(body.remove)
    if drop_err:
        raise HTTPException(400, drop_err)
    if not add and not drop:
        raise HTTPException(400, "nothing to do: send add and/or remove")
    results = []
    for jid in ids:
        try:
            results.append({"id": jid, "ok": True, "tags": _gen_retag(jid, who, add, drop)})
        except HTTPException as e:
            results.append({"id": jid, "ok": False, "error": str(e.detail)})
    return {"results": results}


class GenBatchBody(BaseModel):
    ids: list[str] = []


def _gen_set_autotag(jid: str, user: Optional[str]) -> dict[str, Any]:
    """One job's mark: the pass is queued (`pending`, a previous failure and its
    clock cleared) — the ONLY way an old picture is ever tagged, and how a
    `done` one is re-tagged. A queued or in-flight image is markable — it
    simply isn't due until it completes (gen_jobs.autotag_due); a video, a
    failed and a canceled job are refused per id: no finished picture is
    coming."""
    job = gen_jobs.get_job(jid)
    if not job or not gen_jobs.job_visible(job, user):
        raise HTTPException(404, "no such job")
    if job.get("kind") != "image":
        raise HTTPException(400, f"autotag: {job.get('model')!r} is a video model — auto-tagging reads a picture")
    if job.get("state") in (gen_jobs.FAILED, gen_jobs.CANCELED):
        raise HTTPException(400, f"autotag: the job {job.get('state')} — auto-tagging reads a finished picture")

    def _m(j: dict[str, Any]) -> None:
        j["autotag"] = gen_jobs.mark_autotag(j)

    gen_jobs.update_job(jid, _m)
    _audit(user, "gen-job-autotag", [jid], 0)
    return gen_jobs.get_job(jid)["autotag"]


@app.post(
    "/api/gen/jobs/autotag",
    tags=["admin"],
    responses=_doc(schemas.GenAutotagResults, schemas.ADMIN_DOOR_REFUSALS, schemas.BAD_REQUEST),
)
def gen_jobs_autotag(body: GenBatchBody, who: Optional[str] = Depends(require_admin)) -> dict[str, Any]:
    """Batch mark for the auto-tag post-pass — the gallery's "tag these", over a
    selection or the job modal's button. BACKFILL IS OFF: the settings' toggle
    only decides what NEW jobs are stamped with, so enabling it never spends the
    target's card on hundreds of pictures nobody asked for. Every id gets an
    answer, like the other batches."""
    ids = list(dict.fromkeys(body.ids))
    if not ids:
        raise HTTPException(400, "no job ids")
    results = []
    for jid in ids:
        try:
            results.append({"id": jid, "ok": True, "autotag": _gen_set_autotag(jid, who)})
        except HTTPException as e:
            results.append({"id": jid, "ok": False, "error": str(e.detail)})
    return {"results": results}


@app.post(
    "/api/gen/jobs/remove",
    tags=["admin"],
    responses=_doc(schemas.GenBatchResults, schemas.ADMIN_DOOR_REFUSALS, schemas.BAD_REQUEST),
)
def gen_jobs_remove(body: GenBatchBody, _admin: Optional[str] = Depends(require_admin)) -> dict[str, Any]:
    """Batch cancel/delete — every id through the same _gen_remove path as the
    single endpoint (in flight or queued → cancel, terminal → record + files).
    No cap: the selection is what the operator picked, and the store bounds
    it. Every id gets an answer — an unknown one fails per id, never aborting
    the rest."""
    ids = list(dict.fromkeys(body.ids))
    if not ids:
        raise HTTPException(400, "no job ids")
    results = []
    for jid in ids:
        try:
            results.append({"id": jid, "ok": True, "action": _gen_remove(jid, _admin)})
        except HTTPException as e:
            results.append({"id": jid, "ok": False, "error": str(e.detail)})
    return {"results": results}


# The two byte paths answer a FileResponse, so their routes say
# `response_class=Response`: without it FastAPI documents a phantom
# `application/json: {}` next to the bytes (no response_model to fill it).
@app.post(
    "/api/gen/jobs/archive",
    tags=["admin"],
    response_class=Response,
    responses=_doc(
        schemas.ARCHIVE_ZIP[200], schemas.ADMIN_DOOR_REFUSALS, schemas.BAD_REQUEST, schemas.host_faults(500),
        schemas.not_found("Nothing to pack: no selected job has an artifact on disk."),
    ),
)
def gen_jobs_archive(body: GenBatchBody, _admin: Optional[str] = Depends(require_admin)) -> FileResponse:
    """Batch download: the selected jobs' artifacts in one ZIP (stored, not
    deflated — PNG/MP4 are already compressed) plus a prompts.txt manifest; the
    job's stored inputs ride along. No size cap (the selection is explicit;
    the store bounds it); files gone from disk are skipped; nothing to pack is
    a 404."""
    ids = list(dict.fromkeys(body.ids))
    if not ids:
        raise HTTPException(400, "no job ids")
    store = gen_jobs.load_jobs()
    rows = [store["jobs"][i] for i in ids if i in store["jobs"]]
    files: list[tuple[dict[str, Any], Path]] = []
    extra: list[Path] = []  # the job's own inputs — packed beside its result
    for job in rows:
        url = (job.get("artifact") or {}).get("url") or ""
        if not url:
            continue
        path = GEN_ARTIFACT_DIR / url.rsplit("/", 1)[-1]
        if not path.is_file():
            continue
        files.append((job, path))
        edit = job.get("edit") or {}
        for ref in [
            *(edit.get("images") or []),
            edit.get("mask"),
            *((job.get("cond") or {}).get("parts") or []),
        ]:
            u = ref.get("url") if isinstance(ref, dict) else None
            if isinstance(u, str) and u:
                src = GEN_ARTIFACT_DIR / u.rsplit("/", 1)[-1]
                if src.is_file():
                    extra.append(src)
    if not files:
        raise HTTPException(404, "no artifacts to download (nothing selected has one on disk)")
    # The temp ZIP lands in the artifact dir, not /tmp (which may be a RAM
    # disk): the age GC skips it (non-job-* name) and the nginx allowlist can
    # never serve it (job-* names only). The BackgroundTask unlinks it after
    # the response; what a hard kill leaves behind, the engine's zip sweep
    # takes (the in-flight hold keeps a live file out of that reach).
    GEN_ARTIFACT_DIR.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=GEN_ZIP_PREFIX, suffix=".zip", dir=GEN_ARTIFACT_DIR)
    os.close(fd)
    _GEN_ZIP_INFLIGHT.add(os.path.basename(tmp))
    try:
        with zipfile.ZipFile(tmp, "w", compression=zipfile.ZIP_STORED) as zf:
            for _j, path in files:
                zf.write(path, arcname=path.name)
            # the job's inputs ride along (job-…-in0/-mask names tie them to
            # the result)
            for path in extra:
                zf.write(path, arcname=path.name)
            # the manifest covers exactly what is in the zip — a file the age
            # GC took is not packed, so it is not listed
            manifest = []
            for job, _p in files:
                when = time.strftime("%Y-%m-%d %H:%M", time.localtime(job["created_at"]))
                edit = job.get("edit") or {}
                cond = job.get("cond") or {}
                n_src = len(edit.get("images") or [])
                manifest.append(
                    f"[{job['id']}] {job['model']} ({(job.get('cond') or {}).get('mode') or ('edit' if edit else job['kind'])}) — {when}\n"
                    f"  prompt:   {job['prompt']}\n"
                    + (f"  negative: {job['negative_prompt']}\n" if job.get("negative_prompt") else "")
                    + (f"  enhanced: {job['enhanced_prompt']}\n" if job.get("enhanced_prompt") else "")
                    + (
                        f"  enhanced negative: {job['enhanced_negative']}\n"
                        if job.get("enhanced_negative")
                        else ""
                    )
                    + (
                        f"  sources:  {n_src} picture(s){' + mask' if edit.get('mask') else ''} "
                        f"({', '.join(str((r or {}).get('url', '')).rsplit('/', 1)[-1] for r in edit.get('images') or [])})\n"
                        if n_src
                        else ""
                    )
                    + (
                        f"  media:    {len(cond.get('parts') or [])} file(s) "
                        f"({', '.join(f"{p.get('part')}={str(p.get('url', '')).rsplit('/', 1)[-1]}" for p in cond.get('parts') or [])})\n"
                        if cond.get("parts")
                        else ""
                    )
                    + f"  params:   {json.dumps(job.get('params') or {}, sort_keys=True)}\n"
                )
            zf.writestr("prompts.txt", "\n".join(manifest))
    except OSError as e:
        _GEN_ZIP_INFLIGHT.discard(os.path.basename(tmp))
        _gen_unlink(tmp)
        raise HTTPException(500, f"archive failed: {type(e).__name__}: {e}") from e
    _audit(_admin, "gen-archive", [f"{len(files)} file(s)"], 0)
    return FileResponse(
        tmp,
        media_type="application/zip",
        filename=f"panel-gen-{time.strftime('%Y%m%d-%H%M%S')}.zip",
        background=BackgroundTask(_gen_archive_done, tmp),
    )


@app.get(
    "/api/gen/jobs/{jid}/content", response_class=Response,
    tags=["admin"],
    responses=_doc(
        schemas.ARTIFACT_BYTES[200], schemas.ADMIN_DOOR_REFUSALS, schemas.BAD_REQUEST, schemas.ARTIFACT_NOT_FOUND, schemas.ARTIFACT_GONE,
    ),
)
def gen_job_content(
    jid: str, variant: str = Query("full", json_schema_extra={"enum": list(GEN_CONTENT_VARIANTS)}),
    who: Optional[str] = Depends(require_admin),
):
    """The artifact bytes (image or video — one endpoint, as settled). The
    machine surface re-exposes this under /machine/gen/* behind the bearer
    key — the machine consumer's ONLY byte path (the record's /gen/... URL is
    the browser twin, behind Authelia). Served inline (no Content-
    Disposition): the UI displays via the /gen/ static twin, and a machine
    consumer takes the bytes regardless of the header. 404 also answers a job
    outside the caller's namespace (never 403 — no existence leak).

    `?variant=thumbnail` answers the small webp stored beside the file instead
    (the record's `thumb`) — a consumer that cannot reach Authelia has no other
    way to one. `variant` is one of GEN_CONTENT_VARIANTS.

    The job's door answers first: an invalid variant on a job the caller
    cannot see is that job's 404, not a 400 (no leak, one shape)."""
    job = gen_jobs.get_job(jid)
    if not job or not gen_jobs.job_visible(job, who) or not job.get("artifact"):
        raise HTTPException(404, "no artifact for this job")
    if variant not in GEN_CONTENT_VARIANTS:
        raise HTTPException(400, f"variant: one of {', '.join(GEN_CONTENT_VARIANTS)}")
    small = variant == "thumbnail"
    url = job["artifact"].get("thumb" if small else "url")
    if not url:
        raise HTTPException(404, "this job has no thumbnail")
    path = GEN_ARTIFACT_DIR / url.rsplit("/", 1)[-1]
    if not path.is_file():
        raise HTTPException(410, "thumbnail removed (GC)" if small else "artifact removed (GC)")
    return FileResponse(path, media_type="image/webp" if small else (job["artifact"].get("mime") or "application/octet-stream"))


# Dev loop only: panel-web's nginx serves /gen/* from the ro bind in
# production (invariant: artifacts are served only through that allowlisted
# location), but the vite dev proxy has no nginx to lean on — this route is
# its stand-in, with the same job-* name allowlist. It can never exist on the
# server: PANEL_DEV is local development only, and the systemd unit never
# sets it.
_GEN_ARTIFACT_NAME_RE = re.compile(
    r"^job-[0-9]+(-(in[0-9]+|mask))?(-thumb)?\.(png|jpg|jpeg|webp|webm|mp4)$"
)


if DEV_MODE:

    @app.get("/gen/{name}")
    def gen_artifact_dev(name: str, _admin: Optional[str] = Depends(require_admin)):
        if not _GEN_ARTIFACT_NAME_RE.match(name):
            raise HTTPException(404, "no such artifact")
        path = GEN_ARTIFACT_DIR / name
        if not path.is_file():
            raise HTTPException(404, "no such artifact")
        mime, _ = mimetypes.guess_type(name)
        return FileResponse(path, media_type=mime or "application/octet-stream")


class GenSettingsBody(BaseModel):
    purposes: dict[str, str] = {}
    enhance: dict[str, Any] = {}
    autotag: dict[str, Any] = {}
    # The per-model negative field (validated in gen_jobs) — declared here so
    # the parse keeps it: Pydantic drops undeclared keys, and the
    # rebuild-from-body PUT would wipe it from the file.
    negative: dict[str, Any] = {}
    gc_days: int = 14


@app.get(
    "/api/gen/settings",
    tags=["admin"],
    responses=_doc(schemas.GenSettingsView, schemas.ADMIN_DOOR_REFUSALS, schemas.host_faults(500, 502)),
)
def gen_settings_get(_admin: Optional[str] = Depends(require_admin)) -> dict[str, Any]:
    w = _gen_world()
    return {"settings": gen_jobs.load_settings(), "models": gen_jobs.known_models(w["slots"])}


@app.put(
    "/api/gen/settings",
    tags=["admin"],
    responses=_doc(schemas.GenSettingsSaved, schemas.ADMIN_DOOR_REFUSALS, schemas.BAD_REQUEST, schemas.host_faults(500, 502)),
)
def gen_settings_put(body: GenSettingsBody, _admin: Optional[str] = Depends(require_admin)) -> dict[str, Any]:
    w = _gen_world()
    clean, errors = gen_jobs.validate_settings(body.model_dump(), w["slots"], w["instances"])
    if errors:
        raise HTTPException(400, "; ".join(errors[:5]))
    with gen_jobs.gen_lock():
        gen_jobs.save_settings(clean)
    _audit(_admin, "gen-settings-put", [json.dumps(clean, sort_keys=True)[:200]], 0)
    return {"settings": clean}


@app.patch(
    "/api/gen/settings",
    tags=["admin"],
    responses=_doc(schemas.GenSettingsSaved, schemas.ADMIN_DOOR_REFUSALS, schemas.BAD_REQUEST, schemas.host_faults(500, 502)),
)
def gen_settings_patch(body: dict[str, Any], _admin: Optional[str] = Depends(require_admin)) -> dict[str, Any]:
    """The partial write: only the keys this body SENDS change
    (gen_jobs.merge_settings — a dict merges into what is stored, null deletes
    a key, anything else replaces it), and the merged document goes through
    the same validation as a PUT, so a patch that would leave the settings
    inconsistent applies nothing.

    No body model on purpose: null is a value here, and the key sets are
    judged by the merge (which names an unknown key) rather than by Pydantic
    (which would drop it)."""
    w = _gen_world()
    merged, errors = gen_jobs.merge_settings(gen_jobs.load_settings(), body)
    if errors:
        raise HTTPException(400, "; ".join(errors[:5]))
    clean, errors = gen_jobs.validate_settings(merged, w["slots"], w["instances"])
    if errors:
        raise HTTPException(400, "; ".join(errors[:5]))
    with gen_jobs.gen_lock():
        gen_jobs.save_settings(clean)
    _audit(_admin, "gen-settings-patch", [json.dumps(clean, sort_keys=True)[:200]], 0)
    return {"settings": clean}


# ────────────────────────── machine surface (/machine/gen/*) ──────────────────
# The SAME handlers over the machine door (require_machine: Bearer LLM_API_KEY,
# never dev-bypassed). Edge-segment-only: the 172.17.0.1:8010 bind under the
# existing UFW edge line (the servitor VM is a KVM domain on the edge bridge)
# — NO router may route /machine (make doctor, rule-based).
# Curated set: discover + create + sweep + track + cancel + bytes. Deliberately NOT
# on this surface: GET/PUT/PATCH settings (operator state — a shared fleet key
# must not rewrite enhance prompts or the GC age), the batch remove/archive
# endpoints (gallery conveniences; DELETE covers cancel) and the batch save/tags
# pair (curation — a create still carries `saved`/`tags`, so the fleet key can
# pin its own work and no more; the sweep is a create fan-out, so it rides the
# same rule and its jobs land in the machine's own namespace).


def machine_overview(who: str = Depends(require_machine), if_none_match: Optional[str] = Header(default=None)) -> Response:
    return gen_overview(who=who, if_none_match=if_none_match)


def machine_job_create(body: GenJobBody, who: str = Depends(require_machine)) -> dict[str, Any]:
    return gen_job_create(body=body, who=who)


def machine_sweep(body: GenSweepBody, who: str = Depends(require_machine)) -> dict[str, Any]:
    return gen_sweep(body=body, who=who)


def machine_jobs_list(
    limit: int = 50, cursor: int = 0, q: str = "", filter: str = "all", since: Optional[float] = None,
    if_none_match: Optional[str] = Header(default=None), who: str = Depends(require_machine),
) -> Response:
    """The machine's window of the same list — the row KEEPS progress
    (gen_jobs.MACHINE_CARD_ADD): this door rarely polls, so the page's wire
    budget doesn't apply to it. `q`, `filter` and `since` are the admin
    endpoint's own — the same parser and the same values (gen_jobs_list
    documents the `q` grammar)."""
    return gen_jobs_list(
        limit=limit, cursor=cursor, q=q, filter=filter, since=since, who=who, if_none_match=if_none_match
    )


def machine_job_get(jid: str, who: str = Depends(require_machine)) -> Response:
    return gen_job_get(jid=jid, who=who)


def machine_job_delete(jid: str, who: str = Depends(require_machine)) -> dict[str, Any]:
    return gen_job_delete(jid=jid, who=who)


def machine_job_content(
    jid: str, variant: str = Query("full", json_schema_extra={"enum": list(GEN_CONTENT_VARIANTS)}),
    who: str = Depends(require_machine),
):
    return gen_job_content(jid=jid, variant=variant, who=who)


machine_gen = APIRouter(prefix="/machine/gen", tags=["machine"])
# The same SUCCESS docs as the admin door (schemas.py) — they must not drift,
# and tests/test_schemas.py checks the exported spec path by path.
machine_gen.add_api_route(
    "", machine_overview, methods=["GET"], description=gen_overview.__doc__,
    responses=_doc(schemas.GenOverviewMachine, schemas.MACHINE_DOOR_REFUSALS, schemas.host_faults(500, 502), schemas.NOT_MODIFIED),
)
machine_gen.add_api_route(
    "/jobs", machine_job_create, methods=["POST"], status_code=201, description=gen_job_create.__doc__,
    responses=_doc(
        schemas.GenJob, schemas.MACHINE_DOOR_REFUSALS, schemas.BAD_REQUEST, schemas.TOO_LARGE,
        schemas.host_faults(500, 502), status=201,
    ),
)
machine_gen.add_api_route(
    "/jobs", machine_jobs_list, methods=["GET"], description=machine_jobs_list.__doc__,
    responses=_doc(schemas.GenPage, schemas.MACHINE_DOOR_REFUSALS, schemas.BAD_REQUEST, schemas.NOT_MODIFIED),
)
machine_gen.add_api_route(
    "/sweep", machine_sweep, methods=["POST"], status_code=201, description=gen_sweep.__doc__,
    responses=_doc(
        schemas.GenSweepResults, schemas.MACHINE_DOOR_REFUSALS, schemas.BAD_REQUEST,
        schemas.host_faults(500, 502), status=201,
    ),
)
machine_gen.add_api_route(
    "/jobs/{jid}", machine_job_get, methods=["GET"], description=gen_job_get.__doc__,
    responses=_doc(schemas.GenJob, schemas.MACHINE_DOOR_REFUSALS, schemas.JOB_NOT_FOUND),
)
machine_gen.add_api_route(
    "/jobs/{jid}", machine_job_delete, methods=["DELETE"], description=gen_job_delete.__doc__,
    responses=_doc(schemas.GenRemoved, schemas.MACHINE_DOOR_REFUSALS, schemas.JOB_NOT_FOUND),
)
machine_gen.add_api_route(
    "/jobs/{jid}/content", machine_job_content, methods=["GET"], response_class=Response,
    description=gen_job_content.__doc__,
    responses=_doc(
        schemas.ARTIFACT_BYTES[200], schemas.MACHINE_DOOR_REFUSALS, schemas.BAD_REQUEST, schemas.ARTIFACT_NOT_FOUND, schemas.ARTIFACT_GONE,
    ),
)
app.include_router(machine_gen)
