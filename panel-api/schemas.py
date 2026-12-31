"""The response half of the exported contract (`make openapi`): one Pydantic
model per response body panel-api answers — the 200s and every refusal's
`detail` — so a generated client knows what it receives and not only what it
sends.

DOCUMENTED, NOT ENFORCED — the routes reference these through
`responses=`, never `response_model=`. A response_model validates on the way
out: it drops every key nobody enumerated (the one way a contract file can
quietly disagree with the wire) and turns an odd sysfs reading into a 500 on
the metric readers, which promise the opposite ("an unreadable metric is
null/absent, never a 500"). Drift is caught where it's cheap instead —
tests/test_schemas.py validates real producer output (the job record, the
card projection, the gen overview, the GPU pool view) against these models,
and the spec census fails on an undocumented endpoint.

Types mirror the producers, not the UI's reading of them: a reading can be
null because a sysfs read failed, a key can be absent because nothing has
filled it yet (the first poll's rates, a record written before a field
shipped). compose/panel-frontend/src/types.ts is the browser's hand-written
mirror of the same shapes.
"""

from __future__ import annotations

from typing import Literal, Optional

from pydantic import BaseModel, ConfigDict, Field


class Contract(BaseModel):
    """extra=forbid: model_validate on a producer row is the drift check —
    an unmodeled key must fail, not be dropped."""

    model_config = ConfigDict(extra="forbid")


# ───────────────────────── the refusal surface ─────────────────────────
#
# Documented, not enforced, like the bodies below: a refusal's detail is free
# text, so the model is the shape and the description is where a client's
# options live. Merged into a route's `responses=` beside the 200 (`_doc` in
# main.py), per door — a code a door never answers is as wrong as one it misses.


class Detail(Contract):
    """The body of every refusal — FastAPI's own HTTPException shape."""

    detail: str


ADMIN_DOOR_REFUSALS: dict[int, dict[str, object]] = {
    401: {
        "model": Detail,
        "description": "Not authenticated: a bad or absent X-Panel-Token, or no Remote-User (forward-auth never ran).",
    },
    403: {
        "model": Detail,
        "description": "Authenticated, but not in `admins`.",
    },
}

MACHINE_DOOR_REFUSALS: dict[int, dict[str, object]] = {
    401: {
        "model": Detail,
        "description": "Not authenticated: a wrong or absent Bearer LLM_API_KEY.",
    },
    503: {
        "model": Detail,
        "description": "LLM_API_KEY not configured on the host — the fleet is not set up. Not a key fault.",
    },
}


def not_found(description: str) -> dict[int, dict[str, object]]:
    """A 404 for whichever routes answer one — the description says what the id names."""
    return {404: {"model": Detail, "description": description}}


JOB_NOT_FOUND: dict[int, dict[str, object]] = not_found("No such job.")
ARTIFACT_NOT_FOUND: dict[int, dict[str, object]] = not_found(
    "No such job, or one with no artifact (no thumb, for `variant=thumbnail`)."
)

# The artifact path only: the record still answers 200.
ARTIFACT_GONE: dict[int, dict[str, object]] = {
    410: {"model": Detail, "description": "The job's file is gone from disk for good — not a server fault, not a retry."},
}

# The two gen polls only — a route that does not conditional-respond must not carry it.
NOT_MODIFIED: dict[int, dict[str, object]] = {
    304: {"description": "The If-None-Match matches the current body — unchanged, and no body."},
}

BAD_REQUEST: dict[int, dict[str, object]] = {
    400: {"model": Detail, "description": "The request was rejected — the detail says why."},
}
TOO_LARGE: dict[int, dict[str, object]] = {
    413: {"model": Detail, "description": "The body is over the limit — fewer or smaller attachments."},
}

_HOST_FAULTS: dict[int, dict[str, object]] = {
    500: {"model": Detail, "description": "A server fault behind the route — not the request's fault."},
    502: {"model": Detail, "description": "panel-do or the instance answered something unusable."},
    504: {"model": Detail, "description": "The host-side call timed out; it may still be running."},
}


def host_faults(*codes: int) -> dict[int, dict[str, object]]:
    """The 5xx a route answers, one entry per code — its helpers each raise a
    different subset, so a bundle would document codes it never answers."""
    unknown = set(codes) - _HOST_FAULTS.keys()
    assert not unknown, f"host fault {sorted(unknown)} has no description (known: {sorted(_HOST_FAULTS)})"
    return {c: _HOST_FAULTS[c] for c in codes}


# ───────────────────────── host + fleet ─────────────────────────

class GpuCard(Contract):
    """One AMD card (sysfs; `rocr_index` is the KFD order the pool counts
    in — the sysfs card NUMBER is not)."""

    card: str
    rocr_index: int
    driver: str
    pci_id: str
    pci_slot: str
    temp_edge_c: Optional[float] = None
    temp_junction_c: Optional[float] = None
    temp_mem_c: Optional[float] = None
    util_pct: Optional[int] = None
    vram_used_mib: Optional[int] = None
    vram_total_mib: Optional[int] = None
    power_w: Optional[float] = None
    power_cap_w: Optional[float] = None
    fan_rpm: Optional[int] = None
    clock_mhz: Optional[int] = None
    mem_clock_mhz: Optional[int] = None
    # /api/metrics only: the pool's fence (this card belongs to that instance)
    reserved_for: Optional[str] = None
    reserved_note: Optional[str] = None


class HostInfo(Contract):
    hostname: str
    kernel: str


class Cpu(Contract):
    temp_c: Optional[float] = None
    cores: int
    model: str
    freq_mhz: Optional[float] = None
    usage_pct: Optional[float] = None  # null on the first poll (a counter delta)
    procs_running: Optional[int] = None
    procs_blocked: Optional[int] = None


class Ram(Contract):
    """Empty object when /proc/meminfo is unreadable — every field optional."""

    total_mib: Optional[int] = None
    used_mib: Optional[int] = None
    avail_mib: Optional[int] = None
    free_mib: Optional[int] = None
    cache_mib: Optional[int] = None


class Swap(Contract):
    """Empty object when no swap is configured."""

    total_mib: Optional[int] = None
    used_mib: Optional[int] = None


class Disk(Contract):
    mount: str
    device: str
    fstype: str
    total_mib: Optional[int] = None
    used_mib: Optional[int] = None
    avail_mib: Optional[int] = None
    read_bytes_s: Optional[float] = None
    write_bytes_s: Optional[float] = None
    temp_c: Optional[float] = None  # the drive's own sensor (NVMe always has one)
    error: Optional[str] = None  # set INSTEAD of the usage fields when unusable


class Sensor(Contract):
    """One hwmon chip, reduced to its hottest reading."""

    chip: str
    device: str
    label: str
    temp_c: float


class Net(Contract):
    """Empty object when no physical interface has readable counters."""

    ifaces: Optional[list[str]] = None
    rx_bits_s: Optional[float] = None
    tx_bits_s: Optional[float] = None


class Metrics(Contract):
    ts: int
    host: HostInfo
    gpus: list[GpuCard]
    cpu: Cpu
    ram: Ram
    swap: Swap
    disks: list[Disk]
    load: list[float]  # 1/5/15 min; empty when unreadable
    uptime_s: Optional[float] = None
    net: Net
    sensors: list[Sensor]


class Health(Contract):
    ok: bool
    dev: bool
    ts: int


class Root(Contract):
    service: str
    llm: str
    panel: str
    machine: str


class Container(Contract):
    id: str  # the 12-hex short id
    name: str
    service: Optional[str] = None  # compose service — joins /api/stack-services
    category: Optional[str] = None  # panel.category (None/"" render as "Other")
    host: str  # public subdomain label; "" for non-fleet/private
    private: bool  # gpu.private=true — no public host, so no dashboard link
    image: str
    state: str
    status: str


class Containers(Contract):
    containers: list[Container]


class Proc(Contract):
    pid: int
    name: str
    cpu_pct: Optional[float] = None  # null on the first poll / a reused pid
    rss_mib: int
    threads: int
    container: Optional[str] = None  # display name of the container, null on the host


class Procs(Contract):
    ts: int
    procs: list[Proc]


class StackService(Contract):
    name: str
    image: str
    display: str
    restart: str
    category: str  # "" = uncategorized


class StackServices(Contract):
    services: list[StackService]


class Action(Contract):
    """One entry of panel-do's registry — what the binary enforces."""

    name: str
    summary: str
    group: str
    arity: int
    patterns: list[str]
    timeout_sec: int
    confirm: bool


class Actions(Contract):
    actions: list[Action]


class ActionResult(Contract):
    """A privileged action's outcome (a non-zero exit is 200 here — the
    caller renders stdout/stderr; a spawn failure is a 5xx)."""

    ok: bool
    exit_code: int
    stdout: str
    stderr: str


class ContainerAction(Contract):
    """A container verb's success — a failure is a 502 carrying panel-do's
    stderr."""

    ok: bool


# ───────────────────────── auto-update ─────────────────────────

Change = Literal["major", "minor", "moved", "rebuilt", "unchanged", "removed", "changed"]


class UpdateStateServices(Contract):
    """One snapshotted service: the rollback anchor for it."""

    image_id: str
    rollback_image: str
    image_tags: str


class UpdateState(Contract):
    """The raw state file (absent before the first update)."""

    snapshot: Optional[str] = None
    status: Optional[str] = None
    repo_root: Optional[str] = None
    repo_head: Optional[str] = None
    failure: Optional[dict[str, str]] = None  # {"gate", "detail"} of the last failed gate
    services: Optional[dict[str, UpdateStateServices]] = None


class UpdateRow(Contract):
    """One service's before→after of the LAST update (`change` classified
    here; panel-do emits the raw facts)."""

    service: str
    pre_image: str
    pre_tags: str
    pre_version: Optional[str] = None
    post_image: Optional[str] = None
    post_version: Optional[str] = None
    state: str
    change: Change


class UpdateReport(Contract):
    state: Optional[UpdateState] = None
    timer_enabled: Optional[bool] = None  # null when the unit isn't installed
    services: list[UpdateRow]
    log_tail: str  # ANSI-stripped tail of /opt/panel/.update-run.log


class PreviewChange(Contract):
    kind: Literal["image", "base", "npm", "pip"]
    name: str
    old: str
    new: str
    change: Change


class UpdatePreview(Contract):
    """What the NEXT update would apply (panel-do update-preview; the raw
    `files` diff input is stripped before it is sent)."""

    repo_root: str
    deployed_head: Optional[str] = None
    clone_head: Optional[str] = None
    deployed_at: Optional[str] = None
    status: Optional[str] = None
    commits: list[str]  # the last 30
    commit_count: int  # the FULL pending count
    dirty: list[str]  # `git status --porcelain` — non-empty ⇒ the timer skips
    git_error: Optional[str] = None  # set ⇒ the timer refuses (fail closed)
    changes: list[PreviewChange]


# ───────────────────────── LLM fallback router ─────────────────────────

LlmState = Literal["up", "down", "unknown"]


class LlmFleetEntry(Contract):
    """A gpu-* instance (the router's add-list): name = compose service."""

    name: str
    display: str
    state: str


class LlmSettings(Contract):
    order: list[str]
    status: dict[str, LlmState]
    active: Optional[str] = None  # the router's first candidate
    fleet: list[LlmFleetEntry]
    probe_interval_s: float


class LlmSettingsSaved(Contract):
    """PUT /api/settings/llm — the stored order re-read, no fleet list."""

    order: list[str]
    status: dict[str, LlmState]
    active: Optional[str] = None


# ───────────────────────── GPU pool ─────────────────────────


class GpuReservation(Contract):
    for_service: str = Field(alias="for")  # `for` is a reserved word
    note: str = ""


class GpuPoolCard(Contract):
    index: int
    holder: Optional[str] = None  # the instance holding it NOW (live container env)
    reserved: Optional[GpuReservation] = None


class GpuInstance(Contract):
    name: str
    display: str
    host: str  # public subdomain label (shared hosts point at the same origin)
    cards_needed: int
    assigned: Optional[list[int]] = None  # the ledger's intent (never assigned → null)
    holding: Optional[list[int]] = None  # what its up-container actually pins
    state: str
    running: bool
    autostart: bool
    private: bool  # no public host


class GpuPool(Contract):
    """The GPUs view — also the reply of every /api/gpus mutation (a fresh
    view, so the caller needs no second round-trip)."""

    cards: int  # the pool size (host card count from /sys)
    pool: list[GpuPoolCard]
    instances: list[GpuInstance]
    autostart: list[str]
    warnings: list[str]


# ───────────────────────── Gen (image/video) ─────────────────────────

ModelKind = Literal["llm", "image", "video"]  # gen_jobs.KIND_DIRS, from the /models layout


class GenMedia(Contract):
    """A stored file (an artifact, an edit's source, a conditioning part).

    `thumb` is the small webp written beside it — what the gallery loads instead
    of the multi-MiB original. A video artifact's is shrunk from radiance's first
    frame; a picture stored before thumbs existed may still be waiting for the
    backfill."""

    url: str  # the /gen/ static twin (panel-web's allowlisted location)
    mime: str
    size: int
    thumb: Optional[str] = None


class GenCondPart(GenMedia):
    part: str  # the radiance part it is sent as


class GenEdit(Contract):
    """The EDIT block: set on a job that went to /v1/images/edits (its kind
    stays "image" — this says the request read pictures)."""

    images: list[GenMedia]
    mask: Optional[GenMedia] = None
    source_size: Optional[list[int]] = None  # [w, h] of the first picture
    size_origin: Optional[str] = None  # "fit" when the panel auto-fitted the frame


class GenCond(Contract):
    """The COND block: a video job's conditioning media (absent = t2v)."""

    mode: Literal["t2v", "i2v", "fl2v", "ref2v", "v2v"]
    parts: list[GenCondPart]


class GenSweep(Contract):
    """The fan-out a record is one row of (`POST /api/gen/sweep`). `n` is the
    PLAN's job count (models × shots), not the number that got created — a model
    the door refused leaves a gap the gallery shows."""

    id: str
    models: list[str]
    shots: int
    idx: int  # 1-based position in the fan-out, model-major
    n: int


class GenJob(Contract):
    """The full job record (GET by id, POST create)."""

    id: str
    model: str
    kind: Literal["image", "video"]
    prompt: str
    negative_prompt: Optional[str] = None
    enhance: bool
    enhance_variant: Optional[str] = None  # null = the "default" set
    params: dict[str, object]
    user: Optional[str] = None
    state: Literal["queued", "starting", "enhancing", "loading", "running", "completed", "failed", "canceled"]
    slot: Optional[str] = None
    enhanced_prompt: Optional[str] = None
    enhanced_negative: Optional[str] = None
    progress: Optional[float] = None  # 0-100 while a video renders
    error: Optional[str] = None
    artifact: Optional[GenMedia] = None
    edit: Optional[GenEdit] = None
    cond: Optional[GenCond] = None
    radiance_video_id: Optional[str] = None
    created_at: float
    started_at: Optional[float] = None
    finished_at: Optional[float] = None
    # curation (the gallery): `saved` pins the job past the store's count trim
    # and the age GC, `tags` is the filter vocabulary (hand-typed, or selected
    # by a pass the record's `autotag` block describes). Both are on the card
    # too (a ★, the chips and the pass's mark render from the page, not the modal).
    saved: bool = False
    tags: list[str] = []
    autotag: Optional[GenAutotag] = None
    sweep: Optional[GenSweep] = None  # null = queued on its own


class GenJobCard(GenJob):
    """The gallery page's projection of a record: the JOB_CARD_FIELDS of it
    (gen_jobs classifies; main._gen_card projects), the remaining text
    clipped. The gen_jobs.JOB_CARD_HIDDEN fields are absent from the card's
    wire — but Pydantic can't drop inherited fields, so they're re-declared
    nullable here and stay listed in the contract (tests/test_schemas.py ties
    the two together), and a new record field lands on the card without being
    re-declared."""

    params: Optional[dict[str, object]] = None
    radiance_video_id: Optional[str] = None
    enhanced_prompt: Optional[str] = None
    enhanced_negative: Optional[str] = None
    progress: Optional[float] = None


class GenPage(Contract):
    """One window of the history, newest first — both doors."""

    jobs: list[GenJobCard]
    next: Optional[int] = None  # cursor for the next page — null at the end


class GenSlotStatus(Contract):
    state: Literal["running", "down", "down-idle-stops", "blocked"]
    stops: list[str]  # the IDLE gen slots that would have to stop — non-empty only in down-idle-stops
    blockers: list[str]  # what holds a lane the yield can't cover
    busy: bool  # a job is in flight on this slot


class GenSlot(Contract):
    """A gen slot: a gpu.private instance hosting an image/video model."""

    name: str
    display: str
    cards: int
    assigned: Optional[list[int]] = None
    holding: Optional[list[int]] = None
    running: bool
    container: Optional[str] = None
    ip: str  # "" when down
    models: dict[str, Optional[ModelKind]]  # parking entry → class (null = an unusable path)
    mlens: dict[str, int]  # entry → max-model-len (0 = unset)
    max_px: dict[str, int]  # entry → the model's largest image (0 = undeclared)
    status: GenSlotStatus


class GenInstance(Contract):
    """A fleet instance hosting llm entries — an enhance-target candidate."""

    name: str
    display: str
    cards: int
    assigned: Optional[list[int]] = None
    holding: Optional[list[int]] = None
    running: bool
    container: Optional[str] = None
    ip: str
    models: dict[str, Optional[ModelKind]]
    mlens: dict[str, int]
    max_px: dict[str, int]
    llms: list[str]


class GenModelInfo(Contract):
    """One gen model across the slots that host it."""

    kind: Literal["image", "video"]
    slots: list[str]
    edits: Optional[bool] = None  # radiance's answer, cached; null = never probed
    mlen: int  # the LONGEST pass any slot gives it (0 = unbounded)
    mlen_min: int  # the SHORTEST bounded one (0 = nothing bounds it)
    max_px: int  # its largest image in pixels (0 = not fully declared)


class GenRowModel(Contract):
    """The row model both sides price a pass with."""

    row_px: int
    ref_rows: int
    prompt_rows: int


class GenCounts(Contract):
    all: int
    active: int
    image: int
    video: int
    edit: int  # a modifier, not a kind
    failed: int  # failed + canceled
    saved: int  # pinned for the gallery — outlives the GC and the count trim
    saved_bytes: int  # what those pins cost on disk (the artifact's own size)


class GenPrompt(Contract):
    text: str
    # `json` shadows BaseModel.json (a deprecation warning on every import)
    # — the alias keeps the wire name and the schema key.
    json_reply: bool = Field(alias="json")  # the reply is the {"positive", "negative"} object the engine splits


class GenEnhance(Contract):
    enabled: bool
    prompts: dict[str, dict[str, dict[str, GenPrompt]]]  # model → variant → mode
    instance: str
    model: str


class GenAutotagSettings(Contract):
    """The auto-tag settings: the create-time default + the target the pass runs
    on. No prompt set — the instruction is the panel's (it names the reply
    contract), and no cap (GEN_AUTOTAG_CAP is a constant, like the enhance
    target's max-num-seqs carries its own)."""

    enabled: bool
    instance: str
    model: str


class GenTarget(Contract):
    """The settings' target resolved against the current fleet — the enhance
    target (where prompt enhancement runs) and the auto-tag target (where the
    post-pass reads pictures), same shape and same rule: a deployed gpu-*
    instance and one of its llm entries."""

    instance: str
    model: str
    running: bool
    ip: str
    ok: bool
    reason: str  # user-ready, when not ok


class GenAutotag(Contract):
    """A record's auto-tag pass — CURATION, not run state (the record keeps its
    terminal `completed` state). `null` on the record is the only ineligible
    value and means "never marked": neither a record that predates the feature
    nor one created while auto-tagging was off is backfilled.

    `added` is the provenance — which names this pass contributed — and is what
    lets the chips mark an auto name; `state` is pending while the record waits
    for a batch (or is not eligible yet), running inside one, and done/failed
    after it. A failure is TERMINAL for the pass (no retry: re-marking the job
    is the retry)."""

    state: Literal["pending", "running", "done", "failed"]
    model: str  # the target entry that tagged it ("" until one has)
    at: Optional[float] = None  # when the pass landed (null while it has not)
    added: list[str] = []
    error: Optional[str] = None  # user-ready, truncated like every other job error


class GenSettings(Contract):
    purposes: dict[str, str]
    enhance: GenEnhance
    # `enabled` is the CREATE-TIME default only — it never gates the runner, so
    # a marked old job is serviced whatever it says
    autotag: GenAutotagSettings
    negative: dict[str, bool]  # model → the composer offers a negative field
    gc_days: int


class GenActiveJob(GenJob):
    """An in-flight record as the overviews' `active` rows carry it: the record
    plus `eta_s`, which is DERIVED rather than stored (the render tail's
    estimate — main._GEN_ETA, in memory), so it is on those rows only, never
    on a stored record, a card or a single-job GET. A video with a rate to
    stand on; null for everything else (an image, a queued video, the first
    poll of a render)."""

    eta_s: Optional[float] = None


class GenOverview(Contract):
    """GET /api/gen — the admin door (everything)."""

    slots: list[GenSlot]
    instances: list[GenInstance]
    enhance_target: GenTarget
    autotag_target: GenTarget
    active: list[GenActiveJob]  # the in-flight set, FULL records + eta_s
    counts: GenCounts
    models: dict[str, GenModelInfo]
    row_model: GenRowModel
    purposes: dict[str, str]
    enhance: GenEnhance
    autotag: GenAutotagSettings
    negative: dict[str, bool]
    gc_days: int
    # the tag vocabulary: name → how many jobs carry it, most-used first and
    # cut at main.GEN_TAG_VOCAB (the autocomplete's source — derived from the
    # store, never a list anyone keeps by hand)
    tags: dict[str, int]


class GenOverviewMachine(Contract):
    """GET /machine/gen — the fleet-key door: the slots it prices against, its
    own live jobs and the counts. The operator state (purposes, enhance, the
    GC age) and the fleet's llm view stay admin-only (main.MACHINE_OVERVIEW_KEYS
    is the allowlist — a new payload key stays admin-only until named).
    Deliberately NOT a subclass of GenOverview: the machine document must
    not advertise keys the door never sends."""

    slots: list[GenSlot]
    active: list[GenActiveJob]
    counts: GenCounts
    models: dict[str, GenModelInfo]
    row_model: GenRowModel


class GenSettingsView(Contract):
    """GET /api/gen/settings."""

    settings: GenSettings
    models: dict[str, GenModelInfo]


class GenSettingsSaved(Contract):
    """PUT /api/gen/settings (the whole document) and PATCH (only the keys
    sent) — what was validated and stored."""

    settings: GenSettings


class GenRemoved(Contract):
    """DELETE /api/gen/jobs/{id}: canceled (queued or in flight — the record
    stays as history), deleted (terminal — record + files gone) or done (it
    finished while the cancel was in flight)."""

    ok: bool
    action: Literal["canceled", "deleted", "done"]


class GenBatchResult(Contract):
    """One id's answer from the batch endpoint — an unknown id fails per id."""

    id: str
    ok: bool
    action: Optional[Literal["canceled", "deleted", "done"]] = None
    error: Optional[str] = None


class GenBatchResults(Contract):
    results: list[GenBatchResult]


class GenSavedResult(Contract):
    """One id's answer from POST /api/gen/jobs/save — an unknown id fails per
    id, `saved` is the mark it now carries."""

    id: str
    ok: bool
    saved: Optional[bool] = None
    error: Optional[str] = None


class GenSavedResults(Contract):
    results: list[GenSavedResult]


class GenTaggedResult(Contract):
    """One id's answer from POST /api/gen/jobs/tags — `tags` is the job's whole
    list after the edit (the card re-renders from it, no second read)."""

    id: str
    ok: bool
    tags: Optional[list[str]] = None
    error: Optional[str] = None


class GenTaggedResults(Contract):
    results: list[GenTaggedResult]


class GenAutotagResult(Contract):
    """One id's answer from POST /api/gen/jobs/autotag — `autotag` is the mark
    the record now carries (pending, the previous failure cleared), so a card
    re-renders from it like the tags batch's does."""

    id: str
    ok: bool
    autotag: Optional[GenAutotag] = None
    error: Optional[str] = None


class GenAutotagResults(Contract):
    results: list[GenAutotagResult]


class GenSweepResult(Contract):
    """One model's answer from the sweep — `job` is the record it queued (the
    create path's own body), and a model the door refuses is a row, not a 400.
    """

    model: str
    ok: bool
    job: Optional[GenJob] = None
    error: Optional[str] = None


class GenSweepResults(Contract):
    """POST /api/gen/sweep: the whole fan-out's answer — every model gets a row,
    and a sweep that queued nothing answers 400 instead."""

    sweep: str
    models: list[str]
    shots: int
    results: list[GenSweepResult]


# ── the two byte paths: not JSON, so no model — the content map says what
# the wire carries. The artifact endpoint serves the record's own mime
# (gen_jobs.sniff's outputs; octet-stream when the mime is absent), so the
# map lists every type it can answer — one schema, since a client keys off
# the bytes, not the header. The archive is always a ZIP. ──

_ARTIFACT_BINARY = {"schema": {"type": "string", "format": "binary"}}

ARTIFACT_BYTES = {
    200: {
        "description": "The artifact's bytes — or its thumb's with `?variant=thumbnail` — inline; the media type is the file's own.",
        "content": {
            media: _ARTIFACT_BINARY
            for media in (
                "image/png", "image/jpeg", "image/webp", "video/webm", "video/mp4", "application/octet-stream",
            )
        },
    }
}

ARCHIVE_ZIP = {
    200: {
        "description": "application/zip — the selected artifacts plus a prompts.txt manifest.",
        "content": {"application/zip": {"schema": {"type": "string", "format": "binary"}}},
    }
}