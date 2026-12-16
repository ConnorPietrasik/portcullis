import { useCallback, useEffect, useRef, useState } from 'react'
import { NotModified, Unauthorized } from './api'

// re-probe cadence while the session is dead and the tab is visible
const PROBE_MS = 30_000

/**
 * Poll `fn` every `intervalMs`; keeps `fn` fresh via a ref (no stale closures).
 *
 * Pauses while the tab is hidden (phone lock, another tab, a minimized
 * window) — the data-budget control: nothing polls while it can't be seen.
 * Becoming visible triggers an immediate refresh, so the view is current the
 * moment you return: "once per load" becomes "once per (re)appearance".
 *
 * A 401 stops the interval but not the view: the app's sign-in banner (from
 * api.ts) covers the failure, and the effect keeps re-probing every PROBE_MS
 * while the tab stays visible, so a session that comes back elsewhere resumes
 * without a tab switch or a reload. The probe chain belongs to the effect —
 * unmount, a hidden tab, and a successful probe all end it.
 */
export function usePoll<T>(fn: () => Promise<T>, intervalMs: number) {
  const fnRef = useRef(fn)
  fnRef.current = fn

  const [data, setData] = useState<T | null>(null)
  const [error, setError] = useState<string | null>(null)
  const [last, setLast] = useState<number | null>(null)
  const [signedOut, setSignedOut] = useState(false)

  const refresh = useCallback(async () => {
    try {
      const d = await fnRef.current()
      setData(d)
      setError(null)
      setLast(Date.now())
      setSignedOut(false)
    } catch (e) {
      // The poll's 304 (the server's ETag says the body is unchanged — the
      // idle ticks): the browser usually re-serves its cached body instead,
      // but if the 304 reaches the app it is a SUCCESS — the data stands (it
      // is current: the server says the body is unchanged), a stale error
      // clears, and only the timestamp moves.
      if (e instanceof NotModified) {
        setError(null)
        setLast(Date.now())
        return
      }
      // the app's sign-in banner covers it — the last data stands, no per-view
      // copy. The effect (below) turns signedOut into a probe chain.
      if (e instanceof Unauthorized) {
        setError(null)
        setSignedOut(true)
        return
      }
      setError(e instanceof Error ? e.message : String(e))
    }
  }, [])

  /**
   * Adopt a value fetched outside the poll cycle (e.g. a mutation's response
   * carrying the fresh server state) — same effect as a successful refresh,
   * so the view updates immediately instead of waiting for the next tick.
   */
  const adopt = useCallback((d: T) => {
    setData(d)
    setError(null)
    setLast(Date.now())
    setSignedOut(false)
  }, [])

  useEffect(() => {
    let t: number | undefined
    let p: number | undefined
    let alive = true
    const stop = () => {
      if (t !== undefined) {
        window.clearInterval(t)
        t = undefined
      }
    }
    const stopProbe = () => {
      if (p !== undefined) {
        window.clearTimeout(p)
        p = undefined
      }
    }
    const start = () => {
      stop() // guard against double-start (visible→visible events)
      void refresh()
      t = window.setInterval(() => void refresh(), Math.max(250, intervalMs))
    }
    // The dead-session probe: one request per PROBE_MS while visible. A 401
    // re-arms it (signedOut is already true — the effect does not re-run); a
    // success flips signedOut, which re-runs this effect — the cleanup ends
    // the chain and the interval poll takes over.
    const probe = () => {
      if (!alive || document.hidden) return
      void refresh().finally(() => {
        if (!alive) return
        p = window.setTimeout(probe, PROBE_MS)
      })
    }
    const onVis = () => {
      if (document.hidden) {
        stop()
        stopProbe() // the chain re-arms from the visibility event, not from here
      } else if (signedOut) {
        setSignedOut(false) // the effect restarts the poll on the state change
      } else {
        start()
      }
    }
    // A tab restored already-hidden (mobile tab restore) polls nothing until
    // it is actually shown — its first refresh comes from the visibility event.
    if (!document.hidden) {
      if (signedOut) p = window.setTimeout(probe, PROBE_MS)
      else start()
    }
    document.addEventListener('visibilitychange', onVis)
    return () => {
      alive = false
      stop()
      stopProbe()
      document.removeEventListener('visibilitychange', onVis)
    }
  }, [intervalMs, refresh, signedOut])

  return { data, error, last, refresh, adopt, signedOut }
}
