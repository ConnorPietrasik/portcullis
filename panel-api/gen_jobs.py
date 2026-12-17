"""Gen job queue — the panel's image/video generation section (panel tab "Gen").

A GEN SLOT is a ``gpu-*`` fleet instance whose radiance config lists at least
one model under ``/models/image/`` or ``/models/video/`` (the /models/{llm,
image,video} layout is the contract) — the gpu.private instances, discovered
from the deployed configs (``/opt/panel/gpu-configs/``, the repo copy in dev)
— no second model registry to drift. A slot's config is GEN-ONLY (no LLM
shares it); its entries are PARKING partners, never concurrent ones —
admission keeps ONE model per slot in flight (see ``admission``). Prompt
enhancement runs OFF-SLOT, on the settings' ENHANCE TARGET (default: the
gpu-writer instance's "Writer" model — a public chat instance the engine
reaches by container IP, like the slots), so a slot's VRAM never serves the
enhancer.

Three state files (next to this file; /opt/panel-api/ in production), the
gpu_pool.py pattern:
- ``gen-settings.json`` (0600) — admin-editable from the Gen tab: purposes
  (purpose key → model name), enhance (global toggle + the enhancement
  prompts — model → variant → mode → {text, json} — + the enhance target:
  instance + model), negative (model → bool, the composer's negative field:
  an image model is offered it unless false, a video model only when true),
  gc_days.
- ``gen-jobs.json`` (0600) — the FIFO: seq, jobs (id → record), order
  (oldest first).
- ``gen-capabilities.json`` (0600) — per-model capabilities DISCOVERED from
  radiance (``/v1/models`` → ``capabilities.image_edit``), cached by model
  name; the stored container path is the row's validity (a file swapped under
  a name re-probes). Never probed = ``edits: null`` = unverified, never
  "cannot" — the panel keeps no hand-written model table. See ``known_models``.

History is a WINDOW, not an archive: the store keeps the newest MAX_JOBS_KEPT
records and an age GC (gc_days) takes the artifact files. A SAVED job sits
outside both — the trim never drops it, so its files never orphan into the GC,
and its tags (hand-typed, ``tags``) are the gallery's filter vocabulary.

Job lifecycle: queued → enhancing → queued → starting → loading → running →
completed (a job without enhance skips straight from the first queued to
starting). `enhanced_prompt` set ⇒ the enhancement is done and only the gen
phase remains. `enhancing` is OFF-SLOT: no slot is claimed or started, and
the global enhance cap (not a slot's) gates it. Auto-tagging is a POST-PASS
over a finished picture, not a state of it: the record stays `completed` and
its `autotag` block carries the pass.

A job's negative is `negative_prompt` (typed) + `enhanced_negative` (the
enhance phase's JSON split — ``parse_enhance_reply``); the gen request omits
the field when empty: a guidance-distilled video model REFUSES it.

Admission — the tick's claim and the gen phase are each capped per slot at
GEN_CAP; the gen-phase one is checked and applied in one critical section
(claim_gen_phase):
- THE CLAIM (claim_admission): at most GEN_CAP in-flight flights on a slot —
  a STARTING flight already holds a claimed seat, so a burst parks in the
  queue, not on the lane.
- GEN PHASE (admission): at most GEN_CAP jobs whose gen request is on the
  slot (LOADING: admitted, about to be sent; RUNNING: in radiance) — one in
  progress + one queued in radiance, which sequences the model's work itself.
  Enhancement runs off-slot,
  so it never contends for the slot's VRAM either. Plus ONE MODEL AT A TIME
  per slot: a flight on a different model than one in flight (or starting)
  on that slot waits — the entries park for each other (see admission).
- ENHANCEMENT (system-wide, GEN_ENHANCE_CAP): at most GEN_ENHANCE_CAP jobs
  in ENHANCING — their rewrites all land on ONE entry (the enhance target),
  so the cap is global, not per slot. Enhancement runs BEFORE the slot
  phase and off-slot (a different card): a queued job enhances as soon as
  there is enhance headroom, without a slot being claimed or started. The
  target's max-num-seqs carries the cap (radiance queues excess sequences
  before 429ing).
- AUTO-TAGGING has neither a cap nor an admission: one runner owns a batch of
  GEN_AUTOTAG_CAP pictures with a barrier between them and YIELDS the target
  whenever anything is running or waiting on it (see main._gen_tag_runner).

Pure logic + these files: no FastAPI, no panel-do, no HTTP — callers pass
defs (gpu-fleet), live (gpu-live), ledger (gpu_pool) and ips (edge) in, and
run the privileged parts themselves. Operator view: docs/RUNBOOK.md → "Gen".
"""

from __future__ import annotations

import fcntl
import io
import json
import math
import os
import re
import struct
import time
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable, Iterator, Optional

DEV_MODE = os.environ.get("PANEL_DEV") == "1"

# Production lives under /opt/panel-api (panel-owned); dev mode keeps the
# files in the checkout, like the LLM settings (main.py).
SETTINGS_PATH = Path(
    "gen-settings.json" if DEV_MODE else "/opt/panel-api/gen-settings.json"
)
JOBS_PATH = Path(
    "gen-jobs.json" if DEV_MODE else "/opt/panel-api/gen-jobs.json"
)
LOCK_PATH = Path(
    ".gen-jobs.lock" if DEV_MODE else "/opt/panel-api/.gen-jobs.lock"
)
# Discovered per-model capabilities (radiance's answer — see the module
# docstring). Keyed by model name (a name maps to one model file); the stored
# path is the row's validity: a file swapped under the name re-probes.
CAPS_PATH = Path(
    "gen-capabilities.json" if DEV_MODE else "/opt/panel-api/gen-capabilities.json"
)
# The radiance configs — the deployed copy is the running truth; dev reads
# the repo's.
CONFIG_DIR = Path("compose/gpu-configs" if DEV_MODE else "/opt/panel/gpu-configs")

# ── the contracts ──────────────────────────────────────────────────────────
# Purpose keys: what the UI/servitor say; the admin maps them to models in
# the settings. RESERVED — a model literally named one of these could never
# be addressed by name, so the key set is closed over them. "edit" names the
# picture-reading path (/v1/images/edits): its job needs at least one source
# picture and an edit-capable model (validate_settings).
PURPOSE_KEYS = ("image", "video", "edit")
RESERVED_MODEL_NAMES = frozenset(PURPOSE_KEYS)

# /models layout: the 2nd path component of a model path is its class.
KIND_DIRS = frozenset({"llm", "image", "video"})

MODEL_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9-]{0,127}$")  # entry names may carry case (Krea2, Minimax-H3-T2V)

# The enhancement prompt's axes (the settings' prompts[model][variant][mode]):
# the MODE is how the job runs (job_mode), the VARIANT a named prompt set
# picked at create (None = "default"). The lookup is strict — no fallback.
PROMPT_MODES = ("image", "edit", "video", "i2v", "fl2v", "ref2v", "v2v")
# The modes each class can be asked for — validate_settings drops anything else.
IMAGE_PROMPT_MODES = ("image", "edit")
DEFAULT_VARIANT = "default"
VARIANT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9-]{0,31}$")

# An EDIT's source pictures ride the create request as ``data:`` URLs (the
# shape radiance's /v1/images/edits takes) and are stored next to the
# artifact (before/after view, replay).
EDIT_INPUT_MIMES = frozenset({"image/png", "image/jpeg", "image/webp"})  # radiance's edit formats
# A mask is the alpha-having subset: radiance decodes a jpeg mask fully
# opaque, so nothing would change — a silent no-op, so the door refuses it.
EDIT_MASK_MIMES = frozenset({"image/png", "image/webp"})
# radiance's cap on an edit's pictures (up to ten); a model with a smaller
# own cap 400s at submit naming its number.
EDIT_MAX_IMAGES = 10
# Per-picture cap. The one size guard besides radiance's submit 400: the
# request is buffered whole with no transport cap, and a 30 MB upload would
# otherwise cost a slot start to fail (bound: 10 × 16 MiB + a mask).
EDIT_INPUT_MAX_BYTES = 16 * 1024 * 1024
# radiance's decoded-source budget (64 MP) on every picture and the mask: a
# 10000x10000 photo is a legal 16-MiB file that would fail after the slot
# started, so the door checks the header's dimensions (image_size).
EDIT_MAX_SOURCE_PIXELS = 1 << 26

# ── video conditioning ────────────────────────────────────────────────────
# The panel's mode names; the task and part names below are radiance's.
# A conditioned job posts a form (radiance reads its media as file parts
# only); plain t2v keeps posting JSON.
VIDEO_MODES = ("t2v", "i2v", "fl2v", "ref2v", "v2v")
# The radiance task a mode becomes (t2v sends none).
VIDEO_TASK = {"i2v": "i2va", "fl2v": "fl2va", "ref2v": "ref2va", "v2v": "ref2va"}
# The enhancement prompt's modes for a video model: `video` (t2v) plus one per
# mode that reads media.
VIDEO_PROMPT_MODES = ("video", *VIDEO_MODES[1:])
# The media each mode takes, as (pictures, clips) ranges; 9 and 3 are
# radiance's ceilings (videos.cpp's kMaxRefImages / kMaxRefVideos).
VIDEO_MODE_MEDIA = {
    "t2v": ((0, 0), (0, 0)),
    "i2v": ((1, 1), (0, 0)),
    "fl2v": ((2, 2), (0, 0)),
    "ref2v": ((1, 9), (0, 0)),
    "v2v": ((0, 9), (1, 3)),
}
# The radiance part names a mode's media is sent under.
VIDEO_KEYFRAMES = ("first_frame", "last_frame")
VIDEO_REF_IMAGE = "ref_image_"
VIDEO_REF_VIDEO = "ref_video_"
# A clip's formats (sniff's magics; the only video extensions the /gen/
# allowlist serves).
CLIP_MIMES = frozenset({"video/mp4", "video/webm"})
# Per-clip cap, the panel's own: the request is buffered whole, and the model
# resamples a reference video to 256 px a side and 289 frames anyway
# (minimaxh3's kEncMaxSide / kEncMaxFrames).
CLIP_MAX_BYTES = 32 * 1024 * 1024


def video_parts(mode: str, pictures: int, clips: int) -> list[str]:
    """The radiance part each media item of a conditioned job goes to
    (pictures first, then the clip). Create computes and stores them on the
    record; the submit posts the record. t2v returns []."""
    if mode not in VIDEO_MODE_MEDIA:
        raise ValueError(f"mode: {mode!r} is not a video mode ({', '.join(VIDEO_MODES)})")
    (p_lo, p_hi), (c_lo, c_hi) = VIDEO_MODE_MEDIA[mode]
    if not p_lo <= pictures <= p_hi or not c_lo <= clips <= c_hi:
        want = f"{p_lo}–{p_hi} pictures" if p_lo != p_hi else f"{p_lo} picture" if p_lo else "no pictures"
        want += ", and "
        want += f"{c_lo}–{c_hi} clips" if c_lo != c_hi else f"{c_lo} clip" if c_lo else "no clip"
        raise ValueError(f"mode {mode!r} takes {want} — got {pictures} picture(s) and {clips} clip(s)")
    if mode in ("i2v", "fl2v"):
        return list(VIDEO_KEYFRAMES[:pictures])
    return [f"{VIDEO_REF_IMAGE}{i + 1}" for i in range(pictures)] + [
        f"{VIDEO_REF_VIDEO}{i + 1}" for i in range(clips)
    ]


def image_size(data: bytes) -> Optional[tuple[int, int]]:
    """(w, h) from the file's header — png (IHDR), webp (VP8/VP8L/VP8X), jpeg
    (first SOFn) — or None when unreadable (radiance's own decode answers
    then). Header-only: needed for the mask-size door and the 64 MP cap."""
    try:
        if data[:8] == b"\x89PNG\r\n\x1a\n":
            w, h = struct.unpack(">II", data[16:24])
            return (w, h) if w and h else None
        if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
            if len(data) < 30:  # shorter than any chunk's header + dimension bytes
                return None
            chunk = data[12:16]
            if chunk == b"VP8 ":  # lossy: 3-byte frame tag + 3-byte start code (9D 01 2A), then 14-bit w/h
                w = int.from_bytes(data[26:28], "little") & 0x3FFF
                h = int.from_bytes(data[28:30], "little") & 0x3FFF
                return (w, h) if w and h else None
            if chunk == b"VP8L":  # lossless: 0x2f, then 14-bit (w-1)/(h-1)
                b0 = int.from_bytes(data[21:25], "little")
                return ((b0 & 0x3FFF) + 1, ((b0 >> 14) & 0x3FFF) + 1)
            if chunk == b"VP8X":  # extended: 1 flag byte + 3 reserved, then 24-bit (w-1) / 24-bit (h-1)
                w = int.from_bytes(data[24:27], "little") + 1
                h = int.from_bytes(data[27:30], "little") + 1
                return (w, h) if w and h else None
            return None
        if data[:2] == b"\xff\xd8":  # jpeg: walk markers to the first SOFn
            i, n = 2, len(data)
            while i + 4 <= n:
                while i < n and data[i] == 0xFF:
                    i += 1
                if i >= n:
                    return None
                marker = data[i]
                i += 1
                if marker == 0xD9 or marker == 0x01 or 0xD0 <= marker <= 0xD8:
                    continue  # EOI / TEM / RSTn / SOI — no length segment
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

# ───────────────────── the row model of one pass (routing) ─────────────────────
# Radiance sizes an image model's context in LATENT ROWS (16x16 px blocks); the
# entry's ``max-model-len`` is the rows ONE pass gets — prompt, every reference
# picture and the drawn picture all pay out of it. A model can be bound
# differently per slot (NoctQ-V4: bound tighter on tp1 than on the tp2 pair), so a job's
# row cost picks its slot (job_candidates). REF_ROWS is upstream's sizing
# figure (MULTIMODEL §6.3; the KV cost is 4096, GUIDE §5.6 — RUNBOOK → Editing
# pictures); PROMPT_ROWS is an allowance, not a measurement. Radiance stays
# the authority: a pass it cannot hold 400s naming the rows needed.
LATENT_ROW_PX = 16
EDIT_REF_ROWS = 4600
PROMPT_ROWS = 256
# No length caps on the user prompt or the enhancement prompts: the real cap
# is per-model and in TOKENS (a video model's max_text, an image model's
# conditioning budget), and radiance enforces it at SUBMIT with a 400 that
# lands in the job's error. That failure IS the "too big" mark; the panel
# does not second-guess it in chars.

# History kept in the state file (newer survive a trim). A SAVED job is exempt
# (see create_job's trim): dropping one would orphan its files, and the age GC
# takes an orphan — so "saved" would delete itself. The kept set is therefore
# the cap PLUS whatever the operator saved, which is the point of the mark.
MAX_JOBS_KEPT = 500
GEN_CAPS_PROBE_S = 60.0  # the capability pass's clock (its work list is usually empty)
GEN_CAPS_REFRESH_S = 3600.0  # re-ask an answer this old — the path check only sees a re-pointed entry

GEN_CAP = 2  # flights per slot, each budget: the tick's claim (all in-flight
             # states) and the gen phase (LOADING + RUNNING)
GEN_ENHANCE_CAP = 8  # enhancements in flight on the (single) enhance target
                     # (system-wide — the target's max-num-seqs carries it)

# The auto-tag batch: the tagger claims up to this many pictures, runs them
# together and WAITS for all of them (a barrier, not a lane — the instance goes
# back between batches). Half GEN_ENHANCE_CAP because 4 concurrent vision
# sequences are half the enhance target's max-num-seqs.
GEN_AUTOTAG_CAP = 4
GEN_TAG_PASS_S = 10.0  # how often an idle runner re-checks for a pending record
GEN_TAG_QUIET_S = 5.0  # the window after a barrier, before the gate is read again
GEN_TAG_TARGET_S = 60.0  # a target that cannot take a batch defers the world build this long

# A tag is a lowercase slug: the gallery's filter is only useful while the
# vocabulary stays small, so names are normalized on the way in ("Golden Hour"
# and "golden-hour" are one tag). Nothing caps how many a record carries —
# curation is the bound.
TAG_RE = re.compile(r"^(?=.{1,32}$)[a-z0-9]+(?:-[a-z0-9]+)*$")
# The gallery's SEARCH is a small boolean expression — one param (`q`), one
# parser, one evaluator. THE DEFAULT IS THE TAGS: a bare word is a name in the
# record's vocabulary, because that is what the gallery is organized by (a chip
# writes the bare name, the completion offers it first). Reaching the TEXT is
# what QUOTES are for:
#
#   fox                the record is TAGGED fox (the vocabulary, exact)
#   "lighthouse"       a case-insensitive SUBSTRING of the record's text: id,
#                      model, either prompt (typed or rewritten), its negative,
#                      its tags. Quotes are the phrase signifier, so one word
#                      between them is a text term and two are a phrase — the
#                      only way to reach a word that is not a tag
#   model:x state:x user:x   a substring of that one field (`model:"foo bar"`)
#   sweep:x                  the sweep a record belongs to (its block's id)
#   -night             NOT the TERM beside it, and it binds tightest — so
#                      `fox | city -night` is fox ∨ (city ∧ ¬night): a job tagged
#                      fox still answers even if it is also tagged night. The
#                      exclusion over the WHOLE query is `(fox | city) -night`
#   fox city           terms AND (implicit; `&` spells it out, `||` is one `|`),
#                      `|` is OR, ( ) groups; precedence is NOT > AND > OR
#
# The cost of tags being the default is a word that is not a tag answering
# nothing, silently — so the box's completion offers the quoted form of exactly
# that word, and the empty grid says so.
#
# Deliberately not: fuzzy matching, field ranges, a sort key, OR/AND/NOT spelled
# out. A query language accretes every one of those the moment it exists, and
# the box behind it is used from a phone.
QUERY_MAX_LEN = 400  # characters — the box is not a place for a document
QUERY_TERMS_MAX = 32  # terms in one expression
QUERY_QUALIFIERS = ("model", "state", "user", "sweep")

# Job states.
QUEUED = "queued"
STARTING = "starting"
ENHANCING = "enhancing"
LOADING = "loading"
RUNNING = "running"
COMPLETED = "completed"
FAILED = "failed"
CANCELED = "canceled"
IN_FLIGHT_STATES = frozenset({STARTING, ENHANCING, LOADING, RUNNING})
GEN_PHASE_STATES = frozenset({LOADING, RUNNING})  # the gen request is on the slot — admission's count
TERMINAL_STATES = frozenset({COMPLETED, FAILED, CANCELED})
# The DELETE endpoint's cancel branch: everything not yet terminal (a queued
# job has no task to interrupt — the mark IS the cancel; terminal records
# get deleted instead).
CANCELLABLE_STATES = IN_FLIGHT_STATES | frozenset({QUEUED})

# Param SHAPE guards only — never "too big": the model's own length/size
# caps are radiance's, and its submit-time 400 is the failure the job records.
SIZE_RE = re.compile(r"^\d{2,4}x\d{2,4}$")
# SIZE_RE's largest side. A fitted size is a TYPED size (the tab sends it
# typed; the machine door resolves "fit" to one), so it must pass the gate —
# radiance takes sides to 16384, the panel's guard is stricter by design.
SIZE_SIDE_MAX = 9999


# ──────────────────────────── state files ────────────────────────────


@contextmanager
def gen_lock() -> Iterator[None]:
    """Serialize the settings/jobs writers (endpoints + the engine task).
    Advisory flock — a crashed writer can't wedge it."""
    LOCK_PATH.parent.mkdir(parents=True, exist_ok=True)
    fh = LOCK_PATH.open("a+")
    try:
        fcntl.flock(fh, fcntl.LOCK_EX)
        yield
    finally:
        fcntl.flock(fh, fcntl.LOCK_UN)
        fh.close()


def _atomic_write(path: Path, text: str, mode: int) -> None:
    """Atomic 0600 write (tmp + rename). Call inside gen_lock()."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(text)
    os.chmod(tmp, mode)
    os.replace(tmp, path)


def _empty_settings() -> dict[str, Any]:
    return {
        "purposes": {},
        # Enhance target: where prompt enhancement runs (defaults to the
        # shipped writer instance; repointable in Gen settings).
        "enhance": {"enabled": True, "prompts": {}, "instance": "gpu-writer", "model": "Writer"},
        # Auto-tagging: `enabled` is only the CREATE-TIME default (a job can ask
        # for it or refuse it), never a gate on the runner — and it ships OFF,
        # so an upgrade never starts spending the target's card on its own.
        "autotag": {"enabled": False, "instance": "gpu-writer", "model": "Uncensored"},
        # The composer's negative field, per model (absent = the kind's
        # default: image offered, video not — radiance takes a negative only
        # when the model guides).
        "negative": {},
        "gc_days": 14,
    }


def coerce_prompt(mv: Any) -> Optional[dict[str, Any]]:
    """A stored prompt entry → {"text", "json"}, or None when unreadable.
    A bare string is the pre-split shape."""
    if isinstance(mv, str):
        return {"text": mv, "json": False}
    if isinstance(mv, dict) and isinstance(mv.get("text"), str):
        return {"text": mv["text"], "json": mv.get("json") is True}
    return None


def parse_prompt_entry(mv: Any, where: str) -> tuple[Optional[dict[str, Any]], str]:
    """A prompt entry → (clean entry, error)."""
    if isinstance(mv, dict) and not isinstance(mv.get("text"), str):
        return None, f"{where}.text: must be a string"
    if isinstance(mv, dict) and not isinstance(mv.get("json", False), bool):
        return None, f"{where}.json: must be true or false"
    p = coerce_prompt(mv)
    if p is None:
        return None, f"{where}: must be a non-blank string or a {{text, json}} object"
    if not p["text"].strip():
        return None, f"{where}: must be a non-blank string (clear the field to unset)"
    return p, ""


def load_settings() -> dict[str, Any]:
    """Settings, tolerating a missing/corrupt file (→ defaults). Shape is
    coerced, never trusted."""
    try:
        data = json.loads(SETTINGS_PATH.read_text())
    except (OSError, json.JSONDecodeError):
        return _empty_settings()
    out = _empty_settings()
    if not isinstance(data, dict):
        return out
    purp = data.get("purposes")
    if isinstance(purp, dict):
        for k, v in purp.items():
            if isinstance(k, str) and isinstance(v, str) and v:
                out["purposes"][k] = v
    enh = data.get("enhance")
    if isinstance(enh, dict):
        if isinstance(enh.get("enabled"), bool):
            out["enhance"]["enabled"] = enh["enabled"]
        prompts = enh.get("prompts")
        if isinstance(prompts, dict):
            for k, v in prompts.items():
                if not isinstance(k, str) or not isinstance(v, dict):
                    continue
                # a hand-edited file's bad variant name or mode key is dropped,
                # not carried (carried, it would read "configured" while no job
                # could ever match it — the PUT path rejects both)
                variants: dict[str, dict[str, dict[str, Any]]] = {}
                for vn, vm in v.items():
                    if not isinstance(vn, str) or not VARIANT_RE.match(vn) or not isinstance(vm, dict):
                        continue
                    modes = {}
                    for mk, mv in vm.items():
                        if mk not in PROMPT_MODES:
                            continue
                        p = coerce_prompt(mv)
                        if p is not None:
                            modes[mk] = p
                    if modes:
                        variants[vn] = modes
                if variants:
                    out["enhance"]["prompts"][k] = variants
        if isinstance(enh.get("instance"), str) and enh["instance"]:
            out["enhance"]["instance"] = enh["instance"]
        if isinstance(enh.get("model"), str) and enh["model"]:
            out["enhance"]["model"] = enh["model"]
    at = data.get("autotag")
    if isinstance(at, dict):
        if isinstance(at.get("enabled"), bool):
            out["autotag"]["enabled"] = at["enabled"]
        if isinstance(at.get("instance"), str) and at["instance"]:
            out["autotag"]["instance"] = at["instance"]
        if isinstance(at.get("model"), str) and at["model"]:
            out["autotag"]["model"] = at["model"]
    neg = data.get("negative")
    if isinstance(neg, dict):
        for k, v in neg.items():
            if isinstance(k, str) and isinstance(v, bool):
                out["negative"][k] = v
    if isinstance(data.get("gc_days"), int) and not isinstance(data.get("gc_days"), bool):
        out["gc_days"] = max(1, min(365, data["gc_days"]))
    return out


def save_settings(s: dict[str, Any]) -> None:
    _atomic_write(SETTINGS_PATH, json.dumps(s, indent=2) + "\n", 0o600)


# ─────────────────── discovered capabilities (radiance's answer) ───────────────────


def _empty_caps() -> dict[str, Any]:
    return {"models": {}}


def load_caps() -> dict[str, Any]:
    """Per-model capabilities {name: {edits, path, at}}; shape-coerced like
    the other state files (a corrupt file is no capabilities, never a
    crash)."""
    try:
        data = json.loads(CAPS_PATH.read_text())
    except (OSError, json.JSONDecodeError):
        return _empty_caps()
    out = _empty_caps()
    if not isinstance(data, dict) or not isinstance(data.get("models"), dict):
        return out
    for name, row in data["models"].items():
        if not isinstance(name, str) or not isinstance(row, dict):
            continue
        if not isinstance(row.get("edits"), bool):
            continue
        out["models"][name] = {
            "edits": row["edits"],
            "path": row.get("path") if isinstance(row.get("path"), str) else "",
            "at": row["at"] if isinstance(row.get("at"), (int, float)) else 0.0,
        }
    return out


def caps_of(caps: dict[str, Any], name: str, path: str) -> Optional[bool]:
    """Does ``name`` read pictures (radiance's ``capabilities.image_edit``)?
    None = never probed, or the cached answer belongs to a different container
    path — both read as unknown, never "cannot". A file swap under the same
    path is re-asked by age, not here."""
    row = caps["models"].get(name)
    if not row or (row["path"] and row["path"] != path):
        return None
    return row["edits"]


def caps_refresh(name: str, path: str, edits: bool) -> bool:
    """Record one probed answer. Call OUTSIDE gen_lock(); returns True when it
    WROTE. A fresh confirm writes nothing (no per-pass writes on a steady
    fleet); a stale or changed answer re-stamps the age clock."""
    with gen_lock():
        caps = load_caps()
        row = caps["models"].get(name)
        if (
            row
            and row["edits"] == edits
            and row["path"] == path
            and time.time() - float(row["at"]) <= GEN_CAPS_REFRESH_S
        ):
            return False  # same answer on the same file, still fresh: nothing to record
        caps["models"][name] = {"edits": edits, "path": path, "at": time.time()}
        _atomic_write(CAPS_PATH, json.dumps(caps, indent=2) + "\n", 0o600)
        return True


def _empty_jobs() -> dict[str, Any]:
    return {"seq": 0, "jobs": {}, "order": []}


def _scrub_non_finite(value: Any) -> Any:
    """Bare NaN/Infinity in a record (a store written before save_jobs'
    allow_nan=False door, or hand-edited) 500s the allow_nan=False poll
    serializer — replace it with None on load, anywhere in the record
    (progress, params, …)."""
    if isinstance(value, dict):
        return {k: _scrub_non_finite(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_scrub_non_finite(v) for v in value]
    if isinstance(value, float) and not math.isfinite(value):
        return None
    return value


def load_jobs() -> dict[str, Any]:
    """The job store, tolerating a missing/corrupt file (→ empty)."""
    try:
        data = json.loads(JOBS_PATH.read_text())
    except (OSError, json.JSONDecodeError):
        return _empty_jobs()
    out = _empty_jobs()
    if not isinstance(data, dict):
        return out
    if isinstance(data.get("seq"), int) and not isinstance(data.get("seq"), bool):
        out["seq"] = max(0, data["seq"])
    jobs = data.get("jobs")
    if isinstance(jobs, dict):
        for jid, job in jobs.items():
            if isinstance(jid, str) and isinstance(job, dict) and isinstance(job.get("state"), str):
                job = _scrub_non_finite(job)
                # a bool/string progress is junk the UI bar can't render —
                # coerce it out of the poisoned store, only where present
                # (load doesn't rewrite a record's shape)
                p = job.get("progress")
                if p is not None and not (isinstance(p, (int, float)) and not isinstance(p, bool)):
                    job["progress"] = None
                out["jobs"][jid] = job
    order = data.get("order")
    if isinstance(order, list):
        out["order"] = [j for j in order if isinstance(j, str) and j in out["jobs"]]
        # re-order against the jobs that survived coercion: keep file order,
        # append any job missing from it (corrupt half-write), oldest first
        seen = set(out["order"])
        out["order"] += [j for j in out["jobs"] if j not in seen]
    else:
        out["order"] = list(out["jobs"])
    return out


def save_jobs(state: dict[str, Any]) -> None:
    # allow_nan=False: a non-finite float must fail the write loudly, not ride
    # into the store bare and 500 every allow_nan=False poll until the record
    # is deleted (the load heal covers stores poisoned before this door)
    _atomic_write(JOBS_PATH, json.dumps(state, indent=2, allow_nan=False) + "\n", 0o600)


def _next_id(state: dict[str, Any]) -> str:
    state["seq"] = int(state.get("seq", 0)) + 1
    return f"job-{state['seq']:06d}"


# The create_job record's keys, classified for the card projections
# (main._gen_card): the ADMIN card (the gallery page's wire unit — the modal
# takes the full record by id) keeps JOB_CARD_FIELDS, the rest stays off it in
# JOB_CARD_HIDDEN; the MACHINE card (/machine/gen/jobs rows) is JOB_CARD_FIELDS
# plus MACHINE_CARD_ADD minus MACHINE_CARD_DROP (empty today — the machine's
# boundary is the namespace: job_visible, its own jobs only, their full records
# one GET away). Every record key is named in the card fields or a hidden
# tuple, and the census in tests/test_gen_jobs.py pins exact coverage: an
# unclassified new field fails make test instead of riding every card (a drop
# list's failure) or vanishing from one (an allowlist's).
#
# PROGRESS is hidden for the wire, not the UI: the page's body IS its etag
# (main._gen_conditional) and a percentage ticks WITHIN one state, so on the
# card it would re-send the whole page every tick of a long render — the
# gallery's bar reads the overview's `active` instead (Gen.tsx). The machine
# row keeps it (MACHINE_CARD_ADD): that door rarely polls.
#
# AUTOTAG rides the card the other way round: the modal reads a pass's
# provenance and failure off the page instead of fetching the record again, and
# a pass flips it a handful of times per job (pending → running → done), so the
# tradeoff is one re-sent page per record tagged.
JOB_CARD_FIELDS = (
    "id", "model", "kind", "prompt", "negative_prompt", "enhance", "enhance_variant",
    "user", "state", "slot", "error", "artifact", "edit", "cond", "autotag", "sweep",
    "created_at", "started_at", "finished_at", "saved", "tags",
)
JOB_CARD_HIDDEN = ("params", "radiance_video_id", "enhanced_prompt", "enhanced_negative", "progress")
MACHINE_CARD_ADD = ("progress",)
MACHINE_CARD_DROP = ()


def create_job(
    model: str,
    kind: str,
    prompt: str,
    enhance: bool,
    params: dict[str, Any],
    user: Optional[str],
    enhance_variant: Optional[str] = None,
    negative: Optional[str] = None,
    saved: bool = False,
    tags: Optional[list[str]] = None,
    autotag: bool = False,
    sweep: Optional[dict[str, Any]] = None,
) -> dict[str, Any]:
    """Append a queued job; returns it. Call inside gen_lock(). ``kind`` is
    the artifact class ("image" for an edit too); ``enhance_variant`` the
    named prompt set the enhance phase rewrites with (None = "default"); the
    edit and cond blocks are set by the create path in the same critical
    section (their files are named after the job). ``saved`` marks it for the
    gallery (the trim below spares it) and ``tags`` the filter vocabulary —
    both normalized by the caller's door (coerce_tags). ``autotag`` stamps the
    post-pass as pending HERE, where the job is born: turning the settings'
    toggle off later neither erases these nor retroactively marks old ones."""
    state = load_jobs()
    job: dict[str, Any] = {
        "id": _next_id(state),
        "model": model,
        "kind": kind,
        "prompt": prompt,
        "negative_prompt": (negative or "").strip() or None,
        "enhance": enhance,
        "enhance_variant": enhance_variant,
        "params": params,
        "user": user,
        "state": QUEUED,
        "slot": None,
        "enhanced_prompt": None,
        "enhanced_negative": None,
        "progress": None,
        "error": None,
        "artifact": None,
        "edit": None,
        "cond": None,
        "radiance_video_id": None,
        "created_at": time.time(),
        "started_at": None,
        "finished_at": None,
        # curation, not run state: the gallery's pin + its filter vocabulary
        "saved": bool(saved),
        "tags": list(tags or []),
        # and the auto-tag pass this job asked for (None = never marked, so a
        # record predating the feature is not backfilled)
        "autotag": _new_autotag() if autotag else None,
        # the fan-out this job is one row of (None = queued on its own)
        "sweep": sweep,
    }
    state["jobs"][job["id"]] = job
    state["order"].append(job["id"])
    # trim the history (newest MAX_JOBS_KEPT survive; in-flight and SAVED jobs
    # never are — a trimmed record orphans its files and the age GC takes them,
    # so a saved job would delete itself)
    if len(state["order"]) > MAX_JOBS_KEPT:
        drop = [
            j
            for j in state["order"][: -MAX_JOBS_KEPT]
            if state["jobs"][j]["state"] in TERMINAL_STATES and not state["jobs"][j].get("saved")
        ]
        for j in drop:
            del state["jobs"][j]
        state["order"] = [j for j in state["order"] if j in state["jobs"]]
    save_jobs(state)
    return job


def new_sweep_id() -> str:
    """One id per fan-out, stamped on every job it creates: what the gallery
    groups by and the `sweep:` qualifier matches."""
    return uuid.uuid4().hex[:8]


def sweep_block(sweep_id: str, models: list[str], shots: int, idx: int) -> dict[str, Any]:
    """A record's sweep block. ``n`` is the PLAN's job count (models × shots),
    not the number that got created — a model the door refused leaves a gap the
    gallery shows rather than a sweep that looks complete."""
    return {"id": sweep_id, "models": list(models), "shots": shots, "idx": idx, "n": len(models) * shots}


def sweep_of(job: dict[str, Any]) -> str:
    """The record's sweep id ("" = queued on its own) — the `sweep:`
    qualifier's field. One home for it: the query's leaf, and nothing else
    reads the block to answer a filter."""
    return str((job.get("sweep") or {}).get("id") or "")


def update_job(jid: str, mutate: Callable[[dict[str, Any]], None]) -> Optional[dict[str, Any]]:
    """Load, apply ``mutate(job)``, save — one critical section. Returns the
    job (or None). Call OUTSIDE gen_lock() (it takes it)."""
    with gen_lock():
        state = load_jobs()
        job = state["jobs"].get(jid)
        if job is None:
            return None
        mutate(job)
        save_jobs(state)
        return dict(job)


def remove_job(jid: str) -> bool:
    """Drop a job (and its slot claim, if any). Call OUTSIDE gen_lock()."""
    with gen_lock():
        state = load_jobs()
        if not remove_job_locked(state, jid):
            return False
        save_jobs(state)
        return True


def remove_job_locked(state: dict[str, Any], jid: str) -> bool:
    """Drop a job from an already-loaded store (caller holds the lock and
    saves) — the create path rolls a job back when its pictures fail to land,
    in the same critical section (no nested lock)."""
    if jid not in state["jobs"]:
        return False
    del state["jobs"][jid]
    state["order"] = [j for j in state["order"] if j != jid]
    return True


def get_job(jid: str) -> Optional[dict[str, Any]]:
    return load_jobs()["jobs"].get(jid)


def job_visible(job: dict[str, Any], who: Optional[str]) -> bool:
    """The machine namespace: the machine door (``who == "machine"``)
    sees only jobs IT created (``user == "machine"``); the admin door sees
    everything (the operator sees the agent's jobs too — cancel/archive them
    there). ``who`` None = the dev admin door = everything. Cross-namespace
    reads answer 404, never 403 — job ids are guessable sequence numbers, so
    a not-yours answer must not confirm existence. One home for the rule: the
    machine routes filter on it, the UI can't drift from it."""
    if who != "machine":
        return True
    return job.get("user") == "machine"


def norm_tag(value: str) -> str:
    """A typed tag name → the stored form: trimmed, lowercased, whitespace runs
    and underscores folded to hyphens ("Golden Hour" → ``golden-hour``). One
    rule for every door that takes a name — the composer's chips, the modal's
    input, the bar's picker and a ``?tags=`` filter all land on one key."""
    return re.sub(r"[\s_]+", "-", value.strip().lower())


def coerce_tags(values: Any) -> tuple[list[str], str]:
    """(clean tags, error) for a create/tag request's list: normalized, in
    order, de-duplicated. A tag is TYPED, not discovered, so a bad name is the
    caller's 400 rather than a tag quietly dropped; an empty entry (the
    trailing comma of a chip list) is nothing to add."""
    if not isinstance(values, list):
        return [], "tags: want a list of names"
    out: list[str] = []
    for v in values:
        if not isinstance(v, str):
            return [], "tags: every entry must be a string"
        t = norm_tag(v)
        if not t:
            continue
        if not TAG_RE.match(t):
            return [], f"tags: {v!r} is not a tag name (letters, digits and hyphens, ≤32)"
        if t not in out:
            out.append(t)
    return out, ""


def apply_tag_delta(tags: list[str], add: list[str], remove: list[str]) -> list[str]:
    """The tag list after adding/removing. Removing a tag the job does not
    carry is a NO-OP, not a failure: the ✕ on a stale chip (another tab just
    tagged it) must not 400."""
    drop = set(remove)
    out = [t for t in tags if t not in drop]
    for t in add:
        if t not in out:
            out.append(t)
    return out


def tag_list(job: dict[str, Any]) -> list[str]:
    """A record's tags, coerced and never trusted (a hand-edited store can
    carry anything): the entries that are valid names, in order, de-duplicated.
    One reader for the filter, the counts and the vocabulary, so the tabs and
    the chips cannot disagree about what a job carries."""
    raw = job.get("tags")
    if not isinstance(raw, list):
        return []
    out: list[str] = []
    for t in raw:
        if isinstance(t, str) and TAG_RE.match(t) and t not in out:
            out.append(t)
    return out


class _QuerySyntax(ValueError):
    """A malformed expression — the parser raises it and ``parse_query`` turns
    it into the caller's 400 (the message names the position, because a query
    typed by hand is the only way to hit these)."""


def _tokenize(q: str) -> list[tuple[str, str, int]]:
    """(kind, text, position) tokens. A `-` opens a term (NOT) whenever a term
    can start there, which is what keeps `NoctQ-V4` and `golden-hour` one word:
    a hyphen inside a word is part of it, a hyphen in front of one is an
    operator."""
    out: list[tuple[str, str, int]] = []
    i, n = 0, len(q)
    while i < n:
        c = q[i]
        if c.isspace() or c == ",":  # a comma separates terms, like whitespace
            i += 1
        elif c in "()|&":
            out.append((c, c, i))
            i += 1
        elif c == '"':
            end = q.find('"', i + 1)
            if end < 0:
                raise _QuerySyntax(f'unterminated phrase (the " at {i} is never closed)')
            text = " ".join(q[i + 1 : end].split())
            if not text:
                raise _QuerySyntax(f"an empty phrase at {i} — put the words between the quotes")
            out.append(("phrase", text, i))
            i = end + 1
        elif c == "-":
            out.append(("-", "-", i))
            i += 1
        else:
            start = i
            while i < n and not q[i].isspace() and q[i] not in '()|&",':
                i += 1
            out.append(("word", q[start:i], start))
    return out


def _qualifier(word: str, pos: int) -> tuple[str, str]:
    """A word's (qualifier, value). NO qualifier means a tag — the default — and
    a word that LOOKS qualified but isn't names what it could have been: `4:3`
    is a ratio in a prompt, so the fix it is told about is quotes."""
    if ":" not in word:
        return "tag", word
    qual, _, value = word.partition(":")
    qual = qual.lower()
    if qual not in QUERY_QUALIFIERS:
        raise _QuerySyntax(
            f"unknown qualifier {qual + ':'!r} at {pos} (one of {', '.join(QUERY_QUALIFIERS)}) — "
            "a bare word is a tag, so quote this one to search the text instead"
        )
    return qual, value


def _leaf(qual: str, value: str, pos: int, phrase: bool = False) -> tuple:
    """The term itself. A tag is the vocabulary's own name (normalized); a
    qualified term is a substring of its field — quotes around the value only
    collapse its whitespace runs, they never turn the term into text (an
    UNQUALIFIED phrase is the text leaf, and it never reaches here)."""
    if qual == "tag":
        name = norm_tag(value)
        if not name:
            raise _QuerySyntax(f"a term at {pos} has nothing in it")
        return ("tag", name)
    if not value.strip():
        raise _QuerySyntax(f"a term at {pos} has nothing in it")
    if phrase:
        value = " ".join(value.split())
    return ("field", qual, value.strip().lower())


def _parse_atom(toks: list[tuple[str, str, int]], i: int) -> tuple[tuple, int]:
    if i >= len(toks):
        raise _QuerySyntax("the expression ends with an operator — it is missing a term")
    kind, val, pos = toks[i]
    if kind == "(":
        node, j = _parse_or(toks, i + 1)
        if j >= len(toks) or toks[j][0] != ")":
            raise _QuerySyntax(f'unbalanced "(" (the group opened at {pos} is never closed)')
        return node, j + 1
    if kind in ("|", "&", "-"):
        raise _QuerySyntax(f'"{val}" at {pos} has no term after it')
    if kind == ")":
        # _parse_and stops at one, so this is only reachable inside a group or
        # after a `-` — a stray close, never a term
        raise _QuerySyntax(f'unexpected ")" at {pos} — a term was due')
    if kind == "phrase":
        # quotes are the text signifier: a phrase is text, never a tag name (a
        # tag is a slug and cannot hold a space) — and a colon inside one is a
        # colon, not a qualifier
        return ("text", " ".join(val.split()).lower()), i + 1
    if kind == "word" and val.endswith(":"):  # `model:` — the value is the next token
        qual = val[:-1].lower()
        if qual not in QUERY_QUALIFIERS:
            raise _QuerySyntax(f"unknown qualifier {qual + ':'!r} at {pos}")
        if i + 1 >= len(toks) or toks[i + 1][0] not in ("word", "phrase"):
            raise _QuerySyntax(f"{qual}: at {pos} has no value after it")
        nk, nv, npos = toks[i + 1]
        return _leaf(qual, nv, npos, phrase=nk == "phrase"), i + 2
    qual, value = _qualifier(val, pos)
    return _leaf(qual, value, pos), i + 1


def _parse_unary(toks: list[tuple[str, str, int]], i: int) -> tuple[tuple, int]:
    if i < len(toks) and toks[i][0] == "-":
        node, j = _parse_unary(toks, i + 1)
        return ("not", node), j
    return _parse_atom(toks, i)


def _parse_and(toks: list[tuple[str, str, int]], i: int) -> tuple[tuple, int]:
    parts: list[tuple] = []
    dangling = False  # a spelled-out AND must have a term after it, wherever the run sits
    while i < len(toks) and toks[i][0] not in ("|", ")"):
        if toks[i][0] == "&":  # spelled-out AND: implicit is the same thing
            i += 1
            dangling = True
            continue
        # `||` is one OR, not an OR with a term missing — the same tolerance a
        # run of `&` already gets, and the habit C people bring with them
        node, i = _parse_unary(toks, i)
        parts.append(node)
        dangling = False
    if dangling:
        raise _QuerySyntax('an "&" with no term after it')
    if not parts:
        raise _QuerySyntax("an operator with no term after it")
    return (parts[0] if len(parts) == 1 else ("and", parts)), i


def _parse_or(toks: list[tuple[str, str, int]], i: int) -> tuple[tuple, int]:
    node, i = _parse_and(toks, i)
    parts = [node]
    while i < len(toks) and toks[i][0] == "|":
        while i < len(toks) and toks[i][0] == "|":  # `||` — one OR
            i += 1
        node, i = _parse_and(toks, i)
        parts.append(node)
    return (parts[0] if len(parts) == 1 else ("or", parts)), i


def parse_query(raw: Optional[str]) -> tuple[Optional[tuple], str]:
    """(expression, error) for a search box's value — ``None`` is "no filter"
    (empty), and the error is the caller's 400. The expression is a nested tuple
    (``("and", [...])`` / ``("or", [...])`` / ``("not", node)`` over the leaves
    ``("text", s)`` / ``("tag", s)`` / ``("field", name, s)``) that
    ``query_matches`` reads — small enough to build and to test, and it carries
    no state a request could hold."""
    q = (raw or "").strip()
    if not q:
        return None, ""
    if len(q) > QUERY_MAX_LEN:
        return None, f"q: at most {QUERY_MAX_LEN} characters"
    try:
        toks = _tokenize(q)
        node, i = _parse_or(toks, 0)
        if i < len(toks):  # only ever a ")": _parse_and stops at one, and _parse_or eats the rest
            raise _QuerySyntax(f'unbalanced ")" at {toks[i][2]} — nothing opened it')
        terms = sum(1 for n in _walk(node))
        if terms > QUERY_TERMS_MAX:
            return None, f"q: at most {QUERY_TERMS_MAX} terms (this one has {terms})"
    except _QuerySyntax as e:
        return None, f"q: {e}"
    return node, ""


def _walk(node: tuple):
    """Every leaf under an expression (the term count)."""
    if node[0] in ("and", "or"):
        for child in node[1]:
            yield from _walk(child)
    elif node[0] == "not":
        yield from _walk(node[1])
    else:
        yield node


def search_text(job: dict[str, Any]) -> str:
    """A record's searchable text — what an unqualified term matches against.
    One home for it: the query's terms, and nothing else invents a haystack."""
    return (
        f"{job.get('id')} {job.get('model')} {job.get('prompt')} {job.get('negative_prompt') or ''} "
        f"{' '.join(tag_list(job))} {job.get('enhanced_prompt') or ''} {job.get('enhanced_negative') or ''}"
    ).lower()


def query_matches(job: dict[str, Any], node: Optional[tuple]) -> bool:
    """Whether a record answers an expression (``None`` = no filter, matches).
    A `text` term is a substring of ``search_text``; a `tag` term is a name in
    the record's vocabulary; a qualified term is a substring of its own field."""
    if node is None:
        return True
    kind = node[0]
    if kind == "and":
        return all(query_matches(job, c) for c in node[1])
    if kind == "or":
        return any(query_matches(job, c) for c in node[1])
    if kind == "not":
        return not query_matches(job, node[1])
    if kind == "text":
        return node[1] in search_text(job)
    if kind == "tag":
        return node[1] in tag_list(job)
    if node[1] == "sweep":  # the id inside the block, not the block's repr
        return node[2] in sweep_of(job)
    field = {"model": "model", "state": "state", "user": "user"}.get(node[1])
    return field is not None and node[2] in str(job.get(field) or "").lower()


def has_work(jobs: dict[str, Any]) -> bool:
    """Any job needing the engine's attention — a QUEUED one (claimable) or an
    in-flight one: after a restart its task may need the tick's re-attach
    pass, and with the task dead its seat needs the orphan sweep. The engine
    loop's idle fast-path: False means a tick would do nothing, so the caller
    skips the fleet world build (two panel-do spawns) and pays only the local
    state-file read."""
    return any(j.get("state") in IN_FLIGHT_STATES or j.get("state") == QUEUED for j in jobs.values())


# ─────────────────────── slot discovery (configs) ───────────────────────


def parse_slot_config(text: str) -> dict[str, dict[str, Any]]:
    """The ``models:`` section of a radiance config → name → {path, kind, tp,
    mlen, max_px}.

    Strict line-based (the repo owns this format and doctor checks it — no
    YAML dependency in the host service); unknown shapes are skipped, not
    fatal: a config the engine can't read simply exposes no models.

    ``mlen`` is the entry's ``max-model-len``: the row budget of one pass
    (None = the model's own length). ``max_px`` is the entry's
    ``image-gen-max-pixels``: the model's own largest image in pixels (None =
    not declared — the fit then stands down and radiance's submit 400 is the
    mark; radiance's key is an OVERRIDE of the model's own default, so an
    entry without it is not an entry with a known cap).
    """
    out: dict[str, dict[str, Any]] = {}
    in_models = False
    current: Optional[str] = None
    for raw in text.splitlines():
        line = raw.rstrip()
        if not line.strip():
            continue
        code = line.split("#", 1)[0].rstrip()  # comments end the code part
        if not code:
            continue
        indent = len(code) - len(code.lstrip())
        if indent == 0:
            in_models = code == "models:"
            current = None
            continue
        if not in_models:
            continue
        if indent == 2 and code.endswith(":"):
            current = code.strip()[:-1]
            out[current] = {"path": None, "kind": None, "tp": None, "mlen": None, "max_px": None}
            continue
        if indent >= 4 and current and ":" in code:
            key, _, val = code.strip().partition(":")
            key, val = key.strip(), val.strip()
            if key == "model" and val.startswith("/"):
                out[current]["path"] = val
            elif key == "tp" and val.isdigit():
                out[current]["tp"] = int(val)
            elif key == "max-model-len" and val.isdigit():
                out[current]["mlen"] = int(val)
            elif key == "image-gen-max-pixels" and val.isdigit():
                out[current]["max_px"] = int(val)
    # kind from the /models layout (the 2nd path component)
    for m in out.values():
        p = m["path"]
        if p:
            parts = Path(p).parts  # ('/', 'models', 'image', 'x.rad')
            if len(parts) >= 3 and parts[1] == "models" and parts[2] in KIND_DIRS:
                m["kind"] = parts[2]
    return {n: m for n, m in out.items() if m["path"]}


def slot_models(defn: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """A service's models from its radiance config ({} when absent/unreadable).
    The config is the file the block mounts — reported by panel-do's
    gpu-fleet; a def that names none falls back to the service-name file."""
    cfg = defn.get("config")
    if not isinstance(cfg, str) or not cfg:
        cfg = f"{defn['name']}.yaml"
    try:
        return parse_slot_config((CONFIG_DIR / cfg).read_text())
    except OSError:
        return {}


def build_instances(
    defs: list[dict[str, Any]],
    live: list[dict[str, Any]],
    ledger: dict[str, Any],
    ips: dict[str, str],
) -> dict[str, dict[str, Any]]:
    """The Gen section's view of the whole fleet: every gpu-* instance with
    its models (name → kind, from the config), its llm entries (the enhance-
    target candidates) and its card state. The gen SLOTS are the subset
    hosting an image/video model (build_slots). Reads the on-disk configs
    (the running truth is the deployed /opt/panel copy — panel reads 0644
    fine)."""
    import gpu_pool  # local: keep the module importable without the fleet helpers

    out: dict[str, dict[str, Any]] = {}
    for d in defs:
        name = d.get("name")
        if not isinstance(name, str) or not name.startswith("gpu-"):
            continue
        models = slot_models(d)
        running = any(
            r.get("service") == name and r.get("state") in gpu_pool.HOLDING_STATES for r in live
        )
        container = next(
            (
                (r.get("container") or "")
                for r in live
                if r.get("service") == name and r.get("state") in gpu_pool.HOLDING_STATES
            ),
            None,
        )
        out[name] = {
            "name": name,
            "display": d.get("display") or name,
            "cards": int(d.get("cards") or 1),
            "assigned": sorted(ledger.get("allocations", {}).get(name) or []) or None,
            "holding": sorted(gpu_pool.holding_of(live, name)) or None,
            "running": running,
            "container": container,
            "ip": (ips.get(container, "") if container else ""),
            "models": {n: m["kind"] for n, m in models.items()},
            "mlens": {n: int(m["mlen"] or 0) for n, m in models.items()},  # 0 = no bound set
            "max_px": {n: int(m["max_px"] or 0) for n, m in models.items()},  # 0 = not declared
            "paths": {n: (m["path"] or "") for n, m in models.items()},  # the capability cache's identity
            "llms": [n for n, m in models.items() if m["kind"] == "llm"],
        }
    return out


def build_slots(instances: dict[str, dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """The gen slots: the instances hosting at least one image or video model
    (that IS the slot — an LLM-only instance, like the writer, is not one)."""
    slots: dict[str, dict[str, Any]] = {}
    for name, row in instances.items():
        if not any(k in ("image", "video") for k in row["models"].values()):
            continue
        slots[name] = {
            "name": name,
            "display": row["display"],
            "cards": row["cards"],
            "assigned": row["assigned"],
            "holding": row["holding"],
            "running": row["running"],
            "container": row["container"],
            "ip": row["ip"],
            "models": dict(row["models"]),
            "mlens": dict(row["mlens"]),
            "max_px": dict(row["max_px"]),
            "paths": dict(row["paths"]),
        }
    return slots


# ───────────────────────── model resolution ─────────────────────────


def _article(word: str) -> str:
    return "an" if word[:1].lower() in "aeiou" else "a"


def known_models(slots: dict[str, dict[str, Any]], caps: Optional[dict[str, Any]] = None) -> dict[str, dict[str, Any]]:
    """model name → {kind, slots, edits, mlen, mlen_min, max_px} across the
    gen slots (the UI's model list and the settings validation's address
    space).

    ``edits`` is radiance's answer from the capability cache (None = never
    probed = unverified, never "cannot"); ``mlen``/``mlen_min`` are the
    longest/shortest BOUNDED pass any slot gives the model (0 = no slot
    bounds it) — the line the tab prices frames against and job_candidates
    routes on. ``max_px`` is the model's own largest image in pixels — the
    slot configs' ``image-gen-max-pixels``, and only the MIN of the entries
    that ALL declare it (an entry without the key still runs the model's own
    default, which the panel does not know: the fit would clamp against a
    number that entry may not take): 0 = not fully declared, the fit stands
    down and radiance's submit 400 is the mark.
    """
    caps = caps if caps is not None else load_caps()
    out: dict[str, dict[str, Any]] = {}
    for slot in slots.values():
        for name, kind in slot["models"].items():
            if kind not in ("image", "video"):
                continue
            path = (slot.get("paths") or {}).get(name) or ""
            bound = int((slot.get("mlens") or {}).get(name) or 0)
            e = out.setdefault(
                name,
                {
                    "kind": kind,
                    "slots": [],
                    "edits": None,
                    "mlen": 0,
                    "mlen_min": 0,
                    "max_px": 0,
                    "_edits": [],
                    "_bounds": [],
                    "_px": [],
                },
            )
            if slot["name"] not in e["slots"]:
                e["slots"].append(slot["name"])
            e["mlen"] = max(e["mlen"], bound)
            e["_bounds"].append(bound)
            e["_px"].append(int((slot.get("max_px") or {}).get(name) or 0))
            e["_edits"].append(caps_of(caps, name, path))
    for e in out.values():
        bounded = [b for b in e.pop("_bounds") if b > 0]
        e["mlen_min"] = min(bounded) if bounded else 0
        px = e.pop("_px")
        e["max_px"] = min(px) if px and all(v > 0 for v in px) else 0
        seen = [v for v in e.pop("_edits") if v is not None]
        # True on any slot beats False on another
        e["edits"] = True if True in seen else (False if seen else None)
        e["slots"].sort()
    return out


def resolve_model(
    model: str, settings: dict[str, Any], slots: dict[str, dict[str, Any]]
) -> tuple[str, str, Optional[str]]:
    """A job's ``model`` field → (model name, kind, purpose key or None). A
    purpose key (image/video/edit) is translated through the settings; anything
    else must be an exact model name. ``kind`` is the artifact class (an
    edit's is still "image"); the third value says the request was asked for
    the picture-reading path. Raises ValueError (user-ready)."""
    model = (model or "").strip()
    known = known_models(slots)
    if model in RESERVED_MODEL_NAMES:
        target = (settings.get("purposes") or {}).get(model)
        if not target:
            raise ValueError(f"purpose {model!r} is not configured (Gen settings)")
        if target not in known:
            raise ValueError(f"purpose {model!r} points at unknown model {target!r}")
        return target, known[target]["kind"], model
    if not model:
        raise ValueError("model is required (a purpose key like 'image' or an exact model name)")
    if model not in known:
        avail = ", ".join(sorted(known)) or "(none — no gen slot is up in compose)"
        raise ValueError(f"unknown model {model!r} (known: {avail})")
    return model, known[model]["kind"], None


def prompt_mode(kind: str, editing: bool, vmode: str = "t2v") -> str:
    """The enhance prompt's MODE a job runs under: an image job reading
    pictures is an `edit`; a video job is its conditioning mode (t2v spelled
    `video`)."""
    if kind == "video":
        return "video" if vmode == "t2v" else vmode
    return "edit" if editing else kind


def job_mode(job: dict[str, Any]) -> str:
    """The prompt mode a job renders under, read off its record: the edit block
    is `edit`, the cond block the conditioning mode, else the kind."""
    if job.get("edit"):
        return "edit"
    return prompt_mode(job.get("kind") or "image", False, (job.get("cond") or {}).get("mode") or "t2v")


def enhance_prompt(
    settings: dict[str, Any], model: str, variant: Optional[str], mode: str
) -> tuple[str, bool]:
    """(instruction, json) for (model, variant, mode) — ("", False) when
    unset. Strict: the job's own variant (None = "default") and mode count; a
    miss is the caller's "no prompt configured" mark, never a silent swap to
    another set. Blank text reads as unset (a hand-edited file's whitespace is
    no prompt).

    `json` only says the reply is the {"positive","negative"} object to split
    (parse_enhance_reply) — the text itself asks for it."""
    v = variant or DEFAULT_VARIANT
    m = ((settings.get("enhance") or {}).get("prompts") or {}).get(model) or {}
    entry = m.get(v)
    p = coerce_prompt(entry.get(mode) if isinstance(entry, dict) else None)
    if not p:
        return "", False
    return p["text"].strip(), p["json"]


def enhance_instruction(
    settings: dict[str, Any], model: str, variant: Optional[str], mode: str
) -> str:
    return enhance_prompt(settings, model, variant, mode)[0]


# a chat model told "JSON only" still wraps the reply in a ``` fence
_REPLY_FENCE_RE = re.compile(r"^\s*```[^\n]*\n?(.*?)\n?\s*```\s*$", re.S)


def parse_enhance_reply(text: str) -> tuple[str, Optional[str]]:
    """A JSON-mode reply → (positive, negative or None); a missing/blank
    negative is None — the job's typed one then stands. A bad reply raises
    ValueError (user-ready — it lands in the job's error) instead of rendering
    as prose; tolerates a ``` fence, prose around the object, extra keys, a
    list negative (joined ", ")."""
    t = (text or "").strip()
    fenced = _REPLY_FENCE_RE.match(t)
    if fenced:
        t = fenced.group(1).strip()
    start, end = t.find("{"), t.rfind("}")
    bad = 'enhancement reply is not the {"positive", "negative"} JSON the prompt asked for'
    if start < 0 or end <= start:
        raise ValueError(f"{bad} (reply: {t[:120]!r})")
    try:
        obj = json.loads(t[start : end + 1])
    except json.JSONDecodeError:
        raise ValueError(f"{bad} (reply: {t[:120]!r})") from None
    if not isinstance(obj, dict):
        raise ValueError(f"{bad} (reply: {t[:120]!r})")
    positive = obj.get("positive")
    if not isinstance(positive, str) or not positive.strip():
        raise ValueError(f'enhancement reply has no "positive" text (reply: {t[:120]!r})')
    negative = obj.get("negative")
    if isinstance(negative, list) and all(isinstance(x, str) for x in negative):
        negative = ", ".join(x.strip() for x in negative if x.strip())
    if negative is None or (isinstance(negative, str) and not negative.strip()):
        return positive.strip(), None
    if not isinstance(negative, str):
        raise ValueError(f'enhancement reply: "negative" is not text (reply: {t[:120]!r})')
    return positive.strip(), negative.strip()


# ────────────────── auto-tagging (the post-pass over a finished picture) ──────────────────
# A pass writes CURATION, not run state: the record keeps its terminal
# `completed` state and the pass rides on its `autotag` block, so
# eligibility is a durable predicate over the store (autotag_due) — the work
# is RE-DISCOVERED after a restart instead of re-attached to anything (a pass
# writes no artifact and re-running one is lossless, which is the argument
# reconcile_taskless makes for the pre-request states).
AUTOTAG_PENDING = "pending"
AUTOTAG_RUNNING = "running"
AUTOTAG_DONE = "done"
AUTOTAG_FAILED = "failed"
AUTOTAG_STATES = (AUTOTAG_PENDING, AUTOTAG_RUNNING, AUTOTAG_DONE, AUTOTAG_FAILED)


def _new_autotag(state: str = AUTOTAG_PENDING) -> dict[str, Any]:
    """A record's pass block. ``added`` is the provenance — which names THIS
    pass contributed (the chips mark an auto name with it); ``at`` is stamped
    when the pass lands."""
    return {"state": state, "model": "", "at": None, "added": [], "error": None}

# The instruction is a panel-owned constant, not an admin-editable prompt like
# enhancement's: it NAMES the reply contract parse_tag_reply reads, so an edit
# that breaks the text breaks the parse. The vocabulary is substituted in —
# the tagger selects from what the store already carries, it never invents.
AUTOTAG_INSTRUCTION = """\
You tag generated pictures for a gallery that is organized by its own tags.
Reply with a JSON array of tag names and nothing else — no prose, no
explanation, and an empty array when nothing applies.

Every name must come from this list; anything else is dropped:
{vocab}

Pick only the tags that actually apply to THIS picture."""


def autotag_instruction(vocab: list[str]) -> str:
    """The tagger's system message: the derived vocabulary inside the reply
    contract."""
    return AUTOTAG_INSTRUCTION.format(vocab=", ".join(vocab))


# radiance's own counters (/metrics, Prometheus text). Only an OPEN entry
# reports, so a cold target reads 0, 0.
_BUSY_METRIC_RE = re.compile(r"^vllm:num_requests_(running|waiting)\S*\s+([+-]?(?:\d|\.)+(?:[eE][+-]?\d+)?)")


def parse_busy_metrics(text: str) -> tuple[int, int]:
    """(running, waiting) out of a radiance /metrics scrape, summed over every
    series it reports. Radiance's OWN count is the signal because it covers all
    traffic to the instance — chat pinned to it, the fallback router, an
    in-flight enhance — where the panel's proxy counters are partial (direct
    instance traffic never touches panel-api) and redundant on top of that."""
    run = wait = 0
    for line in (text or "").splitlines():
        m = _BUSY_METRIC_RE.match(line.strip())
        if not m:
            continue  # a HELP/TYPE line, another family, or a value we cannot read
        try:
            n = int(float(m.group(2)))
        except ValueError:
            continue
        if m.group(1) == "running":
            run += n
        else:
            wait += n
    return run, wait


def parse_tag_reply(text: str, vocab: list[str]) -> tuple[list[str], str]:
    """A tagger reply → (names, error): SELECT-ONLY. Every name goes through
    norm_tag, anything the vocabulary does not carry is DROPPED, the rest are
    de-duplicated. Tolerates the same room a parse_enhance_reply gives: a ```
    fence, prose around the array, a JSON array or a comma/newline list.

    A reply that is not a list at all is the ERROR — the raw reply is quoted in
    it and NOTHING from it reaches the store: the vocabulary stays
    operator-owned (the doctrine POST /api/gen/jobs/tags is written under), so
    a garbled reply can never write a string the panel did not already accept.
    An empty vocabulary selects nothing."""
    t = (text or "").strip()
    fenced = _REPLY_FENCE_RE.match(t)
    if fenced:
        t = fenced.group(1).strip()
    bad = "tag reply is not a list of tag names"
    start, end = t.find("["), t.rfind("]")
    entries: Any
    if 0 <= start < end:
        try:
            entries = json.loads(t[start : end + 1])
        except json.JSONDecodeError:
            try:  # a trailing comma before the ] is formatting, not a new reply
                entries = json.loads(re.sub(r",\s*(?=\])", "", t[start : end + 1]))
            except json.JSONDecodeError:
                entries = None
        if not isinstance(entries, list):
            return [], f"{bad} (reply: {t[:120]!r})"
    elif "," in t or "\n" in t:
        entries = re.split(r"[,\n]", t)
    else:
        return [], f"{bad} (reply: {t[:120]!r})"
    allowed = set(vocab)
    out: list[str] = []
    for v in entries:
        if not isinstance(v, str):
            continue  # a number in the array is nothing to select
        # a list marker or a quote around a name is formatting, not a tag
        name = norm_tag(re.sub(r"^[\s\-•*#\"'`]+|[\s\-•*#\"'`]+$", "", v))
        if name and name in allowed and name not in out:
            out.append(name)
    return out, ""


def autotag_due(job: dict[str, Any]) -> bool:
    """May this record take a pass? MARKED (autotag is a dict that says
    pending — null is "never marked", the only ineligible value), completed and
    an image (a video is never tagged). However many tags it already carries, a
    selection always has somewhere to land."""
    at = job.get("autotag")
    if not isinstance(at, dict) or at.get("state") != AUTOTAG_PENDING:
        return False
    if job.get("state") != COMPLETED or job.get("kind") != "image":
        return False
    return True


def tag_batch(jobs: dict[str, Any], cap: int, order: Optional[list[str]] = None) -> list[str]:
    """The records due for a pass, oldest first, capped at ``cap`` — one batch
    for the runner to claim (there is no per-request admission any more: the
    barrier replaced it). ``order`` is the store's own order list (oldest
    first); the dict's order stands in when the caller has none."""
    ids = [
        jid
        for jid in (order if order is not None else jobs)
        if jid in jobs and autotag_due(jobs[jid])
    ]
    return ids[:cap]


def claim_autotag(jid: str, model: str = "") -> Optional[dict[str, Any]]:
    """pending → running — the runner's claim, one critical section (like
    claim_enhance): NO slot is claimed and no lane is touched, the record is
    already terminal. The model name is stamped here so a record in flight says
    who is tagging it. None when it is gone or no longer due. Call OUTSIDE
    gen_lock()."""

    def _m(job: dict[str, Any]) -> None:
        if not autotag_due(job):
            raise RuntimeError(f"{jid} is not due for a tag pass")
        job["autotag"]["state"] = AUTOTAG_RUNNING
        job["autotag"]["model"] = model

    try:
        return update_job(jid, _m)
    except RuntimeError:
        return None


def mark_autotag(job: dict[str, Any]) -> dict[str, Any]:
    """The MARK: pending, a previous failure and its clock cleared — the block a
    record gets when someone asks for it to be tagged (the create-time stamp or
    the batch endpoint's, which is the only way an OLD picture is tagged). The
    provenance of an earlier pass stands until the new one overwrites it; a
    record that was never marked gets the whole block, because null is not a
    mark."""
    at = job.get("autotag")
    prev = at if isinstance(at, dict) else {}
    return {**_new_autotag(), **prev, "state": AUTOTAG_PENDING, "at": None, "error": None}


def drop_pending_autotag(job: dict[str, Any]) -> None:
    """A job that will not complete has no picture coming to tag — its pending
    mark would read as "tagging soon" forever, so it goes (null: never
    marked). A landed pass (done/failed) stands: it is curation."""
    at = job.get("autotag")
    if isinstance(at, dict) and at["state"] == AUTOTAG_PENDING:
        job["autotag"] = None


def reconcile_autotag(jobs: dict[str, Any]) -> bool:
    """running → pending over an in-memory store (the caller holds gen_lock()
    and saves): the batch's tasks live in one process and a pass writes no
    artifact, so what a restart found in flight is simply due again. Returns
    whether anything changed."""
    changed = False
    for job in jobs.values():
        at = job.get("autotag")
        if isinstance(at, dict) and at.get("state") == AUTOTAG_RUNNING:
            at["state"] = AUTOTAG_PENDING
            changed = True
    return changed


# The settings key space, per level — the only two levels with a CLOSED key
# set (a model / variant / purpose name below them is data validate_settings
# checks against the fleet, not a key this merge could enumerate).
SETTINGS_KEYS = ("purposes", "enhance", "autotag", "negative", "gc_days")
ENHANCE_KEYS = ("enabled", "prompts", "instance", "model")
TAG_KEYS = ("enabled", "instance", "model")
_CLOSED_KEYS = {"enhance": ENHANCE_KEYS, "autotag": TAG_KEYS}


def merge_settings(
    current: dict[str, Any], patch: dict[str, Any]
) -> tuple[dict[str, Any], list[str]]:
    """A PATCH over stored settings → (merged, errors): one rule at every
    depth — a dict merges into its stored counterpart, null DELETES the key,
    anything else replaces it. A key the patch never sends is untouched, so a
    client writes only what it changed and cannot clobber the rest of the
    document (the PUT rebuilds the file from the body alone).

    A closed key set is refused by name at the two levels that have one:
    silently ignoring ``gc_day`` would read as applied. Deeper names are the
    validator's to judge (a purpose or model key it already rejects)."""
    errors: list[str] = []

    def merge(base: Any, part: Any, where: str, allowed: Optional[tuple[str, ...]]) -> Any:
        if not isinstance(part, dict):
            return part  # a scalar leaf: replaced wholesale, the validator judges it
        out = dict(base) if isinstance(base, dict) else {}
        for k, v in part.items():
            if allowed is not None and k not in allowed:
                errors.append(
                    f"{where}{k!r} is not a settings key (want one of: {', '.join(allowed)})"
                )
                continue
            path = f"{where}.{k}" if where else k
            if v is None:
                out.pop(k, None)
            elif isinstance(v, dict):
                out[k] = merge(out.get(k), v, path + ".", _CLOSED_KEYS.get(path))
            else:
                out[k] = v
        return out

    return merge(current, patch, "", SETTINGS_KEYS), errors


def validate_settings(
    s: dict[str, Any],
    slots: dict[str, dict[str, Any]],
    instances: dict[str, dict[str, Any]],
) -> tuple[dict[str, Any], list[str]]:
    """Full validation of an incoming settings PUT, or of a PATCH's merged
    document. Returns (clean, errors); errors non-empty → nothing is applied
    (atomic). ``instances`` is the whole-fleet view (build_instances) — the
    enhance target must name a deployed instance + one of its llm models."""
    errors: list[str] = []
    known = known_models(slots)
    out = _empty_settings()
    if not isinstance(s, dict):
        return out, ["settings must be a JSON object"]
    # purposes: purpose key → model of the matching kind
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
            if v in RESERVED_MODEL_NAMES:
                errors.append(f"purposes.{k}: {v!r} is a reserved purpose key, not a model name")
                continue
            if v not in known:
                errors.append(f"purposes.{k}: unknown model {v!r} (not hosted by any gen slot)")
                continue
            kind = known[v]["kind"]
            if k == "edit":
                # An unprobed model (edits None) is allowed — radiance answers
                # at submit — so a fresh deploy stays configurable.
                if kind != "image":
                    errors.append(f"purposes.edit: {v!r} is {_article(kind)} {kind} model, not an image model")
                    continue
                if known[v]["edits"] is False:
                    errors.append(
                        f"purposes.edit: {v!r} refuses /v1/images/edits (radiance says it reads no "
                        "pictures) — pick an edit-capable model, or start a slot that hosts it so its "
                        "capabilities can be read"
                    )
                    continue
            elif kind != k:
                errors.append(f"purposes.{k}: {v!r} is {_article(kind)} {kind} model, not {_article(k)} {k} model")
                continue
            out["purposes"][k] = v
    # enhance: global toggle + per-model prompts (variant → mode) + the target
    # (instance + llm model the engine runs prompts through)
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
                if k not in known:
                    errors.append(
                        f"enhance.prompts: unknown gen model {k!r} (matches no deployed gen model — "
                        f"copy or delete it in the Gen tab's enhancement prompts)")
                    continue
                if not isinstance(v, dict):
                    errors.append(f"enhance.prompts.{k}: must be an object (variant → mode → instruction)")
                    continue
                modes_ok = IMAGE_PROMPT_MODES if known[k]["kind"] == "image" else VIDEO_PROMPT_MODES
                variants: dict[str, dict[str, dict[str, Any]]] = {}
                for vn, vm in v.items():
                    if not isinstance(vn, str) or not VARIANT_RE.match(vn):
                        errors.append(f"enhance.prompts.{k}: bad variant name {vn!r} (letters, digits, hyphens; ≤32)")
                        continue
                    if not isinstance(vm, dict):
                        errors.append(f"enhance.prompts.{k}.{vn}: must be an object (mode → instruction)")
                        continue
                    modes: dict[str, dict[str, Any]] = {}
                    for mk, mv in vm.items():
                        if mk not in modes_ok:
                            errors.append(
                                f"enhance.prompts.{k}.{vn}: mode {mk!r} is not one of a {known[k]['kind']} "
                                f"model's modes ({', '.join(modes_ok)})"
                            )
                            continue
                        p, err = parse_prompt_entry(mv, f"enhance.prompts.{k}.{vn}.{mk}")
                        if err:
                            errors.append(err)
                            continue
                        modes[mk] = p
                    if modes:  # no surviving mode is "unset" (a blank one errored above)
                        variants[vn] = modes
                if variants:  # a model with no set prompt is "unset"
                    out["enhance"]["prompts"][k] = variants
        inst = enh_in.get("instance", out["enhance"]["instance"])
        mdl = enh_in.get("model", out["enhance"]["model"])
        if not isinstance(inst, str) or inst not in instances:
            errors.append(f"enhance.instance: {inst!r} is not a deployed gpu-* instance")
        elif not isinstance(mdl, str) or mdl not in instances[inst]["llms"]:
            hosted = ", ".join(instances[inst]["llms"]) or "none"
            errors.append(
                f"enhance.model: {inst!r} hosts no llm model {mdl!r} (its llm entries: {hosted})"
            )
        else:
            out["enhance"]["instance"] = inst
            out["enhance"]["model"] = mdl
    # autotag: the create-time default + the target the pass runs on — the same
    # rule as the enhance target (a deployed gpu-* instance + one of its llm
    # entries), and no prompt set: the instruction is the panel's
    at_in = s.get("autotag", {})
    if not isinstance(at_in, dict):
        errors.append("autotag must be an object")
    else:
        out["autotag"]["enabled"] = bool(at_in.get("enabled", out["autotag"]["enabled"]))
        inst = at_in.get("instance", out["autotag"]["instance"])
        mdl = at_in.get("model", out["autotag"]["model"])
        if not isinstance(inst, str) or inst not in instances:
            errors.append(f"autotag.instance: {inst!r} is not a deployed gpu-* instance")
        elif not isinstance(mdl, str) or mdl not in instances[inst]["llms"]:
            hosted = ", ".join(instances[inst]["llms"]) or "none"
            errors.append(f"autotag.model: {inst!r} hosts no llm model {mdl!r} (its llm entries: {hosted})")
        else:
            out["autotag"]["instance"] = inst
            out["autotag"]["model"] = mdl
    # negative: model → bool — the composer's negative field (absent = the
    # kind's default, so only overrides are stored)
    neg_in = s.get("negative", out["negative"])
    if not isinstance(neg_in, dict):
        errors.append("negative must be an object (model name → true/false)")
    else:
        for k, v in neg_in.items():
            if k not in known:
                errors.append(f"negative: unknown gen model {k!r} (matches no deployed gen model)")
                continue
            if not isinstance(v, bool):
                errors.append(f"negative.{k}: must be a boolean")
                continue
            out["negative"][k] = v
    # gc_days
    gc = s.get("gc_days", out["gc_days"])
    if not isinstance(gc, int) or isinstance(gc, bool) or not 1 <= gc <= 365:
        errors.append("gc_days must be an integer 1-365")
    else:
        out["gc_days"] = gc
    return out, errors


# ─────────────────────── admission (the lane) ───────────────────────


def flights_on_slot(jobs: dict[str, Any], slot: str) -> list[dict[str, Any]]:
    return [j for j in jobs.values() if j.get("slot") == slot and j.get("state") in IN_FLIGHT_STATES]


def _lane_check(
    jobs: dict[str, Any],
    slot: str,
    self_jid: Optional[str],
    cap_states: frozenset[str],
) -> tuple[bool, str]:
    """The shared lane check: ONE MODEL AT A TIME (a flight on a different
    model blocks, in any in-flight state — a STARTING one is about to ask for
    its model; the slot's entries park for each other, so two models in
    flight would hand the card back and forth every step) + the cap over
    ``cap_states``. ``self_jid`` names the model to compare against."""
    mine = (jobs.get(self_jid) or {}).get("model") if self_jid else None
    same = 0
    for j in jobs.values():
        if j.get("slot") != slot or j.get("id") == self_jid:
            continue
        st = j.get("state")
        if st not in IN_FLIGHT_STATES:
            continue
        if mine and j.get("model") != mine:
            return False, f"slot {slot} is on {j.get('model')} (one model per slot at a time)"
        if st in cap_states:
            same += 1
    if same >= GEN_CAP:
        return False, f"slot {slot} is at its cap ({GEN_CAP})"
    return True, ""


def admission(
    jobs: dict[str, Any], slot: str, self_jid: Optional[str] = None
) -> tuple[bool, str]:
    """May a flight on ``slot`` take its GEN PHASE? THE CAP counts
    GEN_PHASE_STATES only: a STARTING flight has no gen request on the card
    yet and consumes no gen-phase headroom."""
    return _lane_check(jobs, slot, self_jid, GEN_PHASE_STATES)


def claim_admission(
    jobs: dict[str, Any], slot: str, self_jid: Optional[str] = None
) -> tuple[bool, str]:
    """May the tick CLAIM another flight on ``slot``? Same one-model-at-a-time
    rule, but the cap counts every in-flight state: a STARTING flight already
    holds a claimed seat (admitted by an earlier claim), so a slot never
    holds more than GEN_CAP flights — a burst parks in the queue, not on the
    lane. The gen-phase seat itself is taken by claim_gen_phase only."""
    return _lane_check(jobs, slot, self_jid, IN_FLIGHT_STATES)


def enhance_admission(jobs: dict[str, Any]) -> tuple[bool, str]:
    """May another job start its ENHANCEMENT? The system-wide cap on the
    ENHANCE TARGET's load: at most GEN_ENHANCE_CAP jobs in ENHANCING (their
    rewrites all land on one entry, so the cap is global, not per slot). The
    target is a different card from every slot — enhancement neither waits
    for a lane nor holds one."""
    n = sum(1 for j in jobs.values() if j.get("state") == ENHANCING)
    if n >= GEN_ENHANCE_CAP:
        return False, f"the enhance target is at its cap ({GEN_ENHANCE_CAP})"
    return True, ""


def claim_job(
    jid: str,
    slot: str,
    state: str,
    started: bool = False,
) -> Optional[dict[str, Any]]:
    """queued → ``state`` on ``slot`` — the claim (one critical section).
    A QUEUED job's error is a wait reason by construction (the tick's mark,
    a re-queue, the startup reap) — the claim clears it, so the lane wait
    shows until the job is admitted, never into the start. Call OUTSIDE
    gen_lock()."""
    def _m(job: dict[str, Any]) -> None:
        if job.get("state") != QUEUED:
            raise RuntimeError(f"{jid} is {job.get('state')}, not queued")
        job["slot"] = slot
        job["state"] = state
        job["error"] = None  # stale the moment the job is admitted
        if started:
            job["started_at"] = job.get("started_at") or time.time()

    try:
        return update_job(jid, _m)
    except RuntimeError:
        return None


def claim_enhance(jid: str) -> Optional[dict[str, Any]]:
    """queued → ENHANCING with NO slot claim — the enhance phase is off-slot
    (gated by enhance_admission's global cap, not a lane). The job's FIFO
    position is untouched (it rides the order list): on success it goes back
    to QUEUED with enhanced_prompt set, and the gen phase claims it in its
    own position. Like claim_job, the claim clears the error (a QUEUED job's
    is a wait reason by construction). One critical section, like claim_job.
    Call OUTSIDE gen_lock()."""

    def _m(job: dict[str, Any]) -> None:
        if job.get("state") != QUEUED:
            raise RuntimeError(f"{jid} is {job.get('state')}, not queued")
        job["state"] = ENHANCING
        job["slot"] = None  # off-slot — the gen phase re-picks its slot later
        job["error"] = None  # the wait reason is stale the moment the phase is admitted

    try:
        return update_job(jid, _m)
    except RuntimeError:
        return None


def claim_gen_phase(jid: str, slot: str) -> Optional[dict[str, Any]]:
    """STARTING → LOADING on ``slot`` — the admit (one critical section): the
    gen-phase admission is re-checked against the fresh state read, so two
    flights can't both take the last seat. LOADING is the seat held (the gen
    request is about to be sent); a flight that isn't admitted yet stays
    STARTING and holds no counted seat. Call OUTSIDE gen_lock()."""
    with gen_lock():
        store = load_jobs()
        job = store["jobs"].get(jid)
        if job is None or job.get("state") != STARTING or job.get("slot") != slot:
            return None
        ok, _why = admission(store["jobs"], slot, jid)
        if not ok:
            return None
        job["state"] = LOADING
        save_jobs(store)
        return dict(job)


def reconcile_taskless(
    jobs: dict[str, Any],
    live_ids: frozenset[str],
    now: float,
    fail_reason: str,
    requeue_reason: str,
) -> bool:
    """Reconciliation pass over an in-memory store (the caller holds
    gen_lock() and saves): an in-flight record with no live task is orphaned —
    its task died on a failed state write (the failed write never reaches the
    rename, so the store still loads with the record in flight), or the store
    was hand-edited. An unreconciled orphan holds its claimed seat forever
    (claim_admission counts every in-flight state) — this pass is what frees
    it. Arms: RUNNING with a radiance id stays (the tick's re-attach pass owns
    it — radiance kept the video); RUNNING without one is failed (the gen
    request may have landed on the slot unseen); the pre-request states
    (STARTING/ENHANCING/LOADING) are lossless to re-run — back to QUEUED with
    the slot claim released (the slot start is idempotent, the enhance rewrite
    simply runs again, no gen request was sent). The caller supplies the
    reasons; at boot no tasks exist, so pass an empty ``live_ids``. Returns
    whether anything changed."""
    changed = False
    for job in jobs.values():
        state = job.get("state")
        if state not in IN_FLIGHT_STATES or job.get("id") in live_ids:
            continue
        if state == RUNNING:
            if job.get("radiance_video_id"):
                continue  # the re-attach pass owns it
            job["state"] = FAILED
            job["error"] = fail_reason
            job["finished_at"] = now
        else:
            job["state"] = QUEUED
            job["slot"] = None  # the next tick re-picks a candidate
            job["started_at"] = None
            job["error"] = requeue_reason
        changed = True
    return changed


def slot_pass(slot: dict[str, Any], model: str) -> int:
    """The rows this slot's config gives one pass of ``model`` (0 = no bound)."""
    return int((slot.get("mlens") or {}).get(model) or 0)


def slot_covers(slot: dict[str, Any], model: str, rows: Optional[int]) -> bool:
    """Can one pass of ``model`` on ``slot`` hold ``rows``? Unknown rows route
    as an unknown cost — radiance answers for them."""
    bound = slot_pass(slot, model)
    return bound <= 0 or rows is None or rows <= bound


def size_rows(size: Any) -> Optional[int]:
    """WxH → the latent rows a frame that size costs. None when it is not two
    numbers: the model then draws its own default, and the panel keeps no
    model table — an unknown size is an unknown cost, and radiance says no."""
    if not isinstance(size, str):
        return None
    m = re.match(r"^\s*(\d+)\s*[x*]\s*(\d+)\s*$", size, re.I)
    if not m:
        return None
    w, h = int(m.group(1)), int(m.group(2))
    if w <= 0 or h <= 0:
        return None
    return (w // LATENT_ROW_PX) * (h // LATENT_ROW_PX)


def pass_rows(kind: str, params: dict[str, Any], refs: int = 0) -> Optional[int]:
    """The rows one gen pass needs: the frame + its reference pictures + the
    prompt allowance. None for a video job (its bound is its own conditioning)
    or an image job whose size cannot be costed."""
    if kind != "image":
        return None
    rows = size_rows((params or {}).get("size"))
    if rows is None:
        return None
    return rows + max(0, refs) * EDIT_REF_ROWS + PROMPT_ROWS


def job_rows(job: dict[str, Any]) -> Optional[int]:
    """``pass_rows`` for a stored job record (its edit block says how many
    reference pictures it carries)."""
    refs = len(((job.get("edit") or {}).get("images")) or [])
    return pass_rows(job.get("kind") or "", job.get("params") or {}, refs)


# The grid a fitted frame's sides land on: size_multiple is per-MODEL
# (qwenimage21: 32, krea2/flux3: 16) and not in the config — the 32 grid is a
# multiple of every current one, so a fitted side is legal on all of them (a
# 16-grid model loses at most 16 px of side: the largest multiple of 16 under
# x sits 0 or 16 px above the largest multiple of 32 under it). Radiance
# truncates sides to the model's own multiple at submit anyway (images.cpp).
FIT_MULT = 32


def fit_size(
    dims: Optional[tuple[int, int]],
    bound: int,
    refs: int,
    max_px: int = 0,
    mult: int = FIT_MULT,
) -> Optional[tuple[int, int]]:
    """The LARGEST frame a ``bound``-row pass of this model takes, at the
    aspect of ``dims`` (the first source picture) with ``refs`` reference
    pictures: sides on the FIT_MULT grid and inside the shape gate (both ≤
    SIZE_SIDE_MAX — a fit is a typed size), area clamped to min(the pass's
    frame budget, the model's own largest image when ``max_px`` is known).
    "Keep the phone photo at its max size" — create's auto-fit and the tab's
    ``fit <seat>`` chips both call this (the tab mirrors it; the numbers must
    stay equal).

    None when there is nothing to fit against (``bound <= 0``: no seat bounds
    the model — radiance answers), the picture's size is unreadable, or no
    gate-legal grid frame fits (the references + prompt leave the budget no
    frame, or the aspect is so extreme that every gate-legal frame is too
    wide or too tall)."""
    if not dims:
        return None
    w, h = dims
    if bound <= 0 or w <= 0 or h <= 0 or mult < 2:
        return None
    cap_rows = bound - max(0, refs) * EDIT_REF_ROWS - PROMPT_ROWS
    if cap_rows <= 0:
        return None
    cap = cap_rows * LATENT_ROW_PX * LATENT_ROW_PX
    if max_px:
        cap = min(cap, max_px)
    # LARGEST, not just a fit: area(hh) = floor(hh·w/h/mult)·mult·hh is
    # monotone in hh, so scan DOWN from a safe upper bound — the width floor
    # loses < mult, so a fit forces w·hh² − mult·h·hh − cap·h <= 0 (the isqrt
    # root below; +2·mult covers the floor, and the JS mirror's float root
    # the same way).
    gate = (SIZE_SIDE_MAX // mult) * mult  # the largest grid side the gate takes
    top = (
        (mult * h + math.isqrt(mult * mult * h * h + 4 * w * cap * h)) // (2 * w) + 2 * mult
    )
    top = (min(top, gate) // mult) * mult
    # the smallest height with a width of at least one grid (below it the
    # width floors to nothing); its frame is the minimum legal one, so if its
    # area outruns the budget, none fits
    hh_min = mult * ((h + w - 1) // w)  # ceil(h/w)
    if hh_min > gate or ((hh_min * w // h) // mult * mult) * hh_min > cap:
        return None
    while top >= hh_min:
        ww = (top * w // h) // mult * mult
        if ww <= SIZE_SIDE_MAX and ww * top <= cap:
            return (ww, top)
        top -= mult
    return None


def longest_pass(slots: dict[str, dict[str, Any]], model: str) -> tuple[int, list[str]]:
    """(the longest pass any slot gives ``model``, the slots that host it) —
    0 means some slot runs it unbounded."""
    host = [s for s in slots.values() if model in s["models"]]
    return max((slot_pass(s, model) for s in host), default=0), [s["name"] for s in host]


def edit_default_size(
    dims: Optional[tuple[int, int]],
    refs: int,
    model: str,
    slots: dict[str, dict[str, Any]],
    max_px: int = 0,
    bound: Optional[int] = None,
) -> tuple[Optional[str], str]:
    """(size, origin) — the frame a size-less MASKLESS edit defaults to. The
    source's own size when its pass fits a seat — or is uncostable (an
    unreadable header, a size the shape gate would refuse typed: radiance's
    auto answers, as it does for any unparsable size); otherwise the FIT —
    the largest frame the LONGEST pass takes at the source's aspect, clamped
    to the model's own largest image (the phone photo comes back at its max
    size, not a create-time 400 that spends a slot start to learn the rows —
    and not a smaller frame: an over-max source is the case the fit exists
    for). Same rule when the source fits the seats but outruns the MODEL's
    largest image (radiance would 400 it at submit naming the pixels). When
    NO grid frame at the source's aspect fits the LONGEST pass (the reference
    pictures' cost leaves the budget no frame, or the aspect is so extreme
    the remainder holds none at its ratio), the source's own size stands
    anyway: create's routing check 400s it at the door when no seat takes it
    — exactly as the same size typed would be refused. The size is never
    DROPPED here: a size-less job would slip past that check and spend a slot
    start to be told the same by radiance.

    ``origin`` is "fit" only for the fit (the record marks it, the modal's
    "fitted to" note names the fitted size); everything else is "source".
    (With a mask the caller keeps the old source-size rule: any other size
    STRETCHES the first picture, so there is no fit to offer.) ``max_px`` is
    the caller's known_models figure (the capability cache is its, not ours).
    ``bound`` OVERRIDES the model's longest pass — the sweep prices the frame
    against the seat its WHOLE model list shares, so every row gets the same
    frame instead of each model's own roomiest one (0/None = the model's).
    """
    if not dims:
        return None, "source"
    size = f"{dims[0]}x{dims[1]}"
    if not SIZE_RE.match(size):
        return None, "source"
    rows = pass_rows("image", {"size": size}, refs)
    if rows is None:
        return None, "source"
    longest, _ = longest_pass(slots, model)
    if bound:
        longest = bound
    if longest <= 0:
        return size, "source"  # no seat bounds the model — radiance answers
    if rows <= longest and (not max_px or dims[0] * dims[1] <= max_px):
        return size, "source"
    fit = fit_size(dims, longest, refs, max_px)
    if fit:
        return f"{fit[0]}x{fit[1]}", "fit"
    return size, "source"  # no gate-legal grid frame fits: the routing check decides (above)


def job_candidates(
    jobs: dict[str, Any],
    slots: dict[str, dict[str, Any]],
    job: dict[str, Any],
) -> list[tuple[str, str]]:
    """Slots that can serve ``job``, most-attractive first: running before
    down, then the CHEAPEST PASS THAT FITS (a model bound tighter on tp1 than on tp2
    is one model; a 2048x2048 request only fits the second),
    then LEAST-LOADED (spreads a multi-slot model across its slots), then
    name. Cost comes after "running" because a cold slot costs a start + a
    load, dearer than the card-minutes it saves. The caller reloads ``jobs``
    per claim, so a claim earlier in the same tick already counts. Returns
    [(slot, reason-if-not-running)]."""
    model = job.get("model") or ""
    rows = job_rows(job)
    out = []
    UNBOUNDED = 1 << 40  # an unbounded entry is the most expensive seat, not the free one
    for name in sorted(slots):
        slot = slots[name]
        if model not in slot["models"] or not slot_covers(slot, model, rows):
            continue
        up = bool(slot["running"] and slot["ip"])
        bound = slot_pass(slot, model)
        out.append(
            (name, "" if up else "down", 0 if up else 1, bound if bound > 0 else UNBOUNDED,
             len(flights_on_slot(jobs, name)), name)
        )
    out.sort(key=lambda x: (x[2], x[3], x[4], x[5]))
    return [(name, why) for name, why, *_rest in out]


def queue_wait_reason(
    job: dict[str, Any],
    slots: dict[str, dict[str, Any]],
    status: Optional[dict[str, dict[str, Any]]] = None,
) -> Optional[str]:
    """Why a QUEUED, gen-phase-bound job can never be claimed under the
    CURRENT configs: a config drift since the job was queued (its model is no
    longer hosted, or no slot's pass covers it), or a lane EVERY hosting slot
    is blocked on. The normal queue (caps, free/yieldable lanes, a stop that
    didn't land, a slot parked on another model) gets None. The result is
    marked on the record's error column (the enhance target's structural
    reasons up front in the tick's enhance branch); a later claim clears it.
    None otherwise (a re-queue's reason may be riding it)."""
    model = job.get("model") or ""
    hosting = [s for s in slots.values() if model in s["models"]]
    if not hosting:
        return f"no gen slot hosts {model!r} (a config changed since the job was queued)"
    # Only the slots whose pass covers this job count: a 2048x2048 edit of a
    # model bound tighter on tp1 than on tp2 is not "waiting for tp1 to
    # drain", it is a pass tp1 can never take. Create refuses that shape, so
    # reaching here means the configs shrank (or the store was edited) since
    # the job was queued.
    rows = job_rows(job)
    covers = [s for s in hosting if slot_covers(s, model, rows)]
    if not covers:
        longest, _names = longest_pass(slots, model)
        return (
            f"no slot hosting {model!r} takes a {rows}-row pass (the longest bound is {longest}) "
            f"— a smaller frame or one fewer reference picture fits (the configs changed since this was queued)"
        )
    hosting = covers
    # Every hosting slot blocked (a lane the engine can't free: held by an
    # LLM instance, the pool can't cover it even after the idle yield —
    # structural, only an admin clears it — or a busy gen holder — transient,
    # it drains on its own), so the job row says why instead of waiting in
    # silence. The mark rides until the claim, which clears it (claim_job).
    if status is not None:
        sts = [status.get(s["name"]) for s in sorted(hosting, key=lambda s: s["name"])]
        if sts and all(st is not None and st.get("state") == "blocked" for st in sts):
            for st in sts:
                for b in st.get("blockers") or []:
                    return f"waiting for the lane: {b}"
    return None


def slot_status(
    slots: dict[str, dict[str, Any]],
    jobs: dict[str, Any],
    holds: dict[int, str],
    cards_total: int = 0,
    reserved: Optional[dict[int, dict[str, Any]]] = None,
) -> dict[str, dict[str, Any]]:
    """Per slot: the UI state + the IDLE gen slots that would have to stop
    to free its lane + the blockers otherwise. Pure — ``holds`` is
    gpu_pool.live_holds(live) (card index → holding service), ``reserved``
    the ledger's fence (card → {for, note, bdf}), ``cards_total`` the pool
    size (0 in dev, where the engine is off).

    The LANE is the card set an ENGINE start would actually take — two branches
    shaped like gpu_pool.plan_start's, but the saved-set condition is
    slot_status' own: shape-valid for the slot's card need and not fenced by a
    reservation for another service. It deliberately does NOT add plan_start's
    "and unheld": a saved set held by other instances keeps the lane, and its
    holders become the stops/blockers below — the engine waits on the lane
    instead of re-laning (plan_start's admin Start and plan_boot re-lane).
    The yield reasons over the saved lane's cards; else the FREE-GRAB: the
    slot's OWN reserved cards first, then the lowest unheld, then (only if
    still short) the LOWEST cards the IDLE gen slots hold, until the need is
    met (a card reserved for ANOTHER service is fenced — the grab skips it).
    free_cards' own-first ordering is mirrored EXACTLY, not approximated: an
    idle neighbour on a card the grab would skip must not be stopped for
    nothing. A slot with NO usable saved set (a fresh deploy never assigned
    it, a reservation fence, a shape drift) rides this branch — the idle
    neighbours holding the cards the grab would take are the yield set, and
    a lane the pool can't cover even after the yield is BLOCKED — the
    blocker names what holds the gap (a busy gen slot that drains on its
    own, an LLM occupant to stop, a fenced card to unreserve) — instead of
    the engine claiming the job and flapping a start it can't win.

    states: running | down | down-idle-stops | blocked. ``stops`` is
    non-empty ONLY in down-idle-stops — a blocked lane is not stopped into
    by any consumer (the tick, the engine's _gen_free_slot, the admin-start
    path and the UI all gate on that state). Only a gen slot is ever
    stoppable by the engine; an LLM instance or a busy gen slot is a
    blocker, full stop.
    """
    reserved = reserved or {}
    out: dict[str, dict[str, Any]] = {}
    for name, slot in slots.items():
        busy = bool(flights_on_slot(jobs, name))
        if slot["running"]:
            out[name] = {"state": "running", "stops": [], "blockers": [], "busy": busy}
            continue
        n = int(slot.get("cards") or 1)
        saved = slot["assigned"]
        # The saved lane, by slot_status' own condition (shape-valid + not
        # fenced — NOT plan_start's "and unheld"): the lane is the saved cards
        # even while other instances hold them (those holders are the
        # stops/blockers below). Anything else (no saved set, a shape drift,
        # a reservation fence) lands in the free-grab lane.
        saved_lanes = (
            isinstance(saved, list)
            and len(saved) == n
            and len(set(saved)) == n
            and all(isinstance(c, int) and not isinstance(c, bool) and 0 <= c < cards_total for c in saved)
            and all(reserved.get(c, {}).get("for") in (None, name) for c in saved)
        )
        stops: list[str] = []
        blockers: list[str] = []
        if saved_lanes:
            for c in sorted(set(saved)):
                holder = holds.get(c)
                if holder is None:
                    continue
                if holder in slots:
                    if flights_on_slot(jobs, holder):
                        blockers.append(f"card {c} held by {holder} (busy — its jobs finish first)")
                    elif holder not in stops:
                        stops.append(holder)
                else:
                    blockers.append(f"card {c} held by {holder} (not a gen slot — stop it in the GPU view)")
            st = "down-idle-stops" if stops else "down"
        else:
            # Free-grab lane: free_cards' own-first ordering (the slot's
            # reserved cards first, then the lowest unheld), topped up with
            # the LOWEST idle-gen-held cards until the need is met. A card
            # reserved for ANOTHER service is fenced (the grab skips it), and
            # the top-up skips it for the same reason: a card an idle slot
            # holds that is reserved for that slot ITSELF frees nothing the
            # grab can take. The slot's OWN reserved cards sort first, exactly
            # like the grab.
            own = [c for c in range(cards_total) if c not in holds and reserved.get(c, {}).get("for") == name]
            rest = [c for c in range(cards_total) if c not in holds and reserved.get(c, {}).get("for") is None]
            idle = {
                c: svc
                for c, svc in holds.items()
                if svc in slots and reserved.get(c, {}).get("for") in (None, name) and not flights_on_slot(jobs, svc)
            }
            lane = (sorted(own) + sorted(rest))[:n]
            for c in sorted(idle):  # lowest idle first: the grab takes the lowest it needs
                if len(lane) >= n:
                    break
                lane.append(c)
            stops = sorted({idle[c] for c in lane if c in idle})
            if len(lane) < n:
                st = "blocked"
                who = ", ".join(stops) or "none"
                # Name what holds the gap — the advice differs by kind: a
                # busy gen slot drains on its own (no admin needed); an LLM
                # occupant needs one stopped in the GPU view; a card
                # reserved for ANOTHER service is fenced (unreserve it).
                lane_set = set(lane)
                gap_busy: dict[str, list[int]] = {}
                gap_llm: dict[str, list[int]] = {}
                gap_fenced: list[tuple[int, str]] = []
                for c in range(cards_total):
                    if c in lane_set:
                        continue
                    owner = reserved.get(c, {}).get("for")
                    holder = holds.get(c)
                    if owner is not None and owner != name:
                        gap_fenced.append((c, owner))
                    elif holder is not None:
                        (gap_busy if holder in slots else gap_llm).setdefault(holder, []).append(c)
                detail: list[str] = []
                for svc in sorted(gap_busy):
                    detail.append(
                        f"card(s) {', '.join(map(str, sorted(gap_busy[svc])))} held by {svc} "
                        "(busy — it drains on its own)"
                    )
                for svc in sorted(gap_llm):
                    detail.append(
                        f"card(s) {', '.join(map(str, sorted(gap_llm[svc])))} held by {svc} "
                        "(stop it in the GPU view)"
                    )
                for c, owner in sorted(gap_fenced):
                    detail.append(f"card {c} reserved for {owner} (fenced — unreserve it in the GPU view)")
                if not detail:
                    detail.append("the pool has no more cards")
                blockers.append(
                    f"lane short: {name} needs {n} card(s), only {len(lane)} free even after "
                    f"stopping the idle gen slots ({who}) — {'; '.join(detail)} — "
                    + (
                        f"its saved set {sorted(saved)} is unusable (fenced or drifted): reassign it (auto)"
                        if saved
                        else "unassigned: assign its lane cards in the GPU view"
                    )
                )
            else:
                st = "down-idle-stops" if stops else "down"
        if blockers:
            st = "blocked"
            # A blocked lane is never stopped into (see the states contract
            # above) — the reported field stays strict (the would-be stops
            # already ride in the lane-short blocker's "who" text).
            stops = []
        out[name] = {"state": st, "stops": sorted(stops), "blockers": blockers, "busy": busy}
    return out


# ─────────────────────── artifacts + GC ───────────────────────


# ── thumbnails ─────────────────────────────────────────────────────────────

# One small webp per stored picture, written beside it: the gallery shows a
# page of them at once and a raw artifact is a multi-MiB PNG (an edit's source
# a phone photo). Sized for the two places a picture is displayed — the grid
# card and the job modal's media box, both under ~640 CSS px wide; the full
# file stays one click away (the download link).
THUMB_MAX_PX = 640
THUMB_QUALITY = 75
# The artifact extensions that are pictures (``sniff``'s image set) — what a
# thumb can be made of; a clip's file is never even read for one.
PICTURE_EXTS = frozenset({".png", ".jpg", ".jpeg", ".webp"})


def thumb_name(stem: str) -> str:
    """The thumb of the stored picture ``<stem>.<ext>``: ``job-7`` →
    ``job-7-thumb.webp``, ``job-7-in0`` → ``job-7-in0-thumb.webp``. Named so
    ``_artifact_job_id`` reads it back as its job's — the age GC and the
    record's delete reach a thumb by the same rule as the file it shrinks."""
    return f"{stem}-thumb.webp"


def make_thumb(data: bytes, max_px: int = THUMB_MAX_PX, quality: int = THUMB_QUALITY) -> Optional[bytes]:
    """``data`` shrunk to ``max_px`` on its long edge and re-encoded as webp,
    or None when these bytes are no picture that can be read (a video's MP4,
    a truncated file). A thumb is a bonus, never a job's failure — the UI
    falls back to the full file when a row carries none."""
    try:
        from PIL import Image, ImageOps

        with Image.open(io.BytesIO(data)) as im:
            im = ImageOps.exif_transpose(im)
            im.thumbnail((max_px, max_px))
            if im.mode in ("P", "LA", "PA"):  # a mask's transparent pixels survive
                im = im.convert("RGBA")
            elif im.mode not in ("RGB", "RGBA"):
                im = im.convert("RGB")
            out = io.BytesIO()
            im.save(out, "WEBP", quality=quality, method=6)
            return out.getvalue()
    except Exception:  # unreadable / decompression bomb — no thumb, no raise
        return None


def sniff(data: bytes) -> tuple[str, str]:
    """(ext, mime) from magic bytes; falls back to PNG (krea-2's output)."""
    if data[:4] == b"\x89PNG":
        return ".png", "image/png"
    if data[:3] == b"\xff\xd8\xff":
        return ".jpg", "image/jpeg"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return ".webp", "image/webp"
    if data[:4] == b"\x1a\x45\xdf\xa3":
        return ".webm", "video/webm"
    if len(data) >= 12 and data[4:8] == b"ftyp":
        return ".mp4", "video/mp4"
    return ".png", "image/png"


def _artifact_job_id(name: str) -> str:
    """The job id an artifact FILENAME belongs to: the name minus its extension
    and a trailing ``-thumb`` / ``-mask`` / ``-in<N>`` — all job-named files age
    GC with their record. A thumb stacks on the other two (``job-7-in0-thumb``
    is job-7's), so the suffixes come off in that order."""
    stem = name.rsplit(".", 1)[0]
    for suffix in ("-thumb", "-mask"):
        if stem.endswith(suffix):
            stem = stem[: -len(suffix)]
    if "-in" in stem:
        head, _, tail = stem.rpartition("-in")
        if head.startswith("job-") and tail.isdigit():
            stem = head
    return stem


def input_names(jid: str, pictures: int, mask: bool) -> tuple[list[str], Optional[str]]:
    """A job's input file names: ``job-<n>-in<i>.<ext>`` (one per media file) +
    ``job-<n>-mask.<ext>``. Named like the artifact so the nginx allowlist, the
    age GC and the record's delete all reach them by the same rules."""
    return (
        [f"{jid}-in{i}" for i in range(pictures)],
        f"{jid}-mask" if mask else None,
    )


def gc_old_artifacts(
    directory: Path,
    days: int,
    keep_ids: Optional[frozenset[str]] = None,
    now: Optional[float] = None,
) -> list[str]:
    """Age-based GC: delete artifact files older than ``days`` (mtime),
    EXCEPT the files of jobs still in the store (``keep_ids``) — a record the
    UI still shows must not point at a deleted file, so a stored record's
    artifact outlives ``days``. The record's other two exits: the DELETE
    endpoint removes its files with it (immediate), and a record trimmed by
    the count cap orphans its file — which this pass takes on the first sweep
    after the file ages past ``days``. No size caps by design. Returns the
    removed names (the caller audits).

    A SAVED job is never trimmed (create_job's trim spares it), so its files
    are in ``keep`` for as long as the record stands — the pin is what takes it
    past ``days``, and unsaving hands it back to this pass."""
    now = now if now is not None else time.time()
    cutoff = now - days * 86400.0
    keep = keep_ids or frozenset()
    removed: list[str] = []
    try:
        entries = list(directory.iterdir())
    except OSError:
        return removed
    for p in entries:
        if not p.is_file() or not p.name.startswith("job-"):
            continue  # never touch anything we didn't name
        if _artifact_job_id(p.name) in keep:
            continue  # the record is still in the store — its artifact stands
        try:
            if p.stat().st_mtime < cutoff:
                p.unlink()
                removed.append(p.name)
        except OSError:
            continue
    return removed
