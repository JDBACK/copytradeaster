/** Shared presentational pieces (part-1 scope + dynamic environment badge). */

import { useEffect, useId, useRef, type ReactNode } from 'react'
import { TRUST_RAIL_STEPS, TRUST_STEP } from '../trustSteps'

export function Brand({ right }: { right?: ReactNode }) {
  return (
    <header className="brand">
      <div className="brand-mark" aria-hidden />
      <div className="brand-name">
        ASTER <span>COPY</span>
      </div>
      {right}
    </header>
  )
}

/** Network badge driven strictly by session.environment — never hardcodes testnet. */
export function NetworkBadge({
  environment,
  compact = false,
}: {
  environment?: string | null
  compact?: boolean
}) {
  const normalized = environment?.trim().toLowerCase()
  if (!normalized) return null
  if (normalized === 'mainnet') {
    return (
      <span className="badge-mainnet">
        {compact ? 'Mainnet' : 'Aster mainnet'}
      </span>
    )
  }
  return (
    <span className="badge-testnet">
      {compact ? normalized : `Aster ${normalized}`}
    </span>
  )
}

/** Shared screen header showing the masked wallet chip and/or network badge.
 * On mainnet, keeps a high-contrast Mainnet indicator visible alongside the
 * wallet chip so real-money sessions are always unmistakable. */
export function AccountBrand({
  accountMasked,
  environment,
  onAccountClick,
}: {
  accountMasked?: string | null
  environment?: string | null
  onAccountClick?: () => void
}) {
  const isMainnet = environment?.trim().toLowerCase() === 'mainnet'
  const chip = accountMasked ? (
    onAccountClick ? (
      <button type="button" className="wallet-chip num" onClick={onAccountClick}>
        {accountMasked}
      </button>
    ) : (
      <span className="wallet-chip num">{accountMasked}</span>
    )
  ) : null

  const right = chip ? (
    isMainnet ? (
      <div className="brand-right-group">
        <NetworkBadge environment={environment} compact />
        {chip}
      </div>
    ) : (
      chip
    )
  ) : (
    <NetworkBadge environment={environment} />
  )

  return <Brand right={right ?? undefined} />
}

export function TrustRail({
  active,
  doneCount,
}: {
  active: number
  doneCount: number
}) {
  return (
    <nav className="rail" aria-label="Этапы подключения">
      {TRUST_RAIL_STEPS.map((key, index) => {
        const label = TRUST_STEP[key]
        const isDone = index < doneCount
        const isActive = index === active
        const state = isDone ? 'done' : isActive ? 'active' : ''
        return (
          <div
            key={label}
            className={`rail-step ${state}`}
            aria-current={isActive ? 'step' : undefined}
          >
            <div className="rail-circle">
              {isDone ? (
                <svg width="18" height="18" viewBox="0 0 20 20" fill="none" aria-hidden>
                  <path
                    d="M4 10.5 8.2 14.5 16 6"
                    stroke="currentColor"
                    strokeWidth="2.2"
                    strokeLinecap="round"
                    strokeLinejoin="round"
                  />
                </svg>
              ) : (
                <RailGlyph index={index} />
              )}
            </div>
            <div className="rail-label">{label}</div>
          </div>
        )
      })}
    </nav>
  )
}

function RailGlyph({ index }: { index: number }) {
  const common = { stroke: 'currentColor', strokeWidth: 1.8, strokeLinecap: 'round' as const, fill: 'none' }
  switch (index) {
    case 0:
      return (
        <svg width="20" height="20" viewBox="0 0 24 24" aria-hidden>
          <rect x="3" y="6" width="18" height="13" rx="3" {...common} />
          <path d="M3 10h18M16.5 15h1.5" {...common} />
        </svg>
      )
    case 1:
      return (
        <svg width="20" height="20" viewBox="0 0 24 24" aria-hidden>
          <circle cx="12" cy="8" r="3.4" {...common} />
          <path d="M5 19c1.4-3.2 4-4.8 7-4.8s5.6 1.6 7 4.8" {...common} />
        </svg>
      )
    case 2:
      return (
        <svg width="20" height="20" viewBox="0 0 24 24" aria-hidden>
          <path d="M12 3.5 19 6v5.2c0 4.6-2.9 7.6-7 9.3-4.1-1.7-7-4.7-7-9.3V6l7-2.5Z" {...common} />
          <path d="m9 11.8 2.1 2.1L15.4 9.6" {...common} />
        </svg>
      )
    default:
      return (
        <svg width="20" height="20" viewBox="0 0 24 24" aria-hidden>
          <path d="M19.5 12a7.5 7.5 0 1 1-2.2-5.3" {...common} />
          <path d="M19.8 3.8v3.4h-3.4" {...common} />
        </svg>
      )
  }
}

export function ErrorBox({
  title,
  hint,
  code,
  children,
}: {
  title: string
  hint: string
  code?: string
  children?: ReactNode
}) {
  return (
    <section className="error-box" role="alert">
      <div className="error-title">{title}</div>
      <div className="error-hint">{hint}</div>
      {code && <div className="error-code num">код: {code}</div>}
      {children}
    </section>
  )
}

export function Sheet({
  title,
  body,
  onClose,
  children,
}: {
  title: string
  body: string
  onClose?: () => void
  children: ReactNode
}) {
  const titleId = useId()
  const sheetRef = useRef<HTMLDivElement>(null)
  const onCloseRef = useRef(onClose)

  useEffect(() => {
    onCloseRef.current = onClose
  }, [onClose])

  useEffect(() => {
    const previousFocus = document.activeElement instanceof HTMLElement ? document.activeElement : null
    const previousOverflow = document.body.style.overflow
    document.body.style.overflow = 'hidden'

    const focusableSelector =
      'button:not([disabled]), [href], input:not([disabled]), select:not([disabled]), textarea:not([disabled]), [tabindex]:not([tabindex="-1"])'
    const focusables = () =>
      Array.from(sheetRef.current?.querySelectorAll<HTMLElement>(focusableSelector) ?? [])
    const frame = window.requestAnimationFrame(() => {
      ;(focusables()[0] ?? sheetRef.current)?.focus()
    })

    const handleKeyDown = (event: KeyboardEvent) => {
      if (event.key === 'Escape' && onCloseRef.current) {
        event.preventDefault()
        onCloseRef.current()
        return
      }
      if (event.key !== 'Tab') return
      const items = focusables()
      if (items.length === 0) {
        event.preventDefault()
        sheetRef.current?.focus()
        return
      }
      const first = items[0]
      const last = items[items.length - 1]
      if (event.shiftKey && document.activeElement === first) {
        event.preventDefault()
        last.focus()
      } else if (!event.shiftKey && document.activeElement === last) {
        event.preventDefault()
        first.focus()
      }
    }

    document.addEventListener('keydown', handleKeyDown)
    return () => {
      window.cancelAnimationFrame(frame)
      document.removeEventListener('keydown', handleKeyDown)
      document.body.style.overflow = previousOverflow
      if (previousFocus?.isConnected) previousFocus.focus()
    }
  }, [])

  return (
    <div
      className="overlay"
      role="dialog"
      aria-modal="true"
      aria-labelledby={titleId}
      onClick={(e) => {
        if (e.target === e.currentTarget && onCloseRef.current) {
          onCloseRef.current()
        }
      }}
    >
      <div ref={sheetRef} className="sheet" tabIndex={-1}>
        <h2 id={titleId} className="h2">
          {title}
        </h2>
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
  return (
    <svg width="17" height="17" viewBox="0 0 20 20" fill="none" aria-hidden>
      <circle cx="10" cy="10" r="8.4" stroke={ok ? 'var(--success)' : 'var(--danger)'} strokeWidth="1.7" />
      {ok ? (
        <path d="m6.4 10.3 2.4 2.4 4.8-5" stroke="var(--success)" strokeWidth="1.9" strokeLinecap="round" strokeLinejoin="round" />
      ) : (
        <path d="m7 7 6 6m0-6-6 6" stroke="var(--danger)" strokeWidth="1.9" strokeLinecap="round" />
      )}
    </svg>
  )
}
