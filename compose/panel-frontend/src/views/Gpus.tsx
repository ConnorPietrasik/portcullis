// GPU pool: which cards each LLM instance runs on, auto-grab from the free
// set, and the boot-autostart list. The server is the arbiter — this view
// only renders and asks; every mutation re-derives the whole view from the
// response (assigned = the ledger's intent, holding = the live truth).
import { Fragment, useState } from 'react'
import { api, Unauthorized } from '../api'
import { usePoll } from '../usePoll'
import { DashboardLink, Meter } from '../ui'
import { mem, num } from '../fmt'
import type { Gpu, GpuPool, LlmGpuInstance, Metrics } from '../types'

function stateClass(state: string): string {
  if (state === 'running') return 'badge ok'
  if (state === 'absent') return 'badge'
  return 'badge warn'
}

function Cards({ xs, tone }: { xs: number[] | null; tone?: 'bad' }) {
  if (!xs || xs.length === 0) return <span className="muted">—</span>
  return (
    <span className="cardset">
      {xs.map((c) => (
        <span key={c} className={`cardchip${tone === 'bad' ? ' bad' : ''}`}>
          {c}
        </span>
      ))}
    </span>
  )
}

function GpuTile({
  index,
  holder,
  reserved = null,
  reservedDisplay = null,
  gpu,
}: {
  index: number
  holder: string | null
  // optional — only the dedicated group below passes these; the main pool
  // grid renders unreserved cards only (its filter)
  reserved?: { for: string; note: string } | null
  reservedDisplay?: string | null
  gpu: Gpu | undefined
}) {
  return (
    <div className={`gpu-tile${holder ? ' held' : reserved ? ' reserved' : ' free'}`}>
      <div className="gpu-tile-top">
        <span className="gpu-idx">{index}</span>
        {holder ? (
          <span className="badge ok">{holder}</span>
        ) : reserved ? (
          <span
            className="badge"
            title={`reserved for ${reserved.for}`}
          >
            {reserved.note || 'reserved'}
          </span>
        ) : (
          <span className="badge">free</span>
        )}
      </div>
      <div className="gpu-tile-row">
        {gpu ? (
          <>
            <span className="muted" title="edge temperature">
              {num(gpu.temp_edge_c)}°C
            </span>
            <span className="muted" title="VRAM used / total">
              {mem(gpu.vram_used_mib)}/{mem(gpu.vram_total_mib)}
            </span>
          </>
        ) : (
          <span className="muted">—</span>
        )}
      </div>
      {reserved && (
        <div className="gpu-tile-row">
          <span className="muted">→ {reservedDisplay ?? reserved.for}</span>
        </div>
      )}
      {gpu && gpu.util_pct != null && (
        <div className="gpu-tile-row" title={`utilisation ${gpu.util_pct}%`}>
          <span className="b">
            <Meter pct={gpu.util_pct / 100} tone={gpu.util_pct >= 90 ? 'warn' : 'load'} />
          </span>
        </div>
      )}
    </div>
  )
}

export default function Gpus({ intervalMs }: { intervalMs: number }) {
  const pool = usePoll(() => api<GpuPool>('/gpus'), intervalMs)
  // hardware readings (temp/VRAM/util) ride the metrics poll at the same
  // cadence, joined on pool index = ROCR index (the space
  // ROCR_VISIBLE_DEVICES counts in). The API supplies it as rocr_index (the
  // card's position in the KFD topology order — node id, host CPU node
  // skipped) — the sysfs card NAME is not the ROCR index (a non-GPU drm
  // device can take a card slot), so the join is on the index, never the
  // name.
  const metrics = usePoll(() => api<Metrics>('/metrics'), intervalMs)

  const [busy, setBusy] = useState<string | null>(null)
  // drag-reorder of the instances table (persisted as the ledger's display order)
  const [dragName, setDragName] = useState<string | null>(null)
  const [overName, setOverName] = useState<string | null>(null)
  const [pickerFor, setPickerFor] = useState<string | null>(null)
  const [picked, setPicked] = useState<number[]>([])
  // the reserve-a-card form (the card dedication — e.g. the x8-linked card)
  const [reserving, setReserving] = useState(false)
  const [resCard, setResCard] = useState<number | null>(null)
  const [resFor, setResFor] = useState('')
  const [resNote, setResNote] = useState('')

  const data = pool.data
  const gpusByIndex = new Map<number, Gpu>()
  for (const g of metrics.data?.gpus ?? []) {
    gpusByIndex.set(g.rocr_index, g)
  }

  // Every mutation endpoint responds with the fresh pool view
  // (panel-api's _gpu_pool_now) — adopt it so the view updates
  // immediately instead of waiting for the next poll tick.
  async function act(key: string, fn: () => Promise<GpuPool | undefined>) {
    setBusy(key)
    try {
      const next = await fn()
      if (next) pool.adopt(next)
    } catch (e) {
      if (!(e instanceof Unauthorized)) window.alert(String(e))
    }
    setBusy(null)
  }

  function openPicker(inst: LlmGpuInstance) {
    setPickerFor(inst.name)
    // seed from what it holds, else the ledger's set, else nothing
    setPicked(inst.holding ?? inst.assigned ?? [])
  }

  function toggleCard(c: number) {
    setPicked((p) => (p.includes(c) ? p.filter((x) => x !== c) : [...p, c]))
  }

  const instance = (name: string) => data?.instances.find((i) => i.name === name)

  function endDrag() {
    setDragName(null)
    setOverName(null)
  }

  // moving downward inserts after the hovered row, upward inserts before it —
  // the insertion line goes on the side the row lands on
  const dragIndex = dragName ? data?.instances.findIndex((i) => i.name === dragName) ?? -1 : -1
  const overIndex = overName ? data?.instances.findIndex((i) => i.name === overName) ?? -1 : -1

  function reorder(from: string, to: string) {
    if (!data || from === to || busy !== null) return
    const names = data.instances.map((i) => i.name)
    if (!names.includes(from)) return // the row left the list mid-drag (a poll landed)
    const next = names.filter((n) => n !== from)
    next.splice(next.indexOf(to) + (names.indexOf(from) < names.indexOf(to) ? 1 : 0), 0, from)
    act('order', () =>
      api<GpuPool>('/gpus/order', {
        method: 'POST',
        body: JSON.stringify({ order: next }),
      })
    )
  }

  if (pool.error) return <div className="banner err">gpu pool: {pool.error}</div>
  if (!data) return <div className="banner">loading…</div>

  const holderDisplay = (name: string | null) => (name ? instance(name)?.display ?? name : null)
  const reservedCards = data.pool.filter((p) => p.reserved != null)
  // "free" = open to the auto-grab: unheld AND unreserved (a reserved card
  // is free only for its owner — it is its dedication)
  const freeCount = data.pool.filter((p) => p.holder == null && p.reserved == null).length

  return (
    <div className="gpus-view">
      <div className="card">
        <h3>
          gpu pool{' '}
          <span className="muted">
            — {data.cards} cards · {freeCount} free
            {reservedCards.length ? ` · ${reservedCards.length} reserved` : ''}
          </span>
        </h3>
        <div className="gpu-pool">
          {data.pool
            .filter((p) => p.reserved == null) // reserved cards render in the dedicated group below
            .map((p) => (
              <GpuTile
                key={p.index}
                index={p.index}
                holder={holderDisplay(p.holder)}
                gpu={gpusByIndex.get(p.index)}
              />
            ))}
        </div>

        {reservedCards.length > 0 && (
          <div className="gpu-pool-dedicated">
            <div className="gpu-pool-caption">dedicated</div>
            <div className="gpu-pool dedicated">
              {reservedCards.map((p) => (
                <GpuTile
                  key={p.index}
                  index={p.index}
                  holder={holderDisplay(p.holder)}
                  reserved={p.reserved}
                  reservedDisplay={instance(p.reserved!.for)?.display ?? p.reserved!.for}
                  gpu={gpusByIndex.get(p.index)}
                />
              ))}
            </div>
          </div>
        )}

        {/* Always rendered (not gated on reservedCards.length): with zero
            reservations the only entry point to create the first one would be
            this button — gating it on existing reservations is a chicken-and-
            egg dead end. */}
        <div className="reservations">
          {reservedCards.map((p) => {
            const r = p.reserved!
            const inst = instance(r.for)
            return (
              <div key={p.index} className="reservation">
                <span className="cardchip">{p.index}</span>
                {r.note && <span className="muted">{r.note}</span>}
                <span className="muted">→</span>
                <span>
                  {inst?.display ?? r.for}
                  {inst && <span className="muted"> {r.for}</span>}
                </span>
                {p.holder && <span className="badge ok">held by {holderDisplay(p.holder)}</span>}
                <button
                  className="danger"
                  disabled={busy !== null}
                  onClick={() =>
                    act(`unreserve:${p.index}`, () =>
                      api<GpuPool>('/gpus/unreserve', {
                        method: 'POST',
                        body: JSON.stringify({ card: p.index }),
                      })
                    )
                  }
                >
                  unreserve
                </button>
              </div>
            )
          })}
          {!reserving ? (
            <button
              disabled={busy !== null || data.instances.length === 0}
              onClick={() => {
                setResCard(null)
                setResFor(data.instances[0]?.name ?? '')
                setResNote('')
                setReserving(true)
              }}
            >
              reserve a card…
            </button>
          ) : (
            <div className="reservation form">
              <span className="muted">card</span>
              {data.pool
                .filter((p) => p.reserved == null || p.reserved!.for === resFor)
                .map((p) => {
                  const owner = p.reserved?.for ?? null
                  const title = owner
                    ? `reserved for ${holderDisplay(owner) ?? owner}`
                    : p.holder
                      ? `held by ${holderDisplay(p.holder)}`
                      : `card ${p.index}`
                  return (
                    <label key={p.index} className="pick" title={title}>
                      <input
                        type="radio"
                        name="reserve-card"
                        checked={resCard === p.index}
                        onChange={() => setResCard(p.index)}
                      />
                      <span className="cardchip">{p.index}</span>
                    </label>
                  )
                })}
              <span className="muted">for</span>
              <select value={resFor} onChange={(e) => setResFor(e.target.value)}>
                {data.instances.map((i) => (
                  <option key={i.name} value={i.name}>
                    {i.display} ({i.name})
                  </option>
                ))}
              </select>
              <input
                type="text"
                value={resNote}
                maxLength={200}
                placeholder="why — e.g. PCIe5 x8"
                onChange={(e) => setResNote(e.target.value)}
              />
              <button
                disabled={busy !== null || resCard == null || !resFor}
                onClick={() => {
                  const card = resCard!
                  const forSvc = resFor
                  const note = resNote
                  setReserving(false)
                  void act(`reserve:${card}`, () =>
                    api<GpuPool>('/gpus/reserve', {
                      method: 'POST',
                      body: JSON.stringify({ card, for: forSvc, note }),
                    })
                  )
                }}
              >
                apply
              </button>
              <button disabled={busy !== null} onClick={() => setReserving(false)}>
                cancel
              </button>
            </div>
          )}
        </div>
      </div>

      {data.warnings.length > 0 && (
        <div className="banner warn">
          {data.warnings.map((w, i) => (
            <div key={i}>{w}</div>
          ))}
        </div>
      )}

      <div className="card">
        <h3>
          instances
        </h3>
        <table>
          <thead>
            <tr>
              <th>instance</th>
              <th>cards</th>
              <th>assigned</th>
              <th>state</th>
              <th>boot</th>
              <th></th>
            </tr>
          </thead>
          <tbody>
            {data.instances.map((inst) => {
              const drift =
                inst.assigned && inst.holding && JSON.stringify(inst.assigned) !== JSON.stringify(inst.holding)
              return (
                <Fragment key={inst.name}>
                  <tr
                    className={
                      [
                        dragName === inst.name && 'dragging',
                        overName === inst.name && (dragIndex < overIndex ? 'over' : 'over-up'),
                      ]
                        .filter(Boolean)
                        .join(' ') || undefined
                    }
                    onDragOver={(e) => {
                      if (dragName && dragName !== inst.name) {
                        e.preventDefault()
                        setOverName(inst.name)
                      }
                    }}
                    onDragLeave={(e) => {
                      // ignore crossings into the row's own children (they bubble
                      // as dragleave and would blink the insertion line off)
                      if (
                        overName === inst.name &&
                        !e.currentTarget.contains(e.relatedTarget as Node | null)
                      )
                        setOverName(null)
                    }}
                    onDrop={(e) => {
                      e.preventDefault()
                      if (dragName) reorder(dragName, inst.name)
                      endDrag()
                    }}
                  >
                    <td>
                      <span
                        className="drag-handle"
                        title="drag to reorder"
                        draggable={busy === null}
                        onDragStart={(e) => {
                          e.dataTransfer.effectAllowed = 'move'
                          // some browsers won't start a drag without data on the transfer
                          e.dataTransfer.setData('text/plain', inst.name)
                          // the drag source is the handle, but the ghost should be
                          // the whole row
                          const row = (e.currentTarget as HTMLElement).closest('tr')
                          if (row) {
                            const r = row.getBoundingClientRect()
                            e.dataTransfer.setDragImage(row, e.clientX - r.left, e.clientY - r.top)
                          }
                          setDragName(inst.name)
                        }}
                        onDragEnd={endDrag}
                      >
                        ⠿
                      </span>{' '}
                      {inst.display} <span className="muted">{inst.name}</span>
                      {inst.autostart && <span className="badge">boot</span>}
                    </td>
                    <td className="muted">{inst.cards_needed}</td>
                    <td>
                      <Cards xs={inst.assigned} tone={drift ? 'bad' : undefined} />
                      {drift && inst.holding && (
                        <span
                          className="muted"
                          title="live container pins different cards"
                        >
                          {' '}
                          → holds <Cards xs={inst.holding} tone="bad" />
                        </span>
                      )}
                    </td>
                    <td>
                      <span className={stateClass(inst.state)}>{inst.state}</span>
                    </td>
                    <td>
                      <input
                        type="checkbox"
                        checked={inst.autostart}
                        disabled={busy !== null}
                        title="start on boot"
                        onChange={(e) =>
                          act(`autostart:${inst.name}`, () =>
                            api<GpuPool>('/gpus/autostart', {
                              method: 'POST',
                              body: JSON.stringify({ service: inst.name, enabled: e.target.checked }),
                            }))
                        }
                      />
                    </td>
                    <td className="btns">
                      <DashboardLink service={inst.name} running={inst.running} isPrivate={inst.private} />
                      {inst.running ? (
                        <button
                          className="danger"
                          disabled={busy !== null}
                          onClick={() =>
                            act(`stop:${inst.name}`, async () => {
                              if (!window.confirm(`stop ${inst.display}?`)) return
                              return api<GpuPool>('/gpus/stop', {
                                method: 'POST',
                                body: JSON.stringify({ service: inst.name }),
                              })
                            })
                          }
                        >
                          stop
                        </button>
                      ) : (
                        <button
                          title="saved cards when free, else the lowest free cards (re-lanes)"
                          disabled={busy !== null}
                          onClick={() =>
                            act(`start:${inst.name}`, () =>
                              api<GpuPool>('/gpus/start', {
                                method: 'POST',
                                body: JSON.stringify({ service: inst.name }),
                              }))
                          }
                        >
                          start
                        </button>
                      )}
                      <button
                        title={inst.running ? 'recreates the container' : undefined}
                        disabled={busy !== null}
                        onClick={() =>
                          act(`auto:${inst.name}`, async () => {
                            if (
                              inst.running &&
                              !window.confirm(`move ${inst.display} to the lowest free cards? (the model reloads)`)
                            )
                              return
                            return api<GpuPool>('/gpus/assign', {
                              method: 'POST',
                              body: JSON.stringify({ service: inst.name, gpus: 'auto' }),
                            })
                          })
                        }
                      >
                        auto
                      </button>
                      <button
                        disabled={busy !== null}
                        onClick={() => (pickerFor === inst.name ? setPickerFor(null) : openPicker(inst))}
                      >
                        pick…
                      </button>
                    </td>
                  </tr>
                  {pickerFor === inst.name && (
                    <tr className="pick-row">
                      <td colSpan={6}>
                        <span className="muted">
                          {inst.name}: pick exactly {inst.cards_needed} card(s)
                        </span>{' '}
                        {Array.from({ length: data.cards }, (_, c) => {
                          const holder = data.pool[c]?.holder ?? null
                          const reserved = data.pool[c]?.reserved ?? null
                          // fenced two ways: held by someone else, OR reserved for
                          // someone else — the reservation is the x8 card's fence.
                          // The fence blocks SELECTING a card, not deselection: a
                          // card already in the seeded set can become fenced after
                          // the fact (a reservation is made, or another instance
                          // grabs it). Disabling that checkbox strands the set —
                          // apply would always 400 (the backend re-checks the
                          // fence) with no way out but "auto". The backend fence
                          // stays the authority; this only keeps the picker usable.
                          const blockedHolder = holder != null && holder !== inst.name
                          const blockedResv = reserved != null && reserved.for !== inst.name
                          const blocked = blockedHolder || blockedResv
                          const bits: string[] = []
                          if (blockedHolder && holder) bits.push(`held by ${holder}`)
                          if (blockedResv && reserved)
                            bits.push(`reserved for ${reserved.for}${reserved.note ? ` — ${reserved.note}` : ''}`)
                          return (
                            <label
                              key={c}
                              className={`pick${blocked ? ' blocked' : ''}`}
                              title={bits.length ? bits.join(' · ') : `card ${c}`}
                            >
                              <input
                                type="checkbox"
                                disabled={blocked && !picked.includes(c)}
                                checked={picked.includes(c)}
                                onChange={() => toggleCard(c)}
                              />
                              <span className="cardchip">{c}</span>
                            </label>
                          )
                        })}{' '}
                        <button
                          disabled={busy !== null || picked.length !== inst.cards_needed}
                          onClick={() => {
                            const gpus = picked.join(',')
                            const name = inst.name
                            setPickerFor(null)
                            void act(`pick:${name}`, () =>
                              api<GpuPool>('/gpus/assign', {
                                method: 'POST',
                                body: JSON.stringify({ service: name, gpus }),
                              }))
                          }}
                        >
                          apply
                        </button>{' '}
                        <button disabled={busy !== null} onClick={() => setPickerFor(null)}>
                          cancel
                        </button>
                        {picked.length !== inst.cards_needed && (
                          <span className="muted">
                            {' '}
                            ({picked.length}/{inst.cards_needed} selected)
                          </span>
                        )}
                      </td>
                    </tr>
                  )}
                </Fragment>
              )
            })}
            {data.instances.length === 0 && (
              <tr>
                <td colSpan={6} className="muted">
                  no gpu-* services in the deployed compose
                </td>
              </tr>
            )}
          </tbody>
        </table>
      </div>
    </div>
  )
}
