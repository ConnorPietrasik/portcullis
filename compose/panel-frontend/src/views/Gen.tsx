// Gen — the panel's image/video queue (panel-api's gen section).
//
// One composer, one queue, one gallery of what came out of it. The slots
// themselves live in the GPUs view (cards, starts, lane math) — this tab only
// shows what they are doing and links there.
//
// Two polls, both small (the tab may sit on a phone on a metered line — the
// whole 500-job store never crosses the wire):
//   /api/gen        counts + the in-flight set (bounded by the admission caps)
//   /api/gen/jobs   ONE page of history (newest first; cursor/q/filter/since)
// Both are ETag/304'd — an idle tick (nothing in flight, no card changing
// hands, no instance flapping) answers 304, headers only; the browser's
// cache re-serves its stored body for the app (the wire is what shrinks), and
// usePoll's NotModified path covers a 304 that reaches the app directly.
// The page's records are CARD projections: the human prompts (positive + the
// negative one) clipped — the enhanced rewrites are dropped, they are machine
// text and the modal's — and no params or progress (the bar reads it from the
// merged live set — gen_jobs' note). The in-flight set is FULL and is merged
// into whatever page is showing (so a long video keeps its progress bar on
// every page), and the modal + remix fetch the full record by id for a
// TERMINAL job. Every mutation just re-polls.
//
// The `model` field accepts a purpose key (image/video — mapped in the
// settings) or an exact model name; the server resolves it.
import { useEffect, useMemo, useRef, useState } from 'react'
import type { Tab } from '../App'
import { api, download, NotFound, Unauthorized, unauthorized, sessionBack } from '../api'
import { usePoll } from '../usePoll'
import MaskEditor from './MaskEditor'
import type { Painted } from './MaskEditor'
import { ConfirmModal, CopyBtn, Field, FRow, Meter, Modal, Segmented, Toggle } from '../ui'
import { clockOf, dur, relTime } from '../fmt'
import { SRC_CLIP_MAX_BYTES, SRC_MAX_BYTES } from '../gen'
import type {
  GenCondInput,
  GenEditInput,
  GenRowModel,
  GenAutotag,
  GenInstance,
  GenActiveJob,
  GenJob,
  GenJobCard,
  GenModelInfo,
  GenOverview,
  GenPage,
  GenPrompt,
  GenPrompts,
  GenSlot,
  GenState,
  GenVariants,
  GenVideoMode,
} from '../types'

const IN_FLIGHT: ReadonlySet<GenState> = new Set(['queued', 'starting', 'enhancing', 'loading', 'running'])
const isLive = (j: GenJob | GenJobCard) => IN_FLIGHT.has(j.state)

/** The record's params — the card projection drops the field (the modal and
 *  the remix hold the full record; the beat before the fetch lands, there
 *  are none). */
function paramsOf(j: GenJob | GenJobCard): Record<string, unknown> {
  return 'params' in j ? (j as GenJob).params : {}
}

/** The record's enhanced prompt — the card projection drops the field (the
 *  modal holds the full record; the beat before its fetch lands, there is
 *  none). */
function enhancedOf(j: GenJob | GenJobCard): string | null {
  return 'enhanced_prompt' in j ? ((j as GenJob).enhanced_prompt ?? null) : null
}

/** The render's percentage — cards carry none (gen_jobs' note); it arrives
 *  from the overview's `active` through the merge. */
function progressOf(j: GenJob | GenJobCard): number | null {
  return 'progress' in j ? ((j as GenJob).progress ?? null) : null
}

/** Seconds the render has left — the live row's derived `eta_s` (GenActiveJob),
 *  so a card and a stored record carry none. */
function etaOf(j: GenJob | GenJobCard): number | null {
  return 'eta_s' in j ? ((j as GenActiveJob).eta_s ?? null) : null
}

/** The ETA's display — coarse on purpose: the figure is a rate over the last
 *  few polls of a render, and a number that jitters every second reads as
 *  wrong even when it is right. */
function fmtEta(s: number): string {
  if (s < 60) return `~${Math.max(1, Math.round(s))}s`
  if (s < 3600) return `~${Math.round(s / 60)}m`
  const h = Math.floor(s / 3600)
  const m = Math.round((s % 3600) / 60)
  return `~${h}h${m ? ` ${m}m` : ''}`
}

/** the typed negative — on the card shape (the rewrite is not) */
function negativeOf(j: GenJob | GenJobCard): string | null {
  return j.negative_prompt ?? null
}

function enhancedNegativeOf(j: GenJob | GenJobCard): string | null {
  return 'enhanced_negative' in j ? ((j as GenJob).enhanced_negative ?? null) : null
}

const STATE: Record<GenState, { cls: string; label: string }> = {
  queued: { cls: 'badge', label: 'queued' },
  starting: { cls: 'badge warn', label: 'starting' },
  enhancing: { cls: 'badge warn', label: 'enhancing' },
  loading: { cls: 'badge warn', label: 'loading' },
  running: { cls: 'badge ok', label: 'running' },
  completed: { cls: 'badge ok', label: 'done' },
  failed: { cls: 'badge err', label: 'failed' },
  canceled: { cls: 'badge dim', label: 'canceled' },
}

const shortId = (id: string) => id.replace('job-', '#')

/** A record's tags (absent on a record written before the gallery shipped). */
const tagsOf = (j: GenJob | GenJobCard): string[] => j.tags ?? []

/** A job's mode label: an edit (its `kind` is still "image"), or the video
 *  mode a video job ran in. */
const modeOf = (j: GenJob | GenJobCard) => j.cond?.mode ?? (j.edit ? 'edit' : j.kind)

/** The enhance prompt's MODE a draft runs under (gen_jobs.prompt_mode): a
 *  video job is its conditioning mode, t2v spelled `video`; pictures on an
 *  image model make it an `edit`. */
const promptMode = (kind: string, editing: boolean, vmode: GenVideoMode): string =>
  kind === 'video' ? (vmode === 't2v' ? 'video' : vmode) : editing ? 'edit' : kind

/** A video job's conditioning mode — `pics`/`clips` the [min, max] counts
 *  (mirrors gen_jobs.VIDEO_MODE_MEDIA; create re-checks). */
const VIDEO_MODES: { k: GenVideoMode; pics: [number, number]; clips: [number, number]; hint: string }[] = [
  { k: 't2v', pics: [0, 0], clips: [0, 0], hint: 'the prompt alone makes the clip' },
  { k: 'i2v', pics: [1, 1], clips: [0, 0], hint: 'one picture, pinned as the first frame' },
  { k: 'fl2v', pics: [2, 2], clips: [0, 0], hint: 'two pictures: the clip runs from the first frame to the last' },
  {
    k: 'ref2v',
    pics: [1, 9],
    clips: [0, 0],
    hint: 'reference pictures: the model borrows subjects and style from them, it does not pin them',
  },
  { k: 'v2v', pics: [0, 9], clips: [1, 3], hint: 'source clips (1–3) — reference pictures may go with them' },
]
const VIDEO_MODE = Object.fromEntries(VIDEO_MODES.map(m => [m.k, m])) as Record<
  GenVideoMode,
  (typeof VIDEO_MODES)[number]
>

/** A conditioning file's caption, by the radiance part it was sent as */
const partLabel = (part: string, i: number) => {
  if (part === 'first_frame') return 'first'
  if (part === 'last_frame') return 'last'
  const n = part.match(/^ref_video_(\d+)$/)
  if (n) return n[1] === '1' ? 'source' : `source ${n[1]}`
  return `ref ${i + 1}`
}

// What a deployed model can actually do, read off radiance's implementation
// (ref/radiance). A tooltip, not a second model registry: no discovery, no
// enforcement — radiance's submit-time 400 stays the authority, and unknown
// models get no note. (What a model is ALLOWED to do — generate, or also
// edit — is radiance's answer: `models[name].edits`.)
const MODEL_NOTES: Record<string, string> = {
  'Minimax-H3-T2V':
    '5.17–14.38 s (24 fps, request rounds up to a ≈0.71 s chunk) · with sound · sides ×32, ≥256 px, ≤1344×768 area, aspect ≤4:1 · prompt ≤8192 tokens',
}

// The models whose container carries a LATENT UPSCALER (read off radiance's
// implementation — ref/radiance's minimaxh3: the container's latent_upscaler/
// folder), by the largest factor radiance takes (2 for minimax-h3). Same
// posture as MODEL_NOTES: no discovery (radiance's /v1/models caps say
// nothing of it) and no enforcement — an unlisted model gets no toggle, and
// radiance's submit-time 400 stays the authority for a hand-built request.
const LATENT_UPSCALES: Record<string, number> = { 'Minimax-H3-T2V': 2 }

// ── an edit's row budget (why the frames change with the model) ────────────
// max-model-len is the rows ONE pass gets: prompt + every reference picture +
// the frame. A reference resamples to the model's 1024x1024 reference area,
// which is what the 4600-row figure sizes (MULTIMODEL §6.3; the KV cost is
// 4096, GUIDE §5.6 — RUNBOOK → Editing pictures). PROMPT_ROWS is an
// allowance, not a measurement. Over budget is radiance's 400, which lands in
// the job's error column.
const ROW_PX = 16 // one latent row is a 16x16 block of pixels
const REF_ROWS = 4600 // MULTIMODEL §6.3: sizing a pass for one reference
const PROMPT_ROWS = 256 // allowance for the prompt's text rows (not measured)
// The fallback row model; the server's (`row_model`) arrives with the overview
// so the chips and the scheduler's routing price a pass the same way.
const RM0: GenRowModel = { row_px: ROW_PX, ref_rows: REF_ROWS, prompt_rows: PROMPT_ROWS }

/** What one pass costs: the frame + every reference picture + the prompt. */
function passRows(rm: GenRowModel, rows: number, refs: number): number {
  return rows + refs * rm.ref_rows + rm.prompt_rows
}

/** The slots that could take a `need`-row pass for `model`, cheapest seat
 *  first — the UI's echo of gen_jobs.job_candidates. An unbounded slot takes
 *  any pass, so it is the dearest seat, not the free one. */
function seatsFor(o: GenOverview, model: string | null, need: number | null): string[] {
  if (!model) return []
  const rank = (b: number) => (b > 0 ? b : Number.MAX_SAFE_INTEGER)
  return o.slots
    .filter(s => model in s.models)
    .filter(s => {
      const b = s.mlens[model] ?? 0
      return b <= 0 || need == null || need <= b
    })
    .sort((a, b) => rank(a.mlens[model] ?? 0) - rank(b.mlens[model] ?? 0))
    .map(s => s.display.replace(/^Gen /, ''))
}

/** WxH (or W*H) → the latent rows it costs, or null when it isn't two numbers
 *  (the row width comes from the server's row model, so the chips and the
 *  routing price a frame the same way). */
function latentRows(rm: GenRowModel, size: string): number | null {
  const m = /^\s*(\d+)\s*[x*]\s*(\d+)\s*$/i.exec(size)
  if (!m) return null
  const px = rm.row_px || ROW_PX
  return Math.floor(Number(m[1]) / px) * Math.floor(Number(m[2]) / px)
}

/** Rows a frame has LEFT on a slot bounding the model at `bound`: the bound
 *  minus the reference pictures and the prompt. 0 = that slot bounds nothing. */
function editBudget(rm: GenRowModel, bound: number, refs = 1): number {
  return bound > 0 ? Math.max(0, bound - refs * rm.ref_rows - rm.prompt_rows) : 0
}

// The frame ladder per aspect, largest first — the widest rung that fits the
// budget becomes the chip. Sides stay multiples of 32 (what these models take).
const EDIT_LADDER: { ratio: string; sizes: string[] }[] = [
  { ratio: '1:1', sizes: ['1024x1024', '960x960', '896x896', '768x768', '640x640'] },
  { ratio: '4:3', sizes: ['1152x864', '1024x768', '896x672', '768x576'] },
  { ratio: '3:2', sizes: ['1152x768', '1024x672', '896x576'] },
  { ratio: '16:9', sizes: ['1280x704', '1024x576', '896x512', '768x448'] },
  { ratio: '3:4', sizes: ['864x1152', '768x1024', '672x896', '576x768'] },
  { ratio: '2:3', sizes: ['768x1152', '672x1024', '576x896'] },
  { ratio: '9:16', sizes: ['704x1280', '576x1024', '512x896', '448x768'] },
]

/** The edit's frames: each aspect's largest rung the CHEAP seat can take; when
 *  it can take nothing, the largest rung the LONG-PASS bound covers (the chips
 *  stay dotted "far"). An unbounded model takes the top rung, and the smallest
 *  rung is the last resort when even the long-pass bound holds no rung. Sizing
 *  off the cheap seat keeps the chips on the frames the fleet serves routinely. */
function editFrames(rm: GenRowModel, bound: number, refs = 1, cheap = 0): { ratio: string; size: string }[] {
  const budget = editBudget(rm, bound, refs)
  const cheapBudget = cheap > 0 && cheap < bound ? editBudget(rm, cheap, refs) : budget
  return EDIT_LADDER.map(({ ratio, sizes }) => {
    const rung = (cap: number) => (cap > 0 ? sizes.find(x => (latentRows(rm, x) ?? 0) <= cap) : undefined)
    return {
      ratio,
      size: bound <= 0 ? sizes[0] : (rung(cheapBudget) ?? rung(budget) ?? sizes[sizes.length - 1]),
    }
  })
}

// The grid a fitted frame's sides land on: size_multiple is per-MODEL
// (qwenimage21: 32, krea2/flux3: 16) and not in the config — the 32 grid is a
// multiple of every current one, so a fitted side is legal on all of them.
// MIRROR of gen_jobs.fit_size (the server's create does the same fit) — the
// numbers must stay equal.
const FIT_MULT = 32
// gen_jobs.SIZE_SIDE_MAX: a fitted size is a TYPED size — the shape gate's
// largest side (2-4 digits)
const SIZE_SIDE_MAX = 9999

/** The LARGEST frame a `bound`-row pass takes at the source's aspect with
 *  `refs` pictures: sides on the FIT_MULT grid and inside the shape gate,
 *  area clamped to min(the pass's frame budget, the model's own largest image
 *  when known). Null when there is nothing to fit against (an unbounded seat
 *  — radiance answers) or no gate-legal grid frame fits. */
function fitSize(
  rm: GenRowModel,
  sw: number,
  sh: number,
  bound: number,
  refs: number,
  maxPx = 0,
): { w: number; h: number } | null {
  if (!sw || !sh || bound <= 0) return null
  const rowPx = rm.row_px || ROW_PX
  const capRows = bound - refs * rm.ref_rows - rm.prompt_rows
  if (capRows <= 0) return null
  const cap = maxPx > 0 ? Math.min(capRows * rowPx * rowPx, maxPx) : capRows * rowPx * rowPx
  // gen_jobs.fit_size mirrored (see there): scan DOWN from the safe upper
  // bound (the quadratic root; +2·FIT_MULT covers float rounding)
  const gate = Math.floor(SIZE_SIDE_MAX / FIT_MULT) * FIT_MULT
  let top = Math.floor((FIT_MULT * sh + Math.sqrt(FIT_MULT * FIT_MULT * sh * sh + 4 * sw * cap * sh)) / (2 * sw)) + 2 * FIT_MULT
  top = Math.min(top, gate)
  top = Math.floor(top / FIT_MULT) * FIT_MULT
  const hhMin = FIT_MULT * Math.ceil(sh / sw) // the smallest height with a legal width
  if (hhMin > gate || Math.floor((hhMin * sw) / sh / FIT_MULT) * FIT_MULT * hhMin > cap) return null
  for (; top >= hhMin; top -= FIT_MULT) {
    const w = Math.floor((top * sw) / sh / FIT_MULT) * FIT_MULT
    if (w <= SIZE_SIDE_MAX && w * top <= cap) return { w, h: top }
  }
  return null
}

// One-click frames per class, square → landscape → portrait. Every entry
// satisfies the model's own grid: H3 wants sides ×32 within 1344×768 of area
// (1152×864 is the largest 4:3 that fits — smaller ones like 1024×768 would
// fit too, they just use less of the frame); Krea2 wants sides ×16 within
// 2048². 4:3 and 3:4 are the phone-camera frame — the one you actually shoot in.
const SIZES: Record<'image' | 'video', { ratio: string; size: string }[]> = {
  image: [
    { ratio: '1:1', size: '1024x1024' },
    { ratio: '4:3', size: '1536x1152' },
    { ratio: '3:2', size: '1536x1024' },
    { ratio: '16:9', size: '1344x768' },
    { ratio: '3:4', size: '1152x1536' },
    { ratio: '9:16', size: '768x1344' },
  ],
  video: [
    { ratio: '1:1', size: '960x960' },
    { ratio: '4:3', size: '1152x864' },
    { ratio: '16:9', size: '1344x768' },
    { ratio: '3:4', size: '864x1152' },
    { ratio: '9:16', size: '768x1344' },
  ],
}

/** WxH (or W*H) as an aspect, or null if it isn't two numbers. */
function aspect(size: string): number | null {
  const m = /^\s*(\d+)\s*[x*]\s*(\d+)\s*$/i.exec(size)
  return m ? Number(m[1]) / Number(m[2]) : null
}

/** A typed size scaled by a factor (the ÷2 / ×2 satellites): both sides keep
 *  the aspect and land on the FIT_MULT grid — radiance truncates to the
 *  model's own multiple at submit, so the 32 grid is honest for every current
 *  model. Null when the field isn't a WxH yet, or the result would leave the
 *  typed gate (a side under one grid step, or past 2-4 digits). */
function scaleSize(size: string, factor: 2 | 0.5): string | null {
  const m = /^\s*(\d+)\s*[x*]\s*(\d+)\s*$/i.exec(size)
  if (!m) return null
  const snap = (n: number) => Math.round((n * factor) / FIT_MULT) * FIT_MULT
  const w = snap(Number(m[1]))
  const h = snap(Number(m[2]))
  if (w < FIT_MULT || h < FIT_MULT || w > SIZE_SIDE_MAX || h > SIZE_SIDE_MAX) return null
  return `${w}x${h}`
}

/** The frame chips for one composer state: a video model's list, an edit's
 *  budget-sized ladder, or the generation list. Identity matters — a change
 *  of list is what retunes the size field (see refit). */
function framesFor(rm: GenRowModel, kind: 'image' | 'video' | null, editing: boolean, bound: number, refs = 1, cheap = 0): { ratio: string; size: string }[] {
  if (kind === 'video') return SIZES.video
  return editing ? editFrames(rm, bound, refs, cheap) : SIZES.image
}

/** A frame that fits one model/list is often illegal on another, so a change
 *  of kind or mode retunes the size: keep it if it is a frame of the new list,
 *  else take that list's rung for the same aspect, else its 16:9. Null = leave
 *  it alone. */
function refit(size: string, frames: { ratio: string; size: string }[]): string | null {
  if (frames.some(p => p.size === size.trim())) return null
  const a = aspect(size)
  const same =
    a == null
      ? undefined
      : frames.find(p => {
          const [w, h] = p.size.split('x').map(Number)
          return Math.abs(w / h - a) < 1e-6
        })
  return (same ?? frames.find(p => p.ratio === '16:9') ?? frames[0]).size
}

/** The composer's one-line note: the hardcoded per-model facts plus what the
 *  config and radiance say about the model in hand — including whether it can
 *  take pictures at all, and what an edit's frame fits. */
function noteFor(
  rm: GenRowModel,
  resolved: string,
  info: GenModelInfo | undefined,
  editing: boolean,
  refs: number,
  need: number | null,
  seats: string[],
): string {
  const parts: string[] = []
  if (MODEL_NOTES[resolved]) parts.push(MODEL_NOTES[resolved])
  if (info) {
    if (info.kind === 'image') {
      if (info.edits === false) parts.push('text only — radiance answers 501 on /v1/images/edits')
      else if (info.edits === null) parts.push('edits unverified — this slot has not answered /v1/models yet')
      if (info.mlen) {
        // WHERE it will draw: the same routing the scheduler will apply.
        const cost = `${refs} picture${refs > 1 ? 's' : ''} cost ${refs * rm.ref_rows}`
        const here = seats.join('/')
        if (need != null && info.mlen_min > 0 && need > info.mlen_min) {
          // here empty = every seat bounds the model and none covers the pass —
          // create refuses it, so say so instead of naming a seat that isn't one
          parts.push(
            here
              ? `${need} rows${editing ? ` (${cost})` : ''} — only ${here} takes that pass (${info.mlen_min} bounds the others)`
              : `${need} rows${editing ? ` (${cost})` : ''} — no slot takes that pass (the longest bound is ${info.mlen} rows)`,
          )
        } else {
          parts.push(
            `${need ?? info.mlen} rows${editing ? ` (${cost})` : ''} — ${here || 'any slot'} can draw it`,
          )
        }
      } else if (editing) {
        parts.push('edits')
      }
    }
  }
  return parts.join(' · ')
}

// The composer survives a reload (the prompt you were writing is the one
// thing worth keeping) and survives a submit (the same prompt twice is a
// perfectly valid thing to want).
interface Draft {
  model: string
  prompt: string
  negative: string // '' = send none (draftPayload)
  size: string
  seed: string
  seconds: string
  /** a video job's conditioning mode (VIDEO_MODES; t2v = plain text → video) */
  vmode: GenVideoMode
  upscale: boolean // latent upscaler on (video models with one — LATENT_UPSCALES)
  enhance: boolean | null // null → the settings' default
  /** auto-tag the finished picture (null → the settings' default) */
  autotag: boolean | null
  variant: string // '' = the settings' "default" prompt set
  autoFit: boolean // size holds the auto-fit — sent with `fit: true`, create verifies it
  saved: boolean // queue it pinned (the gallery's ★ — it outlives the GC)
  /** fan the prompt out to every image model instead of the one picked */
  sweep: boolean
  shots: number // samples per model in a sweep
  /** tags typed at the composer — the record is BORN with them (create takes
   *  the list), so a run of related pictures is tagged once, up front. Like the
   *  pin, it survives a submit: the same tags twice is a thing to want. */
  tags: string[]
}
const DRAFT_KEY = 'panel.gen.draft'
const BLANK: Draft = { model: '', prompt: '', negative: '', size: '1344x768', seed: '-1', seconds: '5', vmode: 't2v', upscale: false, enhance: null, autotag: null, variant: '', autoFit: false, saved: false, sweep: false, shots: 2, tags: [] }

function loadDraft(): Draft {
  try {
    const raw = localStorage.getItem(DRAFT_KEY)
    return raw ? { ...BLANK, ...(JSON.parse(raw) as Partial<Draft>) } : BLANK
  } catch {
    return BLANK
  }
}

// ── the media a job reads (composer state, never the draft) ────────────────
// `dataUrl` is what gets posted (a data: URL, as the gen endpoints take it).
// Held in React state, not the persisted draft: base64 would eat the
// localStorage quota.
interface Source {
  key: string
  name: string
  size: number
  mime: string
  dataUrl: string
  /** the mask marks what may change (its alpha), on the FIRST picture */
  mask?: boolean
  /** a clip — a v2v job's source video (not a picture: no decoded size) */
  clip?: boolean
  /** remixed from this stored artifact */
  from?: string
  /** decoded pixel size (absent when the browser cannot draw it); the mask's
   *  door compares it against the first picture's */
  w?: number
  h?: number
}

// radiance's reference-picture cap and formats; the per-picture size cap is
// SRC_MAX_BYTES (gen.ts — mirrors gen_jobs.EDIT_INPUT_MAX_BYTES).
const SRC_MAX = 10
const SRC_TYPES = ['image/png', 'image/jpeg', 'image/webp']
// a mask is the alpha-having subset (a jpeg mask decodes fully opaque and
// would repaint nothing — the server refuses it the same way)
const SRC_MASK_TYPES = ['image/png', 'image/webp']
// a source clip (v2v): gen_jobs.CLIP_MIMES; the cap is gen.ts's mirror of
// gen_jobs.CLIP_MAX_BYTES
const SRC_CLIP_TYPES = ['video/mp4', 'video/webm']
const SRC_ACCEPT = SRC_TYPES.join(',')
const SRC_MASK_ACCEPT = SRC_MASK_TYPES.join(',')
const SRC_CLIP_ACCEPT = SRC_CLIP_TYPES.join(',')

/** The JPEG's EXIF orientation (tag 0x0112, IFD0): 2-8 = the stored pixels
 *  are flipped/rotated for display, 0 = no tag (or not parseable — a
 *  truncated header stands down and the stored pixels rule). Header-only;
 *  only a jpeg is parsed (a webp can embed EXIF — it stands down, the stored
 *  pixels rule). */
async function jpegOrientation(file: File): Promise<number> {
  // a jpeg's EXIF APP1 can carry a thumbnail, so the walk reads the whole
  // file — non-jpegs never pay it
  if (file.type !== 'image/jpeg') return 0
  let b: Uint8Array
  try {
    b = new Uint8Array(await file.arrayBuffer())
  } catch {
    return 0
  }
  if (b.length < 4 || b[0] !== 0xff || b[1] !== 0xd8) return 0
  const u16 = (i: number) => (b[i] << 8) | b[i + 1]
  let i = 2
  while (i + 3 <= b.length) {
    // 0xFF fill may precede a marker — the server's walker (image_size) skips them too
    while (i < b.length && b[i] === 0xff) i++
    if (i + 3 > b.length) return 0
    const m = b[i]
    i++
    if (m === 0x01 || (m >= 0xd0 && m <= 0xd9)) return 0 // TEM / RSTn / EOI: no length segment
    if (m === 0xda) return 0 // SOS: the scan data has no markers of interest
    const len = u16(i)
    if (len < 2 || i + len > b.length) return 0
    if (m === 0xe1 && len > 9 && b[i + 2] === 0x45 && b[i + 3] === 0x78 && b[i + 4] === 0x69 && b[i + 5] === 0x66 && b[i + 6] === 0 && b[i + 7] === 0) {
      const t = i + 8
      const le = b[t] === 0x49 // "II"; "MM" is big-endian
      const r16 = (o: number) => (le ? b[t + o] | (b[t + o + 1] << 8) : (b[t + o] << 8) | b[t + o + 1])
      const r32 = (o: number) =>
        le
          ? b[t + o] | (b[t + o + 1] << 8) | (b[t + o + 2] << 16) | (b[t + o + 3] << 24)
          : (b[t + o] << 24) | (b[t + o + 2] << 16) | (b[t + o + 1] << 8) | b[t + o + 3]
      if (r16(2) === 42) {
        const off = r32(4)
        if (off >= 0 && off + 2 <= b.length - t) {
          const n = r16(off)
          for (let k = 0; k < n; k++) {
            const e = off + 2 + k * 12
            if (e + 10 > b.length - t) break // an entry's value ends at e+9
            if (r16(e) === 0x0112) return r16(e + 8)
          }
        }
      }
    }
    i += len
  }
  return 0
}

/** The browser shows an EXIF-rotated jpeg rotated (image-orientation), but
 *  radiance — and the mask-size door — read the STORED pixels: such a file
 *  would come back turned, and a mask at the displayed size would never
 *  match its header. Bake the displayed orientation into the pixels (same
 *  size, one re-encode; a re-encode past the per-picture cap stands down and
 *  the stored bytes rule, as before). */
async function bakeOrientation(file: File, img: HTMLImageElement): Promise<{ dataUrl: string; size: number } | null> {
  try {
    const or = await jpegOrientation(file)
    if (or < 2) return null
    const c = document.createElement('canvas')
    c.width = img.naturalWidth
    c.height = img.naturalHeight
    c.getContext('2d')!.drawImage(img, 0, 0)
    const blob: Blob | null = await new Promise(res => c.toBlob(res, 'image/jpeg', 0.92))
    if (!blob || blob.size > SRC_MAX_BYTES) return null
    const dataUrl = await new Promise<string>((res, rej) => {
      const f = new FileReader()
      f.onload = () => res(String(f.result))
      f.onerror = () => rej(new Error('re-encode failed'))
      f.readAsDataURL(blob)
    })
    return { dataUrl, size: blob.size }
  } catch {
    return null // a bake that fails anywhere keeps the stored bytes
  }
}

function readSource(file: File, mask: boolean): Promise<Source> {
  return new Promise((resolve, reject) => {
    if (!SRC_TYPES.includes(file.type)) {
      reject(new Error(`${file.name}: not a png, jpeg or webp picture`))
      return
    }
    if (file.size > SRC_MAX_BYTES) {
      reject(new Error(`${file.name}: ${(file.size / 1048576).toFixed(1)} MiB — a picture is at most 16 MiB`))
      return
    }
    const fr = new FileReader()
    fr.onload = () => {
      // the decoded pixel size rides along (the mask's door compares it to the
      // first picture's); a picture the browser cannot decode still attaches —
      // without w/h the check stands down.
      const base = { key: `${file.name}-${file.size}-${crypto.randomUUID?.() ?? Math.random()}`, name: file.name, size: file.size, mime: file.type, dataUrl: String(fr.result), mask }
      const img = new Image()
      img.onload = () => {
        const dims = { w: img.naturalWidth, h: img.naturalHeight }
        // a mask is png/webp (the jpeg that could carry EXIF is refused as a
        // mask); a picture's displayed orientation is baked into the pixels,
        // so its header matches what is shown
        void (mask ? Promise.resolve(null) : bakeOrientation(file, img)).then(baked =>
          resolve(baked ? { ...base, ...dims, dataUrl: baked.dataUrl, size: baked.size } : { ...base, ...dims }),
        )
      }
      img.onerror = () => resolve(base)
      img.src = String(fr.result)
    }
    fr.onerror = () => reject(new Error(`${file.name}: could not be read`))
    fr.readAsDataURL(file)
  })
}

/** A stored input (a remix's source) → the same shape, so one code path posts
 *  it. A dead URL (age GC, a deleted record) throws — the caller says so
 *  rather than queueing an edit with a missing picture. */
async function fetchSource(url: string, mask: boolean, mime?: string): Promise<Source> {
  const r = await fetch(url)
  if (r.status === 401) return unauthorized(r)
  sessionBack() // any non-401 answer proves the session is alive — banner down
  if (!r.ok) throw new Error(`${url}: ${r.status}`)
  const blob = await r.blob()
  const name = url.split('/').pop() ?? 'picture'
  // the record's mime wins over the transport's: the panel stored exactly
  // these bytes under exactly that type
  const type = mime || blob.type || 'image/png'
  const file = new File([blob], name, { type })
  const src = type.startsWith('video/') ? await readClip(file) : await readSource(file, mask)
  return { ...src, from: url }
}

/** A source clip (a v2v job's input): its own formats and cap, no size decode. */
function readClip(file: File): Promise<Source> {
  return new Promise((resolve, reject) => {
    if (!SRC_CLIP_TYPES.includes(file.type)) {
      reject(new Error(`${file.name}: a clip is an mp4 or webm`))
      return
    }
    if (file.size > SRC_CLIP_MAX_BYTES) {
      reject(
        new Error(
          `${file.name}: ${(file.size / 1048576).toFixed(1)} MiB — a source clip is at most ${SRC_CLIP_MAX_BYTES / 1048576} MiB`,
        ),
      )
      return
    }
    const fr = new FileReader()
    fr.onload = () =>
      resolve({
        key: `${file.name}-${file.size}-${crypto.randomUUID?.() ?? Math.random()}`,
        name: file.name,
        size: file.size,
        mime: file.type,
        dataUrl: String(fr.result),
        clip: true,
      })
    fr.onerror = () => reject(new Error(`${file.name}: could not be read`))
    fr.readAsDataURL(file)
  })
}

/** The client's mirror of gen_jobs.video_parts — captions only (create names
 *  the parts and stores them on the record). */
function picParts(mode: GenVideoMode, pics: number): string[] {
  if (mode === 'i2v') return ['first_frame']
  if (mode === 'fl2v') return ['first_frame', 'last_frame']
  return Array.from({ length: pics }, (_, i) => `ref_image_${i + 1}`)
}

/** The attached media a mode still reads: up to its picture and clip caps,
 *  never a mask. */
function fitMode(mode: GenVideoMode, list: Source[]): Source[] {
  const spec = VIDEO_MODE[mode]
  let n = 0
  let c = 0
  return list.filter(s => {
    if (s.clip) return ++c <= spec.clips[1]
    if (s.mask) return false
    return ++n <= spec.pics[1]
  })
}

/** A chip's preview; a picture that will not decode collapses to a
 *  placeholder rather than a broken-image glyph. */
function SrcPreview({ src }: { src: Source }) {
  const [bad, setBad] = useState(false)
  if (src.clip)
    return bad ? (
      <span className="noimg">no preview</span>
    ) : (
      <video className="clip" src={src.dataUrl} muted playsInline onError={() => setBad(true)} />
    )
  return bad ? <span className="noimg">no preview</span> : <img src={src.dataUrl} alt="" onError={() => setBad(true)} />
}

const kibi = (n: number) => (n < 1024 * 1024 ? `${Math.max(1, Math.round(n / 1024))} KiB` : `${(n / 1048576).toFixed(1)} MiB`)

// ── status strip ────────────────────────────────────────────────────────────

function GenBar({ o, onSettings, onTab }: { o: GenOverview; onSettings: () => void; onTab?: (t: Tab) => void }) {
  const run = o.active.filter(j => j.state === 'running' || j.state === 'loading' || j.state === 'starting').length
  const enh = o.active.filter(j => j.state === 'enhancing').length
  const queue = o.active.filter(j => j.state === 'queued').length
  const et = o.enhance_target
  const at = o.autotag_target
  return (
    <div className="bar">
      <span className="grp">
        {run > 0 && (
          <span className="c ok">
            <i />
            {run} running
          </span>
        )}
        {enh > 0 && (
          <span className="c" title="the rewrite is running on the enhance target">
            <i />
            {enh} enhancing
          </span>
        )}
        {queue > 0 && (
          <span className="c">
            <i />
            {queue} queued
          </span>
        )}
        {run + queue + enh === 0 && <span className="c idle">queue empty</span>}
      </span>
      <span className="div" />
      <span className="grp">
        {o.slots.map((s: GenSlot) => (
          <span
            key={s.name}
            className={`slot s-${s.status.busy ? 'busy' : s.running ? 'up' : s.status.state === 'blocked' ? 'blocked' : 'down'}`}
            title={
              s.status.busy
                ? `${s.name} — a job is in flight`
                : s.running
                  ? `${s.name} — up, idle (model resident)`
                  // the idle-yield a start would perform (the old slots table's
                  // "down · yields N" — the bar chip is too small for the text)
                  : `${s.name} — down · ${
                      s.status.blockers.length
                        ? `blocked: ${s.status.blockers.join(' · ')}`
                        : s.status.stops.length
                          ? `a start would stop: ${s.status.stops.join(', ')} (idle)`
                          : 'cards free'
                    }`
            }
          >
            <i />
            {s.display.replace(/^Gen /, '')}
          </span>
        ))}
        {onTab && (
          <button className="mini" onClick={() => onTab('GPUs')} title="GPU pool — cards, starts, lanes">
            pool ↗
          </button>
        )}
      </span>
      <span className="sp" />
      <button
        className={`tgt${at.ok ? (at.running ? ' ok' : '') : ' err'}`}
        onClick={onSettings}
        title={at.ok ? `auto-tagging reads pictures on ${at.instance} · ${at.model}` : at.reason || 'auto-tag target misconfigured'}
      >
        auto-tag {at.ok ? `${at.model}${at.running ? '' : ' (asleep)'}` : '· broken'}
      </button>
      <button
        className={`tgt${et.ok ? (et.running ? ' ok' : '') : ' err'}`}
        onClick={onSettings}
        title={et.ok ? `enhancement runs on ${et.instance} · ${et.model}` : et.reason || 'enhance target misconfigured'}
      >
        enhance {et.ok ? `${et.model}${et.running ? '' : ' (asleep)'}` : '· broken'}
      </button>
      <button onClick={onSettings}>settings</button>
    </div>
  )
}

// ── composer ────────────────────────────────────────────────────────────────

function Composer({
  o,
  draft,
  setDraft,
  srcs,
  setSrcs,
  running,
  onSubmit,
}: {
  o: GenOverview
  draft: Draft
  setDraft: (d: Draft) => void
  /** an edit's source pictures (composer state — see the Source note) */
  srcs: Source[]
  setSrcs: (s: Source[]) => void
  running: boolean
  onSubmit: () => Promise<string | null>
}) {
  const [err, setErr] = useState<string | null>(null)
  const [flash, setFlash] = useState<string | null>(null)
  const [drag, setDrag] = useState(false)
  // the mask painter modal
  const [paint, setPaint] = useState(false)
  const ta = useRef<HTMLTextAreaElement>(null)
  const fileIn = useRef<HTMLInputElement>(null)
  const maskIn = useRef<HTMLInputElement>(null)
  const clipIn = useRef<HTMLInputElement>(null)
  const flashTimer = useRef<number | null>(null)

  const { imageModels, videoModels, editModels, effective, kind, resolved, purpose } = resolveModel(o, draft.model)
  const info = resolved ? o.models[resolved] : undefined
  // the media a job reads: pictures (an edit's sources / a video's frames and
  // references), one mask (an edit's) and the clips (a v2v job's sources)
  const refs = srcs.filter(s => !s.mask && !s.clip)
  const mask = srcs.find(s => s.mask)
  const clips = srcs.filter(s => s.clip)
  /** what the model radiance says about pictures: false = "text only", null
   *  = "never probed" — not "cannot", so the attach stays open */
  const canEdit = kind === 'image' && info?.edits !== false
  // a mode is a video job's conditioning — it means nothing on any other kind
  // (the payload mirrors this)
  const vmode: GenVideoMode = kind === 'video' ? draft.vmode : 't2v'
  const vspot = VIDEO_MODE[vmode]
  const cond = kind === 'video' && vmode !== 't2v'
  const picMax = cond ? vspot.pics[1] : SRC_MAX
  /** the mode's required media is not all attached */
  const needMedia = cond && (refs.length < vspot.pics[0] || clips.length < vspot.clips[0])
  const needWhat = [
    refs.length < vspot.pics[0] ? `${vspot.pics[0]} picture${vspot.pics[0] === 1 ? '' : 's'} (${refs.length} attached)` : '',
    clips.length < vspot.clips[0] ? `${vspot.clips[0]} source clip${vspot.clips[0] === 1 ? '' : 's'}` : '',
  ]
    .filter(Boolean)
    .join(' and ')
  const editing = kind === 'image' && (refs.length > 0 || purpose === 'edit')
  // a sweep fans the prompt out to every image model — it is an image job's
  // dispatch (the server refuses a video model's fields), so a stale draft that
  // turned it on over a video model queues nothing of the sort
  const sweep = kind === 'image' && draft.sweep
  // One picture is assumed the moment the edit purpose is chosen with nothing
  // attached yet (submit stays disabled until one is). The model can be bound
  // differently per slot, so two lines matter: what the CHEAPEST seat takes and
  // what the LONGEST BOUNDED one takes (an unbounded seat takes any pass).
  const rm = o.row_model ?? RM0
  const big = info?.mlen ?? 0
  const cheap = info?.mlen_min ?? 0
  const nrefs = Math.max(1, refs.length)
  const frames = framesFor(rm, kind, editing, big, nrefs, cheap)
  const rows = latentRows(rm, draft.size)
  const need = rows == null ? null : passRows(rm, rows, editing ? nrefs : 0)
  const seats = seatsFor(o, resolved, need)
  const only = rows != null && cheap > 0 && need != null && need > cheap
  // create's routing check, mirrored: a pass is refused only when EVERY seat
  // bounds the model and none covers it (an unbounded seat takes any pass).
  const seatBounds = resolved ? o.slots.filter(s => resolved in s.models).map(s => s.mlens[resolved] ?? 0) : []
  const noSeat = (n: number) => seatBounds.length > 0 && seatBounds.every(b => b > 0 && n > b)
  /** no slot's pass covers it: create refuses this, and says it up front here */
  const over = rows != null && need != null && noSeat(need)
  const overLabel = `${draft.size}${refs.length ? ` + ${refs.length} picture${refs.length > 1 ? 's' : ''}` : ''} = ${need} rows > ${big} — no slot gives ${resolved} that pass`
  // The model's own largest image in pixels (its slot config's
  // image-gen-max-pixels; 0 = not fully declared) — the second "400 at
  // submit" door, the seats' row budgets being the first.
  const maxPx = info?.max_px ?? 0
  const maxPxMP = Math.round((maxPx / 1048576) * 10) / 10
  // The frame fits the seats' row budgets but outruns the MODEL's own
  // largest image: create takes it (radiance is the pixel authority) — the
  // mark is "it 400s at submit", not "the door refuses it".
  const sizeM = /^\s*(\d+)\s*[x*]\s*(\d+)\s*$/i.exec(draft.size)
  const sizeArea = sizeM ? Number(sizeM[1]) * Number(sizeM[2]) : null
  // The shape gate's mark on the TYPED size (gen_jobs.SIZE_RE: 2-4 digit
  // sides) — a size outside it is a create refusal: the gate, not
  // radiance's submit, says no
  const sizeTyped =
    sizeM != null &&
    sizeM[1].length >= 2 && sizeM[1].length <= 4 &&
    sizeM[2].length >= 2 && sizeM[2].length <= 4
  // The ÷2 / ×2 satellites: the current size scaled both ways (null = the
  // field isn't a WxH yet, or the result would leave the typed gate)
  const half = scaleSize(draft.size, 0.5)
  const dbl = scaleSize(draft.size, 2)
  const overMaxNote =
    kind === 'image' && maxPx > 0 && sizeArea != null && sizeArea > maxPx
      ? {
          text: sizeTyped
            ? `${draft.size} is larger than ${resolved} makes (${maxPxMP} MP max) — radiance 400s it at submit`
            : `${draft.size} is larger than ${resolved} makes (${maxPxMP} MP max) — create refuses the size (2-4 digit sides)`,
          title: sizeTyped
            ? `${draft.size} is ${sizeArea.toLocaleString()} pixels — ${resolved} makes at most ${maxPx.toLocaleString()} (its slot config's image-gen-max-pixels) — create takes it; radiance 400s it at submit naming the pixels`
            : `${draft.size} is ${sizeArea.toLocaleString()} pixels — ${resolved} makes at most ${maxPx.toLocaleString()} (its slot config's image-gen-max-pixels) — and the size gate wants 2-4 digit sides, so create refuses it first`,
        }
      : null
  const note = noteFor(rm, resolved, info, editing, editing ? nrefs : 0, need, seats)
  // The FIRST picture's own size as a frame — the img chip: the edit comes
  // back at the source's resolution (create defaults a size-less edit to the
  // same thing; here it is one tap). Absent until a picture decodes with a
  // size, and priced like a ladder chip (the same over/far marks).
  const firstRef = refs[0]
  const imgSize = editing && firstRef?.w && firstRef?.h ? `${firstRef.w}x${firstRef.h}` : null
  const imgRows = imgSize ? latentRows(rm, imgSize) ?? 0 : null
  const imgNeed = imgRows == null ? null : passRows(rm, imgRows, nrefs)
  const imgBad = imgNeed != null && noSeat(imgNeed)
  const imgFar = !imgBad && imgNeed != null && cheap > 0 && imgNeed > cheap
  // The source's OWN size outruns the model's largest image: the seats' ROW
  // budgets take it, radiance 400s it at submit — the same dead end as
  // `over`, one door later (the same mark; the tooltip says which door).
  const imgMax = !imgBad && maxPx > 0 && !!firstRef?.w && !!firstRef?.h && firstRef.w * firstRef.h > maxPx
  // The shape gate's mark on the source's own size: a 5-digit side (or a
  // one-digit one) is a create refusal when typed — the gate, not
  // radiance's submit, says no
  const imgTyped =
    !!firstRef?.w && !!firstRef?.h && firstRef.w >= 10 && firstRef.w <= 9999 && firstRef.h >= 10 && firstRef.h <= 9999
  // a masked edit resamples the picture and its mask to the frame together: another
  // aspect stretches both (why the fit chips are hidden while a mask is attached).
  // The fits are not "another aspect" — the source's aspect on the 32 grid: their
  // small deviation from it is quantization, not a stretch
  const srcA = firstRef?.w && firstRef?.h ? firstRef.w / firstRef.h : null
  const sizeA = aspect(draft.size)
  const sizeNorm = draft.size.replace(/\s+/g, '').toLowerCase().replace('*', 'x')
  const isFit = [big, cheap].some(b => {
    const f = b > 0 ? fitSize(rm, firstRef?.w ?? 0, firstRef?.h ?? 0, b, nrefs, info?.max_px ?? 0) : null
    return f != null && sizeNorm === `${f.w}x${f.h}`
  })
  const stretch =
    mask && imgSize && srcA != null && sizeA != null && !isFit && Math.abs(sizeA - srcA) > 1e-3
      ? `${draft.size} is another aspect than the masked picture (${imgSize}) — the picture and its mask are stretched to the frame together`
      : null
  // THE FIT CHIPS (edit, no mask, first picture decoded): the LARGEST frame
  // at the attached picture's aspect the longest / the cheap seat serves —
  // the auto-fit (create does the same server-side) and the deliberate
  // downscale. Hidden with a mask: any other size STRETCHES the picture.
  const fitLong =
    editing && !mask && firstRef?.w && firstRef?.h ? fitSize(rm, firstRef.w, firstRef.h, big, nrefs, info?.max_px ?? 0) : null
  const fitCheap =
    editing && !mask && firstRef?.w && firstRef?.h ? fitSize(rm, firstRef.w, firstRef.h, cheap, nrefs, info?.max_px ?? 0) : null
  const fitNeed = (f: { w: number; h: number }) => passRows(rm, latentRows(rm, `${f.w}x${f.h}`) ?? 0, nrefs)
  // the chip's label is the seat the size is FITTED TO (that bound's hosts),
  // not every seat the pass would fit (the long seat takes the cheap pass too)
  const seatsAtBound = (bound: number) =>
    o.slots
      .filter(s => resolved && resolved in s.models && (s.mlens[resolved] ?? 0) === bound)
      .sort((a, b) => a.display.localeCompare(b.display))
      .map(s => s.display.replace(/^Gen /, ''))
  const fitLongSeats = fitLong ? seatsAtBound(big) : []
  const fitCheapSeats = fitCheap ? seatsAtBound(cheap) : []
  const pMode = kind ? promptMode(kind, editing, vmode) : null
  const variants = resolved && pMode ? promptVariants(o, resolved, pMode) : []
  const effVariant = effVariantOf(variants, draft.variant)
  // the enhance step's strict lookup: (model, variant, mode) — the mode is the
  // job's shape (pictures make it an edit), the variant the picked set
  const configured = !!resolved && !!pMode && promptSet(o, resolved, pMode, effVariant)
  const enhanceOn = draft.enhance ?? o.enhance.enabled
  // the auto-tag post-pass: images only (a video has no picture to read tags
  // from), and the target's own health gates the toggle the same way a missing
  // prompt gates the enhancer's
  const atTarget = o.autotag_target
  const autotagOn = kind === 'image' && (draft.autotag ?? o.autotag.enabled) && atTarget.ok
  // this set's reply is the {positive, negative} JSON
  const replyJson = enhanceOn && configured && !!resolved && !!pMode && promptJson(o, resolved, pMode, effVariant)

  const patch = (p: Partial<Draft>) => setDraft({ ...draft, ...p })

  /** A tag typed here rides the CREATE body, so the composer keeps to the
   *  server's name rule: a name create would 400 on is refused before the
   *  queue button rather than as a failed job. */
  function addTag(name: string) {
    if (draft.tags.includes(name)) return
    if (!TAG_NAME_RE.test(name)) {
      setErr(`#${name} is not a tag name`)
      return
    }
    setErr(null)
    patch({ tags: [...draft.tags, name] })
  }

  function say(msg: string | null) {
    setFlash(msg)
    // the previous message's timer would clear this one early
    if (flashTimer.current != null) window.clearTimeout(flashTimer.current)
    flashTimer.current = msg ? window.setTimeout(() => setFlash(null), 4000) : null
  }

  /** Attach pictures. The first one retunes the frame (an edit pays for its
   *  reference picture out of the frame's row budget); a video mode caps the
   *  list at what the mode reads. */
  async function addPics(files: File[]) {
    if (!files.length) return
    setErr(null)
    if (!canEdit && !cond) {
      setErr(`${resolved} reads no pictures — pick an edit-capable model`)
      return
    }
    const room = picMax - refs.length
    if (room <= 0) {
      setErr(
        cond
          ? `${vmode} reads ${picMax} picture${picMax === 1 ? '' : 's'} — remove one first`
          : `an edit takes ${picMax} pictures — remove one first`,
      )
      return
    }
    const take = files
      .filter(f => !srcs.some(s => !s.mask && !s.clip && s.name === f.name && s.size === f.size))
      .slice(0, room)
    if (!take.length) return
    const first = refs.length === 0
    try {
      const got = await Promise.all(take.map(f => readSource(f, false)))
      setSrcs([...srcs, ...got])
      if (first) {
        const nr = refs.length + take.length
        // THE AUTO-FIT (create does the same server-side): the first
        // picture's own size is the default — when its pass fits NO seat, or
        // it outruns the model's own largest image, the default is the fit:
        // the largest frame the longest seat takes at the picture's aspect.
        // Never with a mask (another size stretches the picture).
        const f = got[0]
        let size: string | null = null
        let autoFit = false
        if (f.w && f.h && !mask && kind === 'image') {
          const srcRows = latentRows(rm, `${f.w}x${f.h}`)
          const srcNeed = srcRows == null ? null : passRows(rm, srcRows, nr)
          const overMax = srcNeed != null && (noSeat(srcNeed) || (maxPx > 0 && f.w * f.h > maxPx))
          if (overMax) {
            const fit = fitSize(rm, f.w, f.h, big, nr, maxPx)
            if (fit) {
              size = `${fit.w}x${fit.h}`
              autoFit = true
            }
          }
        }
        if (!size) size = refit(draft.size, framesFor(rm, kind, true, big, nr, cheap))
        if (size) patch({ size, autoFit })
      }
      if (take.length < files.length)
        setErr(`${files.length - take.length} picture(s) skipped (${picMax} a request, or already attached)`)
    } catch (e) {
      setErr(String(e instanceof Error ? e.message : e))
    }
  }

  /** A v2v job's source clips (up to the mode's cap). */
  async function addClips(files: File[]) {
    if (!files.length) return
    setErr(null)
    if (vspot.clips[1] === 0) {
      setErr(`${vmode} reads no clips — pick v2v`)
      return
    }
    const room = vspot.clips[1] - clips.length
    if (room <= 0) {
      setErr(`v2v takes ${vspot.clips[1]} clips — remove one first`)
      return
    }
    const take = files
      .slice(0, room)
      .filter(f => !clips.some(s => s.name === f.name && s.size === f.size))
    if (!take.length) return
    try {
      setSrcs([...srcs, ...(await Promise.all(take.map(readClip)))])
      if (take.length < files.length) setErr(`${files.length - take.length} clip(s) skipped (${vspot.clips[1]} a job, or already attached)`)
    } catch (e) {
      setErr(String(e instanceof Error ? e.message : e))
    }
  }

  /** A dropped file is a picture or a clip by its type. */
  function addDropped(files: File[]) {
    const vids = files.filter(f => f.type.startsWith('video/'))
    const pics = files.filter(f => !f.type.startsWith('video/'))
    if (vids.length) void addClips(vids)
    if (pics.length) void addPics(pics)
  }

  /** A mode change keeps the media that still fits it and says what it dropped. */
  function pickMode(next: GenVideoMode) {
    patch({ vmode: next })
    const keep = fitMode(next, srcs)
    if (keep.length !== srcs.length) {
      setSrcs(keep)
      setErr(`${next} dropped ${srcs.length - keep.length} of the ${srcs.length} attached — ${VIDEO_MODE[next].hint}`)
    }
  }

  /** One mask slot: it belongs to the FIRST picture, so a second one replaces
   *  the first rather than joining the list the model never reads. */
  async function addMask(files: File[]) {
    if (!files.length) return
    setErr(null)
    if (!refs.length) {
      setErr('a mask belongs to a picture — attach that picture first')
      return
    }
    const f = files[0]
    if (!SRC_MASK_TYPES.includes(f.type)) {
      setErr(`${f.name}: a mask is a png or webp (its alpha is what the model reads)`)
      return
    }
    try {
      const m = await readSource(files[0], true)
      // the door radiance enforces at submit, asked of the browser first — a
      // mismatch would cost a slot start to 400
      const first = refs[0]
      if (m.w != null && first.w != null && (m.w !== first.w || m.h !== first.h)) {
        setErr(`${m.name}: a mask must be the first picture's size (${m.w}x${m.h} ≠ ${first.w}x${first.h}) — radiance compares them, it does not resample`)
        return
      }
      setSrcs([...refs, m])
    } catch (e) {
      setErr(String(e instanceof Error ? e.message : e))
    }
  }

  /** A painting becomes the first picture's mask (replacing any attached one),
   *  and the frame follows to the picture's own aspect when it was another —
   *  picture and mask resample to the frame together. */
  function applyMask(p: Painted) {
    const first = refs[0]
    if (!first) return
    const m: Source = {
      key: `mask-${crypto.randomUUID?.() ?? Math.random()}`,
      name: `${first.name.replace(/\.[^.]+$/, '')}-mask.png`,
      size: p.bytes,
      mime: p.mime,
      dataUrl: p.dataUrl,
      mask: true,
      w: p.w,
      h: p.h,
    }
    setSrcs([...refs, m])
    setPaint(false)
    const a = aspect(draft.size)
    // a fit frame stands — it is the picture's aspect on the grid, and the
    // deliberate choice it encodes (auto-fit or a fit chip) is not stale
    if (imgSize && !imgBad && !imgMax && imgTyped && srcA != null && !isFit && (a == null || Math.abs(a - srcA) > 1e-3)) {
      patch({ size: imgSize, autoFit: false })
      say(`${imgSize} — a masked edit keeps its picture's own aspect`)
    } else say('mask applied')
  }

  function drop(src: Source) {
    let next = srcs.filter(s => s.key !== src.key)
    // a mask qualifies the FIRST picture — removing that one (or the last,
    // which re-anchors the list) orphans it, so it goes with its picture
    if (!src.mask && !src.clip && (refs.length === 1 || refs[0].key === src.key)) {
      next = next.filter(s => !s.mask)
    }
    setSrcs(next)
    // the last picture off ⇒ back to a generation: let the frame grow back
    // (image jobs only — a video's frame list never changes with its pictures)
    if (src.mask || src.clip || kind !== 'image') return
    if (next.some(s => !s.mask && !s.clip)) return
    const size = refit(draft.size, framesFor(rm, kind, false, big))
    if (size) patch({ size, autoFit: false })
  }

  async function submit() {
    if (!effective || !draft.prompt.trim()) return
    setErr(null)
    say(null)
    try {
      const out = await onSubmit()
      // a job id shortens to #NNN; a sweep answers with its own summary
      say(out ? (out.startsWith('job-') ? `queued ${shortId(out)}` : out) : 'queued')
      ta.current?.focus()
    } catch (e) {
      if (!(e instanceof Unauthorized)) setErr(String(e instanceof Error ? e.message : e))
    }
  }

  const needPic = purpose === 'edit' && refs.length === 0
  // a sweep with no sample count is not queueable (the server's "at least 1")
  const canSubmit =
    !!effective && draft.prompt.trim().length > 0 && !running && !needPic && !needMedia && !(sweep && draft.shots < 1)

  return (
    <div className="card gen-comp">
      <div className="rail">
        <Field label="model" className="w-model">
          <select
            value={effective}
            onChange={e => {
              const next = e.target.value
              const r = resolveModel(o, next)
              const nk = r.kind
              const ni = r.resolved ? o.models[r.resolved] : undefined
              // the frame follows the LIST the new state gets (a purpose key and
              // a model name can be the same class: only a real change retunes)
              const size =
                nk !== kind || (ni?.edits === false && refs.length > 0)
                  ? refit(draft.size, framesFor(rm, nk, nk === 'image' && ni?.edits !== false && refs.length > 0, ni?.mlen ?? 0, Math.max(1, refs.length), ni?.mlen_min ?? 0))
                  : null
              patch({ model: next, enhance: null, ...(size ? { size } : {}) })
              // the media follows the new model: a video model reads it through
              // its mode (t2v reads none, no mode takes a mask), an image model
              // reads it as an edit — unless it reads no pictures at all
              let keep: Source[]
              let why: string
              if (nk === 'video') {
                keep = fitMode(draft.vmode, srcs)
                why =
                  draft.vmode === 't2v'
                    ? `${r.resolved} is a video model — pick a mode to condition it on`
                    : `${r.resolved} reads its media as ${draft.vmode}`
              } else if (ni?.edits === false) {
                keep = []
                why = `${r.resolved} reads no pictures`
              } else {
                keep = srcs.filter(s => !s.clip)
                why = 'a clip only goes to a video model'
              }
              if (keep.length !== srcs.length) {
                setSrcs(keep)
                say(`dropped ${srcs.length - keep.length} of ${srcs.length} attached — ${why}`)
              }
            }}
            disabled={running}
            title={note}
          >
            {o.purposes.image && (
              <option value="image" disabled={imageModels.length === 0}>
                image → {o.purposes.image}
              </option>
            )}
            {o.purposes.video && (
              <option value="video" disabled={videoModels.length === 0}>
                video → {o.purposes.video}
              </option>
            )}
            {o.purposes.edit && (
              <option value="edit" disabled={editModels.length === 0}>
                edit → {o.purposes.edit}
              </option>
            )}
            {imageModels.length > 0 && (
              <optgroup label="image models">
                {imageModels.map(n => (
                  <option key={n} value={n}>
                    {n}
                    {o.models[n]?.edits === true ? ' · edits' : o.models[n]?.edits === null ? ' · edits?' : ''}
                  </option>
                ))}
              </optgroup>
            )}
            {videoModels.length > 0 && (
              <optgroup label="video models">
                {videoModels.map(n => (
                  <option key={n} value={n}>
                    {n}
                  </option>
                ))}
              </optgroup>
            )}
          </select>
        </Field>

        {/* the video's conditioning mode: it decides what the media strip takes
            and which radiance part each file is sent as */}
        {kind === 'video' && (
          <Field
            label="mode"
            className="w-mode"
            title="what the clip conditions on — the media attached below goes as this mode's parts"
          >
            <span className="ratios">
              {VIDEO_MODES.map(m => (
                <button
                  key={m.k}
                  type="button"
                  className={`mini${vmode === m.k ? ' on' : ''}`}
                  disabled={running}
                  title={`${m.k}: ${m.hint}`}
                  onClick={() => pickMode(m.k)}
                >
                  {m.k}
                </button>
              ))}
            </span>
          </Field>
        )}

        <Field label="size" className="w-size" title="WxH — the chips are the frames this model and mode accept">
          <span className="lin">
            <input value={draft.size} onChange={e => patch({ size: e.target.value, autoFit: false })} placeholder="1344x768" disabled={running} />
            <button
              type="button"
              className="mini"
              disabled={running || !half}
              title={half ? `${half} — halve both sides (the aspect is kept)` : 'halve both sides — the field is not a WxH yet'}
              onClick={() => half && patch({ size: half, autoFit: false })}
            >
              ÷2
            </button>
            <button
              type="button"
              className="mini"
              disabled={running || !dbl}
              title={dbl ? `${dbl} — double both sides (the aspect is kept)` : 'double both sides — the field is not a WxH yet'}
              onClick={() => dbl && patch({ size: dbl, autoFit: false })}
            >
              ×2
            </button>
          </span>
        </Field>

        {/* its own field, not satellites of the input: the label row stays one
            line and a custom size simply leaves every chip off */}
        <Field label="aspect" className="w-aspect">
          <span className="ratios">
            {editing && imgSize && imgNeed != null && (
              <button
                type="button"
                className={`mini${draft.size === imgSize ? ' on' : ''}${imgBad || imgMax ? ' over' : imgFar ? ' far' : ''}`}
                title={
                  `${imgSize} — the attached picture's own size (the edit comes back at the source's resolution)${big ? ` · ${imgNeed} rows` : ''}${imgBad ? ` — no slot gives ${resolved} more than ${big}` : imgMax ? ` — larger than ${resolved} makes (at most ${maxPxMP} MP) — ${imgTyped ? 'it queues, then radiance 400s it at submit' : 'create refuses this size (the gate wants 2-4 digit sides)'}` : imgFar ? ` — only ${seatsFor(o, resolved, imgNeed).join('/')} takes this; it parks what is on those cards` : big ? ` · fits ${seatsFor(o, resolved, imgNeed).join('/') || 'any slot'}` : ''}`
                }
                onClick={() => patch({ size: imgSize, autoFit: false })}
              >
                img
              </button>
            )}
            {fitLong && (
              <button
                type="button"
                className={`mini${draft.size === `${fitLong.w}x${fitLong.h}` ? ' on' : ''}${cheap > 0 && fitNeed(fitLong) > cheap ? ' far' : ''}`}
                title={`${fitLong.w}x${fitLong.h} — the largest ${resolved} frame at the attached picture's aspect the longest seat takes · ${fitNeed(fitLong)} rows → ${fitLongSeats.join('/') || 'any slot'}${maxPx > 0 ? ` · the model itself makes at most ${maxPxMP} MP` : ''}${cheap > 0 && fitNeed(fitLong) > cheap ? ` — only the long-pass seat takes this; it parks what is on those cards` : ''}`}
                onClick={() => patch({ size: `${fitLong.w}x${fitLong.h}`, autoFit: true })}
              >
                fit {fitLongSeats.join('/')}
              </button>
            )}
            {fitCheap && (fitCheap.w !== fitLong?.w || fitCheap.h !== fitLong?.h) && (
              <button
                type="button"
                className={`mini${draft.size === `${fitCheap.w}x${fitCheap.h}` ? ' on' : ''}`}
                title={`${fitCheap.w}x${fitCheap.h} — the largest frame at the attached picture's aspect that ${fitCheapSeats.join('/')} takes · ${fitNeed(fitCheap)} rows — a deliberate downscale to the one-card seat(s)`}
                // not the auto-fit's claim: create honors fit:true only for
                // the LONGEST pass's fit — this chip is the cheap one
                onClick={() => patch({ size: `${fitCheap.w}x${fitCheap.h}`, autoFit: false })}
              >
                fit {fitCheapSeats.join('/')}
              </button>
            )}
            {frames.map(p => {
              const r = latentRows(rm, p.size) ?? 0
              const pneed = passRows(rm, r, editing ? nrefs : 0)
              const bad = noSeat(pneed)
              // past the CHEAP SEAT'S BOUND (pneed already pays for the
              // references): only the long-pass slot takes this frame — worth a
              // dot. (An unbounded long-pass seat: "far" = past every BOUNDED
              // seat.)
              const far = !bad && cheap > 0 && pneed > cheap
              return (
                <button
                  key={p.size}
                  type="button"
                  className={`mini${draft.size === p.size ? ' on' : ''}${bad ? ' over' : far ? ' far' : ''}`}
                  title={
                    big
                      ? `${p.size} · ${pneed} rows${bad ? ` — no slot gives ${resolved} more than ${big}` : far ? ` — only ${seatsFor(o, resolved, pneed).join('/')} takes this; it parks what is on those cards` : ` · fits ${seatsFor(o, resolved, pneed).join('/') || 'any slot'}`}`
                      : p.size
                  }
                  onClick={() => patch({ size: p.size, autoFit: false })}
                >
                  {p.ratio}
                </button>
              )
            })}
          </span>
        </Field>

        {kind === 'video' && (
          <Field label="seconds" className="w-num">
            <input type="number" step="0.5" min="1" value={draft.seconds} onChange={e => patch({ seconds: e.target.value })} disabled={running} />
          </Field>
        )}

        <Field label="seed" className="w-seed" title="-1 = a random seed each run">
          <span className="lin">
            <input type="number" value={draft.seed} onChange={e => patch({ seed: e.target.value })} disabled={running} />
            <button
              type="button"
              className="mini"
              title="random seed"
              onClick={() => patch({ seed: String(Math.floor(Math.random() * 2 ** 31)) })}
            >
              ↻
            </button>
          </span>
        </Field>

        {variants.length > 1 && (
          <Field
            label="variant"
            className="w-num"
            title={`which prompt set the enhance step rewrites with — only the sets that carry a ${pMode} prompt for ${resolved} (gen settings)`}
          >
            <select value={effVariant} onChange={e => patch({ variant: e.target.value })} disabled={running}>
              {!variants.includes('default') && <option value="" disabled>pick…</option>}
              {variants.map(v => (
                <option key={v} value={v}>
                  {v}
                </option>
              ))}
            </select>
          </Field>
        )}

        <span className="railtail">
          {kind === 'video' && resolved && LATENT_UPSCALES[resolved] != null && (
            <Toggle
              label="2× upscale"
              checked={draft.upscale}
              disabled={running}
              title={
                'radiance’s latent upscaler: the early steps run at half the size (a quarter of the pixels per step) and the last steps refine at full size — 5 s at 1344×768 went 8.8 → 3.4 min on the 2× R9700 pair'
              }
              onChange={v => patch({ upscale: v })}
            />
          )}
          <Toggle
            label="enhance"
            // honest state: with no prompt configured the job renders as-is
            // (the create path skips the rewrite), so the toggle reads off
            checked={enhanceOn && configured}
            disabled={running || !configured}
            title={
              configured
                ? `rewrite the prompt on ${o.enhance_target.model} with the ${effVariant || 'default'} set’s ${pMode} instruction before rendering${
                    replyJson ? ' and split its {positive, negative} reply' : ''
                  }`
                : `off — ${resolved || 'this model'} has no ${pMode} prompt in its ${effVariant || 'default'} set; the job would render as-is (set one in gen settings)`
            }
            onChange={v => patch({ enhance: v })}
          />
          {kind === 'image' && (
            <Toggle
              label="auto-tag"
              // honest state, like the enhancer's: a broken target would fail
              // the pass, so the toggle cannot claim it
              checked={autotagOn}
              disabled={running || !atTarget.ok}
              title={
                atTarget.ok
                  ? `after the picture exists, ${atTarget.model} SELECTS tags from the gallery's own vocabulary — batches of up to 4, and it yields the instance to anything waiting on it`
                  : atTarget.reason || 'auto-tag target misconfigured'
              }
              onChange={v => patch({ autotag: v })}
            />
          )}
        </span>
      </div>

      {/* the media this job reads: attach by button or by drag, one chip each
          — an edit's pictures (and its mask, of the first picture's size), or
          a video mode's frames / references and, in v2v, the source clips */}
      {(canEdit || cond) && (
        <div
          className={`srcs${drag ? ' drag' : ''}${refs.length ? ' on' : ''}`}
          onDragOver={e => {
            e.preventDefault()
            setDrag(true)
          }}
          onDragLeave={() => setDrag(false)}
          onDrop={e => {
            e.preventDefault()
            setDrag(false)
            void addDropped(Array.from(e.dataTransfer?.files ?? []))
          }}
        >
          {refs.map((s, i) => (
            <figure key={s.key} className="src" title={`${s.name} · ${kibi(s.size)}${s.from ? ` · remixed from ${s.from}` : ''}`}>
              <SrcPreview src={s} />
              <figcaption>{cond ? partLabel(picParts(vmode, refs.length)[i] ?? '', i) : i === 0 ? 'source' : `ref ${i + 1}`}</figcaption>
              <button type="button" title="remove" disabled={running} onClick={() => drop(s)}>
                ✕
              </button>
            </figure>
          ))}
          {mask && (
            <figure className="src mask" title={`${mask.name} · ${kibi(mask.size)} — transparent pixels may change${mask.from ? ` · remixed from ${mask.from}` : ''}`}>
              {/* the thumbnail is the control: it opens the painter */}
              <button
                type="button"
                className="maskedit"
                title={
                  firstRef?.w && firstRef?.h
                    ? 'paint on the first picture — this mask comes back to be refined'
                    : 'the first picture\u2019s size can\u2019t be read — a mask has to be its exact size'
                }
                disabled={running || !firstRef?.w || !firstRef?.h}
                onClick={() => setPaint(true)}
              >
                <SrcPreview src={mask} />
              </button>
              <figcaption>mask</figcaption>
              <button type="button" title="remove" disabled={running} onClick={() => drop(mask)}>
                ✕
              </button>
            </figure>
          )}
          {/* the v2v job's source clips */}
          {clips.map((s, i) => (
            <figure key={s.key} className="src clip" title={`${s.name} · ${kibi(s.size)} — a source clip (the video this one is re-rendered from)${s.from ? ` · remixed from ${s.from}` : ''}`}>
              <SrcPreview src={s} />
              <figcaption>{partLabel(`ref_video_${i + 1}`, i)}</figcaption>
              <button type="button" title="remove" disabled={running} onClick={() => drop(s)}>
                ✕
              </button>
            </figure>
          ))}
          <div className="srcpick">
            <span className="pickrow">
              <button type="button" className="pick" disabled={running || refs.length >= picMax} onClick={() => fileIn.current?.click()} title={`png, jpeg or webp · up to ${picMax} · ≤16 MiB each · or drop them here`}>
                + {cond && (vmode === 'i2v' || vmode === 'fl2v') ? 'frame' : 'picture'}
              </button>
              {kind === 'image' && (
                <>
                  <button
                    type="button"
                    className="pick"
                    disabled={running || !refs.length}
                    onClick={() => maskIn.current?.click()}
                    title={refs.length ? 'a mask: transparent pixels are what the model may change — it must be the first picture\u2019s exact size' : 'attach the picture the mask belongs to first'}
                  >
                    + mask
                  </button>
                  <button
                    type="button"
                    className="pick"
                    disabled={running || !firstRef?.w || !firstRef?.h}
                    onClick={() => setPaint(true)}
                    title={
                      firstRef?.w && firstRef?.h
                        ? `paint the part ${firstRef.name} may change — the mask it makes is the picture's own size (${firstRef.w}x${firstRef.h})`
                        : firstRef
                          ? 'the attached picture\u2019s size can\u2019t be read — a mask has to be its exact size'
                          : 'attach the picture to paint on first (a mask has to be its exact size)'
                    }
                  >
                    paint mask
                  </button>
                </>
              )}
              {vspot.clips[1] > 0 && (
                <button
                  type="button"
                  className="pick"
                  disabled={running || clips.length >= vspot.clips[1]}
                  onClick={() => clipIn.current?.click()}
                  title={`the source clips — the model keeps their motion and beats (mp4 / webm, ≤32 MiB each) · up to ${vspot.clips[1]}`}
                >
                  + clip
                </button>
              )}
              <input
                ref={fileIn}
                type="file"
                accept={SRC_ACCEPT}
                multiple
                hidden
                onChange={e => {
                  void addPics(Array.from(e.target.files ?? []))
                  e.target.value = ''
                }}
              />
              <input
                ref={maskIn}
                type="file"
                accept={SRC_MASK_ACCEPT}
                hidden
                onChange={e => {
                  void addMask(Array.from(e.target.files ?? []))
                  e.target.value = ''
                }}
              />
              <input
                ref={clipIn}
                type="file"
                accept={SRC_CLIP_ACCEPT}
                multiple
                hidden
                onChange={e => {
                  void addClips(Array.from(e.target.files ?? []))
                  e.target.value = ''
                }}
              />
            </span>
            <span className="hint">
              {cond
                ? `${refs.length} picture${refs.length === 1 ? '' : 's'}${vspot.clips[0] ? ` + ${clips.length ? `${clips.length} clip${clips.length === 1 ? '' : 's'}` : 'no clip'}` : ''} · ${vmode}: ${vspot.hint}`
                : refs.length
                  ? `${refs.length} picture${refs.length === 1 ? '' : 's'}${mask ? ' + mask' : ''}${need != null && big ? (over ? ` · ${need} rows — over every slot` : only ? ` · ${need} rows → ${seats.join('/') || 'the long-pass slot'} only` : ` · ${need} rows → ${seats.join('/') || 'any slot'}`) : ''}`
                  : info?.edits === null
                    ? 'drop a picture in to edit — radiance has not confirmed this model reads them yet (its slot has never been up)'
                    : 'drop a picture in to edit — this model reads what you attach (png / jpeg / webp)'}
            </span>
          </div>
        </div>
      )}

      <textarea
        ref={ta}
        rows={2}
        value={draft.prompt}
        placeholder={kind === 'video' ? 'a red fox trotting through a snowy pine forest, snow crunching underfoot' : editing ? 'put a red scarf on the fox' : 'a red fox in fresh snow, morning light'}
        onChange={e => patch({ prompt: e.target.value })}
        onKeyDown={e => {
          if ((e.metaKey || e.ctrlKey) && e.key === 'Enter') {
            e.preventDefault()
            if (canSubmit) void submit()
          }
        }}
      />
      {/* hidden while enhance is on: the rewrite replaces the typed negative
          with its own (the payload still mirrors whatever the draft holds) */}
      {negativeOn(o, resolved || null, kind) && !enhanceOn && (
        <Field
          label="negative"
          className="neg"
          title="radiance’s negative_prompt — what the model should steer away from (empty = send none)"
        >
          <input
            type="text"
            value={draft.negative}
            placeholder="blurry, extra fingers, captions, watermarks"
            disabled={running}
            onChange={e => patch({ negative: e.target.value })}
          />
        </Field>
      )}
      {/* the tags this record is BORN with — the create body carries the list,
          so the gallery filters it from the first render (no second trip) */}
      <Field label="tags" className="tags">
        <TagEntry
          tags={draft.tags}
          vocab={o.tags ?? {}}
          listId="gen-tags-compose"
          busy={running}
          onAdd={addTag}
          onRemove={t => patch({ tags: draft.tags.filter(x => x !== t) })}
        />
      </Field>
      <div className="cfoot">
        {over ? (
          <span className="note warn" title={`${overLabel} (the frame is ${rows} rows, a reference picture ${rm.ref_rows}, the prompt allowance ${rm.prompt_rows}) — create refuses it instead of queueing a job that spends a slot start to fail`}>
            {overLabel}
          </span>
        ) : overMaxNote ? (
          <span className="note warn" title={overMaxNote.title}>
            {overMaxNote.text}
          </span>
        ) : (
          <>
            {/* stretch keeps the rows/seat note — a stretched edit still has to be routed somewhere */}
            {stretch && (
              <span className="note warn" title={`${stretch} — the img chip goes back to the picture's own frame`}>
                {stretch}
              </span>
            )}
            {note && (
              <span className="note" title={note}>
                {resolved} · {note}
              </span>
            )}
          </>
        )}
        {flash && <span className="flash">{flash} ✓</span>}
        <label className="keep" title="save to the gallery — this job is pinned, so it outlives the age GC and the store's count cap">
          <input type="checkbox" checked={draft.saved} disabled={running} onChange={e => patch({ saved: e.target.checked })} />
          keep
        </label>
        {kind === 'image' && (
          <span className="sweeprail" title="the same prompt to EVERY image model, N samples each — one render cannot tell a weak model from an unlucky seed">
            <label className="keep">
              <input type="checkbox" checked={draft.sweep} disabled={running} onChange={e => patch({ sweep: e.target.checked })} />
              sweep
            </label>
            {draft.sweep && (
              <input
                className="shots"
                type="number"
                min={1}
                step={1}
                value={draft.shots || ''}
                disabled={running}
                onChange={e => patch({ shots: Math.max(0, Math.trunc(Number(e.target.value))) })}
              />
            )}
          </span>
        )}
        {err && (
          <span className="banner err gen-err" title={err}>
            {err}
          </span>
        )}
        <button
          className="go"
          disabled={!canSubmit}
          onClick={() => void submit()}
          title={
            needPic
              ? 'an edit needs at least one source picture — attach one'
              : needMedia
                ? `${vmode} needs ${needWhat}`
                : sweep
                  ? `queue the prompt to all ${imageModels.length} image models, ${draft.shots} each — ⌘/ctrl + ⏎`
                  : `queue ${editing ? 'edit' : cond ? vmode : kind} — ⌘/ctrl + ⏎`
          }
        >
          {running ? 'queueing…' : sweep ? `sweep ${imageModels.length}×${draft.shots}` : `queue ${editing ? 'edit' : cond ? vmode : kind ?? 'job'}`}
        </button>
      </div>

      {paint && firstRef && (
        <MaskEditor
          key={firstRef.key}
          src={firstRef}
          mask={mask ?? null}
          onApply={applyMask}
          onRemove={
            mask
              ? () => {
                  drop(mask)
                  setPaint(false)
                }
              : undefined
          }
          onClose={() => setPaint(false)}
        />
      )}
    </div>
  )
}

// ── the gallery ─────────────────────────────────────────────────────────────

function Thumb({ job, big }: { job: GenJob | GenJobCard; big?: boolean }) {
  const a = job.artifact
  // The file can die under a row: a record still in the store is protected (the
  // age GC skips its files), but a trimmed record or a hand `rm` leaves the URL
  // dead. Show that, not a broken image.
  const [gone, setGone] = useState(false)
  // A <video> the browser can't play (an odd codec, a dead file) — the poster
  // stands in when there is one. Never reported as "removed": the file may be
  // fine on the host (the download link still works).
  const [noplay, setNoplay] = useState(false)
  if (!a || gone)
    return (
      <span className="noimg">
        {big ? (gone ? 'artifact removed' : IN_FLIGHT.has(job.state) ? 'rendering…' : 'nothing rendered') : ''}
      </span>
    )
  // Big view: the player itself — the poster is a bonus, not a prerequisite
  // (a video radiance never gave a first frame to is still watchable).
  if (big && job.kind === 'video') {
    if (noplay)
      return a.thumb ? (
        <img className="media" src={a.thumb} alt="" title="this browser cannot play the file — showing its first frame" />
      ) : (
        <span className="noimg" title="the file may still be on the host — use the download link">
          can't play here
        </span>
      )
    return (
      <video
        className="media"
        src={a.url}
        poster={a.thumb ?? undefined}
        controls
        playsInline
        onError={() => setNoplay(true)}
      />
    )
  }
  // A video's thumbnail is best-effort; without one there is no image to show
  // (never the MP4 as an <img> — it would decode-fail and read as "removed").
  // An image falls back to its full file only when it has no thumb (a job
  // stored before thumbs, whose backfill hasn't reached it).
  const src = a.thumb ?? (job.kind === 'video' ? null : a.url)
  if (!src)
    return (
      <span className="noimg" title={`${a.size / 1048576 < 0.1 ? '<0.1' : (a.size / 1048576).toFixed(1)} MiB — no thumbnail`}>
        '▶'
      </span>
    )
  return <img className="media" src={src} alt="" loading="lazy" onError={() => setGone(true)} />
}

/** The card's corner chip: the media a job worked from (an edit's first
 *  picture, or a conditioned video's first part). A dead URL (age GC, a
 *  deleted record) drops the chip. */
function SrcChip({ job }: { job: GenJob | GenJobCard }) {
  const src = job.edit?.images?.[0] ?? job.cond?.parts?.[0]
  const [gone, setGone] = useState(false)
  if (!src || gone) return null
  const n = (job.edit?.images.length ?? 0) + (job.cond?.parts.length ?? 0)
  return (
    <span
      className="jsrc"
      title={`${job.cond ? `${job.cond.mode} from` : 'edited from'} ${n} input${n === 1 ? '' : 's'}${job.edit?.mask ? ' + mask' : ''}`}
    >
      {src.mime.startsWith('video/') ? (
        <video src={src.url} muted playsInline onError={() => setGone(true)} />
      ) : (
        <img src={src.thumb ?? src.url} alt="" loading="lazy" onError={() => setGone(true)} />
      )}
    </span>
  )
}

/** One tag on a card: the same name the modal's editor adds, and a click puts
 *  it in the search box — a bare word is a tag, so that is the query. */
function TagChip({ name, auto, onPick }: { name: string; auto?: boolean; onPick: (name: string) => void }) {
  return (
    <button
      type="button"
      className={`jtag${auto ? ' auto' : ''}`}
      title={`search for the ${name} tag${auto ? ' — the auto-tag pass added it' : ''}`}
      onClick={e => {
        e.stopPropagation()
        onPick(name)
      }}
    >
      {auto && <em>✦</em>}#{name}
    </button>
  )
}

function JobCard({
  job,
  selected,
  onSel,
  onOpen,
  onRemove,
  onSave,
  onTag,
  onSweep,
}: {
  job: GenJob | GenJobCard
  selected: boolean
  onSel: (on: boolean) => void
  onOpen: () => void
  onRemove: () => void
  onSave: (on: boolean) => void
  onTag: (name: string) => void
  /** filter the gallery down to the rest of the sweep */
  onSweep: (id: string) => void
}) {
  const st = STATE[job.state]
  const inf = IN_FLIGHT.has(job.state)
  const negative = negativeOf(job)
  const prog = progressOf(job)
  const eta = etaOf(job)
  const ago = relTime(Date.now(), (inf ? job.created_at : (job.finished_at ?? job.created_at)) * 1000)
  return (
    <div
      className={`jc${selected ? ' sel' : ''}${inf ? ' inf' : ''}${job.state === 'failed' ? ' fail' : ''}`}
      title={job.error ?? undefined}
    >
      <div className="jthumb" onClick={onOpen} title="open">
        <Thumb job={job} />
        <label className="jcheck" onClick={e => e.stopPropagation()}>
          <input type="checkbox" checked={selected} onChange={e => onSel(e.target.checked)} />
        </label>
        <span className="jkind">{modeOf(job)}</span>
        <SrcChip job={job} />
        {inf &&
          (prog != null ? (
            <span className="jprog">
              <Meter pct={prog / 100} tone="load" />
              <em>
                {prog}%
                {eta != null && <span className="jeta">{fmtEta(eta)}</span>}
              </em>
            </span>
          ) : (
            <span className="jbar" />
          ))}
        {/* the card opens on click — the actions must not also open it */}
        <span className="jacts" onClick={e => e.stopPropagation()}>
          <button
            type="button"
            className={`star${job.saved ? ' kept' : ''}`}
            title={
              job.saved
                ? 'pinned — unpin (the age GC and the store cap take it back)'
                : 'save to the gallery (outlives the age GC and the store cap)'
            }
            onClick={() => onSave(!job.saved)}
          >
            {job.saved ? '★' : '☆'}
          </button>
          {job.artifact && (
            <a href={job.artifact.url} download title="download">
              ↓
            </a>
          )}
          <button type="button" title="delete" onClick={onRemove}>
            ✕
          </button>
        </span>
      </div>
      <div className="jbody" onClick={onOpen}>
        <div className="jline">
          <span className="jid">{shortId(job.id)}</span>
          {job.saved && <span className="jkeep" title="pinned — it outlives the GC and the store's count cap">★</span>}
          {job.user === 'machine' && (
            <span className="badge dim" title="queued via the machine surface (servitor)">
              machine
            </span>
          )}
          {job.sweep && (
            <span
              className="badge dim"
              title={`sweep ${job.sweep.id} — row ${job.sweep.idx} of ${job.sweep.n} (${job.sweep.shots}× every image model)`}
              onClick={e => { e.stopPropagation(); onSweep(job.sweep!.id) }}
            >
              {job.sweep.idx}/{job.sweep.n}
            </span>
          )}
          <span className={st.cls}>{st.label}</span>
        </div>
        {/* the human prompts only — the rewrites (when there are any) are the
            modal's: they are machine text, not what was typed */}
        <p className="jprompt" title={negative ? `${job.prompt}\n\nnegative: ${negative}` : job.prompt}>
          {job.prompt}
          {negative && <span className="jneg"> · not {negative}</span>}
        </p>
        <div className="jfoot">
          <span className="muted">{job.model}</span>
          <span className="muted">{job.error && inf ? job.error : ago}</span>
        </div>
        {tagsOf(job).length > 0 && (
          <div className="jtags" onClick={e => e.stopPropagation()}>
            {tagsOf(job).map(t => (
              <TagChip key={t} name={t} auto={(job.autotag?.added ?? []).includes(t)} onPick={onTag} />
            ))}
          </div>
        )}
      </div>
    </div>
  )
}

function Row({ k, children }: { k: string; children: React.ReactNode }) {
  return (
    <div className="mrow">
      <span className="mk">{k}</span>
      <span className="mv">{children}</span>
    </div>
  )
}

function PromptBlock({ label, text, hint }: { label: string; text: string; hint?: string }) {
  return (
    <div className="pblock">
      <div className="ph">
        <span>{label}</span>
        {hint && <span className="muted">{hint}</span>}
        <CopyBtn text={text} />
      </div>
      <p className="pt">{text}</p>
    </div>
  )
}

/** What the modal's footer button says for each pass state (null — never
 *  marked — reads "tag now", which is the mark itself). */
const AT_LABEL: Record<GenAutotag['state'], string> = {
  pending: 'tagging soon…',
  running: 'tagging…',
  done: 'tag again',
  failed: 'tag again',
}

/** The server's tag name rule (gen_jobs.TAG_RE) — the composer holds to it,
 *  because a create it lets through with a name the server refuses is a job
 *  that never queues. Nothing caps how many a record carries. */
const TAG_NAME_RE = /^(?=.{1,32}$)[a-z0-9]+(?:-[a-z0-9]+)*$/

/** The tags row: chips (✕ removes) and an input that adds one — the vocabulary
 *  it suggests is the store's own (`vocab`, most used first), so there is no tag
 *  list anyone keeps by hand. A name is normalized and validated by the
 *  server's rule before it is sent, and a repeat is a no-op there — the chip
 *  is simply already on.
 *
 *  Two doors: the composer, where the names ride the CREATE body and the record
 *  is born tagged, and the modal, over a record that already exists — there the
 *  chips a pass contributed wear the auto mark (`auto`), so a selection and a
 *  hand-typed name stay told apart. */
function TagEntry({ tags: have, vocab, listId, busy, onAdd, onRemove, auto }: {
  tags: string[]
  vocab: Record<string, number>
  listId: string
  busy: boolean
  onAdd: (name: string) => void
  onRemove: (name: string) => void
  /** the names to wear the auto mark */
  auto?: Set<string>
}) {
  const [val, setVal] = useState('')
  const submit = () => {
    const name = normTag(val)
    setVal('')
    if (name && !have.includes(name)) onAdd(name)
  }
  // what the input could complete to and the job does not carry yet
  const ideas = Object.keys(vocab)
    .filter(t => !have.includes(t) && (!val.trim() || t.startsWith(normTag(val))))
    .slice(0, 8)
  return (
    <div className="mte">
      <div className="mchips">
        {have.map(t => (
          <span className={`jtag${auto?.has(t) ? ' auto' : ''}`} key={t} title={auto?.has(t) ? `remove #${t} — the auto-tag pass added it` : `remove #${t}`}>
            {auto?.has(t) && <em>✦</em>}
            #{t}
            <button type="button" disabled={busy} onClick={() => onRemove(t)}>
              ✕
            </button>
          </span>
        ))}
        {!have.length && <span className="muted">no tags</span>}
      </div>
      <div className="madd">
        <input
          type="text"
          list={ideas.length ? listId : undefined}
          placeholder="add a tag"
          value={val}
          disabled={busy}
          maxLength={32}
          onChange={e => setVal(e.target.value)}
          onKeyDown={e => {
            if (e.key === 'Enter' || e.key === ',') {
              e.preventDefault()
              submit()
            }
          }}
        />
        <button type="button" className="mini" disabled={busy || !val.trim()} onClick={submit}>
          add
        </button>
        {/* the suggestions as a datalist: native, and it never eats a keystroke */}
        <datalist id={listId}>
          {ideas.map(t => (
            <option key={t} value={t} />
          ))}
        </datalist>
      </div>
    </div>
  )
}

function JobModal({
  job,
  o,
  tick,
  busy,
  rev,
  onClose,
  onRemove,
  onRemix,
  onSave,
  onRetag,
  onAutotag,
}: {
  job: GenJob | GenJobCard
  o: GenOverview
  /** the overview poll's `last` (a bump per successful tick, a re-served
   *  304 included) — the full-record fetch's retry clock */
  tick: number
  busy: boolean
  /** a curation call landed — the record the modal is holding is stale (its own
   *  fetch is not replaced by any poll) */
  rev: number
  onClose: () => void
  onRemove: (j: GenJob | GenJobCard) => void
  onRemix: (j: GenJob | GenJobCard) => void
  onSave: (on: boolean) => void
  onRetag: (add: string[], remove: string[]) => void
  /** mark this picture for the auto-tag pass (the batch endpoint's single id) */
  onAutotag: () => void
}) {
  // The page's records are card projections (clipped prompt, no params) —
  // the modal is the one place a clip would be seen, so a TERMINAL job takes
  // its full record, one GET. In-flight records arrive full (the overview's
  // active set the merge prefers) — use them directly, progress updates and
  // all. When one goes terminal the fetch takes over — the record the modal
  // stands on is then a clipped card, or (an off-page modal) the
  // open-snapshot: FULL, but still the IN-FLIGHT one (a full snapshot was
  // taken while live — terminal is sticky, so it can't be the finished
  // record) — the fetch carries the terminal transition: due even when the
  // standing record has params (skipping it would freeze the modal on
  // "running"); the standing record covers the beat before it lands.
  const [full, setFull] = useState<GenJob | null>(null)
  // The job 404'd (deleted mid-open, or the store trim took it) — the card
  // stands for good, no point re-asking. A blip is NOT that: the next tick
  // retries, so one failed fetch never leaves the clipped card on display
  // for the modal's whole life.
  const [gone, setGone] = useState(false)
  // a curation call landed: the fetched record is stale — drop it, and the fetch
  // effect below re-runs on `full` going null (the first rev is the mount's)
  const firstRev = useRef(true)
  useEffect(() => {
    if (firstRev.current) {
      firstRev.current = false
      return
    }
    setFull(null)
  }, [rev])
  // A full live record in hand: the overview still lists the job in flight
  // (the source of truth — the record the modal stands on can be a stale
  // snapshot, and a stale in-flight state would skip the fetch, reading
  // "running" forever) AND the record is full (the card projections carry
  // no params — a card means the fetch is due, for the beat before the
  // overview catches up).
  const liveFull = o.active.some(a => a.id === job.id) && 'params' in job
  // the in-flight fetch's hold: `tick` re-runs this effect every poll, and a
  // response slower than the interval must not pile up a request per tick —
  // the clock retries a SETTLED failure only (the flag clears on settle, the
  // next tick re-fires)
  const inflight = useRef(false)
  useEffect(() => {
    if (liveFull || gone || full || inflight.current) return
    inflight.current = true
    let on = true
    void api<GenJob>(`/gen/jobs/${job.id}`)
      .then(r => {
        if (on) setFull(r)
      })
      .catch(e => {
        if (!on) return
        // a 404 (NotFound) is the only kind that keeps — the record is gone
        // (deleted mid-open, or the store's trim took it); a blip retries on
        // the next tick
        if (e instanceof NotFound) setGone(true)
      })
      .finally(() => {
        inflight.current = false
      })
    return () => {
      on = false
    }
  }, [job.id, liveFull, gone, full, tick])
  const j: GenJob | GenJobCard = liveFull ? job : (full ?? job)
  const params = paramsOf(j)
  const enhanced = enhancedOf(j)
  const negative = negativeOf(j)
  const enhancedNegative = enhancedNegativeOf(j)
  const prog = progressOf(j)
  const eta = etaOf(j)
  const st = STATE[j.state]
  const jVariant = j.enhance_variant || 'default'
  const jMode = modeOf(j) // the strict prompt mode this job ran under
  // the strict (model, variant, mode) the enhance step would have used
  const instruction = o.enhance.prompts[j.model]?.[jVariant]?.[jMode] ?? null
  const queueS = j.started_at != null ? j.started_at - j.created_at : null
  const runS = j.started_at != null && j.finished_at != null ? j.finished_at - j.started_at : null
  const at = j.autotag ?? null  // null = never marked (nothing to retry, only to mark)
  // the before/after strip: the media the job worked from — an edit's pictures
  // (the mask last: it qualifies the first picture, it is not one), or a
  // conditioned video's frames / references / clip
  const inputs: { key: string; url: string; thumb?: string | null; label: string; size: number; mask?: boolean; clip?: boolean }[] = [
    ...(j.edit?.images ?? []).map((s: GenEditInput, i: number) => ({
      key: `in${i}`,
      url: s.url,
      thumb: s.thumb,
      label: i === 0 ? 'source' : `ref ${i + 1}`,
      size: s.size,
    })),
    ...(j.edit?.mask
      ? [{ key: 'mask', url: j.edit.mask.url, thumb: j.edit.mask.thumb, label: 'mask', size: j.edit.mask.size, mask: true }]
      : []),
    ...(j.cond?.parts ?? []).map((s: GenCondInput, i: number) => ({
      key: `c${i}`,
      url: s.url,
      thumb: s.thumb,
      label: partLabel(s.part, i),
      size: s.size,
      clip: s.mime.startsWith('video/'),
    })),
  ]
  const [show, setShow] = useState<string | null>(null)
  const shown = inputs.find(s => s.key === show)
  // the auto-fit's mark: the frame was NOT the source's own size, because
  // that size fit no seat (or outran the model's largest image)
  const fittedNote =
    j.edit?.size_origin === 'fit' && j.edit.source_size
      ? ` — fitted to ${params.size}: the source's own ${j.edit.source_size[0]}x${j.edit.source_size[1]} fit no seat (or outran the model's largest image)`
      : ''

  return (
    <Modal
      title={
        <>
          {j.id} <span className={st.cls}>{st.label}</span>
        </>
      }
      onClose={onClose}
      width={1000}
      footer={
        <>
          <button
            className={j.saved ? 'kept' : ''}
            disabled={busy}
            onClick={() => onSave(!j.saved)}
            title={
              j.saved
                ? 'unpin — the age GC and the store count cap take it back'
                : 'save to the gallery: past the age GC and the store count cap'
            }
          >
            {j.saved ? '★ saved' : '☆ save to gallery'}
          </button>
          <button className="danger solid" disabled={busy} onClick={() => onRemove(j)}>
            delete
          </button>
          {j.artifact && (
            <a href={j.artifact.url} download>
              download
            </a>
          )}
          <button onClick={() => onRemix(j)} title="load this prompt + settings into the composer">
            remix
          </button>
          {j.kind === 'image' && (
            <button
              disabled={busy || !o.autotag_target.ok || at?.state === 'pending' || at?.state === 'running'}
              onClick={() => onAutotag()}
              title={
                o.autotag_target.ok
                  ? at?.state === 'pending'
                    ? 'waiting for the runner’s next batch'
                    : at?.state === 'running'
                      ? 'a pass is running on it now'
                      : at?.state === 'failed'
                        ? `the last pass failed (${at.error || 'no reason given'}) — re-marking is the only retry`
                        : at?.state === 'done'
                          ? `tag it again on ${at.model || o.autotag_target.model}`
                          : 'run the auto-tag pass: the target selects from the gallery’s own vocabulary'
                  : o.autotag_target.reason || 'auto-tag target misconfigured'
              }
            >
              {at ? AT_LABEL[at.state] : 'tag now'}
            </button>
          )}
        </>
      }
    >
      <div className="jm">
        <div className="jm-l">
          <div className="jm-media">
            {shown ? (
              <>
                {shown.clip ? (
                  // the v2v source clip, playable
                  <video className="media" src={shown.url} controls playsInline />
                ) : (
                  <img className={`media${shown.mask ? ' mask' : ''}`} src={shown.thumb ?? shown.url} alt="" />
                )}
                <button type="button" className="back" onClick={() => setShow(null)}>
                  ← result
                </button>
              </>
            ) : (
              <Thumb job={j} big />
            )}
            {j.state === 'running' &&
              (prog != null ? (
                <span className="jprog under">
                  <Meter pct={prog / 100} tone="load" />
                  <em>
                    {prog}%
                    {eta != null && <span className="jeta">{fmtEta(eta)}</span>}
                  </em>
                </span>
              ) : (
                <span className="jbar" />
              ))}
          </div>
          {/* an edit's before/after: the pictures it worked from, stored beside
              its result — flip the big view between them */}
          {inputs.length > 0 && (
            <div className="b4">
              <button type="button" className={shown ? '' : 'on'} onClick={() => setShow(null)} title="what the model made">
                {/* a picture's artifact shows its thumb (the strip is a comparison,
                    not a zoom — the download link is the full file) */}
                {j.artifact ? (
                  <img src={j.artifact.thumb ?? j.artifact.url} alt="" />
                ) : (
                  <span className="noimg">—</span>
                )}
                <em>after</em>
              </button>
              {inputs.map(s => (
                <button
                  key={s.key}
                  type="button"
                  className={[show === s.key && 'on', s.mask && 'mask'].filter(Boolean).join(' ')}
                  onClick={() => setShow(shown === s ? null : s.key)}
                  title={`${s.label} · ${kibi(s.size)}${s.mask ? ' — transparent pixels are what the model may change' : s.clip ? ' — the clip it was re-rendered from' : s.key === 'in0' ? fittedNote : ''}`}
                >
                  {s.clip ? <video src={s.url} muted playsInline /> : <img src={s.thumb ?? s.url} alt="" />}
                  <em>{s.label}</em>
                </button>
              ))}
              <span className="muted b4hint">click to compare</span>
            </div>
          )}
          <PromptBlock label="prompt" text={j.prompt} hint={enhanced ? 'what you typed' : undefined} />
          {enhanced && <PromptBlock label="enhanced" text={enhanced} hint="what rendered" />}
          {/* the negatives follow the same rule: typed, then what rendered */}
          {negative && <PromptBlock label="negative" text={negative} hint={enhancedNegative ? 'what you typed' : undefined} />}
          {enhancedNegative && <PromptBlock label="enhanced negative" text={enhancedNegative} hint="what rendered" />}
          {instruction && (
            <details className="pblock">
              <summary>
                enhance instruction{' '}
                <span className="muted">
                  {j.model} · {jVariant} · {jMode}
                  {instruction.json ? ' · json reply' : ''}
                </span>
              </summary>
              <p className="pt muted">{instruction.text}</p>
              <CopyBtn text={instruction.text} />
            </details>
          )}
        </div>

        <div className="jm-r">
          <Row k="model">
            {j.model} <span className="muted">{j.edit ? 'image · edit' : j.kind}</span>
          </Row>
          <Row k="slot">
            {j.slot ?? <span className="muted">—</span>}
          </Row>
          <Row k="params">
            {Object.keys(params).length
              ? Object.entries(params)
                  .map(([k, v]) => `${k} ${v}`)
                  .join(' · ')
              : '—'}
          </Row>
          <Row k="enhance">
            {j.enhance ? (
              <>
                on <span className="muted">{o.enhance_target.model}{jVariant !== 'default' ? ` · ${jVariant}` : ''}</span>
              </>
            ) : (
              'off'
            )}
          </Row>
          <Row k="queued">
            {clockOf(j.created_at * 1000)}
            {queueS != null && <span className="muted"> · waited {dur(queueS)}</span>}
          </Row>
          <Row k={j.kind === 'video' ? 'rendered' : 'ran'}>
            {j.started_at ? (
              <>
                {clockOf(j.started_at * 1000)}
                {runS != null ? <span className="muted"> · {dur(runS)}</span> : <span className="muted"> · running</span>}
              </>
            ) : (
              '—'
            )}
          </Row>
          {j.artifact && (
            <Row k="artifact">
              {(j.artifact.size / 1048576).toFixed(1)} MiB <span className="muted">{j.artifact.mime}</span>
            </Row>
          )}
          {j.user && <Row k="by">{j.user}</Row>}
          {at && (
            <Row k="auto-tag">
              {at.state === 'pending' && <span className="muted">waiting for the next batch</span>}
              {at.state === 'running' && <span className="muted">running on {at.model}</span>}
              {at.state === 'done' && (
                <>
                  {at.added.length ? at.added.map(t => `#${t}`).join(' ') : 'nothing applied'}
                  <span className="muted">
                    {' '}
                    · {at.model} · {at.at ? relTime(Date.now(), at.at * 1000) : '—'}
                  </span>
                </>
              )}
              {/* a failed pass says why, and re-marking is the only retry — the
                  record is already generated, so there is nothing to re-run for */}
              {at.state === 'failed' && (
                <span className="muted" title={at.error || ''}>
                  failed — re-tag to retry
                </span>
              )}
            </Row>
          )}
          <div className="mtags">
            <span className="mk">tags</span>
            <TagEntry
              tags={tagsOf(j)}
              auto={new Set(j.autotag?.added ?? [])}
              vocab={o.tags ?? {}}
              listId={`gen-tags-${j.id}`}
              busy={busy}
              onAdd={t => onRetag([t], [])}
              onRemove={t => onRetag([], [t])}
            />
          </div>
          {j.error && (
            <div className="merr">
              {j.error}
            </div>
          )}
          {at?.state === 'failed' && at.error && <div className="merr">auto-tag: {at.error}</div>}
        </div>
      </div>
    </Modal>
  )
}

// ── settings ────────────────────────────────────────────────────────────────

/** the entry a text or json edit merges over when the mode has none yet */
const BLANK_PROMPT: GenPrompt = { text: '', json: false }

interface Form {
  purposes: Record<string, string>
  enhanceEnabled: boolean
  prompts: GenPrompts
  enhanceInstance: string
  enhanceModel: string
  autotagEnabled: boolean
  autotagInstance: string
  autotagModel: string
  negative: Record<string, boolean>
  gcDays: string
}

/** An 'edit' prompt on a model radiance says reads no pictures can never run
    (no edit job names it) — drop it from the draft so it can't count as "set"
    or rot back into the file on save */
function pruneNoEditPrompts(o: GenOverview, prompts: GenPrompts): GenPrompts {
  const out: GenPrompts = {}
  for (const [m, entry] of Object.entries(prompts)) {
    const noEdit = o.models[m]?.kind === 'image' && o.models[m].edits === false
    const ve: GenVariants = {}
    for (const [v, mm] of Object.entries(entry)) {
      const modes = noEdit ? Object.fromEntries(Object.entries(mm).filter(([mk]) => mk !== 'edit')) : mm
      if (Object.keys(modes).length) ve[v] = modes
    }
    if (Object.keys(ve).length) out[m] = ve
  }
  return out
}

/** the settings document the modal opened with — the PATCH's baseline. NOT
    pruned: what the form drops on open (an `edit` prompt on a model that reads
    no pictures) has to still read as a deletion when the save goes out. */
function storedSettings(o: GenOverview): Record<string, unknown> {
  return structuredClone({
    purposes: o.purposes,
    enhance: o.enhance,
    autotag: o.autotag,
    negative: o.negative,
    gc_days: o.gc_days,
  })
}

/** The PATCH body — the mirror of the server's merge (gen_jobs.merge_settings):
    what `want` changes about `before`. Objects merge at every depth, a key
    `want` dropped goes out as null (the server deletes it), and nothing is
    sent for what the two agree on. `undefined` is "no change" all the way up,
    so a section nobody touched is not on the wire at all. */
function settingsPatch(before: unknown, want: unknown): Record<string, unknown> {
  const isObj = (v: unknown): v is Record<string, unknown> =>
    !!v && typeof v === 'object' && !Array.isArray(v)
  const diff = (a: unknown, b: unknown): unknown => {
    if (isObj(a) && isObj(b)) {
      const out: Record<string, unknown> = {}
      for (const k of Object.keys(b)) {
        const d = diff(a[k], b[k])
        if (d !== undefined) out[k] = d
      }
      for (const k of Object.keys(a)) if (!(k in b)) out[k] = null
      return Object.keys(out).length ? out : undefined
    }
    return Object.is(a, b) ? undefined : b
  }
  return (diff(before, want) ?? {}) as Record<string, unknown>
}

// One form, two tabs. The save is one atomic PATCH of what this form changed,
// so both tabs save the same draft and stale prompt entries — keys matching no
// deployed model — must be copied or deleted here, because the server rejects
// the document while any of them is in it (deleting one here is how it leaves).
function SettingsModal({ o, busy, onSaved, onClose }: { o: GenOverview; busy: boolean; onSaved: () => void; onClose: () => void }) {
  const [tab, setTab] = useState<'gen' | 'prompts'>('gen')
  const [form, setForm] = useState<Form>({
    purposes: { ...o.purposes },
    enhanceEnabled: o.enhance.enabled,
    prompts: pruneNoEditPrompts(o, o.enhance.prompts),
    enhanceInstance: o.enhance.instance,
    enhanceModel: o.enhance.model,
    autotagEnabled: o.autotag.enabled,
    autotagInstance: o.autotag.instance,
    autotagModel: o.autotag.model,
    negative: { ...o.negative },
    gcDays: String(o.gc_days),
  })
  const [err, setErr] = useState<string | null>(null)
  const [saving, setSaving] = useState(false)
  // captured once: the poll moves `o` under an open dialog, and whatever someone
  // else changes meanwhile is not this form's to write back
  const [opened] = useState(() => storedSettings(o))

  const imageModels = Object.entries(o.models)
    .filter(([, m]) => m.kind === 'image')
    .map(([n]) => n)
  const videoModels = Object.entries(o.models)
    .filter(([, m]) => m.kind === 'video')
    .map(([n]) => n)
  // the "edit" purpose may name an UNPROBED model (null) — the server's rule;
  // one radiance says reads no pictures is not offered (the save would 400)
  const editModels = imageModels.filter(n => o.models[n].edits !== false)
  const genModels = [...imageModels, ...videoModels]
  const stale = Object.keys(form.prompts).filter(n => !genModels.includes(n))
  // stale negative flags (models that left the fleet) — named in the negative
  // row, the save stays blocked until they are copied over or dropped
  const staleNeg = Object.keys(form.negative).filter(n => !genModels.includes(n))
  // a model's prompt is "set" when any variant has text for any of its modes
  const setOf = (p: GenVariants | undefined) =>
    !!p && Object.values(p).some(mm => Object.values(mm).some(t => t.text.trim() !== ''))
  const textsOf = (p: GenVariants | undefined) =>
    Object.entries(p ?? {})
      .flatMap(([v, mm]) =>
        Object.entries(mm)
          .filter(([, t]) => t.text.trim() !== '')
          .map(([mk, t]) => `[${v} · ${mk}]${t.json ? ' {json reply}' : ''} ${t.text}`),
      )
      .join('\n')
  const setCount = genModels.filter(n => setOf(form.prompts[n])).length
  const [sel, setSel] = useState(genModels[0] ?? stale[0] ?? '')
  // The editor follows the highlight: the clicked row is what you edit — a
  // live model or a stale entry (you may want to read its text before
  // dropping it). The fallback to the first model is only for a click that
  // matches nothing (the fleet changed under an open dialog).
  const selStale = stale.includes(sel)
  const editing = selStale || genModels.includes(sel) ? sel : (genModels[0] ?? '')
  // the modes a model's prompts may cover (a stale entry's kind is unknown —
  // the whole set; the save stays blocked while it exists). 'edit' is absent
  // for a model radiance says reads no pictures: no edit job can name it, so
  // the prompt would never run
  const modesOf = (n: string): string[] => {
    const m = o.models[n]
    if (m?.kind === 'video') return PROMPT_MODES.slice(2) // video (t2v) + the four that read media
    if (m?.kind === 'image') return m.edits === false ? ['image'] : ['image', 'edit']
    return PROMPT_MODES
  }
  // the modes a model's text actually covers (across its variants) — the row
  // marks "image gen only" when part of the set is uncovered, so the dot never
  // implies every job of the model enhances
  const coveredModes = (n: string): string[] => {
    const p = form.prompts[n]
    if (!p) return []
    return modesOf(n).filter(mk => Object.values(p).some(mm => (mm[mk]?.text ?? '').trim() !== ''))
  }
  const [variantSel, setVariantSel] = useState('default')
  const variantsOf = (n: string) => Object.keys(form.prompts[n] ?? {})
  // the active set: the picked one, else "default", else the model's first
  // set (an editor with no set starts the unnamed "default")
  const editingVariants = variantsOf(editing)
  const variant = editingVariants.includes(variantSel)
    ? variantSel
    : (editingVariants.find(v => v === 'default') ?? editingVariants[0] ?? 'default')
  const [newVariant, setNewVariant] = useState('')
  const [copyFrom, setCopyFrom] = useState('')
  // copy sources are (model, variant) pairs with text — the edited pair is
  // excluded (copying a set into itself is a no-op)
  const sources: { model: string; variant: string }[] = []
  for (const [m, entry] of Object.entries(form.prompts)) {
    for (const [v, mm] of Object.entries(entry)) {
      if (m === editing && v === variant) continue
      if (Object.values(mm).some(t => t.text.trim() !== '')) sources.push({ model: m, variant: v })
    }
  }
  const copySrc = sources.find(s => `${s.model}\u0000${s.variant}` === copyFrom) ?? null
  // the copy brings the modes the source has that this model can run (the
  // server refuses a "video" text on an image model) — the target's other
  // modes stay, and with no intersection there is nothing to copy
  const copyModes = copySrc
    ? modesOf(editing).filter(mk => (form.prompts[copySrc.model]?.[copySrc.variant]?.[mk]?.text ?? '').trim() !== '')
    : []
  const target = o.instances.find((i: GenInstance) => i.name === form.enhanceInstance)
  const atTarget = o.instances.find((i: GenInstance) => i.name === form.autotagInstance)

  /** merge a text or json edit into the mode's entry (they belong to one prompt) */
  function setPrompt(m: string, v: string, mode: string, patch: Partial<GenPrompt>) {
    const entry = { ...(form.prompts[m] ?? {}) }
    entry[v] = { ...(entry[v] ?? {}), [mode]: { ...(entry[v]?.[mode] ?? BLANK_PROMPT), ...patch } }
    setForm({ ...form, prompts: { ...form.prompts, [m]: entry } })
  }

  function addVariant() {
    const name = newVariant.trim()
    if (!name || !VARIANT_RE.test(name) || variantsOf(editing).includes(name)) return
    setForm({
      ...form,
      prompts: { ...form.prompts, [editing]: { ...(form.prompts[editing] ?? {}), [name]: {} } },
    })
    setVariantSel(name)
    setNewVariant('')
  }

  function dropVariant(v: string) {
    const entry = { ...(form.prompts[editing] ?? {}) }
    delete entry[v]
    const prompts = { ...form.prompts }
    if (Object.keys(entry).length) prompts[editing] = entry
    else delete prompts[editing]
    setForm({ ...form, prompts })
    if (variantSel === v) setVariantSel('default')
  }

  function doCopy() {
    if (!copySrc || !copyModes.length) return
    const from = form.prompts[copySrc.model]?.[copySrc.variant] ?? {}
    const entry = { ...(form.prompts[editing] ?? {}) }
    // the json flag comes with the text that asks for it (without it the engine reads JSON as prose)
    entry[variant] = {
      ...(entry[variant] ?? {}),
      ...Object.fromEntries(copyModes.map(mk => [mk, from[mk] ?? BLANK_PROMPT])),
    }
    setForm({ ...form, prompts: { ...form.prompts, [editing]: entry } })
    setCopyFrom('')
  }

  async function save() {
    setErr(null)
    setSaving(true)
    // empties are "unset": drop the mode, then the variant, then the model
    const clean: GenPrompts = {}
    for (const [m, entry] of Object.entries(form.prompts)) {
      const ve: GenVariants = {}
      for (const [v, mm] of Object.entries(entry)) {
        const modes = Object.fromEntries(Object.entries(mm).filter(([, t]) => t.text.trim() !== ''))
        if (Object.keys(modes).length) ve[v] = modes
      }
      if (Object.keys(ve).length) clean[m] = ve
    }
    // the document the form wants — everything it leaves out is unset, which
    // is a null in the patch, not silence (a non-finite gc_days would ride as
    // null = a delete; 0 earns the server's refusal)
    const gcDays = Number(form.gcDays)
    const want = {
      purposes: Object.fromEntries(Object.entries(form.purposes).filter(([, v]) => v)),
      enhance: {
        enabled: form.enhanceEnabled,
        prompts: clean,
        instance: form.enhanceInstance,
        model: form.enhanceModel,
      },
      autotag: {
        enabled: form.autotagEnabled,
        instance: form.autotagInstance,
        model: form.autotagModel,
      },
      // only the overrides (absent = the kind's default): the flag that
      // DIFFERS from the kind's default — false for an image model (offered
      // by default), true for a video model (hidden by default). A stale key
      // is dropped too (the save is blocked while one exists — the filter
      // keeps the document clean regardless)
      negative: Object.fromEntries(
        Object.entries(form.negative).filter(([m, v]) => {
          const mi = o.models[m]
          return !!mi && v === (mi.kind === 'video')
        }),
      ),
      gc_days: Number.isFinite(gcDays) ? gcDays : 0,
    }
    try {
      await api('/gen/settings', { method: 'PATCH', body: JSON.stringify(settingsPatch(opened, want)) })
      onSaved()
      onClose()
      return true
    } catch (e) {
      if (!(e instanceof Unauthorized)) setErr(String(e instanceof Error ? e.message : e))
      return false
    } finally {
      setSaving(false)
    }
  }

  const blocked = stale.length > 0 || staleNeg.length > 0
  const staleParts = [
    stale.length ? `${stale.length} stale prompt ${stale.length === 1 ? 'entry' : 'entries'}` : '',
    staleNeg.length ? `${staleNeg.length} stale negative ${staleNeg.length === 1 ? 'flag' : 'flags'}` : '',
  ].filter(Boolean)

  return (
    <Modal
      title={
        <>
          gen settings{' '}
          <Segmented
            value={tab}
            onChange={setTab}
            options={[
              { value: 'gen', label: 'general' },
              { value: 'prompts', label: 'prompts', title: `${setCount}/${genModels.length} models set${stale.length ? ` · ${stale.length} stale` : ''}`, count: stale.length ? stale.length : undefined },
            ]}
          />
        </>
      }
      onClose={onClose}
      closeOnBackdrop={false}
      width={820}
      footer={
        <>
          {blocked && (
            <span
              className="muted blocknote"
              title="the server rejects the save while any key matches no deployed model — to carry a value over, set the live control to the same one, then delete the stale entry"
            >
              {staleParts.join(' + ')} — copy or delete {staleParts.length === 1 ? 'it' : 'them'} first
            </span>
          )}
          <button onClick={onClose}>close</button>
          <button disabled={busy || saving || blocked} onClick={() => void save()}>
            {saving ? 'saving…' : 'save'}
          </button>
        </>
      }
    >
      {tab === 'gen' ? (
        <div className="fset">
          <FRow label="image purpose">
            <select
              value={form.purposes.image ?? ''}
              onChange={e => setForm({ ...form, purposes: { ...form.purposes, image: e.target.value } })}
            >
              <option value="">— none —</option>
              {imageModels.map(n => (
                <option key={n} value={n}>
                  {n}
                </option>
              ))}
            </select>
          </FRow>
          <FRow label="video purpose">
            <select
              value={form.purposes.video ?? ''}
              onChange={e => setForm({ ...form, purposes: { ...form.purposes, video: e.target.value } })}
            >
              <option value="">— none —</option>
              {videoModels.map(n => (
                <option key={n} value={n}>
                  {n}
                </option>
              ))}
            </select>
          </FRow>
          <FRow
            label="edit purpose"
            hint="what a request naming the “edit” purpose gets — a model radiance reports as reading pictures (unprobed ones stay pickable)"
          >
            <select
              value={form.purposes.edit ?? ''}
              onChange={e => setForm({ ...form, purposes: { ...form.purposes, edit: e.target.value } })}
            >
              <option value="">— none —</option>
              {editModels.map(n => (
                <option key={n} value={n}>
                  {n}
                  {o.models[n].edits === null ? ' — unprobed' : ''}
                </option>
              ))}
            </select>
          </FRow>
          <FRow label="negative prompt">
            {genModels.map(n => (
              <Toggle
                key={n}
                label={n}
                checked={o.models[n].kind === 'video' ? form.negative[n] === true : form.negative[n] !== false}
                title={
                  o.models[n].kind === 'video'
                    ? 'the composer’s negative field for this model — hidden by default; radiance takes a negative only when the model guides'
                    : 'the composer’s negative field for this model — hide it where the model ignores a negative (unguided)'
                }
                onChange={v => setForm({ ...form, negative: { ...form.negative, [n]: v } })}
              />
            ))}
            {genModels.length === 0 && <span className="muted">no gen models deployed</span>}
            {staleNeg.length > 0 && (
              <div className="stale">
                <div className="stale-h">
                  <span className="muted">stale</span>
                  <button
                    className="mini danger"
                    onClick={() =>
                      setForm({
                        ...form,
                        negative: Object.fromEntries(Object.entries(form.negative).filter(([k]) => !staleNeg.includes(k))),
                      })
                    }
                  >
                    delete all
                  </button>
                </div>
                {staleNeg.map(n => (
                  <div key={n} className="stale-r">
                    <span
                      className="muted"
                      title="no deployed model by this name — set a live toggle to the same value to carry the flag over (a rename or a version bump), then drop this entry"
                    >
                      {n} · {form.negative[n] ? 'on' : 'off'}
                    </span>
                    <button
                      className="mini danger"
                      title="drop this flag"
                      onClick={() => {
                        const next = { ...form.negative }
                        delete next[n]
                        setForm({ ...form, negative: next })
                      }}
                    >
                      ✕
                    </button>
                  </div>
                ))}
              </div>
            )}
          </FRow>
          <FRow label="enhance by default">
            <Toggle label="on" checked={form.enhanceEnabled} onChange={v => setForm({ ...form, enhanceEnabled: v })} />
          </FRow>
          <FRow label="enhance on">
            <select
              value={form.enhanceInstance}
              onChange={e => {
                const inst = o.instances.find(i => i.name === e.target.value)
                setForm({ ...form, enhanceInstance: e.target.value, enhanceModel: inst?.llms[0] ?? '' })
              }}
            >
              {o.instances.map(i => (
                <option key={i.name} value={i.name}>
                  {i.display} ({i.name}){i.running ? '' : ' — down'}
                </option>
              ))}
            </select>
            <select value={form.enhanceModel} onChange={e => setForm({ ...form, enhanceModel: e.target.value })}>
              {(target?.llms ?? []).map(m => (
                <option key={m} value={m}>
                  {m}
                </option>
              ))}
            </select>
          </FRow>
          <FRow
            label="auto-tag by default"
            hint={
              'the create-time default only — a job can refuse it, and a marked old picture is ' +
              'tagged whatever this says. It ships OFF: an upgrade never spends the target’s card ' +
              'on its own'
            }
          >
            <Toggle
              label="on"
              checked={form.autotagEnabled}
              onChange={v => setForm({ ...form, autotagEnabled: v })}
            />
          </FRow>
          <FRow
            label="auto-tag on"
            hint={
              'selects from the gallery’s own vocabulary, in batches of up to 4 with a barrier ' +
              'between them and a ~5 s quiet window, yielding the instance to anything running or ' +
              'waiting on it — never started for a pass, so it shows as asleep when down'
            }
          >
            <select
              value={form.autotagInstance}
              onChange={e => {
                const inst = o.instances.find(i => i.name === e.target.value)
                setForm({ ...form, autotagInstance: e.target.value, autotagModel: inst?.llms[0] ?? '' })
              }}
            >
              {o.instances.map(i => (
                <option key={i.name} value={i.name}>
                  {i.display} ({i.name}){i.running ? '' : ' — down'}
                </option>
              ))}
            </select>
            <select
              value={form.autotagModel}
              onChange={e => setForm({ ...form, autotagModel: e.target.value })}
            >
              {(atTarget?.llms ?? []).map(m => (
                <option key={m} value={m}>
                  {m}
                </option>
              ))}
            </select>
          </FRow>
          <FRow label="delete artifacts after">
            <div className="unit">
              <input
                type="number"
                min="1"
                max="365"
                value={form.gcDays}
                onChange={e => setForm({ ...form, gcDays: e.target.value })}
              />
              <em>days</em>
            </div>
          </FRow>
          {err && <div className="banner err">{err}</div>}
        </div>
      ) : (
        <div className="ped">
          <div className="ped-list">
            {genModels.map(n => {
              const covered = coveredModes(n)
              const partial = covered.length > 0 && covered.length < modesOf(n).length
              return (
                <button key={n} type="button" className={n === editing ? 'on' : ''} onClick={() => setSel(n)}>
                  <i className={stale.includes(n) ? 'stale' : setOf(form.prompts[n]) ? 'set' : ''} />
                  <span>{n}</span>
                  {partial && <em>{covered.map(mk => MODE_LABEL[mk]).join(' · ')} only</em>}
                </button>
              )
            })}
            {genModels.length === 0 && <span className="muted">no gen models deployed</span>}
            {stale.length > 0 && (
              <div className="stale">
                <div className="stale-h">
                  <span className="muted">stale</span>
                  <button className="mini danger" onClick={() => setForm({ ...form, prompts: Object.fromEntries(Object.entries(form.prompts).filter(([k]) => !stale.includes(k))) })}>
                    delete all
                  </button>
                </div>
                {stale.map(n => (
                  <div key={n} className="stale-r">
                    <button type="button" className={n === editing ? 'on' : ''} onClick={() => setSel(n)} title={textsOf(form.prompts[n])}>
                      <span>{n}</span>
                    </button>
                    <button
                      className="mini danger"
                      title="drop this entry"
                      onClick={() => {
                        const next = { ...form.prompts }
                        delete next[n]
                        setForm({ ...form, prompts: next })
                        if (sel === n) setSel(genModels[0] ?? '')
                      }}
                    >
                      ✕
                    </button>
                  </div>
                ))}
              </div>
            )}
          </div>
          <div className="ped-edit">
            {editing && (
              <>
                <div className="ped-h">
                  <code>{editing}</code>
                  {selStale && <span className="muted">stale — no deployed model by this name</span>}
                  {!selStale && sources.length > 0 && (
                    <span className="ped-copy">
                      <select value={copyFrom} onChange={e => setCopyFrom(e.target.value)}>
                        <option value="">copy from…</option>
                        {sources.map(s => (
                          <option key={`${s.model}\u0000${s.variant}`} value={`${s.model}\u0000${s.variant}`}>
                            {s.model}
                            {stale.includes(s.model) ? ' (stale)' : ''} · {s.variant}
                          </option>
                        ))}
                      </select>
                      <button
                        disabled={saving || !copySrc || !copyModes.length}
                        title={
                          copySrc
                            ? `copy ${copySrc.model} · ${copySrc.variant} into ${editing} · ${variant}${
                                copyModes.length
                                  ? ` (its ${copyModes.map(m => MODE_LABEL[m]).join(' + ')} text)`
                                  : ' — no mode this model runs, nothing to copy'
                              }`
                            : ''
                        }
                        onClick={doCopy}
                      >
                        copy
                      </button>
                    </span>
                  )}
                </div>
                <div className="ped-variants">
                  {variantsOf(editing).map(v => (
                    <span key={v} className={v === variant ? 'ped-v on' : 'ped-v'}>
                      <button
                        type="button"
                        className="ped-vb"
                        disabled={busy || saving}
                        onClick={() => setVariantSel(v)}
                      >
                        {v}
                      </button>
                      <button
                        type="button"
                        className="ped-vx"
                        disabled={busy || saving}
                        title={`drop the ${v} prompt set`}
                        onClick={() => dropVariant(v)}
                      >
                        ✕
                      </button>
                    </span>
                  ))}
                  {!selStale && (
                    <input
                      className="ped-vn"
                      placeholder="+ variant"
                      title={"a named prompt set the job picks in the composer (letters, digits, hyphens, ≤32; 'default' is the unnamed one)"}
                      value={newVariant}
                      onChange={e => setNewVariant(e.target.value)}
                      onKeyDown={e => e.key === 'Enter' && addVariant()}
                      disabled={busy || saving}
                    />
                  )}
                </div>
                {modesOf(editing).map(mk => (
                  <div key={mk} className="ped-mode">
                    <span className="ped-model">{MODE_LABEL[mk]}</span>
                    <div className="ped-body">
                      <Toggle
                        label="json reply"
                        checked={form.prompts[editing]?.[variant]?.[mk]?.json === true}
                        disabled={busy || saving}
                        title={
                          'this prompt answers with {"positive": "…", "negative": "…"} and the engine splits it '
                            + '(write that ask into the instruction yourself). A reply that is not that object fails '
                            + 'the job. Worth it where the generator steers with a negative — a guidance-distilled model refuses one'
                        }
                        onChange={v => setPrompt(editing, variant, mk, { json: v })}
                      />
                      <textarea
                        rows={10}
                        value={form.prompts[editing]?.[variant]?.[mk]?.text ?? ''}
                        placeholder={
                          selStale
                            ? '(stale entry — delete it, or copy its text into a current model)'
                            : `(empty = no ${MODE_LABEL[mk]} enhancement for ${editing} · ${variant})`
                        }
                        onChange={e => setPrompt(editing, variant, mk, { text: e.target.value })}
                      />
                    </div>
                  </div>
                ))}
              </>
            )}
          </div>
        </div>
      )}
      {tab === 'prompts' && err && <div className="banner err">{err}</div>}
    </Modal>
  )
}

// ── the view ────────────────────────────────────────────────────────────────

/** The qualifiers a term can carry (gen_jobs.QUERY_QUALIFIERS — the box's
 *  completion offers them; the parser is the server's, and the only thing here
 *  that repeats the list is what it suggests). */
const QUALIFIERS = ['model', 'state', 'user', 'sweep']

/** A typed tag name → the stored form (gen_jobs.norm_tag's twin): the server
 *  normalizes what it is sent anyway, but a chip that lit up as `Golden Hour`
 *  and came back as `golden-hour` would read as a failure. */
const normTag = (v: string) => v.trim().toLowerCase().replace(/[\s_]+/g, '-')

/** The gallery's search box: the query language (gen_jobs.parse_query) with
 *  completion. A real dropdown, not a `<datalist>` — a datalist completes the
 *  WHOLE value, and mid-expression (`fox | ci`) it never fires. What it offers
 *  is the qualifiers and the store's own tag vocabulary, most used first: the
 *  tags that exist are the ones worth completing, and they are derived from the
 *  store rather than kept anywhere. */
function QueryBox({ value, onChange, vocab, placeholder }: {
  value: string
  onChange: (v: string) => void
  vocab: Record<string, number>
  placeholder: string
}) {
  const box = useRef<HTMLInputElement>(null)
  // the word under the caret — what a pick replaces. Tracked from the events
  // that move it (typing, arrows, clicks) rather than read during render.
  const [word, setWord] = useState('')
  const [open, setOpen] = useState(false)
  const [hi, setHi] = useState(0)

  // `v` is the value the word is read FROM: on a keystroke it is the new text
  // (the prop is still the old one until the parent re-renders)
  const wordAt = (at: number | null, v: string = value) => {
    const head = v.slice(0, at ?? v.length)
    const bare = head.match(/[^\s()|,"]*$/)?.[0] ?? ''
    // an unclosed opening quote belongs to the word — a pick replaces it
    // instead of splicing a second quote in beside the typed one
    return (head.match(/"/g) ?? []).length % 2 === 1 && head[head.length - bare.length - 1] === '"'
      ? `"${bare}`
      : bare
  }
  const track = () => setWord(wordAt(box.current?.selectionStart ?? null))

  // A BARE WORD IS A TAG, so the tags lead. The one thing a tag cannot be is a
  // word that is not in the vocabulary, and QUOTES are how the text is reached —
  // so the quoted form is offered exactly when it is the answer (the word typed
  // is not a tag). Inside a quote the tags cannot be (a phrase is text), so the
  // only completion there is the closing quote — and a qualifier is not one
  // either (`model:` inside a phrase would replace the phrase, not join it).
  // A leading `-` is the NOT operator, so its word is never offered as text.
  const ideas = useMemo(() => {
    const raw = word.trim()
    const quoted = raw.startsWith('"')
    const inner = (quoted ? raw.slice(1) : raw).toLowerCase()
    const out: string[] = []
    const tags = Object.keys(vocab).sort((a, b) => vocab[b] - vocab[a] || a.localeCompare(b))
    if (!quoted) for (const t of tags) if (t !== inner && t.startsWith(inner)) out.push(t)
    // the tags that match the word ARE the answer; the quoted form is offered
    // only when the tag route is a dead end (no tag starts with what was typed),
    // which is exactly when the word can only mean the text
    const anyTag = !quoted && tags.some(t => t.startsWith(inner))
    if (inner && !anyTag && !inner.includes(':') && !inner.startsWith('-')) out.push(`"${quoted ? raw.slice(1) : raw}"`)
    if (!quoted) for (const q of QUALIFIERS) if (`${q}:`.startsWith(inner) && `${q}:` !== inner) out.push(`${q}:`)
    return out.slice(0, 8)
  }, [word, vocab])
  const shown = open && ideas.length > 0
  // the highlight is clamped to the list: a poll can shrink the ideas under an
  // open dropdown, and an Enter on a gone index would be a dead key
  const hiAt = ideas.length ? Math.min(hi, ideas.length - 1) : 0

  function pick(i: number) {
    const idea = ideas[i]
    if (!idea) return
    const at = box.current?.selectionStart ?? value.length
    const head = value.slice(0, at)
    const space = idea.endsWith(':') ? ' ' : ''
    onChange(head.slice(0, head.length - word.length) + idea + space + value.slice(at))
    setOpen(false)
    // the caret follows the text we just typed for it
    const caret = head.length - word.length + idea.length + space.length
    requestAnimationFrame(() => {
      box.current?.setSelectionRange(caret, caret)
      box.current?.focus()
    })
  }

  return (
    <span className="qbox">
      <input
        ref={box}
        className="search"
        placeholder={placeholder}
        value={value}
        title={
          'the whole history, not just this page. A BARE WORD IS A TAG: fox, fox city, -night. ' +
          'QUOTES reach the text instead — "lighthouse" finds a prompt, "a red fox" is a phrase in one. ' +
          'model: / state: / user: / sweep: scope to one field. Terms AND, | ORs, ( ) group'
        }
        onChange={e => {
          onChange(e.target.value)
          setWord(wordAt(e.target.selectionStart, e.target.value))
          setHi(0)
          setOpen(true)
        }}
        onKeyUp={track}
        onClick={track}
        onFocus={() => setOpen(true)}
        onBlur={() => setOpen(false)}
        onKeyDown={e => {
          if (!shown) {
            if (e.key === 'Escape') setOpen(false)
            return
          }
          if (e.key === 'ArrowDown') {
            e.preventDefault()
            setHi(h => (h + 1) % ideas.length)
          } else if (e.key === 'ArrowUp') {
            e.preventDefault()
            setHi(h => (h - 1 + ideas.length) % ideas.length)
          } else if (e.key === 'Enter' || e.key === 'Tab') {
            e.preventDefault()
            pick(hiAt)
          } else if (e.key === 'Escape') {
            e.preventDefault()
            setOpen(false)
          }
        }}
      />
      {shown && (
        <span className="qdrop">
          {ideas.map((idea, i) => (
            <button
              key={idea}
              type="button"
              className={i === hiAt ? 'on' : ''}
              // mousedown beats the input's blur, so the pick lands
              onMouseDown={e => {
                e.preventDefault()
                pick(i)
              }}
              onMouseEnter={() => setHi(i)}
            >
              {idea}
            </button>
          ))}
        </span>
      )}
    </span>
  )
}

type Filter = 'all' | 'active' | 'image' | 'video' | 'edit' | 'failed' | 'saved'

// The recency window (`since`, epoch seconds — the unit created_at is in). A
// chip's width is a guess at "a day/week/month", not a calendar rule: the
// server takes an instant, so the chips stay honest about what they send.
const SINCE_S: Record<'day' | 'week' | 'month', number> = { day: 86_400, week: 604_800, month: 2_592_000 }
type Since = 'all' | keyof typeof SINCE_S

const PAGE = 24 // the gallery's window: one screenful of cards per transfer

type BatchResult = { id: string; ok: boolean; action?: string; error?: string }
/** One id's answer from the curation batches (save / tags) — the same contract
 *  as BatchResult: one bad id never aborts the rest. */
type BatchMark = { id: string; ok: boolean; saved?: boolean; tags?: string[]; error?: string }

/** The page's context as far as the CLIENT can judge it (filter + `since`, and
 *  `q` when it is one bare word — which is a tag term, the check below): the
 *  in-flight merge honors it too, so a render in flight never floats onto a page
 *  its tabs, its search or its window excluded — and anything but that one word
 *  (an expression is the server's to parse) leaves the live record alone. */
function pageMatches(j: GenJob, filter: Filter, q: string, since: number): boolean {
  if (filter === 'image' && j.kind !== 'image') return false
  if (filter === 'video' && j.kind !== 'video') return false
  // "edit" is a modifier on the image class (its artifact is a picture too)
  if (filter === 'edit' && !j.edit) return false
  if (filter === 'failed') return false
  if (filter === 'saved' && !j.saved) return false
  if (since && j.created_at < since) return false
  const needle = q.trim()
  if (needle) {
    // one bare word is a tag term (gen_jobs' rule) and checkable here; anything
    // else — an operator, a quote, a qualifier — is the server's to parse, so
    // the merge simply does not claim it
    if (!/^\w[\w-]*$/.test(needle)) return false
    if (!tagsOf(j).includes(normTag(needle))) return false
  }
  return true
}

export default function Gen({ intervalMs, onTab }: { intervalMs: number; onTab?: (t: Tab) => void }) {
  const poll = usePoll(() => api<GenOverview>('/gen'), intervalMs)
  // The history page: cursor per depth in a stack (numbers only) — → pushes
  // the server's `next`, ← drops back to a previous one, and the same page
  // index always asks for the same records.
  const [pageIdx, setPageIdx] = useState(0)
  const cursors = useRef<number[]>([0])
  // Armed by older(), disarmed when a page load (or a context change) lands —
  // a → click before the current page's fetch has resolved would push a
  // cursor read from the PREVIOUS page's `next`, and the new page would just
  // duplicate it.
  const navigating = useRef(false)
  const [filter, setFilter] = useState<Filter>('all')
  // The recency window: which chip is on, and the INSTANT it starts at. The
  // click pins the instant (a re-derived `now` would rewrite the URL every
  // tick and slide records out from under the page); read during render like
  // the cursor stack above. 0 = no window = the whole history.
  const sinceCut = useRef(0)
  const [since, setSince] = useState<Since>('all')
  function pickSince(s: Since) {
    sinceCut.current = s === 'all' ? 0 : Math.floor(Date.now() / 1000 - SINCE_S[s])
    setSince(s)
  }
  const [qIn, setQIn] = useState('')
  const [q, setQ] = useState('')
  const page = usePoll(
    () =>
      api<GenPage>(
        `/gen/jobs?limit=${PAGE}&cursor=${cursors.current[pageIdx] ?? 0}&filter=${filter}&q=${encodeURIComponent(q)}` +
          (sinceCut.current ? `&since=${sinceCut.current}` : ''),
      ),
    intervalMs,
  )
  const pageRefresh = page.refresh
  const pageBooted = useRef(false)
  // A filter/search/window change starts a fresh walk from the newest page — the
  // cursor stack belongs to the previous filter context and is stale the
  // moment any of them changes. Declared BEFORE the refetch effect below: that
  // fetch must see the reset stack (and `?? 0` covers the one render before
  // pageIdx itself settles — a truncated stack reads as the newest page).
  useEffect(() => {
    cursors.current = [0]
    setPageIdx(0)
  }, [filter, q, since])
  // usePoll's first fetch covers the initial params; refetch immediately when
  // the user navigates / refilters / searches instead of waiting for the tick
  useEffect(() => {
    if (!pageBooted.current) {
      pageBooted.current = true
      return
    }
    void pageRefresh()
  }, [pageIdx, filter, q, since, pageRefresh])
  // older()'s guard lifts when the page's fetch lands (a `last` bump) or the
  // context changes — a fetch that fails just leaves → off until one succeeds
  useEffect(() => {
    navigating.current = false
  }, [page.last, filter, q, since])
  // the search is server-side (the whole store is searched, not the page) —
  // debounce the keystrokes so a search doesn't become a poll per character
  useEffect(() => {
    const t = window.setTimeout(() => setQ(qIn.trim()), 300)
    return () => window.clearTimeout(t)
  }, [qIn])

  const [busy, setBusy] = useState<string | null>(null)
  // the selection's tag input (the selbar's "tag" button opens it)
  const [tagOpen, setTagOpen] = useState(false)
  const [tagVal, setTagVal] = useState('')
  // bumped by every curation call (the pin, a tag): the open modal holds a
  // FETCHED full record, which no poll replaces — without this its chips and
  // its ★ would lag a change it just made until it is reopened
  const [rev, setRev] = useState(0)
  const [draft, setDraft] = useState<Draft>(loadDraft)
  // an edit's attached pictures — deliberately OUT of the persisted draft
  // (base64 would eat the localStorage quota); they survive a submit (the same
  // picture twice is a perfectly valid thing to want)
  const [srcs, setSrcs] = useState<Source[]>([])
  const [sel, setSel] = useState<Set<string>>(() => new Set())
  // what the selection carries, remembered per id: the MiB total and the
  // artifact count must survive paging (a job off the current page still
  // counts); refreshed from the record while it is on screen
  const [selMeta, setSelMeta] = useState<Record<string, { b: number; a: boolean }>>({})
  const [open, setOpen] = useState<string | null>(null)
  // the opened job's record at open time — the modal must not vanish when a
  // page change scrolls its record off screen (it re-lives while in-flight and
  // matching the filter/search: the active set is merged into every page)
  const openSnap = useRef<GenJob | GenJobCard | null>(null)
  const [settings, setSettings] = useState(false)
  const [ask, setAsk] = useState<{ ids: string[] } | null>(null)
  const [note, setNote] = useState<string | null>(null)
  const composer = useRef<HTMLDivElement>(null)

  useEffect(() => localStorage.setItem(DRAFT_KEY, JSON.stringify(draft)), [draft])

  async function act(key: string, fn: () => Promise<unknown>) {
    setBusy(key)
    try {
      await fn()
      poll.refresh()
      return true
    } catch (e) {
      if (!(e instanceof Unauthorized)) setNote(String(e instanceof Error ? e.message : e))
      return false
    } finally {
      setBusy(null)
    }
  }

  const o = poll.data
  // This page's window: the fetched records, with the in-flight set merged on
  // top (always fresh from the small poll, always worth showing) — through the
  // same filter/search the page was asked with, so the tabs and search filter
  // everything on screen, not just the fetched records.
  const jobs = useMemo(() => {
    const m = new Map<string, GenJob | GenJobCard>()
    for (const j of page.data?.jobs ?? []) m.set(j.id, j)
    // the live set over the top — a card's progress comes from here, the page's
    // projection carries none. A record the PAGE returned is refreshed whatever
    // the query says; one it did not return merges only where pageMatches is
    // exact (one bare word — a tag term), because an expression is the server's
    // to parse: better a live job that waits for the next page than one the
    // search never asked for.
    const onPage = new Set((page.data?.jobs ?? []).map(j => j.id))
    for (const j of o?.active ?? [])
      if (onPage.has(j.id) || pageMatches(j, filter, q, sinceCut.current)) m.set(j.id, j)
    return [...m.values()].sort((a, b) => Number(isLive(b)) - Number(isLive(a)) || b.created_at - a.created_at)
  }, [page.data, o, filter, q, since])

  // keep the selection's byte/artifact total current for what is on screen
  useEffect(() => {
    setSelMeta(m => {
      let changed = false
      const n = { ...m }
      for (const id of Object.keys(n))
        if (!sel.has(id)) {
          delete n[id]
          changed = true
        }
      for (const j of jobs) {
        if (!sel.has(j.id)) continue
        const v = { b: j.artifact?.size ?? 0, a: !!j.artifact }
        if (!n[j.id] || n[j.id].b !== v.b || n[j.id].a !== v.a) {
          n[j.id] = v
          changed = true
        }
      }
      return changed ? n : m
    })
  }, [jobs, sel])
  const selBytes = Object.values(selMeta).reduce((n, v) => n + v.b, 0)
  const selArts = Object.values(selMeta).filter(v => v.a).length
  // the live record wins while it is on this page (progress updates); the
  // snapshot keeps an off-page modal alive
  const openJob: GenJob | GenJobCard | null = open
    ? (jobs.find(j => j.id === open) ?? (openSnap.current?.id === open ? openSnap.current : null))
    : null

  /** A tag chip drops its name into the box — a shortcut into the search, not a
   *  filter of its own: the box IS the filter, and the language is what the
   *  chips could never express. Appended as one more AND term where the box
   *  holds a COMPLETE expression (balanced group, closed phrase, ends on a
   *  term); a fragment would swallow the tag into whatever it left dangling,
   *  so there the box is reset to the tag instead. */
  function searchFor(text: string) {
    setQIn(v => {
      const cur = v.trim()
      if (!cur) return text
      const complete =
        (cur.match(/\(/g) ?? []).length === (cur.match(/\)/g) ?? []).length &&
        (cur.match(/"/g) ?? []).length % 2 === 0 &&
        /[)\w"]$/.test(cur)
      return complete ? `${cur} ${text}` : text
    })
  }

  function toggle(id: string, on: boolean) {
    setSel(s => {
      const n = new Set(s)
      if (on) n.add(id)
      else n.delete(id)
      return n
    })
  }

  function openJobModal(j: GenJob | GenJobCard) {
    openSnap.current = j
    setOpen(j.id)
  }

  function older() {
    if (navigating.current) return
    const nxt = page.data?.next
    if (nxt == null) return
    navigating.current = true
    if (cursors.current.length <= pageIdx + 1) cursors.current.push(nxt)
    setPageIdx(pageIdx + 1)
  }

  function loadRemix(j: GenJob) {
    // what the composer wants out of a full record: the prompt the modal
    // shows (the rewrite, when there is one — that is what rendered) + the
    // params, as the draft's string fields
    const p = j.params as { size?: string; seed?: number; seconds?: number; latent_upscale?: number }
    setDraft({
      model: j.model,
      prompt: j.enhanced_prompt || j.prompt,
      // the negative that actually rendered — the same rule as the positive above
      negative: j.enhanced_negative || j.negative_prompt || '',
      size: p.size ?? BLANK.size,
      seed: p.seed != null ? String(p.seed) : BLANK.seed,
      seconds: p.seconds != null ? String(p.seconds) : BLANK.seconds,
      // the mode it ran in, back on the chips (no cond block = plain t2v)
      vmode: j.cond?.mode ?? 't2v',
      upscale: (p.latent_upscale ?? 0) > 1,
      enhance: j.enhance,
      // the remix copies the ask, not the pass: the re-render decides for itself
      autotag: null,
      variant: j.enhance_variant ?? '',
      autoFit: false,
      // curation, like the pin: the tags are THIS record's, not the remix's
      saved: false,
      // a remix re-renders ONE model: the fan-out is not copied with it
      sweep: false,
      shots: BLANK.shots,
      tags: [],
    })
    // the job's media remixes too, all stored under /gen/*. A file that is
    // gone is said, not silently dropped.
    const stored: (GenCondInput | GenEditInput)[] = [...(j.edit?.images ?? []), ...(j.cond?.parts ?? [])]
    const refs = stored.map(s => fetchSource(s.url, false, s.mime))
    const mask = j.edit?.mask ? [fetchSource(j.edit.mask.url, true, j.edit.mask.mime)] : []
    if (refs.length + mask.length) {
      // allSettled: a dead session fails every fetch at once — Promise.all
      // would leave the rest of the rejections unhandled
      void Promise.allSettled([...refs, ...mask]).then(rs => {
        const rejected = rs.filter((r): r is PromiseRejectedResult => r.status === 'rejected')
        setSrcs(rejected.length ? [] : rs.flatMap(r => (r.status === 'fulfilled' ? [r.value] : [])))
        // a dead session gets the app's sign-in banner — but a real failure
        // mixed in with it (an artifact GC'd mid-session) still gets said
        const why = rejected.map(r => r.reason).find(r => !(r instanceof Unauthorized))
        if (!why) return
        setNote(
          `remix: media it read is gone (${why instanceof Error ? why.message : String(why)}) — attach it again to repeat the job`,
        )
      })
    } else {
      setSrcs([])
    }
    setOpen(null)
    composer.current?.scrollIntoView({ behavior: 'smooth', block: 'start' })
  }

  function remix(j: GenJob | GenJobCard) {
    // A full record in hand — the live one off the poll, or the modal's
    // fetched one (terminal states are sticky, so it cannot have moved) —
    // remixes directly: no second GET for what the modal is already showing.
    // A card is clipped (prompt) and paramless: fetch the full record first.
    // A failed fetch NEVER falls back to the card — that would load the
    // 200-char clip into the composer as if it were the prompt — refuse with
    // a note instead (the modal closes; the card stands for a retry when the
    // job is still there).
    if ('params' in j) {
      loadRemix(j)
      return
    }
    void api<GenJob>(`/gen/jobs/${j.id}`)
      .then(loadRemix)
      .catch(e => {
        setOpen(null)
        if (!(e instanceof Unauthorized)) setNote(`remix: ${e instanceof Error ? e.message : String(e)}`)
      })
  }

  async function remove(ids: string[]) {
    setAsk(null)
    // a plain `let res` would be narrowed to `never` here — TS doesn't track
    // the closure's assignment — so the result rides in a holder object
    const res: { r: { results: BatchResult[] } | null } = { r: null }
    // act() swallows a request-level failure into the error note — bail
    // before touching the selection, or a batch that never reached the server
    // reads as a successful one. Per-id failures are NOT thrown here: the
    // server's contract is that one bad id never aborts the rest, so the
    // selection and the note follow the per-id answers below
    const ok = await act(`rm:${ids.join(',')}`, async () => {
      res.r = await api<{ results: BatchResult[] }>('/gen/jobs/remove', {
        method: 'POST',
        body: JSON.stringify({ ids }),
      })
    })
    if (!ok || !res.r) return
    // Drop only the ids the server actually acted on — a failed one stays
    // selectable, so the retry names it instead of silently re-404ing it
    const done = new Set(res.r.results.filter(x => x.ok).map(x => x.id))
    if (done.size) {
      setSel(s => {
        const n = new Set(s)
        for (const id of done) n.delete(id)
        return n
      })
      if (open && done.has(open)) setOpen(null)
    }
    // the note says what actually happened, per the response (not a guess
    // from the current page — the batch may span pages)
    const c = res.r.results.filter(x => x.ok && x.action === 'canceled').length
    const d = res.r.results.filter(x => x.ok && x.action === 'deleted').length
    const rest = res.r.results.filter(x => x.ok && x.action === 'done').length
    const bad = res.r.results.length - c - d - rest
    const parts = [c && `${c} canceled`, d && `${d} deleted`, rest && `${rest} already done`, bad && `${bad} failed`].filter(Boolean)
    setNote(parts.join(' · ') || null)
    void pageRefresh()
  }

  /** The three batch curation calls (the pin, the tags, the auto-tag mark),
   *  one shape and one note: the per-id answers are the server's — one bad id
   *  never aborts the rest — so the note says what actually happened rather
   *  than guessing from the selection. All re-poll: the card's ★, its chips and
   *  the pass's mark come from the page. */
  async function curation(path: 'save' | 'tags' | 'autotag', ids: string[], body: Record<string, unknown>, verb: string) {
    const res: { r: { results: BatchMark[] } | null } = { r: null }
    const ok = await act(`${path}:${ids.join(',')}`, async () => {
      res.r = await api<{ results: BatchMark[] }>(`/gen/jobs/${path}`, {
        method: 'POST',
        body: JSON.stringify({ ids, ...body }),
      })
    })
    if (!ok || !res.r) return false
    const bad = res.r.results.filter(x => !x.ok)
    const done = res.r.results.length - bad.length
    if (done) setRev(r => r + 1)
    // the per-id answers ARE the note: "N failed" alone leaves the operator
    // to guess which id and why
    const why = [...new Set(bad.map(b => b.error).filter(Boolean))].join('; ')
    setNote(
      [done && `${done} ${verb}`, bad.length && `${bad.length} failed${why ? ` — ${why}` : ''}`]
        .filter(Boolean)
        .join(' · ') || null,
    )
    void pageRefresh()
    return true
  }

  const setSaved = (ids: string[], on: boolean) => curation('save', ids, { saved: on }, on ? 'kept' : 'unpinned')
  const retag = (ids: string[], add: string[], remove: string[]) => curation('tags', ids, { add, remove }, 'retagged')
  const autotag = (ids: string[]) => curation('autotag', ids, {}, 'marked for tagging')

  if (poll.error) return <div className="banner err">gen: {poll.error}</div>
  if (!o) return <div className="banner">loading…</div>

  const liveIds = new Set(o.active.map(j => j.id))

  return (
    <div className="gen">
      <GenBar
        o={o}
        onSettings={() => setSettings(true)}
        onTab={onTab}
      />

      <div ref={composer}>
        <Composer
          o={o}
          draft={draft}
          setDraft={setDraft}
          srcs={srcs}
          setSrcs={setSrcs}
          running={busy !== null}
          onSubmit={async () => {
            setBusy('new')
            try {
              // a sweep is the same ask fanned out server-side: one record per
              // (model, shot), so the flash names the fan-out, not one job
              const r = draft.sweep && resolveModel(o, draft.model).kind === 'image'
                ? await api<{ sweep: string; results: { ok: boolean }[] }>('/gen/sweep', {
                    method: 'POST',
                    body: JSON.stringify(sweepPayload(draft, o, srcs)),
                  })
                : await api<{ id: string }>('/gen/jobs', {
                    method: 'POST',
                    body: JSON.stringify(draftPayload(draft, o, srcs)),
                  })
              poll.refresh()
              return 'id' in r ? r.id : `sweep ${r.results.filter(x => x.ok).length}/${r.results.length} · ${r.sweep}`
            } finally {
              setBusy(null)
            }
          }}
        />
      </div>

      {note && (
        <div className="banner note-bar" onClick={() => setNote(null)}>
          {note} <span className="muted">✕</span>
        </div>
      )}

      <div className="card jobs">
        <div className="jobs-bar">
          <Segmented
            value={filter}
            onChange={setFilter}
            options={[
              { value: 'all', label: 'all', count: o.counts.all },
              { value: 'active', label: 'active', count: o.counts.active },
              { value: 'image', label: 'image', count: o.counts.image },
              { value: 'edit', label: 'edit', count: o.counts.edit },
              { value: 'video', label: 'video', count: o.counts.video },
              { value: 'failed', label: 'failed', count: o.counts.failed },
              {
                value: 'saved',
                label: 'saved',
                count: o.counts.saved,
                title: `${o.counts.saved} pinned — past the age GC and the store's count cap · ${(o.counts.saved_bytes / 1048576).toFixed(1)} MiB on disk`,
              },
            ]}
          />
          <QueryBox
            value={qIn}
            onChange={setQIn}
            vocab={o.tags ?? {}}
            placeholder={'fox, fox | city, -night, "a red fox"'}
          />
          <span className="sp" />
          <Segmented
            value={since}
            onChange={pickSince}
            options={[
              { value: 'day', label: '24h', title: 'queued in the last day' },
              { value: 'week', label: '7d', title: 'queued in the last week' },
              { value: 'month', label: '30d', title: 'queued in the last 30 days' },
              { value: 'all', label: 'all', title: 'the whole history — no window' },
            ]}
          />
          <span className="pgnp">
            <button
              className="mini"
              disabled={pageIdx === 0}
              onClick={() => setPageIdx(i => Math.max(0, i - 1))}
              title="newer"
            >
              ←
            </button>
            <button className="mini" disabled={page.data?.next == null} onClick={older} title="older">
              →
            </button>
          </span>
          {sel.size > 0 ? (
            <span className="selbar">
              <b>{sel.size}</b> selected
              {selArts > 0 && <span className="muted">· {(selBytes / 1048576).toFixed(1)} MiB</span>}
              <button
                disabled={busy !== null || selArts === 0}
                onClick={() =>
                  void act('archive', async () => {
                    await download('/gen/jobs/archive', { ids: [...sel] }, 'panel-gen.zip')
                  })
                }
                title={selArts ? `the ${selArts} artifact${selArts === 1 ? '' : 's'} as one zip (plus a prompts.txt)` : 'none of these has an artifact'}
              >
                {busy === 'archive' ? 'zipping…' : 'download'}
              </button>
              <button
                disabled={busy !== null}
                onClick={() => void setSaved([...sel], true)}
                title="save the selection to the gallery — it outlives the age GC and the store's count cap"
              >
                save
              </button>
              {tagOpen ? (
                <input
                  className="search"
                  autoFocus
                  placeholder="tag — Enter adds it to the selection"
                  maxLength={32}
                  value={tagVal}
                  disabled={busy !== null}
                  onChange={e => setTagVal(e.target.value)}
                  onKeyDown={async e => {
                    if (e.key === 'Enter') {
                      e.preventDefault()
                      const name = normTag(tagVal)
                      if (name && (await retag([...sel], [name], []))) {
                        setTagVal('')
                        setTagOpen(false)
                      }
                    } else if (e.key === 'Escape') {
                      setTagVal('')
                      setTagOpen(false)
                    }
                  }}
                  onBlur={() => setTagOpen(false)}
                />
              ) : (
                <button disabled={busy !== null} onClick={() => setTagOpen(true)} title="add a tag to every selected job">
                  tag
                </button>
              )}
              <button
                disabled={busy !== null}
                onClick={() => void autotag([...sel])}
                title={
                  o.autotag_target.ok
                    ? 'queue the selection for the auto-tag pass — it selects from the gallery’s own vocabulary (a picture still rendering is tagged once it finishes)'
                    : o.autotag_target.reason || 'auto-tag target misconfigured'
                }
              >
                auto-tag
              </button>
              <button className="danger" disabled={busy !== null} onClick={() => setAsk({ ids: [...sel] })}>
                delete
              </button>
              <button className="mini" title="clear selection" onClick={() => { setSel(new Set()); setTagOpen(false) }}>
                ✕
              </button>
            </span>
          ) : (
            <button
              className="mini selall"
              disabled={jobs.length === 0}
              title="every job on this page (the batch endpoints take any ids)"
              onClick={() => setSel(new Set(jobs.map(j => j.id)))}
            >
              select all
            </button>
          )}
        </div>

        {/* the overview is the tab's oxygen — without it there is nothing to
            render. A REFUSED query is not: the box stays where it is, so the
            mistake gets fixed in it instead of from a banner with no way back
            (the server's message names the character) */}
        {page.error ? (
          <div className="banner err" title="the query was refused — fix it in the box above">
            {page.error}
          </div>
        ) : (
          <div className="jgrid">
            {jobs.map(j => (
              <JobCard
                key={j.id}
                job={j}
                selected={sel.has(j.id)}
                onSel={on => toggle(j.id, on)}
                onOpen={() => openJobModal(j)}
                onRemove={() => setAsk({ ids: [j.id] })}
                onSave={on => setSaved([j.id], on)}
                onTag={name => searchFor(name)}
                onSweep={id => searchFor(`sweep:${id}`)}
              />
            ))}
            {jobs.length === 0 && (
              <div className="empty">
                {q || filter !== 'all' || since !== 'all'
                  ? q
                    ? 'nothing matches — a bare word is a tag, so "word" in quotes is the one that reaches the prompts'
                    : 'nothing matches'
                  : 'queue something above'}
              </div>
            )}
          </div>
        )}
      </div>

      {openJob && (
        <JobModal
          key={openJob.id} // remount per job: the editor's state is that job's
          job={openJob}
          o={o}
          tick={poll.last ?? 0} // the full-record fetch's retry clock
          busy={busy !== null}
          rev={rev}
          onClose={() => setOpen(null)}
          onRemove={j => setAsk({ ids: [j.id] })}
          onRemix={remix}
          onSave={on => setSaved([openJob.id], on)}
          onRetag={(add, remove) => retag([openJob.id], add, remove)}
          onAutotag={() => void autotag([openJob.id])}
        />
      )}

      {ask && (
        <ConfirmModal
          title={
            ask.ids.some(id => liveIds.has(id))
              ? 'cancel / delete these jobs?'
              : `delete ${ask.ids.length} job${ask.ids.length === 1 ? '' : 's'}?`
          }
          body={
            <div className="asklist">
              {ask.ids.map(id => {
                const j = jobs.find(x => x.id === id) ?? (openSnap.current?.id === id ? openSnap.current : null)
                return (
                  <div key={id}>
                    <code>{shortId(id)}</code>{' '}
                    <span className="muted">{j ? `${j.model} · ${j.prompt.slice(0, 60)}` : id}</span>
                  </div>
                )
              })}
              <p className="muted">
                in-flight jobs are canceled and stay in the history; finished ones lose their record and their files.
              </p>
            </div>
          }
          confirm={ask.ids.length === 1 ? 'delete' : `delete ${ask.ids.length}`}
          danger
          busy={busy !== null}
          onClose={() => setAsk(null)}
          onConfirm={() => void remove(ask.ids)}
        />
      )}

      {settings && <SettingsModal o={o} busy={busy !== null} onSaved={poll.refresh} onClose={() => setSettings(false)} />}
    </div>
  )
}

/** The composer draft + its attached pictures as the create endpoint wants
 *  them (the draft is UI state: strings, the settings-default sentinel, and
 *  fields the model may not take). Pictures in the body make it an EDIT. */
function draftPayload(draft: Draft, o: GenOverview, srcs: Source[]) {
  const { effective, kind, resolved, purpose } = resolveModel(o, draft.model)
  const params: Record<string, unknown> = {}
  if (draft.size.trim()) params.size = draft.size.trim()
  const seed = Number(draft.seed)
  if (draft.seed.trim() !== '' && Number.isFinite(seed)) params.seed = Math.trunc(seed)
  const seconds = Number(draft.seconds)
  // an emptied field omits seconds (radiance's default length applies) —
  // the same rule as seed; sending Number('') would 400 on 0
  if (kind === 'video' && draft.seconds.trim() !== '' && Number.isFinite(seconds)) params.seconds = seconds
  // the latent upscaler — only models with one (the draft's flag can outlive
  // a model switch, so the payload mirrors the gate); 1 is the absence
  const up = kind === 'video' && draft.upscale && resolved ? (LATENT_UPSCALES[resolved] ?? 0) : 0
  if (up > 1) params.latent_upscale = up
  const refs = srcs.filter(s => !s.mask && !s.clip)
  const mask = srcs.find(s => s.mask)
  const clips = srcs.filter(s => s.clip)
  const body: Record<string, unknown> = { model: effective, prompt: draft.prompt.trim(), params }
  // t2v is the absence: a mode is sent only by a video job (a stale draft
  // never leaks one onto an image model)
  const vmode: GenVideoMode = kind === 'video' ? draft.vmode : 't2v'
  if (vmode !== 't2v') body.mode = vmode
  // empty sends NO negative_prompt (a guidance-distilled model refuses one),
  // and so does a model the settings hide the field for — draft text can
  // outlive a model switch, so the payload mirrors the gate
  if (draft.negative.trim() && negativeOn(o, resolved || null, kind)) body.negative_prompt = draft.negative.trim()
  if (refs.length) body.images = refs.map(s => s.dataUrl)
  // a mask belongs to the first picture; without one the server refuses it
  // (and a video job has no mask)
  if (refs.length && mask) body.mask = mask.dataUrl
  if (clips.length) body.clips = clips.map(s => s.dataUrl)
  // the picked prompt set — only when the model offers it for this job's mode;
  // "default" is the absence
  const pMode = promptMode(kind, refs.length > 0 || purpose === 'edit', vmode)
  let ev = ''
  if (pMode && resolved) {
    ev = effVariantOf(promptVariants(o, resolved, pMode), draft.variant)
    if (ev && ev !== 'default') body.enhance_variant = ev
  }
  // the enhance toggle renders off when the strict (model, variant, mode)
  // lookup misses — the payload must say the same, or create 400s on a
  // rewrite the UI never claimed
  const rewrite = !!pMode && !!resolved && promptSet(o, resolved, pMode, ev)
  if (draft.enhance !== null) body.enhance = draft.enhance && rewrite
  // the auto-tag ask: images only (a video job's explicit true is a 400), and
  // the payload must not claim a pass the target cannot run
  if (draft.autotag !== null && kind === 'image') body.autotag = draft.autotag && o.autotag_target.ok
  // the auto-fit's mark — the claim carries no trust: create records
  // size_origin "fit" only when the size IS the fit it computes itself
  if (draft.autoFit && typeof params.size === 'string') body.fit = true
  // the pin — only when asked for (the field is the absence otherwise)
  if (draft.saved) body.saved = true
  // the tags typed at the composer: the record carries them from birth (an
  // empty list is the absence — the field is the server's default)
  if (draft.tags.length) body.tags = draft.tags
  return body
}

/** A sweep's body: the one job's ask (the frame, the pictures, the curation)
 *  with the model taken out — the server's own list of image models decides.
 *  The draft's model still prices the frame, which is the point: the sweep
 *  compares models at ONE frame. */
function sweepPayload(draft: Draft, o: GenOverview, srcs: Source[]) {
  const { model: _m, mode: _mode, clips: _clips, ...rest } = draftPayload(draft, o, srcs) as Record<string, unknown>
  return { ...rest, models: [] as string[], shots: draft.shots }
}

/** Purpose key → the class it names. "edit" is an IMAGE model read through the
 *  picture path — the same artifact class. */
const PURPOSE_KIND: Record<string, 'image' | 'video'> = { image: 'image', video: 'video', edit: 'image' }

/** Purpose key or model name → what it resolves to. An empty selection falls
 *  back to the configured purposes (so the composer is useful before anyone
 *  touches the model field). */
function resolveModel(o: GenOverview, model: string) {
  const imageModels = Object.entries(o.models)
    .filter(([, m]) => m.kind === 'image')
    .map(([n]) => n)
  const videoModels = Object.entries(o.models)
    .filter(([, m]) => m.kind === 'video')
    .map(([n]) => n)
  // what the "edit" purpose could name — the server's rule: UNPROBED (null)
  // is not "refuses pictures"
  const editModels = imageModels.filter(n => o.models[n].edits !== false)
  // image → video → edit: an empty composer falls back to the plain-generation
  // models first (its default is never the model the operator pointed "edit"
  // at)
  const effective =
    model || o.purposes.image || o.purposes.video || o.purposes.edit || imageModels[0] || videoModels[0] || ''
  const purpose = effective in o.purposes ? effective : null
  const kind = purpose ? PURPOSE_KIND[purpose] ?? null : o.models[effective]?.kind ?? null
  const resolved = purpose ? o.purposes[purpose] : effective
  return { imageModels, videoModels, editModels, effective, kind, resolved, purpose }
}

/** The negative field's gate (gen settings' `negative`, per model): an image
 *  model is offered it unless the flag is false, a video model only when the
 *  flag is true (radiance takes a negative only when the model guides). */
function negativeOn(o: GenOverview, model: string | null, kind: string | null): boolean {
  if (!model) return true
  const neg = o.negative ?? {}
  if (kind === 'video') return neg[model] === true
  return neg[model] !== false
}

// ── the enhancement prompt's axes (gen settings: prompts[model][variant][mode])
const PROMPT_MODES = ['image', 'edit', 'video', 'i2v', 'fl2v', 'ref2v', 'v2v']
const MODE_LABEL: Record<string, string> = {
  image: 'image gen',
  edit: 'edit',
  video: 'video (t2v)',
  i2v: 'i2v first frame',
  fl2v: 'fl2v first + last',
  ref2v: 'ref2v references',
  v2v: 'v2v source clip',
}
const VARIANT_RE = /^[A-Za-z0-9][A-Za-z0-9-]{0,31}$/

/** The named prompt sets that would serve (model, mode) — the enhance step's
 *  lookup is strict (model, variant, mode): a set counts only when it has
 *  text for THIS mode. "default" (the unnamed set) sorts first. */
function promptVariants(o: GenOverview, model: string, mode: string): string[] {
  const sets = o.enhance.prompts[model]
  if (!sets) return []
  const vs = Object.entries(sets)
    .filter(([, mm]) => (mm[mode]?.text ?? '').trim() !== '')
    .map(([v]) => v)
  return vs.sort((a, b) => (a === 'default' ? -1 : b === 'default' ? 1 : a.localeCompare(b)))
}

/** What a pick (or the absence of one) resolves to: the picked set when the
 *  model offers it, else the "default" set, else the model's ONLY set.
 *  '' = nothing (the enhance step would render the prompt as-is). */
function effVariantOf(variants: string[], picked: string): string {
  if (variants.includes(picked)) return picked
  if (variants.includes('default')) return 'default'
  return variants.length === 1 ? variants[0] : ''
}

/** Would the enhance step actually find a prompt for (model, variant, mode)
 *  — create's own strict lookup, so the toggle and the payload can never
 *  claim a rewrite the server would refuse. */
function promptSet(o: GenOverview, model: string, mode: string, variant: string): boolean {
  return ((o.enhance.prompts[model] ?? {})[variant || 'default']?.[mode]?.text ?? '').trim() !== ''
}

function promptJson(o: GenOverview, model: string, mode: string, variant: string): boolean {
  return (o.enhance.prompts[model] ?? {})[variant || 'default']?.[mode]?.json === true
}
