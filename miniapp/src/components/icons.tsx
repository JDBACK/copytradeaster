/** Shared inline SVG icons for shell navigation, Settings rows and warnings. */

import type { RootTab } from '../navigation'

const NAV_ICON = {
  width: 22,
  height: 22,
  viewBox: '0 0 24 24',
  fill: 'none',
  stroke: 'currentColor',
  strokeWidth: 1.8,
  strokeLinecap: 'round' as const,
  strokeLinejoin: 'round' as const,
  'aria-hidden': true,
}

const SETTINGS_STROKE = {
  stroke: 'var(--champagne)',
  strokeWidth: 1.6,
  strokeLinecap: 'round' as const,
  strokeLinejoin: 'round' as const,
  fill: 'none',
}

export function NavIcon({ tab }: { tab: RootTab }) {
  switch (tab) {
    case 'home':
      return (
        <svg {...NAV_ICON}>
          <path d="M4 11.5 12 4l8 7.5" />
          <path d="M6.5 10v9h11v-9" />
        </svg>
      )
    case 'positions':
      return (
        <svg {...NAV_ICON}>
          <rect x="3.5" y="7.5" width="17" height="12" rx="2.5" />
          <path d="M9 7.5V6a2 2 0 0 1 2-2h2a2 2 0 0 1 2 2v1.5M3.5 12.5h17" />
        </svg>
      )
    case 'activity':
      return (
        <svg {...NAV_ICON}>
          <path d="M3 12h4l2.5-6 4 12L16 12h5" />
        </svg>
      )
    case 'settings':
      return (
        <svg {...NAV_ICON}>
          <circle cx="12" cy="12" r="3.2" />
          <path d="M12 2.8v2.6M12 18.6v2.6M2.8 12h2.6M18.6 12h2.6M5.5 5.5l1.8 1.8M16.7 16.7l1.8 1.8M18.5 5.5l-1.8 1.8M7.3 16.7l-1.8 1.8" />
        </svg>
      )
  }
}

export function Chevron() {
  return (
    <svg
      className="settings-chevron"
      width="16"
      height="16"
      viewBox="0 0 24 24"
      fill="none"
      aria-hidden
    >
      <path
        d="m9.5 6.5 5.5 5.5-5.5 5.5"
        stroke="currentColor"
        strokeWidth="1.8"
        strokeLinecap="round"
        strokeLinejoin="round"
      />
    </svg>
  )
}

export function WarningIcon({ size }: { size: number }) {
  return (
    <svg width={size} height={size} viewBox="0 0 24 24" fill="none" aria-hidden>
      <path d="M12 9v4M12 17h.01" stroke="currentColor" strokeWidth="2" />
      <circle cx="12" cy="12" r="9" stroke="currentColor" />
    </svg>
  )
}

export function RiskIcon() {
  return (
    <svg width="18" height="18" viewBox="0 0 24 24" aria-hidden>
      <path d="M12 3.5 19 6v5.2c0 4.6-2.9 7.6-7 9.3-4.1-1.7-7-4.7-7-9.3V6l7-2.5Z" {...SETTINGS_STROKE} />
      <path d="M12 8.2v5.2M9.6 10.8h4.8" {...SETTINGS_STROKE} />
    </svg>
  )
}

export function BellIcon() {
  return (
    <svg width="18" height="18" viewBox="0 0 24 24" aria-hidden>
      <path d="M6.2 10a5.8 5.8 0 0 1 11.6 0c0 3.1.7 4.9 1.7 6H4.5c1-1.1 1.7-2.9 1.7-6Z" {...SETTINGS_STROKE} />
      <path d="M10 19.5a2.2 2.2 0 0 0 4 0" {...SETTINGS_STROKE} />
    </svg>
  )
}

export function PulseIcon() {
  return (
    <svg width="18" height="18" viewBox="0 0 24 24" aria-hidden>
      <circle cx="12" cy="12" r="8.6" {...SETTINGS_STROKE} />
      <path d="M7.4 12h2.2l1.5-3.2 1.8 6 1.5-2.8h2.2" {...SETTINGS_STROKE} />
    </svg>
  )
}

export function UserIcon() {
  return (
    <svg width="18" height="18" viewBox="0 0 24 24" aria-hidden>
      <circle cx="12" cy="8.4" r="3.4" {...SETTINGS_STROKE} />
      <path d="M5 19c1.4-3.2 4-4.8 7-4.8s5.6 1.6 7 4.8" {...SETTINGS_STROKE} />
    </svg>
  )
}

export function ShieldIcon() {
  return (
    <svg width="18" height="18" viewBox="0 0 24 24" aria-hidden>
      <path d="M12 3.5 19 6v5.2c0 4.6-2.9 7.6-7 9.3-4.1-1.7-7-4.7-7-9.3V6l7-2.5Z" {...SETTINGS_STROKE} />
      <path d="m9.2 12 2 2 3.6-4" {...SETTINGS_STROKE} />
    </svg>
  )
}

export function HelpIcon() {
  return (
    <svg width="18" height="18" viewBox="0 0 24 24" aria-hidden>
      <circle cx="12" cy="12" r="8.6" {...SETTINGS_STROKE} />
      <path d="M9.8 9.4A2.3 2.3 0 0 1 12 7.8c1.3 0 2.3.9 2.3 2 0 1.5-2.3 1.7-2.3 3.3" {...SETTINGS_STROKE} />
      <path d="M12 16.4h.01" {...SETTINGS_STROKE} />
    </svg>
  )
}

export function GlobeIcon() {
  return (
    <svg width="18" height="18" viewBox="0 0 24 24" aria-hidden>
      <circle cx="12" cy="12" r="8.6" {...SETTINGS_STROKE} />
      <path
        d="M3.5 12h17M12 3.5c2.3 2.3 3.4 5.2 3.4 8.5s-1.1 6.2-3.4 8.5c-2.3-2.3-3.4-5.2-3.4-8.5S9.7 5.8 12 3.5Z"
        {...SETTINGS_STROKE}
      />
    </svg>
  )
}
