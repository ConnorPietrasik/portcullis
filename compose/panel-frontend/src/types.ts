// Shape of /api/* (see panel-api/main.py). Every sysfs/proc read can fail, so
// every reading is nullable and the UI must render "—" rather than assume a 0.

export interface Gpu {
  card: string
  /** ROCR device index — the card's position in the KFD topology order
   *  (node id, host CPU node skipped), what ROCR_VISIBLE_DEVICES and the
   *  GPU pool's tile indices count in. The sysfs card name is NOT this
   *  (a non-GPU drm device can take card0). */
  rocr_index: number
  driver: string
  pci_id: string
  pci_slot: string
  temp_edge_c: number | null
  temp_junction_c: number | null
  temp_mem_c: number | null
  util_pct: number | null
  vram_used_mib: number | null
  vram_total_mib: number | null
  power_w: number | null
  /** The card's own power limit — W is meaningless without it. */
  power_cap_w: number | null
  fan_rpm: number | null
  clock_mhz: number | null
  mem_clock_mhz: number | null
  /** GPU pool reservation: this card is dedicated to that instance (the
   *  auto-grab never hands it to another instance) — null when unreserved */
  reserved_for: string | null
  reserved_note: string | null
}

export interface Host {
  hostname?: string
  kernel?: string
}

export interface Cpu {
  temp_c: number | null
  cores: number
  model: string
  freq_mhz: number | null
  /** Δ of /proc/stat between two polls — null on the first sample. */
  usage_pct: number | null
  procs_running: number | null
  procs_blocked: number | null
}

export interface Ram {
  total_mib?: number
  /** total − MemAvailable: memory nothing can reclaim. */
  used_mib?: number
  avail_mib?: number
  free_mib?: number
  /** reclaimable page cache/buffers — NOT the same thing as used. */
  cache_mib?: number
}

export interface Swap {
  total_mib?: number
  used_mib?: number
}

export interface Disk {
  mount: string
  device: string
  fstype: string
  total_mib?: number
  used_mib?: number
  avail_mib?: number
  read_bytes_s?: number
  write_bytes_s?: number
  /** the drive's own sensor, when the kernel has one (NVMe always does) */
  temp_c?: number
  error?: string // set when the mount isn't usable (not mounted, missing, pseudo-fs)
}

/** One hwmon chip, reduced to its hottest reading (see sensors() in panel-api). */
export interface Sensor {
  chip: string
  device: string
  label: string
  temp_c: number
}

export interface Net {
  ifaces?: string[]
  /** bits/s — links are quoted in bits, disks in bytes. */
  rx_bits_s?: number
  tx_bits_s?: number
}

export interface Metrics {
  ts: number
  host: Host
  gpus: Gpu[]
  cpu: Cpu
  /** All fields optional: an unreadable /proc/meminfo yields an empty object. */
  ram: Ram
  swap: Swap
  disks: Disk[]
  load: number[]
  uptime_s: number | null
  net: Net
  sensors: Sensor[]
}

// ── top processes (Overview → processes; see panel-api /api/procs) ──────

export interface Proc {
  pid: number
  name: string
  /** Δ of utime+stime between two /api/procs polls — null on the first sample
   *  (and on a pid the kernel reused between polls) */
  cpu_pct: number | null
  rss_mib: number
  threads: number
  /** display name of the container this process runs in — null on the host */
  container: string | null
}

export interface ContainerInfo {
  id: string
  name: string
  /** compose service name (container label) — joins /api/stack-services */
  service?: string
  /** panel.category compose label — the Services view's group (null/"" → Other) */
  category?: string | null
  /** public subdomain label (gpu.host or service minus gpu-); "" for non-fleet/private */
  host: string
  /** gpu.private=true — a fleet instance with no public host: no dashboard link */
  private?: boolean
  image: string
  state: string
  status: string
}

/** A service defined in the deployed compose, with no container required. */
export interface StackService {
  name: string
  image: string
  display: string
  restart: string
  /** panel.category compose label (panel-do list-services) — same group as the container list */
  category?: string | null
}

export interface ActionInfo {
  name: string
  summary: string
  /** the panel-do registry's display section (gpu · containers · services ·
   *  updates · servitor) — a stale binary reports none, so the view falls
   *  back to deriving it from the name */
  group?: string
  arity: number
  patterns: string[]
  timeout_sec: number
  confirm: boolean
}

export interface LLMFleetEntry {
  name: string
  display: string
  state: string
}

export interface LLMSettings {
  order: string[]
  status: Record<string, 'up' | 'down' | 'unknown'>
  active: string | null
  fleet: LLMFleetEntry[]
  probe_interval_s: number
}

// ── GPU pool (panel tab "GPUs"; see panel-api/gpu_pool.py) ──────────────

export interface GpuPoolCard {
  index: number
  /** the instance holding this card right now (live container env), or null */
  holder: string | null
  /** card dedication: auto-grab never hands it to another instance */
  reserved: { for: string; note: string } | null
}

export interface LlmGpuInstance {
  name: string
  display: string
  /** public subdomain label (gpu.host or service minus gpu-); shared hosts point at the same origin */
  host: string
  /** cards this instance needs (its gpu.cards label — the only source; radiance 2.x has no --tp) */
  cards_needed: number
  /** the ledger's assignment (intent) — null when never assigned */
  assigned: number[] | null
  /** cards its up-container actually pins (live) — drift vs assigned = a failed apply or hand-run compose */
  holding: number[] | null
  state: string
  running: boolean
  autostart: boolean
  /** gpu.private=true — a fleet instance with no public host: no dashboard link */
  private: boolean
}

export interface GpuPool {
  /** the pool size (host card count from /sys) */
  cards: number
  pool: GpuPoolCard[]
  instances: LlmGpuInstance[]
  autostart: string[]
  warnings: string[]
}

export interface ActionResult {
  ok: boolean
  exit_code: number
  stdout: string
  stderr: string
}

// ── auto-update (panel-do update-* actions; see panel-api /api/update*) ───────
// A before→after row of the LAST update, classified by panel-api.
export type UpdateChange =
  | 'major' // a deliberate line edit landed: the leading version integer moved
  | 'minor' // same major, new version — a patch/minor release floated in
  | 'moved' // registry image without a version label (radiance/searxng `latest`)
  | 'rebuilt' // locally built image (panel-web) — a new build, no upstream
  | 'unchanged'
  | 'removed' // the service no longer has a container after the update
  | 'changed' // no comparable version on one side

export interface UpdateRow {
  service: string
  pre_image: string
  pre_tags: string
  pre_version: string | null
  post_image: string | null
  post_version: string | null
  state: string
  change: UpdateChange
}

export interface UpdateReport {
  /** the raw state file (null before the first update) */
  state: {
    snapshot?: string
    status?: string
    repo_root?: string
    repo_head?: string
    /** the last gate's failure (failed / rolled-back runs): the failing checks, recorded by the gate */
    failure?: { gate: string; detail: string }
    services?: Record<string, { image_id: string; rollback_image: string; image_tags: string }>
  } | null
  /** the daily timer's state (null when the unit isn't installed) */
  timer_enabled: boolean | null
  services: UpdateRow[]
  /** ANSI-stripped tail of /opt/panel/.update-run.log (the in-progress view) */
  log_tail: string
}

/** One changed line of what the NEXT update would apply. */
export interface PreviewChange {
  kind: 'image' | 'base' | 'npm' | 'pip'
  name: string
  old: string
  new: string
  change: UpdateChange
}

// ── Gen (panel tab "Gen"; see panel-api/gen_jobs.py) ────────────────────
// One FIFO of image/video jobs served by the gen slots (gpu.private
// fleet instances discovered from their radiance configs).

export interface GenArtifact {
  /** static URL on panel-web (the /models/gen-output ro bind) */
  url: string
  mime: string
  size: number
  thumb: string | null
}

/** One of an edit's stored inputs (a source picture or its mask) — same shape
 *  and /gen/* serving as an artifact. */
export interface GenEditInput {
  url: string
  mime: string
  size: number
  /** the small webp beside a picture — what the gallery loads instead of the
   *  full file (absent for a picture stored before thumbs existed) */
  thumb?: string | null
}

/** The EDIT block: set on a job that went to /v1/images/edits, null on a plain
 *  generation. `kind` stays "image" either way — this says the request read
 *  pictures. */
export interface GenEdit {
  images: GenEditInput[]
  mask: GenEditInput | null
  /** the first picture's own size (its header was readable) — the "fitted
   *  to WxH" note in the modal */
  source_size?: [number, number]
  /** "fit" = the panel auto-fitted the frame: the source's own size fit no
   *  seat (or outran the model's largest image) */
  size_origin?: 'fit'
}

/** A video job's conditioning mode (t2v is the absence: no cond block). */
export type GenVideoMode = 't2v' | 'i2v' | 'fl2v' | 'ref2v' | 'v2v'

/** One stored conditioning file, with the radiance part it was sent as. */
export interface GenCondInput extends GenEditInput {
  part: string
}

/** The COND block: set on a video job that conditioned on media, null on a
 *  plain text→video. */
export interface GenCond {
  mode: GenVideoMode
  /** the media in the order its parts were sent (a v2v clip last) */
  parts: GenCondInput[]
}

export type GenState =
  | 'queued'
  | 'starting'
  | 'enhancing'
  | 'loading'
  | 'running'
  | 'completed'
  | 'failed'
  | 'canceled'

export interface GenJob {
  id: string
  model: string
  kind: 'image' | 'video'
  prompt: string
  negative_prompt?: string | null
  enhance: boolean
  /** the named prompt set the enhance phase rewrites with (null = "default") */
  enhance_variant: string | null
  params: Record<string, unknown>
  user: string | null
  state: GenState
  slot: string | null
  enhanced_prompt: string | null
  /** the enhance phase's JSON-split negative; null = the typed one stands */
  enhanced_negative?: string | null
  /** 0-100 while a video renders (null otherwise) */
  progress: number | null
  error: string | null
  artifact: GenArtifact | null
  /** the edit's source pictures + mask (null = a plain generation). Optional:
   *  records written before the edit path shipped simply have no field. */
  edit?: GenEdit | null
  /** the video's conditioning mode + the media it read (null = plain t2v) */
  cond?: GenCond | null
  radiance_video_id: string | null
  created_at: number
  started_at: number | null
  finished_at: number | null
  /** pinned for the gallery: outlives the store's count trim (so its artifact
   *  never orphans into the age GC). Optional — records written before the
   *  gallery shipped have neither field. */
  saved?: boolean
  /** the hand-typed filter vocabulary (lowercase slugs) — a pass lands its
   *  selection here too */
  tags?: string[]
  /** the auto-tag post-pass over this picture (null = never marked: a record
   *  that predates the feature, or one created while auto-tagging was off) */
  autotag?: GenAutotag | null
  /** the image-model sweep this record is one row of (null = queued on its
   *  own). `n` is the PLAN's count, so a model the door refused leaves a gap */
  sweep?: GenSweep | null
}

/** One fan-out of the same prompt over every image model (POST /gen/sweep).
 *  The rows are ordinary jobs; this is only what ties them together — the
 *  gallery's chip and the `sweep:` qualifier. */
export interface GenSweep {
  id: string
  models: string[]
  shots: number
  /** 1-based position in the fan-out, model major */
  idx: number
  n: number
}

/** The auto-tag pass over a finished picture — curation, not run state: the
 *  record stays `completed` and the pass rides here. `added` is the
 *  provenance (which names THIS pass contributed), which is what marks an
 *  auto chip; `failed` is terminal for the pass — re-marking the job is the
 *  retry. */
export interface GenAutotag {
  state: 'pending' | 'running' | 'done' | 'failed'
  /** the target entry that tagged it ("" until one has) */
  model: string
  /** when the pass landed (null while it has not) */
  at: number | null
  added: string[]
  /** user-ready, when the pass failed */
  error: string | null
}

/** An in-flight record as the overview's `active` rows carry it: the record
 *  plus the render's ETA — derived server-side (the tail's figure, held in
 *  memory), so it rides the live rows only, never a stored record or a card.
 *  Null until there is a rate to stand on (an image, a queued video, a
 *  render's first poll). */
export type GenActiveJob = GenJob & { eta_s?: number | null }

export interface GenSlotStatus {
  state: 'running' | 'down' | 'down-idle-stops' | 'blocked'
  /** idle gen slots that would have to stop to free this slot's lane cards */
  stops: string[]
  blockers: string[]
  /** a job is in flight on this slot */
  busy: boolean
}

export interface GenSlot {
  name: string
  display: string
  cards: number
  assigned: number[] | null
  holding: number[] | null
  running: boolean
  ip: string
  /** entry name → class (a gen slot's config is gen-only — no llm entry). The
   *  entries are PARKING partners: one runs at a time (gen_jobs.admission). */
  models: Record<string, 'llm' | 'image' | 'video' | null>
  /** entry name → max-model-len (0 = unset) — the rows one pass gets HERE. A
   *  model can be bound differently per slot, which is what routes a job: see
   *  GenModelInfo.mlen/mlen_min and gen_jobs.job_candidates. */
  mlens: Record<string, number>
  status: GenSlotStatus
}

/** a fleet instance that hosts llm entries — an enhance-target candidate */
export interface GenInstance {
  name: string
  display: string
  cards: number
  running: boolean
  ip: string
  /** llm entry names (the enhance-target model choices) */
  llms: string[]
}

/** the settings' target resolved against the current fleet — where prompt
 *  enhancement runs, and where the auto-tag post-pass reads pictures */
export interface GenTarget {
  instance: string
  model: string
  running: boolean
  ip: string
  /** false → reason (misconfigured — the UI shows it, create 400s on it) */
  ok: boolean
  reason: string
}

/** an enhancement prompt: the instruction text + the flag that its reply is
 *  the {"positive", "negative"} object the engine splits (gen_jobs.parse_enhance_reply) */
export interface GenPrompt {
  text: string
  json: boolean
}

export type GenVariants = Record<string, Record<string, GenPrompt>>

/** enhance.prompts — model → variant → mode → prompt */
export type GenPrompts = Record<string, GenVariants>

export interface GenModelInfo {
  kind: 'image' | 'video'
  slots: string[]
  /** radiance's answer (capabilities.image_edit), cached by the engine: true
   *  reads pictures, false refuses them ("text only"), null never probed
   *  (unverified). */
  edits: boolean | null
  /** the LONGEST pass any slot gives this model (0 = no slot bounds it). */
  mlen: number
  /** the SHORTEST bounded pass any slot gives it (0 = nothing bounds it). */
  mlen_min: number
  /** the model's own largest image, in pixels (the slot configs'
   *  image-gen-max-pixels, every hosting entry declaring it; 0 = not fully
   *  declared — the fit stands down, radiance answers at submit). */
  max_px: number
}

/** The row model both sides price a pass with — the server's, so the chips
 *  and the routing can never disagree. */
export interface GenRowModel {
  row_px: number
  ref_rows: number
  prompt_rows: number
}

export interface GenCounts {
  all: number
  active: number
  image: number
  video: number
  /** jobs that went to /v1/images/edits (a modifier, not a kind) */
  edit: number
  failed: number
  /** pinned for the gallery — past the GC and the count trim */
  saved: number
  /** what those pins cost on disk (the artifacts' own sizes) */
  saved_bytes: number
}

/** The page projection of a job record (GET /api/gen/jobs): the full record
 *  minus the modal-only fields — the params the remix loads, the radiance
 *  video id the engine owns, and the ENHANCED prompts (the card previews the
 *  human ones; the rewrites are machine text, not prose — they are the
 *  modal's, shown on select) — and PROGRESS, which a render's ticks would
 *  re-send the whole page for (gen_jobs' note; the bar reads the merged live
 *  set) — with the remaining text clipped to the card's width. The modal and
 *  the remix fetch the full record by id for a TERMINAL job; the overview's
 *  `active` records are full, and the gallery's merge prefers them, so
 *  anything in flight is never the clipped shape (eta_s is no record field at
 *  all — it belongs to the live row, GenActiveJob). */
export type GenJobCard = Omit<
  GenJob,
  'params' | 'radiance_video_id' | 'enhanced_prompt' | 'enhanced_negative' | 'progress'
>

/** one page of the job history (GET /api/gen/jobs) — card records, newest first */
export interface GenPage {
  jobs: GenJobCard[]
  /** seq to pass as `cursor` for the next page — null at the end */
  next: number | null
}

export interface GenOverview {
  slots: GenSlot[]
  /** the row model of one pass (frames → rows, a reference picture → rows) */
  row_model?: GenRowModel
  /** fleet instances with llm entries (the enhance-target candidates) */
  instances: GenInstance[]
  enhance_target: GenTarget
  /** where the auto-tag post-pass reads pictures (the same shape as the
   *  enhance target's, its own settings pair) */
  autotag_target: GenTarget
  /** the in-flight set (anything not terminal) — the queue (uncapped at
   *  creation, whatever the operator queued) plus the capped in-flight.
   *  Merged into the gallery page through its current filter/search, so a
   *  long render keeps its progress bar wherever you are on a tab that shows it */
  active: GenActiveJob[]
  /** whole-store counts (the gallery's filter tabs) */
  counts: GenCounts
  /** model name → info (the address space: purposes must point here) */
  models: Record<string, GenModelInfo>
  purposes: Record<string, string>
  /** model name → the composer's negative field is offered (absent = the
   *  kind's default: an image model is offered it, a video model is not —
   *  radiance takes a negative only when the model guides) */
  negative: Record<string, boolean>
  /** instance + model = where prompt enhancement runs. prompts[model]
   *  [variant][mode] — the mode is how the job runs (image | edit for an
   *  image model, video otherwise), the variant the named prompt set the job
   *  picks ("default" = unnamed). A strict lookup — no fallback. */
  enhance: {
    enabled: boolean
    prompts: GenPrompts
    instance: string
    model: string
  }
  /** instance + model = where the auto-tag post-pass reads pictures. `enabled`
   *  is the CREATE-TIME default only (the composer's checkbox starts here and a
   *  job can refuse it) — it never gates the runner, so marking an old picture
   *  works with it off. */
  autotag: {
    enabled: boolean
    instance: string
    model: string
  }
  gc_days: number
  /** the tag vocabulary: name → how many jobs carry it, most used first —
   *  derived from the store, so there is no list anyone keeps by hand. What
   *  the tag input suggests and the chip row offers (admin door only). */
  tags?: Record<string, number>
}

export interface UpdatePreview {
  repo_root: string
  deployed_head: string | null
  clone_head: string | null
  deployed_at: string | null
  status: string | null
  commits: string[]
  /** the FULL pending-commit count (`commits` is capped at the last 30) */
  commit_count: number
  /** `git status --porcelain` — non-empty ⇒ the auto-update skips */
  dirty: string[]
  /** set when the clone is a git checkout whose status cannot be read —
   *  the auto-update REFUSES it (fail closed); only "run anyway" applies it */
  git_error: string | null
  changes: PreviewChange[]
}
