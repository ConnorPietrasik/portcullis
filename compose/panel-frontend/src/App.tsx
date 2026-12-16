// Views are lazy chunks: only the active tab's code ships to the browser. The
// Overview draws its own bars and traces in SVG/CSS, so it is a normal-sized
// chunk now — no chart library in the bundle at all.
import { Suspense, lazy, useEffect, useState, type ComponentType } from 'react'
import { onSignedOut } from './api'
import ErrorBoundary from './ErrorBoundary'

const RELOAD_KEY = 'panel.chunkReload'
const FAIL_KEY = 'panel.chunkFail'
const RELOAD_MAX = 3

/**
 * A deploy swaps every hashed asset: a tab left open keeps the entry chunk it
 * loaded with, so the first click on a view it never visited 404s on a file the
 * server no longer has. React.lazy caches the rejection, so a reload is the
 * only recovery — and index.html is no-cache, so the reload lands on the new
 * build. Any failed import takes this path, not just the deploy one. The count
 * bounds the damage: at most RELOAD_MAX auto-reloads per tab, so an asset that
 * stays missing cannot spin the page (the failures after the cap go to the
 * boundary). The count only resets when every view that failed loads again —
 * another view loading says nothing about a broken one.
 */
let reloadScheduled = false
function reloadThrottled(): void {
  if (reloadScheduled) return // one reload per page load, however many chunks fail at once
  try {
    const n = Number(sessionStorage.getItem(RELOAD_KEY) ?? 0)
    if (!Number.isFinite(n) || n >= RELOAD_MAX) return
    reloadScheduled = true
    // counted before the reload fires: a reload that isn't counted loops forever
    sessionStorage.setItem(RELOAD_KEY, String(n + 1))
    window.location.reload()
  } catch {
    // storage blocked — let the boundary show the error, not a reload spin
  }
}

/** The views whose chunk failed, comma-joined: a second failure before the
 *  reload fires (its reload is suppressed) must not overwrite the first's
 *  name — the budget is spent for every failed view, and each must load
 *  again for the reset. */
function failSet(): string[] {
  try {
    const raw = sessionStorage.getItem(FAIL_KEY)
    return raw ? raw.split(',').filter(Boolean) : []
  } catch {
    return []
  }
}

function rememberFail(name: string): void {
  try {
    const names = failSet()
    if (!names.includes(name)) sessionStorage.setItem(FAIL_KEY, [...names, name].join(','))
  } catch {
    // storage blocked: nothing was counted anyway
  }
}

function forgetFail(name: string): void {
  try {
    const names = failSet()
    if (!names.includes(name)) return
    const rest = names.filter(n => n !== name)
    if (rest.length) sessionStorage.setItem(FAIL_KEY, rest.join(','))
    else {
      sessionStorage.removeItem(FAIL_KEY)
      sessionStorage.removeItem(RELOAD_KEY) // every failed view is back — fresh budget
    }
  } catch {
    // storage blocked: nothing was counted anyway
  }
}

function lazyView<P>(name: string, load: () => Promise<{ default: ComponentType<P> }>) {
  return lazy(() =>
    load()
      .then(m => {
        forgetFail(name)
        return m
      })
      .catch((e: unknown) => {
        rememberFail(name)
        reloadThrottled()
        throw e
      }),
  )
}

const Overview = lazyView('Overview', () => import('./views/Overview'))
const Services = lazyView('Services', () => import('./views/Services'))
const Gpus = lazyView('Gpus', () => import('./views/Gpus'))
const Gen = lazyView('Gen', () => import('./views/Gen'))
const Actions = lazyView('Actions', () => import('./views/Actions'))
const Settings = lazyView('Settings', () => import('./views/Settings'))

export const TABS = ['Overview', 'Services', 'GPUs', 'Gen', 'Actions', 'Settings'] as const
export type Tab = (typeof TABS)[number]

// persisted per tab: a chunk-failure reload lands back on the view that failed
const TAB_KEY = 'panel.tab'

function loadTab(): Tab {
  try {
    const t = sessionStorage.getItem(TAB_KEY)
    if (t != null && TABS.some(v => v === t)) return t as Tab
  } catch {
    // storage blocked — the default tab
  }
  return 'Overview'
}

const INTERVAL_KEY = 'panel.intervalMs'
const DEFAULT_INTERVAL = 2000

function loadInterval(): number {
  const v = Number(localStorage.getItem(INTERVAL_KEY))
  return Number.isFinite(v) && v >= 500 ? v : DEFAULT_INTERVAL
}

export default function App() {
  const [tab, setTab] = useState<Tab>(loadTab)
  const [intervalMs, setIntervalMs] = useState<number>(loadInterval)
  const [signedOut, setSignedOut] = useState<string | null>(null)

  useEffect(() => onSignedOut(setSignedOut), [])
  useEffect(() => {
    try {
      sessionStorage.setItem(TAB_KEY, tab)
    } catch {
      // storage blocked — the tab simply won't survive a reload
    }
  }, [tab])

  const changeInterval = (ms: number) => {
    localStorage.setItem(INTERVAL_KEY, String(ms))
    setIntervalMs(ms)
  }

  return (
    <div className="app">
      <header>
        <h1>panel</h1>
        <nav>
          {TABS.map((t) => (
            <button key={t} className={t === tab ? 'tab active' : 'tab'} onClick={() => setTab(t)}>
              {t}
            </button>
          ))}
        </nav>
      </header>
      <main>
        {signedOut && (
          <div className="banner err">
            {signedOut} — <button className="banner-act" onClick={() => window.location.reload()}>sign in again</button>
          </div>
        )}
        {/* keyed on the tab: a remount clears a render error; a cached chunk failure survives */}
        <ErrorBoundary key={tab}>
          <Suspense fallback={<div className="banner">loading…</div>}>
            {tab === 'Overview' && <Overview intervalMs={intervalMs} />}
            {tab === 'Services' && <Services intervalMs={intervalMs} />}
            {tab === 'GPUs' && <Gpus intervalMs={intervalMs} />}
            {tab === 'Gen' && <Gen intervalMs={intervalMs} onTab={setTab} />}
            {tab === 'Actions' && <Actions intervalMs={intervalMs} />}
            {tab === 'Settings' && <Settings intervalMs={intervalMs} onChange={changeInterval} />}
          </Suspense>
        </ErrorBoundary>
      </main>
      <footer>refresh: {(intervalMs / 1000).toFixed(1)}s</footer>
    </div>
  )
}
