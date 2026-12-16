/** The poll's 304 — the gen endpoints' ETag says the body is unchanged:
 *  not an error, and there is no body. The browser normally never surfaces
 *  this to fetch() — its HTTP cache absorbs the 304 and re-serves the stored
 *  body as the 200 it first got (the wire transfer is what shrinks, the app
 *  code path is unchanged). This path is the defense for a 304 that DOES
 *  reach the app (a caching layer that passes it through, a non-browser
 *  client): usePoll keeps its data on it. A plain api() call (the modal's
 *  full-record fetch) never gets one: only the two gen polls answer
 *  conditionally. */
export class NotModified extends Error {}

/** The 404 — the record the fetch asked for does not exist (deleted,
 *  or the store's trim took it). A subclass so callers can tell "gone"
 *  from a blip without parsing the message (the Gen modal's gone-state). */
export class NotFound extends Error {}

/** The 401 — usually the Authelia session behind the tab is gone: forward-auth
 *  answers a FETCH with a bare 401 (a fetch cannot follow the portal redirect
 *  the way a navigation does), so one expiry fails every poll of the view you
 *  are on at once. The app subscribes with onSignedOut and shows a banner over
 *  the top — the polls' copies of it go there instead of per-view.
 *  panel-api's own 401s (bad X-Panel-Token, missing Remote-User) arrive here
 *  too — their JSON detail names the real cause, so the banner shows it
 *  instead of guessing. Deliberately not automatic: reloading on any 401
 *  would turn a broken X-Panel-Token into a reload loop. */
export class Unauthorized extends Error {}

const signedOutListeners = new Set<(message: string | null) => void>()
let sessionDead = false

/** Register the sign-in handler; the return value unsubscribes. The handler
 *  gets null when a request succeeds again — the session is back. */
export function onSignedOut(fn: (message: string | null) => void): () => void {
  signedOutListeners.add(fn)
  return () => {
    signedOutListeners.delete(fn)
  }
}

function notify(message: string | null): void {
  for (const fn of [...signedOutListeners]) {
    try {
      fn(message)
    } catch {
      // a broken listener must not change what this call does
    }
  }
}

/** Any answer that is not a 401 got through the gate — the session is alive,
 *  however it got back (re-authed in another tab, the portal re-opened). The
 *  banner comes down on the first such answer from ANYWHERE in the app — a
 *  poll, a mutation, a remix-media fetch — not only from a poll recovering. */
export function sessionBack(): void {
  if (!sessionDead) return
  sessionDead = false
  notify(null)
}

/** The 401's body holds the cause when there is one to hold: panel-api answers
 *  with a JSON detail; Authelia's carries nothing readable (HTML at best,
 *  which is not a message). */
export async function unauthorized(res: Response): Promise<never> {
  const body = await res.text().catch(() => '')
  let detail = ''
  try {
    const d = JSON.parse(body)?.detail
    if (typeof d === 'string') detail = d
  } catch {
    // not the JSON envelope — nothing readable in it
  }
  const status = [res.status, res.statusText].filter(Boolean).join(' ')
  const message = detail ? `${status}: ${detail}` : `${status}: sign-in required`
  sessionDead = true
  notify(message)
  throw new Unauthorized(message)
}

/** The message inside a refusal body. FastAPI answers 400 as
 *  `{"detail": "..."}`, and the message is the whole point of the reply — showing
 *  the envelope around it hides the one part that says what to fix. A 422's
 *  `detail` is a LIST of validation errors, not a string — there the raw body
 *  is the more informative half, so anything that is not JSON or not a string
 *  detail IS its own message. */
function detailOf(body: string): string {
  try {
    const d = JSON.parse(body)?.detail
    return typeof d === 'string' ? d : body
  } catch {
    return body
  }
}

export async function api<T>(path: string, init?: RequestInit): Promise<T> {
  // headers last: a spread first would let init.headers replace the merge
  const res = await fetch(`/api${path}`, {
    ...init,
    headers: { 'Content-Type': 'application/json', ...(init?.headers ?? {}) },
  })
  if (res.status !== 401) sessionBack() // auth passed whatever the outcome
  if (res.status === 304) throw new NotModified()
  if (res.status === 404) {
    const body = await res.text().catch(() => '')
    throw new NotFound(`404 ${res.statusText}${body ? ` — ${detailOf(body).slice(0, 300)}` : ''}`)
  }
  if (res.status === 401) return unauthorized(res)
  if (!res.ok) {
    const body = await res.text().catch(() => '')
    const detail = detailOf(body)
    throw new Error(`${res.status} ${res.statusText}${detail ? ` — ${detail.slice(0, 300)}` : ''}`)
  }
  if (res.status === 204) return undefined as T
  return (await res.json()) as T
}

/**
 * POST for a file response (the gen batch download): the body is JSON, the
 * reply is bytes. The server's Content-Disposition names the file when it
 * sets one. A failed request carries a plain-text/JSON detail, so the same
 * "status — detail" error the JSON path throws is what the UI shows.
 */
export async function download(path: string, body: unknown, fallbackName = 'download'): Promise<void> {
  const res = await fetch(`/api${path}`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(body),
  })
  if (res.status !== 401) sessionBack()
  if (res.status === 401) return unauthorized(res)
  if (!res.ok) {
    const text = await res.text().catch(() => '')
    throw new Error(`${res.status} ${res.statusText}${text ? ` — ${detailOf(text).slice(0, 300)}` : ''}`)
  }
  const disp = res.headers.get('Content-Disposition') ?? ''
  const named = /filename="?([^";]+)"?/.exec(disp)?.[1]
  const blob = await res.blob()
  const url = URL.createObjectURL(blob)
  const a = document.createElement('a')
  a.href = url
  a.download = named || fallbackName
  document.body.appendChild(a)
  a.click()
  a.remove()
  // the blob fetch starts after this handler returns — revoking synchronously
  // races the download (Firefox fails outright), so give it a beat
  window.setTimeout(() => URL.revokeObjectURL(url), 1000)
}
