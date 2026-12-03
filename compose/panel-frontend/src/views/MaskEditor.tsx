// MaskEditor — paint the part of an edit's first picture the model may repaint.
//
// Strokes are vectors in the picture's own pixel space: on apply they are
// replayed into a canvas of the picture's exact size. The attached mask stays
// raw (the browser already decoded it for the chip) and composites at each
// replay's resolution — full size in the export. undo moves the op list;
// invert bakes the painting into one layer (its complement, at CAP) — undo
// steps back. The display canvas is the stage itself, redrawn through the view
// transform — crisp at any zoom. radiance resamples the mask with the first
// picture and reads its alpha, so the export renders the flipped polarity
// (opaque black, the paint punched out): one render() serves both the preview
// and the mask, with no decoding or thresholding.

import { useEffect, useRef, useState } from 'react'
import { SRC_MAX_BYTES } from '../gen'
import { Modal, Segmented, Toggle } from '../ui'

/** What the composer needs to turn a painting into a mask picture. */
export interface Painted {
  dataUrl: string
  bytes: number
  mime: string
  w: number
  h: number
}

interface Props {
  src: { name: string; dataUrl: string; w?: number; h?: number }
  /** a mask already attached — opened so it can be refined, not replaced */
  mask?: { dataUrl: string; w?: number; h?: number } | null
  onApply: (m: Painted) => void
  /** drop the attached mask (no painting replaces it) */
  onRemove?: () => void
  onClose: () => void
}

// the "may change" layer over any picture; the mask itself is black + alpha
const PAINT = '#ff3d71'
const CAP = 2048 // invert's working resolution (strokes and the raw mask replay full-size)
const ZMAX = 16
const BRUSH_KEY = 'panel.gen.brush'

type Stroke = { t: 's'; erase: boolean; px: number; pts: number[] }
type Layer = { t: 'b'; c: HTMLCanvasElement }
// the attached mask, raw: render() composites it at each replay's resolution
// (it is always ops[0] — see render)
type MaskOp = { t: 'm'; img: HTMLImageElement }
type Op = Stroke | MaskOp | Layer
type Tool = 'brush' | 'erase' | 'pan'

const ctx2d = (c: HTMLCanvasElement) => c.getContext('2d')!

function canvas(w: number, h: number) {
  const c = document.createElement('canvas')
  c.width = Math.max(1, Math.round(w))
  c.height = Math.max(1, Math.round(h))
  return c
}

const loadImage = (url: string) =>
  new Promise<HTMLImageElement>((res, rej) => {
    const i = new Image()
    i.onload = () => res(i)
    i.onerror = () => rej(new Error('it could not be decoded'))
    i.src = url
  })

/** One stroke's path in picture pixels. With `flip` (the mask's polarity) the
 *  composites swap: painting punches the opaque mask, erasing fills it back. */
function paintPath(ctx: CanvasRenderingContext2D, op: Stroke, pts: number[], flip: boolean) {
  ctx.globalCompositeOperation = op.erase === flip ? 'source-over' : 'destination-out'
  ctx.strokeStyle = ctx.fillStyle = flip ? '#000' : PAINT
  ctx.lineWidth = op.px
  if (pts.length <= 2) {
    // a tap — Safari draws nothing for a zero-length stroked path
    ctx.beginPath()
    ctx.arc(pts[0], pts[1], op.px / 2, 0, Math.PI * 2)
    ctx.fill()
    return
  }
  ctx.beginPath()
  ctx.moveTo(pts[0], pts[1])
  for (let i = 2; i < pts.length; i += 2) ctx.lineTo(pts[i], pts[i + 1])
  ctx.stroke()
}

/** Replay the ops: the paint layer, or the mask itself when `flip`. `k` is
 *  picture px per canvas px, (ox,oy) the picture's top-left in canvas px. The
 *  raw mask op is always ops[0], on the canvas the clear (and, flipped, the
 *  black fill) just prepared — that is what lets it composite in place. */
function render(
  ops: Op[],
  ctx: CanvasRenderingContext2D,
  k: number,
  ox: number,
  oy: number,
  W: number,
  H: number,
  flip: boolean,
) {
  ctx.setTransform(1, 0, 0, 1, 0, 0)
  ctx.globalCompositeOperation = 'source-over'
  ctx.clearRect(0, 0, ctx.canvas.width, ctx.canvas.height)
  if (flip) {
    ctx.fillStyle = '#000'
    ctx.fillRect(0, 0, ctx.canvas.width, ctx.canvas.height)
  }
  ctx.setTransform(k, 0, 0, k, ox, oy)
  ctx.lineJoin = ctx.lineCap = 'round'
  for (const op of ops) {
    if (op.t === 'm') {
      // the raw mask: composite at THIS replay's resolution — stage px on
      // screen, full px in the export — with no baked copy
      if (flip) {
        // keep = the mask's opaque black: destination-in erases the fill
        // under the mask's transparent ("may change") pixels only
        ctx.globalCompositeOperation = 'destination-in'
      } else {
        // paint space: PAINT the picture, the mask's opaque pixels punch it
        ctx.globalCompositeOperation = 'source-over'
        ctx.fillStyle = PAINT
        ctx.fillRect(0, 0, W, H)
        ctx.globalCompositeOperation = 'destination-out'
      }
      ctx.drawImage(op.img, 0, 0, W, H)
      continue
    }
    if (op.t === 'b') {
      ctx.globalCompositeOperation = flip ? 'destination-out' : 'source-over'
      ctx.drawImage(op.c, 0, 0, W, H)
      continue
    }
    paintPath(ctx, op, op.pts, flip)
  }
  ctx.setTransform(1, 0, 0, 1, 0, 0)
  ctx.globalCompositeOperation = 'source-over'
}

export default function MaskEditor({ src, mask, onApply, onRemove, onClose }: Props) {
  const W = src.w ?? 0
  const H = src.h ?? 0
  const [tool, setTool] = useState<Tool>('brush')
  const [bpct, setBpct] = useState(() => {
    const v = Number(localStorage.getItem(BRUSH_KEY))
    return v >= 0.5 && v <= 25 ? v : 4
  })
  const [ops, setOps] = useState<Op[]>([])
  const [back, setBack] = useState<Op[][]>([])
  const [fwd, setFwd] = useState<Op[][]>([])
  const [show, setShow] = useState(true)
  const [view, setView] = useState({ z: 1, x: 0, y: 0 })
  const [box, setBox] = useState({ w: 0, h: 0 })
  const [note, setNote] = useState<string | null>(null)
  const [err, setErr] = useState<string | null>(null)
  const [busy, setBusy] = useState(false)

  const stage = useRef<HTMLDivElement>(null)
  const cv = useRef<HTMLCanvasElement>(null)
  const ring = useRef<HTMLSpanElement>(null)
  const opsRef = useRef<Op[]>([])
  const live = useRef<Stroke | null>(null)
  const pan = useRef<{ x: number; y: number; px: number; py: number } | null>(null)
  const ptrs = useRef(new Map<number, { x: number; y: number }>())
  const pinch = useRef<{ d: number; z: number; mx: number; my: number; x: number; y: number } | null>(null)

  useEffect(() => localStorage.setItem(BRUSH_KEY, String(bpct)), [bpct])
  useEffect(() => {
    opsRef.current = ops
  }, [ops])

  // the stage is a fixed box; the picture is contained in it, and the stage never scrolls
  useEffect(() => {
    const el = stage.current
    if (!el) return
    const ro = new ResizeObserver(() => setBox({ w: el.clientWidth, h: el.clientHeight }))
    ro.observe(el)
    return () => ro.disconnect()
  }, [])

  // an attached mask opens as the painting (refined, not replaced)
  useEffect(() => {
    let on = true
    if (!mask?.dataUrl || !W || !H) return
    if (mask.w && mask.h && (mask.w !== W || mask.h !== H)) {
      setNote(`the attached mask is ${mask.w}x${mask.h}, the picture is ${W}x${H} — starting from an empty one`)
      return
    }
    void loadImage(mask.dataUrl)
      .then(img => {
        if (!on) return
        // strokes committed before the decode landed stay on top of the mask;
        // the undo history is dropped — its snapshots predate it, and
        // restoring one would quietly un-attach the mask
        setBack([])
        setFwd([])
        opsRef.current = [{ t: 'm', img }, ...opsRef.current]
        setOps(opsRef.current)
      })
      .catch(() => {
        if (on) setNote('the attached mask could not be opened — starting from an empty one')
      })
    return () => {
      on = false
    }
  }, [mask, W, H])

  // fit: the whole picture in the box; view.z multiplies it (1.0× = shown entire)
  const fit = W && H && box.w ? Math.min(box.w / W, box.h / H) : 1
  const scale = fit * view.z
  const iw = W * scale
  const ih = H * scale
  const left = box.w / 2 + view.x - iw / 2
  const top = box.h / 2 + view.y - ih / 2
  const bpx = Math.max(1, ((bpct || 4) / 100) * Math.min(W || 1, H || 1))

  function paint() {
    const c = cv.current
    if (!c || !W || !box.w) return
    const dpr = Math.min(2, window.devicePixelRatio || 1)
    const cw = Math.max(1, Math.round(box.w * dpr))
    const ch = Math.max(1, Math.round(box.h * dpr))
    if (c.width !== cw || c.height !== ch) {
      c.width = cw
      c.height = ch
    }
    render(opsRef.current, ctx2d(c), scale * dpr, left * dpr, top * dpr, W, H, false)
  }

  useEffect(paint, [ops, view, box, show, W, H, scale, left, top])

  /** The view's canvas transform, so an in-flight stroke draws without a re-render. */
  function setXf(ctx: CanvasRenderingContext2D) {
    const dpr = Math.min(2, window.devicePixelRatio || 1)
    ctx.setTransform(scale * dpr, 0, 0, scale * dpr, left * dpr, top * dpr)
    ctx.lineJoin = ctx.lineCap = 'round'
  }

  /** Pointer → picture pixels (the stage's border sits outside the geometry). */
  function at(cx: number, cy: number) {
    const el = stage.current!
    const r = el.getBoundingClientRect()
    return {
      x: (cx - r.left - el.clientLeft - left) / scale,
      y: (cy - r.top - el.clientTop - top) / scale,
    }
  }

  /** A pan never loses the picture: at most the overflow, plus a share of the
   *  part that is on screen. */
  const clampPan = (v: number, img: number, bx: number) => {
    const lim = Math.max(0, (img - bx) / 2) + Math.min(img, bx) * 0.4
    return Math.max(-lim, Math.min(lim, v))
  }

  const scale0 = (z: number) => fit * z

  function panTo(z: number, x: number, y: number) {
    setView({ z, x: clampPan(x, W * scale0(z), box.w), y: clampPan(y, H * scale0(z), box.h) })
  }

  /** Zoom about a stage point (default: its centre), keeping the picture pixel
   *  under it. px/py are border-box offsets; the geometry is inside the border. */
  function zoomAt(f: number, px?: number, py?: number) {
    const el = stage.current
    if (!el) return
    const r = el.getBoundingClientRect()
    const z = Math.min(ZMAX, Math.max(1, view.z * f))
    if (z === view.z) return
    const cx = (px ?? r.width / 2) - el.clientLeft
    const cy = (py ?? r.height / 2) - el.clientTop
    const s = scale0(z) / scale
    const ox = cx - el.clientWidth / 2 - view.x
    const oy = cy - el.clientHeight / 2 - view.y
    panTo(z, cx - el.clientWidth / 2 - ox * s, cy - el.clientHeight / 2 - oy * s)
  }

  // non-passive so a zoom can preventDefault the scroll; the ref keeps the handler on the current view
  const zoomRef = useRef(zoomAt)
  useEffect(() => {
    zoomRef.current = zoomAt
  })
  useEffect(() => {
    const el = stage.current
    if (!el) return
    const on = (e: WheelEvent) => {
      // ⌘/ctrl+wheel (a trackpad pinch) zooms; a plain wheel scrolls the dialog
      if (!e.ctrlKey && !e.metaKey) return
      e.preventDefault()
      const r = el.getBoundingClientRect()
      zoomRef.current(Math.exp(-e.deltaY * 0.0016), e.clientX - r.left, e.clientY - r.top)
    }
    el.addEventListener('wheel', on, { passive: false })
    return () => el.removeEventListener('wheel', on)
  }, [])

  const keyRef = useRef<(e: KeyboardEvent) => void>(() => {})
  useEffect(() => {
    keyRef.current = e => {
      // text controls keep their keys — the slider and the toggle don't type, so ours still land
      const t = e.target
      if (
        t instanceof HTMLTextAreaElement ||
        t instanceof HTMLSelectElement ||
        (t instanceof HTMLInputElement && t.type !== 'range' && t.type !== 'checkbox')
      )
        return
      const k = e.key.toLowerCase()
      if ((e.metaKey || e.ctrlKey) && k === 'z') {
        e.preventDefault()
        if (e.shiftKey) redo()
        else undo()
      } else if (k === 'b') setTool('brush')
      else if (k === 'e') setTool('erase')
      else if (k === 'h') setTool('pan')
      else if (k === '[') setBpct(v => Math.max(0.5, v - 1))
      else if (k === ']') setBpct(v => Math.min(25, v + 1))
      else if (k === '+' || k === '=') zoomAt(1.5)
      else if (k === '-') zoomAt(1 / 1.5)
      else if (k === '0') panTo(1, 0, 0)
    }
  })
  useEffect(() => {
    if (!W || !H) return
    const on = (e: KeyboardEvent) => keyRef.current(e)
    window.addEventListener('keydown', on)
    return () => window.removeEventListener('keydown', on)
  }, [W, H])

  // the ring is a brush mark: a switch to the pan tool hides it now, not on the next move
  useEffect(() => {
    if (tool === 'pan' && ring.current) ring.current.style.opacity = '0'
  }, [tool])

  function commit(next: Op[]) {
    // snapshot now, not in the updater: React evaluates it eagerly or at
    // flush, and a post-change snapshot makes undo a no-op
    const prev = opsRef.current
    setBack(b => [...b.slice(-39), prev])
    setFwd([])
    opsRef.current = next
    setOps(next)
  }

  function undo() {
    if (!back.length) return
    const prev = back[back.length - 1]
    setBack(back.slice(0, -1))
    setFwd([opsRef.current, ...fwd])
    opsRef.current = prev
    setOps(prev)
  }

  function redo() {
    if (!fwd.length) return
    const next = fwd[0]
    setFwd(fwd.slice(1))
    setBack([...back, opsRef.current])
    opsRef.current = next
    setOps(next)
  }

  /** Paint the parts to keep instead (an everything-but-one-thing edit). The
   *  complement is committed as the ONLY op: appended, it would carry a hole
   *  exactly where the old paint is, and the old paint would show through it. */
  function invert() {
    const k = Math.min(1, CAP / Math.max(W, H))
    const src2 = canvas(W * k, H * k)
    render(opsRef.current, ctx2d(src2), k, 0, 0, W, H, false)
    const out = canvas(W * k, H * k)
    const ctx = ctx2d(out)
    ctx.fillStyle = PAINT
    ctx.fillRect(0, 0, out.width, out.height)
    ctx.globalCompositeOperation = 'destination-out'
    ctx.drawImage(src2, 0, 0)
    commit([{ t: 'b', c: out }])
  }

  function apply() {
    setErr(null)
    if (!W || !H) return
    setBusy(true)
    // let the button redraw before the full-size canvas and its encode block
    window.setTimeout(() => {
      const c = canvas(W, H)
      render(opsRef.current, ctx2d(c), 1, 0, 0, W, H, true)
      const dataUrl = c.toDataURL('image/png')
      const bytes = Math.round((dataUrl.length - dataUrl.indexOf(',') - 1) * 0.75)
      if (bytes > SRC_MAX_BYTES) {
        setBusy(false)
        setErr(`the mask is ${(bytes / 1048576).toFixed(1)} MiB — a picture is at most ${SRC_MAX_BYTES / 1048576} MiB, paint it with a coarser brush`)
        return
      }
      onApply({ dataUrl, bytes, mime: 'image/png', w: W, h: H })
    }, 40)
  }

  // ── pointer input (one path for mouse, touch and pen) ──────────────────

  function down(e: React.PointerEvent) {
    // the stage is unmeasured for one frame after the modal opens (the fit
    // falls back to 1): a stroke in that window would paint against the
    // unmeasured geometry
    if (!W || !H || !box.w) return
    // a mouse's other buttons are distinct pointers — dropping them here keeps
    // a held one from counting as a second finger (a fake pinch); middle pans, below
    if (e.pointerType === 'mouse' && e.button > 1) return
    setErr(null)
    const el = stage.current!
    try {
      el.setPointerCapture(e.pointerId)
    } catch {
      /* captured elsewhere already */
    }
    ptrs.current.set(e.pointerId, { x: e.clientX, y: e.clientY })
    if (ptrs.current.size >= 2) {
      // a second finger starts a pinch: drop the in-flight stroke, or its pixels outlive the op
      live.current = null
      pan.current = null
      paint()
      const [a, b] = [...ptrs.current.values()]
      const r = el.getBoundingClientRect()
      pinch.current = {
        d: Math.hypot(a.x - b.x, a.y - b.y) || 1,
        z: view.z,
        mx: (a.x + b.x) / 2 - r.left - el.clientLeft - el.clientWidth / 2,
        my: (a.y + b.y) / 2 - r.top - el.clientTop - el.clientHeight / 2,
        x: view.x,
        y: view.y,
      }
      return
    }
    if (tool === 'pan' || e.button === 1) {
      // cancel the browser's own drag too (a middle button starts its auto-scroll)
      e.preventDefault()
      if (ring.current) ring.current.style.opacity = '0'
      pan.current = { x: e.clientX, y: e.clientY, px: view.x, py: view.y }
      return
    }
    const p = at(e.clientX, e.clientY)
    const op: Stroke = { t: 's', erase: tool === 'erase', px: bpx, pts: [p.x, p.y] }
    live.current = op
    const c = cv.current
    if (c) {
      const ctx = ctx2d(c)
      setXf(ctx)
      paintPath(ctx, op, op.pts, false)
    }
  }

  function moveEv(e: React.PointerEvent) {
    if (e.pointerType === 'mouse') ringTo(e)
    const held = ptrs.current.get(e.pointerId)
    if (!held) return
    held.x = e.clientX
    held.y = e.clientY
    const st = stage.current
    if (pinch.current && ptrs.current.size >= 2 && st) {
      const r = st.getBoundingClientRect()
      const [a, b] = [...ptrs.current.values()]
      const p0 = pinch.current
      const d = Math.hypot(a.x - b.x, a.y - b.y) || 1
      const z = Math.min(ZMAX, Math.max(1, (p0.z * d) / p0.d))
      const s = scale0(z) / scale0(p0.z)
      const mx = (a.x + b.x) / 2 - r.left - st.clientLeft - st.clientWidth / 2
      const my = (a.y + b.y) / 2 - r.top - st.clientTop - st.clientHeight / 2
      panTo(z, mx - (p0.mx - p0.x) * s, my - (p0.my - p0.y) * s)
      return
    }
    if (pan.current) {
      panTo(view.z, pan.current.px + (e.clientX - pan.current.x), pan.current.py + (e.clientY - pan.current.y))
      return
    }
    const op = live.current
    if (!op) return
    const ne = e.nativeEvent
    const evs = typeof ne.getCoalescedEvents === 'function' ? ne.getCoalescedEvents() : []
    const pts: number[] = []
    for (const s of evs.length ? evs : [ne]) {
      const p = at(s.clientX, s.clientY)
      pts.push(p.x, p.y)
    }
    if (!pts.length) return
    const c = cv.current
    if (!c) return
    const from = op.pts.slice(-2)
    op.pts = op.pts.concat(pts)
    // only the new segment — cheap while drawn; pointerup commits and replays the whole stroke
    const ctx = ctx2d(c)
    setXf(ctx)
    paintPath(ctx, op, from.concat(pts), false)
  }

  function up(e: React.PointerEvent) {
    // an up for a pointer down() refused (a mouse's other buttons) finishes nothing
    if (!ptrs.current.has(e.pointerId)) return
    ptrs.current.delete(e.pointerId)
    if (pinch.current) {
      if (ptrs.current.size >= 2) return
      // the last finger left from a pinch carries on panning
      pinch.current = null
      const rest = [...ptrs.current.values()][0]
      if (rest) pan.current = { x: rest.x, y: rest.y, px: view.x, py: view.y }
      return
    }
    if (pan.current) {
      pan.current = null
      return
    }
    const op = live.current
    live.current = null
    if (!op) return
    commit([...opsRef.current, op])
  }

  function cancel(e: React.PointerEvent) {
    if (!ptrs.current.has(e.pointerId)) return
    ptrs.current.clear()
    pinch.current = null
    pan.current = null
    live.current = null
    paint()
  }

  /** Mouse-only brush ring, placed in the stage's padding box (inside the border). */
  function ringTo(e: React.PointerEvent) {
    const el = ring.current
    const st = stage.current
    if (!el || !st) return
    const r = st.getBoundingClientRect()
    el.style.left = `${e.clientX - r.left - st.clientLeft}px`
    el.style.top = `${e.clientY - r.top - st.clientTop}px`
    // the ring marks the brush — not the pan tool, not a pan in flight
    el.style.opacity = tool === 'pan' || pan.current ? '0' : '1'
  }

  const dirty = ops.length > 0
  const zoomed = view.z !== 1

  if (!W || !H) {
    return (
      <Modal title="paint a mask" onClose={onClose} width={460} footer={<button onClick={onClose}>close</button>}>
        <div className="banner err">
          {src.name}: its size could not be read, and a mask has to be the picture's exact size — attach the
          picture again.
        </div>
      </Modal>
    )
  }

  return (
    <Modal
      title={
        <>
          paint a mask <span className="muted">{src.name}</span>
        </>
      }
      onClose={onClose}
      closeOnBackdrop={false}
      width={1000}
      footer={
        <>
          {onRemove && (
            <button className="danger solid" onClick={onRemove} title="the edit goes back to repainting the whole picture">
              drop mask
            </button>
          )}
          <span className="sp" />
          <button onClick={onClose}>cancel</button>
          <button
            disabled={!dirty || busy}
            onClick={apply}
            title={
              dirty
                ? `use this as the mask of ${src.name} (${W}x${H}, its exact size)`
                : 'paint something first — an empty mask would leave the whole picture as it is'
            }
          >
            {busy ? 'making…' : 'apply mask'}
          </button>
        </>
      }
    >
      <div className="mke">
        <div className="mke-bar">
          <Segmented
            value={tool}
            onChange={setTool}
            options={[
              { value: 'brush', label: 'brush', title: 'paint what the model may repaint (B)' },
              { value: 'erase', label: 'erase', title: 'paint back what has to stay as it is (E)' },
              { value: 'pan', label: 'pan', title: 'drag the picture around (H) — two fingers do this anywhere' },
            ]}
          />
          <label className="mke-brush" title="brush size, as a share of the picture's smaller side ([ and ] on a keyboard)">
            <input
              type="range"
              min={0.5}
              max={25}
              step={0.5}
              value={bpct}
              onChange={e => setBpct(Number(e.target.value))}
            />
            <em>{Math.round(bpx)} px</em>
          </label>
          <span className="sp" />
          <button className="mini" disabled={!back.length} onClick={undo} title="undo (⌘/ctrl+Z)">
            undo
          </button>
          <button className="mini" disabled={!fwd.length} onClick={redo} title="redo (⌘/ctrl+⇧+Z)">
            redo
          </button>
          <button className="mini" onClick={invert} title="paint the parts to KEEP instead — the quick way round an everything-but edit">
            invert
          </button>
          <button className="mini" disabled={!dirty} onClick={() => commit([])} title="paint nothing">
            clear
          </button>
          <span className="div" />
          {/* the zoom cluster is one flex item, so it wraps as a unit on a phone */}
          <span className="mke-zgrp">
            <button className="mini" onClick={() => zoomAt(1 / 1.5)} title="zoom out (−)">
              −
            </button>
            <em className="mke-zoom" title={zoomed ? 'zoomed past the whole picture' : 'the whole picture fits the box'}>
              {view.z.toFixed(view.z < 3 ? 1 : 0)}×
            </em>
            <button className="mini" onClick={() => zoomAt(1.5)} title="zoom in (+) — or pinch / ⌘+wheel">
              +
            </button>
            <button
              className="mini"
              disabled={view.z === 1 && view.x === 0 && view.y === 0}
              onClick={() => panTo(1, 0, 0)}
              title="show the whole picture again (0)"
            >
              fit
            </button>
          </span>
          <Toggle
            label="picture"
            checked={show}
            onChange={setShow}
            title="hide the picture to judge the shape of the mask on its own"
          />
        </div>

        <div
          ref={stage}
          className={`mke-stage${tool === 'pan' ? ' pan' : ''}`}
          onPointerDown={down}
          onPointerMove={moveEv}
          onPointerUp={up}
          onPointerCancel={cancel}
          onPointerLeave={() => {
            if (ring.current) ring.current.style.opacity = '0'
          }}
          onContextMenu={e => e.preventDefault()}
        >
          {show && <img className="mke-img" src={src.dataUrl} alt="" draggable={false} style={{ left, top, width: iw, height: ih }} />}
          <canvas ref={cv} className="mke-cv" />
          <span className="mke-ring" ref={ring} style={{ width: bpx * scale, height: bpx * scale, borderColor: PAINT }} />
          {!box.w && <span className="mke-wait">measuring…</span>}
        </div>

        <div className="mke-hint">
          <span className="sw" style={{ background: PAINT }} />
          <span>
            painted = what the model may repaint; the rest comes back exactly as it was. Two fingers zoom and move
            the picture{mask ? ' — what is on the picture now is the mask you attached, keep painting over it' : ''}.
          </span>
        </div>
        {note && <div className="mke-note">{note}</div>}
        {err && <div className="banner err">{err}</div>}
      </div>
    </Modal>
  )
}
