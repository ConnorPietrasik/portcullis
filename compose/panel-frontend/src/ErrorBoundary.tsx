import { Component, type ErrorInfo, type ReactNode } from 'react'

/**
 * A view that throws during render used to take the whole page down with it —
 * a black screen with nothing readable on it and no way out but a refresh.
 * The boundary keeps the shell (nav + tabs) alive and puts the error, plus a
 * reload, where it can be read.
 */
type Props = { children: ReactNode }
type State = { message: string | null }

export default class ErrorBoundary extends Component<Props, State> {
  state: State = { message: null }

  static getDerivedStateFromError(error: unknown): State {
    // React hands a boundary whatever was thrown, Error or not — and a message
    // that renders empty would re-render straight back into the throw
    const message = error instanceof Error ? error.message : String(error)
    return { message: message || 'unknown error' }
  }

  componentDidCatch(error: unknown, info: ErrorInfo) {
    console.error(error, info.componentStack)
  }

  render() {
    if (!this.state.message) return this.props.children
    return (
      <div className="banner err">
        {this.state.message} {' — '}
        <button className="banner-act" onClick={() => window.location.reload()}>reload</button>
      </div>
    )
  }
}
