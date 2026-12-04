# CopyTradeAster

Async copy-trading bot for AsterDex Futures V3: one master account and up to 10 REAL follower accounts under the fail-closed v1 launch cap (`CT_MAX_FOLLOWERS=10`). The trading core, Telegram bot, Builder onboarding, and 4-tab Telegram Mini App run as a single modular monolith on Python 3.12, asyncio, aiogram 3.30, aiohttp, SQLite WAL, and Vite 8 + React 19.

Positions, PnL, trade history, and runtime status update automatically in the Mini App over an authenticated WebSocket with no manual refresh button. Pull-to-refresh at the top of the shell is the sole manual refresh gesture.

> Current runs and acceptance target Aster Futures Testnet. Mainnet access stays locked behind fail-closed `CT_ALLOW_MAINNET=false`.

## Developer quickstart

```bash
uv sync                                      # .venv + dev deps; uv manages Python 3.12
cd miniapp && pnpm install && pnpm build && cd ..
uv run pytest -q -m "not testnet"
uv run ruff check --extend-select RUF100 . && uv run ruff format --check .
```

Full local dev stack (bundle build, `cloudflared` tunnel, automatic `CT_MINIAPP_PUBLIC_URL` update, and bot startup):

```bash
./scripts/dev-up.sh                          # stop: ./scripts/dev-up.sh stop
```

Direct process startup without a tunnel:

```bash
uv run copytradeaster init-db
uv run copytradeaster run-bot
```

`uv.lock` pins exact Python dependencies. Signed Testnet suites require a local `wallet.txt` and `CT_TESTNET=1`; keep secrets, `.env`, `.botkey`, `wallet*.txt`, and local SQLite DBs out of git.

## Documentation

- [docs/AGENTS.md](docs/AGENTS.md) — index of all living documentation and workspace skills.
- [PRODUCT.md](PRODUCT.md) — product model, UI boundaries, and design principles.
- [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) — system architecture, modules, and safety invariants.
- [docs/ENGINE_TEST_STATUS_2026-08.md](docs/ENGINE_TEST_STATUS_2026-08.md) — single home for test counters, live E2E status, and closed bug registry.
- [docs/SIMPLIFICATION_ALMANAC.md](docs/SIMPLIFICATION_ALMANAC.md) — post-simplification conventions, module map, and downstream fork sync playbook.
