# CopyTradeAster

Асинхронный copy-trade bot для AsterDex Futures V3: один master и до 10 REAL follower аккаунтов в текущем fail-closed launch-cap (`CT_MAX_FOLLOWERS=10`). Торговое ядро, Telegram-бот, Builder onboarding и 4-табовый Telegram Mini App работают как один modular monolith на Python 3.12, asyncio, aiogram 3.30, aiohttp, SQLite WAL и Vite 8 + React 19.

Позиции, PnL, история сделок и системный статус в Mini App обновляются автоматически по authenticated WebSocket без штатной кнопки обновления. Единственный ручной жест обновления представляет собой pull-to-refresh сверху оболочки.

> Текущий запуск и приёмка выполняются на Aster Futures Testnet. Доступ к Mainnet заблокирован fail-closed флагом `CT_ALLOW_MAINNET=false`.

## Быстрый старт для разработки

```bash
uv sync                                      # .venv + dev-группа; Python 3.12 uv ставит сам
cd miniapp && pnpm install && pnpm build && cd ..
uv run pytest -q -m "not testnet"
uv run ruff check . && uv run ruff format --check .
```

Полный стек разработки (сборка бандла, `cloudflared` туннель, автообновление `CT_MINIAPP_PUBLIC_URL` и запуск бота):

```bash
./scripts/dev-up.sh                          # остановка: ./scripts/dev-up.sh stop
```

Прямой запуск процесса без туннеля:

```bash
uv run copytradeaster init-db
uv run copytradeaster run-bot
```

`uv.lock` зафиксирован в репозитории и воспроизводит точные версии зависимостей. Signed testnet тесты требуют локального `wallet.txt` и `CT_TESTNET=1`; секреты, `.env`, `.botkey`, `wallet.txt` и рабочие SQLite БД не коммитятся.

## Документация

- [docs/AGENTS.md](docs/AGENTS.md) содержит карту всех живых документов.
- [PRODUCT.md](PRODUCT.md) описывает продуктовую модель и границы интерфейса.
- [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) описывает архитектуру, модули и safety-инварианты.
- [docs/ENGINE_TEST_STATUS_2026-08.md](docs/ENGINE_TEST_STATUS_2026-08.md) хранит актуальные счётчики тестов, статус проверок и реестр багов.
- [docs/SIMPLIFICATION_ALMANAC.md](docs/SIMPLIFICATION_ALMANAC.md) описывает стандарты упрощённой архитектуры и руководство синхронизации для параллельных платформ.
