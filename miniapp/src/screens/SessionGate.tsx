import { closeMiniApp } from '../telegram'
import { AccountBrand } from '../components/ui'

export type GateState = 'loading' | 'pending' | 'rejected' | 'invalid' | 'error' | 'recovery_required'

const GATE_COPY: Record<Exclude<GateState, 'loading'>, { title: string; body: string; info?: string; primaryClose?: boolean }> = {
  invalid: {
    title: 'Откройте из бота',
    body: 'Сессия недействительна или устарела. Закройте это окно и запустите мини-ап кнопкой в чате с ботом.',
    primaryClose: true,
  },
  error: {
    title: 'Ошибка подключения',
    body: 'Не удалось связаться с сервером. Проверьте интернет-соединение.',
  },
  recovery_required: {
    title: 'Подключение сохранено',
    body: 'Ключи подключения сохранены в безопасности, но запуск торгового контура был прерван. Нажмите кнопку ниже, чтобы завершить запуск без повторного подключения кошелька.',
    info: 'Повторный ввод подписи не требуется — все разрешения уже подтверждены на бирже.',
  },
  pending: {
    title: 'Заявка на проверке',
    body: 'Заявка на доступ уже у администратора. Отправлять повторно не нужно — вернитесь в мини-ап после одобрения.',
    info: 'Управление подключением и заявками доступно в боте.',
  },
  rejected: {
    title: 'Доступ отклонён',
    body: 'Заявка на доступ отклонена администратором.',
    info: 'Управление подключением и заявками доступно в боте.',
  },
}

export function SessionGate({ state, environment, errorMessage, onRetry, onRecover, isRecovering }: {
  state: GateState; environment?: string | null; errorMessage?: string
  onRetry?: () => void; onRecover?: () => void; isRecovering?: boolean
}) {
  if (state === 'loading') {
    return (
      <div className="screen">
        <AccountBrand environment={environment} />
        <div className="skeleton" style={{ minHeight: 220 }} aria-label="Загрузка" />
        <div className="skeleton" style={{ minHeight: 90 }} />
        <div className="footer-note">Проверяем доступ…</div>
      </div>
    )
  }

  const copy = GATE_COPY[state]
  return (
    <div className="screen">
      <AccountBrand environment={environment} />
      {state === 'pending' && <button type="button" className="btn btn-secondary" onClick={onRetry}>Проверить статус заявки</button>}
      <h1 className="h1">{copy.title}</h1>
      <p className="lede">{state === 'error' ? errorMessage || copy.body : copy.body}</p>
      {copy.info && <div className="info-box">{copy.info}</div>}
      {state === 'recovery_required' && errorMessage && <div className="error-box">{errorMessage}</div>}
      <div className="btn-stack">
        {state === 'error' && onRetry && <button type="button" className="btn btn-primary" onClick={onRetry}>Попробовать снова</button>}
        {state === 'recovery_required' && (
          <button type="button" className="btn btn-primary" disabled={isRecovering} onClick={onRecover}>
            {isRecovering ? 'Завершаем запуск…' : 'Завершить запуск'}
          </button>
        )}
        <button type="button" className={`btn ${copy.primaryClose ? 'btn-primary' : 'btn-secondary'}`} onClick={closeMiniApp}>
          Вернуться в бота
        </button>
      </div>
    </div>
  )
}
