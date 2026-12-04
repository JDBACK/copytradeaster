import type { BuilderOnboardedDTO } from '../types'
import { formatDateFromMs, formatFeeRate, formatUsdt } from '../format'
import { hapticImpact } from '../telegram'
import { SuccessBadgeIcon } from '../components/icons'
import { Row, ScreenFrame } from '../components/ui'

export function SuccessScreen({ result, environment, onHome }: {
  result: BuilderOnboardedDTO; environment?: string | null; onHome: () => void
}) {
  const rows: Array<[string, string]> = [
    ['Кошелёк', result.account_masked],
    ['Agent', result.signer_masked],
    ['Builder', result.builder_name],
    ['Комиссия Builder', formatFeeRate(result.max_fee_rate)],
    ['Доступно для торговли', formatUsdt(result.available_usdt)],
    ['Авторизация до', formatDateFromMs(result.agent_expires_at_ms)],
  ]

  return (
    <ScreenFrame environment={environment}>
      <section className="panel state-card" style={{ marginTop: 8 }}>
        <div className="state-icon" aria-hidden><SuccessBadgeIcon /></div>
        <h1 className="h1" style={{ margin: 0 }}>Подключено</h1>
        <div className="status-text tone-warning">Копирование на паузе</div>
        <div className="freshness">Новые входы не открываются, пока вы их не включите</div>
      </section>
      <section className="panel">
        {rows.map(([label, value]) => <Row key={label} label={label} value={value} />)}
      </section>
      <div className="btn-stack">
        <button type="button" className="btn btn-primary" onClick={() => { hapticImpact('medium'); onHome() }}>
          Открыть главную
        </button>
      </div>
      <p className="footer-note">
        Аккаунт подключён. Новые входы на паузе. Проверьте риск перед включением. При возобновлении могут открыться текущие позиции мастера.
      </p>
    </ScreenFrame>
  )
}
