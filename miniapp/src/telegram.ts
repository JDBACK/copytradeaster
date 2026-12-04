interface TelegramBackButton {
  show(): void; hide(): void; onClick(callback: () => void): void; offClick(callback: () => void): void
}

interface TelegramWebApp {
  initData: string; version: string; platform: string
  ready(): void; expand(): void; close(): void
  setHeaderColor(color: string): void; setBackgroundColor(color: string): void
  enableClosingConfirmation(): void; disableClosingConfirmation(): void
  // Bot API 7.7+; absent on older Telegram clients.
  disableVerticalSwipes?(): void; enableVerticalSwipes?(): void
  BackButton?: TelegramBackButton
  HapticFeedback?: {
    impactOccurred(style: 'light' | 'medium' | 'heavy'): void
    notificationOccurred(type: 'error' | 'success' | 'warning'): void
    selectionChanged(): void
  }
}

declare global {
  interface Window { Telegram?: { WebApp?: TelegramWebApp } }
}

const CANVAS = '#070707'
export const webApp = (): TelegramWebApp | null => window.Telegram?.WebApp ?? null
export const isTelegram = (): boolean => Boolean(webApp()?.initData)
export const initData = (): string => webApp()?.initData ?? ''

function safeTg(run: (app: TelegramWebApp) => void): void {
  const app = webApp()
  if (!app) return
  try { run(app) } catch {}
}

export function setupTelegram(): void {
  const app = webApp()
  if (!app) return
  app.ready()
  app.expand()
  safeTg((a) => { a.setHeaderColor(CANVAS); a.setBackgroundColor(CANVAS) })
}

export const hapticImpact = (style: 'light' | 'medium' | 'heavy' = 'light'): void =>
  safeTg((app) => app.HapticFeedback?.impactOccurred(style))
export const hapticSelectionChanged = (): void => safeTg((app) => app.HapticFeedback?.selectionChanged())
export const hapticNotify = (type: 'error' | 'success' | 'warning'): void =>
  safeTg((app) => app.HapticFeedback?.notificationOccurred(type))
export const closeMiniApp = (): void => safeTg((app) => app.close())
export const setClosingConfirmation = (enabled: boolean): void =>
  safeTg((app) => (enabled ? app.enableClosingConfirmation() : app.disableClosingConfirmation()))
export const setVerticalSwipes = (enabled: boolean): void =>
  safeTg((app) => (enabled ? app.enableVerticalSwipes?.() : app.disableVerticalSwipes?.()))

let backButtonHandler: (() => void) | null = null

export function setBackButton(visible: boolean, onClick?: () => void): void {
  safeTg((app) => {
    const button = app.BackButton
    if (!button) return
    if (backButtonHandler) { button.offClick(backButtonHandler); backButtonHandler = null }
    if (visible && onClick) { backButtonHandler = onClick; button.onClick(onClick); button.show() }
    else button.hide()
  })
}

export function launchTradeRef(): string | null {
  const params = new URLSearchParams(window.location.search)
  const ref = params.get('trade') ?? params.get('trade_ref') ?? new URLSearchParams(initData()).get('start_param')
  return ref === null ? null : /^[A-Za-z0-9_-]{1,128}$/.test(ref) ? ref : 'unavailable-link'
}
