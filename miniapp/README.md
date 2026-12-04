# ASTER COPY Mini App

Telegram Mini App для Builder-авторизации, управления follower аккаунтом и просмотра позиций, истории сделок и активности поверх общего `UserApplicationService`. Стек: Vite 8, React 19, TypeScript и кастомные CSS-токены (`src/index.css` и `src/styles/`).

## Экраны и live-режим

1. **Session gate**: server-derived доступ (`loading`, `pending`, `rejected`, `invalid`, `recovery_required`).
2. **Builder wizard**: trust rail `Кошелёк`, `Agent`, `Builder`, `Сверка`, проверка разрешений и комиссии до подписи, одна комбинированная подпись EIP-712 `approveAgent` (chainId 56).
3. **Success**: подтверждение подключения в состоянии паузы и срока действия авторизации.
4. **AppShell**: 4 корневые вкладки (`Главная`, `Позиции`, `Активность`, `Настройки`) и вложенные экраны (Risk, Notifications, System Status, Account Builder, Security, Help, Trade List, Trade Detail).

Данные обновляются через authenticated single-use-ticket WebSocket с first-frame авторизацией (`{"type":"auth","ticket":"..."}`). При разрыве на экране сохраняется последний подтверждённый снимок и отображается stale-rail; штатной кнопки обновления нет, единственный ручной путь представляет собой pull-to-refresh сверху оболочки.

## Локальная разработка

```bash
pnpm install
pnpm build                                   # собирает dist/ для раздачи бэкендом на /miniapp/
VITE_DEV_USER_ID=<telegram_id> pnpm dev      # HMR с прокси /miniapp/api на 127.0.0.1:8080
```

Полный стек с туннелем и автонастройкой кнопки меню запускается из корня репозитория командой `./scripts/dev-up.sh`. Для работы в браузере без Telegram включите в `.env` `CT_MINIAPP_DEV_UNSIGNED=true` и `CT_MINIAPP_DEV_USER_ID=<telegram_id>` (только loopback и testnet; `vite build` fail-closed запрещает сборку с `VITE_DEV_USER_ID`).

## WalletConnect для Telegram WebView

Telegram WebView не предоставляет `window.ethereum`, поэтому подключение кошелька работает через ленивый чанк `@walletconnect/ethereum-provider`. Для его включения передайте project ID из Reown Cloud на этапе сборки:

```bash
VITE_WC_PROJECT_ID=<project_id> pnpm build
```

Без `VITE_WC_PROJECT_ID` доступен только injected EIP-1193 провайдер.

## Проверки

```bash
pnpm lint       # oxlint
pnpm test       # vitest run
pnpm build      # tsc -b && vite build (0 .map файлов в dist/)
```

Подробная карта фронтенда и контракты live/cache описаны в [miniapp/AGENTS.md](AGENTS.md) и [docs/ARCHITECTURE.md](../docs/ARCHITECTURE.md).
