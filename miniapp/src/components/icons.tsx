import type { ReactNode } from 'react'
import type { RootTab } from '../navigation'

const CAP = { strokeLinecap: 'round' as const, strokeLinejoin: 'round' as const }

function Icon({ size = 18, viewBox = '0 0 24 24', stroke = 'var(--champagne)', strokeWidth = 1.6, fill = 'none', className, children }: {
  size?: number; viewBox?: string; stroke?: string; strokeWidth?: number; fill?: string; className?: string; children: ReactNode
}) {
  return <svg className={className} width={size} height={size} viewBox={viewBox} fill={fill} stroke={stroke} strokeWidth={strokeWidth} {...CAP} aria-hidden>{children}</svg>
}

const NAV_PATHS: Record<RootTab, ReactNode> = {
  home: <><path d="M4 11.5 12 4l8 7.5" /><path d="M6.5 10v9h11v-9" /></>,
  positions: <><rect x="3.5" y="7.5" width="17" height="12" rx="2.5" /><path d="M9 7.5V6a2 2 0 0 1 2-2h2a2 2 0 0 1 2 2v1.5M3.5 12.5h17" /></>,
  activity: <path d="M3 12h4l2.5-6 4 12L16 12h5" />,
  settings: <><circle cx="12" cy="12" r="3.2" /><path d="M12 2.8v2.6M12 18.6v2.6M2.8 12h2.6M18.6 12h2.6M5.5 5.5l1.8 1.8M16.7 16.7l1.8 1.8M18.5 5.5l-1.8 1.8M7.3 16.7l-1.8 1.8" /></>,
}

const RAIL_PATHS: readonly ReactNode[] = [
  <><rect x="3" y="6" width="18" height="13" rx="3" /><path d="M3 10h18M16.5 15h1.5" /></>,
  <><circle cx="12" cy="8" r="3.4" /><path d="M5 19c1.4-3.2 4-4.8 7-4.8s5.6 1.6 7 4.8" /></>,
  <><path d="M12 3.5 19 6v5.2c0 4.6-2.9 7.6-7 9.3-4.1-1.7-7-4.7-7-9.3V6l7-2.5Z" /><path d="m9 11.8 2.1 2.1L15.4 9.6" /></>,
  <><path d="M19.5 12a7.5 7.5 0 1 1-2.2-5.3" /><path d="M19.8 3.8v3.4h-3.4" /></>,
]

export const NavIcon = ({ tab }: { tab: RootTab }) => <Icon size={22} stroke="currentColor" strokeWidth={1.8}>{NAV_PATHS[tab]}</Icon>
export const Chevron = () => <Icon className="settings-chevron" size={16} stroke="currentColor" strokeWidth={1.8}><path d="m9.5 6.5 5.5 5.5-5.5 5.5" /></Icon>
export const WarningIcon = ({ size }: { size: number }) => (
  <svg width={size} height={size} viewBox="0 0 24 24" fill="none" aria-hidden>
    <path d="M12 9v4M12 17h.01" stroke="currentColor" strokeWidth="2" />
    <circle cx="12" cy="12" r="9" stroke="currentColor" />
  </svg>
)
export const RiskIcon = () => <Icon><path d="M12 3.5 19 6v5.2c0 4.6-2.9 7.6-7 9.3-4.1-1.7-7-4.7-7-9.3V6l7-2.5Z" /><path d="M12 8.2v5.2M9.6 10.8h4.8" /></Icon>
export const BellIcon = () => <Icon><path d="M6.2 10a5.8 5.8 0 0 1 11.6 0c0 3.1.7 4.9 1.7 6H4.5c1-1.1 1.7-2.9 1.7-6Z" /><path d="M10 19.5a2.2 2.2 0 0 0 4 0" /></Icon>
export const PulseIcon = () => <Icon><circle cx="12" cy="12" r="8.6" /><path d="M7.4 12h2.2l1.5-3.2 1.8 6 1.5-2.8h2.2" /></Icon>
export const UserIcon = () => <Icon><circle cx="12" cy="8.4" r="3.4" /><path d="M5 19c1.4-3.2 4-4.8 7-4.8s5.6 1.6 7 4.8" /></Icon>
export const ShieldIcon = ({ size = 18, stroke = 'var(--champagne)', check = true }: { size?: number; stroke?: string; check?: boolean } = {}) => (
  <Icon size={size} stroke={stroke}>
    <path d="M12 3.5 19 6v5.2c0 4.6-2.9 7.6-7 9.3-4.1-1.7-7-4.7-7-9.3V6l7-2.5Z" />
    {check && <path d="m9.2 12 2 2 3.6-4" />}
  </Icon>
)
export const HelpIcon = () => <Icon><circle cx="12" cy="12" r="8.6" /><path d="M9.8 9.4A2.3 2.3 0 0 1 12 7.8c1.3 0 2.3.9 2.3 2 0 1.5-2.3 1.7-2.3 3.3" /><path d="M12 16.4h.01" /></Icon>
export const GlobeIcon = () => (
  <Icon><circle cx="12" cy="12" r="8.6" /><path d="M3.5 12h17M12 3.5c2.3 2.3 3.4 5.2 3.4 8.5s-1.1 6.2-3.4 8.5c-2.3-2.3-3.4-5.2-3.4-8.5S9.7 5.8 12 3.5Z" /></Icon>
)
export const CheckMarkIcon = () => <Icon size={18} viewBox="0 0 20 20" stroke="currentColor" strokeWidth={2.2}><path d="M4 10.5 8.2 14.5 16 6" /></Icon>
export const PauseIcon = () => (
  <svg width="18" height="18" viewBox="0 0 24 24" fill="currentColor" aria-hidden>
    <rect x="6" y="4" width="4" height="16" rx="1.5" /><rect x="14" y="4" width="4" height="16" rx="1.5" />
  </svg>
)
export const PlayIcon = () => (
  <svg width="18" height="18" viewBox="0 0 24 24" fill="currentColor" aria-hidden>
    <path d="M7 5.5v13a1 1 0 0 0 1.5.86l11-6.5a1 1 0 0 0 0-1.72l-11-6.5A1 1 0 0 0 7 5.5Z" />
  </svg>
)
export const InfoCircleIcon = () => <Icon size={16} stroke="currentColor" strokeWidth={1.6}><circle cx="12" cy="12" r="8.6" /><path d="M12 11v5M12 7.6h.01" strokeWidth="1.8" /></Icon>
export const CheckCircleIcon = () => <Icon size={16} stroke="currentColor" strokeWidth={1.8}><circle cx="12" cy="12" r="8.6" /><path d="m8.4 12.4 2.5 2.5 4.7-5.3" /></Icon>
export const RefreshArcIcon = () => <Icon size={38} strokeWidth={1.7}><path d="M19.5 12a7.5 7.5 0 1 1-2.2-5.3" /><path d="M19.8 3.8v3.4h-3.4" /></Icon>
export const SuccessBadgeIcon = () => (
  <svg width="38" height="38" viewBox="0 0 24 24" fill="none" aria-hidden>
    <rect x="4.5" y="4.5" width="15" height="15" rx="4" stroke="var(--champagne)" strokeWidth="1.7" />
    <path d="m8.4 12.3 2.5 2.5 4.9-5.4" stroke="var(--success)" strokeWidth="2" {...CAP} />
    <circle cx="16.4" cy="16.6" r="3.4" fill="var(--canvas)" stroke="var(--success)" strokeWidth="1.4" />
    <path d="m14.9 16.6 1.1 1.1 2-2.2" stroke="var(--success)" strokeWidth="1.4" {...CAP} />
  </svg>
)
export const RailGlyph = ({ index }: { index: number }) => <Icon size={20} stroke="currentColor" strokeWidth={1.8}>{RAIL_PATHS[index] ?? RAIL_PATHS[3]}</Icon>
