import type { NestedScreen } from '../navigation'
import { ScreenFrame } from '../components/ui'

type InfoCard = readonly [string, string, { label: string; route: NestedScreen }?]

const HELP_SECTIONS: readonly InfoCard[] = [
  ['Как работает копирование', 'Система повторяет целевое состояние позиций мастера на вашем счёте: размер позиции рассчитывается от вашего баланса и риска на защитный Stop, плечо подбирается автоматически.'],
  ['Пауза и возобновление', 'Пауза останавливает только новые входы. Защитные Stop/TP, сокращения и закрытия продолжают работать. Возобновление требует отдельного подтверждения.'],
  ['Уведомления', 'События копирования приходят в чат с ботом. Включить или выключить доставку можно в разделе «Уведомления»; это не влияет на торговлю.'],
  ['Почему отличаются объёмы?', 'Размер зависит от вашей доступной суммы, риска на стоп и ограничений инструмента. Он не обязан совпадать с объёмом мастера.', { label: 'Настроить риск', route: { kind: 'risk' } }],
  ['Почему PnL сейчас отличается от итога?', 'PnL открытой позиции меняется по маркировочной цене — так же, как в приложении Aster. Итог закрытой сделки — это результат по исполнениям за вычетом комиссий и funding; он появляется, когда все начисления сверены.', { label: 'Открыть историю сделок', route: { kind: 'trade-list', state: 'closed', period: 'all' } }],
  ['Почему не открылась сделка?', 'Вход может быть остановлен паузой, недостатком доступной суммы, отсутствием стопа или неподтверждённым подключением. Причина видна в активности и статусе.', { label: 'Проверить подключение', route: { kind: 'system-status' } }],
]

const SECURITY_SECTIONS: ReadonlyArray<readonly [string, string]> = [
  ['Ключ основного кошелька остаётся у вас', 'Приватный ключ основного кошелька не вводится в сервис и не хранится в нём. Подключение работает через отдельный Agent-ключ, который выдаётся подписью авторизации. Сервис хранит отдельный Agent-ключ зашифрованно.'],
  ['Модель разрешений', 'По модели разрешений запрашивается только торговля фьючерсами; вывод средств не запрашивается. Комиссия Builder ограничена утверждённым потолком при подключении.'],
]

export function HelpScreen({ accountMasked, environment, onOpen }: {
  accountMasked?: string | null; environment?: string | null; onOpen?: (route: NestedScreen) => void
}) {
  return (
    <ScreenFrame title="Помощь" accountMasked={accountMasked} environment={environment}>
      {HELP_SECTIONS.map(([title, body, action]) => (
        <section key={title} className="panel">
          <h2 className="h2">{title}</h2>
          <p className="lede" style={action ? undefined : { margin: 0 }}>{body}</p>
          {action && <button type="button" className="btn btn-ghost" onClick={() => onOpen?.(action.route)}>{action.label}</button>}
        </section>
      ))}
      <button type="button" className="btn btn-secondary" onClick={() => onOpen?.({ kind: 'account-builder' })}>Как отключить аккаунт</button>
      <div className="info-box">
        Экстренные действия доступны администратору. Отключение аккаунта в сервисе не закрывает позиции и автоматически не отзывает разрешения Agent на Aster.
      </div>
    </ScreenFrame>
  )
}

export function SecurityScreen({ accountMasked, environment }: {
  accountMasked?: string | null; environment?: string | null
}) {
  return (
    <ScreenFrame title="Безопасность" accountMasked={accountMasked} environment={environment}>
      {SECURITY_SECTIONS.map(([title, body]) => (
        <section key={title} className="panel">
          <h2 className="h2">{title}</h2>
          <p className="lede" style={{ margin: 0 }}>{body}</p>
        </section>
      ))}
      <div className="info-box">
        Разрешения и срок действия Agent проверяются сервером; в мини-апе отображаются только проверенные факты без секретов.
      </div>
    </ScreenFrame>
  )
}
