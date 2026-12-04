import { useEffect, useId, useRef, type ReactNode } from 'react'
import { describeError } from '../errors'
import { TRUST_RAIL_STEPS, TRUST_STEP } from '../trustSteps'
import { CheckMarkIcon, RailGlyph } from './icons'

const FOCUSABLE_SELECTOR =
  'button:not([disabled]), [href], input:not([disabled]), select:not([disabled]), textarea:not([disabled]), [tabindex]:not([tabindex="-1"])'

export function Brand({ right }: { right?: ReactNode }) {
  return (
    <header className="brand">
      <div className="brand-mark" aria-hidden />
      <div className="brand-name">ASTER <span>COPY</span></div>
      {right}
    </header>
  )
}

export function NetworkBadge({ environment, compact = false }: { environment?: string | null; compact?: boolean }) {
  const env = environment?.trim().toLowerCase()
  if (!env) return null
  return env === 'mainnet'
    ? <span className="badge-mainnet">{compact ? 'Mainnet' : 'Aster mainnet'}</span>
    : <span className="badge-testnet">{compact ? env : `Aster ${env}`}</span>
}

export function AccountBrand({ accountMasked, environment, onAccountClick }: {
  accountMasked?: string | null; environment?: string | null; onAccountClick?: () => void
}) {
  const isMainnet = environment?.trim().toLowerCase() === 'mainnet'
  const chip = accountMasked
    ? onAccountClick
      ? <button type="button" className="wallet-chip num" onClick={onAccountClick}>{accountMasked}</button>
      : <span className="wallet-chip num">{accountMasked}</span>
    : null
  const right = chip
    ? isMainnet ? <div className="brand-right-group"><NetworkBadge environment={environment} compact />{chip}</div> : chip
    : <NetworkBadge environment={environment} />
  return <Brand right={right ?? undefined} />
}

export function ScreenFrame({
  title, accountMasked, environment, onAccountClick, loading, skeletons, error, showErrorCode = false, errorChildren, children,
}: {
  title?: string; accountMasked?: string | null; environment?: string | null; onAccountClick?: () => void
  loading?: boolean; skeletons?: Array<{ height: number; label?: string; role?: string }>; error?: string | null
  showErrorCode?: boolean; errorChildren?: ReactNode; children?: ReactNode
}) {
  const err = error ? describeError(error) : null
  return (
    <div className="screen">
      <AccountBrand accountMasked={accountMasked} environment={environment} onAccountClick={onAccountClick} />
      {title && <h1 className="h1" style={{ marginTop: 4 }}>{title}</h1>}
      {loading && skeletons?.map((s, i) => <div key={i} className="skeleton" style={{ minHeight: s.height }} role={s.role} aria-label={s.label} />)}
      {!loading && err && <ErrorBox title={err.title} hint={err.hint} code={showErrorCode ? (error ?? undefined) : undefined}>{errorChildren}</ErrorBox>}
      {!loading && !err && children}
    </div>
  )
}

export function TrustRail({ active, doneCount }: { active: number; doneCount: number }) {
  return (
    <nav className="rail" aria-label="Этапы подключения">
      {TRUST_RAIL_STEPS.map((key, index) => {
        const label = TRUST_STEP[key]
        const isDone = index < doneCount
        const isActive = index === active
        return (
          <div key={label} className={`rail-step ${isDone ? 'done' : isActive ? 'active' : ''}`} aria-current={isActive ? 'step' : undefined}>
            <div className="rail-circle">{isDone ? <CheckMarkIcon /> : <RailGlyph index={index} />}</div>
            <div className="rail-label">{label}</div>
          </div>
        )
      })}
    </nav>
  )
}

export function ErrorBox({ title, hint, code, children }: { title: string; hint: string; code?: string; children?: ReactNode }) {
  return (
    <section className="error-box" role="alert">
      <div className="error-title">{title}</div>
      <div className="error-hint">{hint}</div>
      {code && <div className="error-code num">код: {code}</div>}
      {children}
    </section>
  )
}

export function Sheet({ title, body, onClose, children }: { title: string; body: string; onClose?: () => void; children: ReactNode }) {
  const titleId = useId()
  const sheetRef = useRef<HTMLDivElement>(null)
  const onCloseRef = useRef(onClose)
  useEffect(() => { onCloseRef.current = onClose }, [onClose])

  useEffect(() => {
    const prevFocus = document.activeElement instanceof HTMLElement ? document.activeElement : null
    const prevOverflow = document.body.style.overflow
    document.body.style.overflow = 'hidden'
    const focusables = () => Array.from(sheetRef.current?.querySelectorAll<HTMLElement>(FOCUSABLE_SELECTOR) ?? [])
    const frame = window.requestAnimationFrame(() => (focusables()[0] ?? sheetRef.current)?.focus())

    const onKeyDown = (e: KeyboardEvent) => {
      if (e.key === 'Escape' && onCloseRef.current) { e.preventDefault(); onCloseRef.current(); return }
      if (e.key !== 'Tab') return
      const items = focusables()
      if (!items.length) { e.preventDefault(); sheetRef.current?.focus(); return }
      const first = items[0]
      const last = items[items.length - 1]
      if (e.shiftKey && document.activeElement === first) { e.preventDefault(); last.focus() }
      else if (!e.shiftKey && document.activeElement === last) { e.preventDefault(); first.focus() }
    }

    document.addEventListener('keydown', onKeyDown)
    return () => {
      window.cancelAnimationFrame(frame)
      document.removeEventListener('keydown', onKeyDown)
      document.body.style.overflow = prevOverflow
      if (prevFocus?.isConnected) prevFocus.focus()
    }
  }, [])

  return (
    <div
      className="overlay" role="dialog" aria-modal="true" aria-labelledby={titleId}
      onClick={(e) => { if (e.target === e.currentTarget && onCloseRef.current) onCloseRef.current() }}
    >
      <div ref={sheetRef} className="sheet" tabIndex={-1}>
        <h2 id={titleId} className="h2">{title}</h2>
        <p className="lede">{body}</p>
        {children}
      </div>
    </div>
  )
}

export function Row({ label, value, valueClass }: { label: ReactNode; value: ReactNode; valueClass?: string }) {
  return (
    <div className="row">
      <div className="row-label">{label}</div>
      <div className={`row-value num ${valueClass ?? ''}`}>{value}</div>
    </div>
  )
}

export function Check({ ok }: { ok: boolean }) {
  const color = ok ? 'var(--success)' : 'var(--danger)'
  return (
    <svg width="17" height="17" viewBox="0 0 20 20" fill="none" aria-hidden>
      <circle cx="10" cy="10" r="8.4" stroke={color} strokeWidth="1.7" />
      <path d={ok ? 'm6.4 10.3 2.4 2.4 4.8-5' : 'm7 7 6 6m0-6-6 6'} stroke={color} strokeWidth="1.9" strokeLinecap="round" strokeLinejoin="round" />
    </svg>
  )
}
