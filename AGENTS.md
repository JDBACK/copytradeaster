# Repository guidelines

## Orientation

`copytradeaster` is a single-process async copy-trading monolith for AsterDex Futures V3 (`CT_MAX_FOLLOWERS=10` fail-closed launch cap; SQLite WAL; 4-tab Mini App). Read the nested `AGENTS.md` for your target directory, then open only the reference docs whose pointer fires.

## Hard guardrails

1. **Mainnet and secrets**: keep `CT_ALLOW_MAINNET=false`. Use `_SecretSafeFormatter` and `AESGCM-v2` AAD storage (`0700`/`0600` on `data/` and DBs); keep plaintext keys, signatures, `.env`, `.botkey`, and `wallet*.txt` out of logs and git.
2. **Fail-closed trading state**: REST snapshots and reconciliation hold authority over WebSocket hints; steady state emits zero commands. New accounts start paused; unknown leverage or unresolved `UNKNOWN` journal rows block new entries while keeping reductions and cancellations open. Presentation stores and mark-price quotes invalidate Mini App DTOs only and never mutate trading targets; pull-to-refresh is the sole manual refresh path.
3. **Money and module hygiene**: represent all prices, quantities, balances, and fees with `Decimal` (`_DecimalStrict`, wire format `format(x, "f")`), keeping `float` out of money paths. Keep every production file in `src/` and `miniapp/src/` and every script in `scripts/` at `<= 400 LOC`, with zero `# noqa` or `# type: ignore`.
4. **Docs and branch discipline**: write all docs, specs, skills, code, comments, and commits in English (quote literal Russian UI labels in backticks only when documenting user copy). Record test counters exclusively in [docs/ENGINE_TEST_STATUS_2026-08.md](docs/ENGINE_TEST_STATUS_2026-08.md). Record debug-expensive discoveries in 1 to 3 lines in the nearest map in the same commit. Separate downstream forks (e.g. `pentagon-boost`) pull from `main` and never merge into `main`.
5. **Proven exit gates (1:1 parity)**: passing `pytest`, `HTTP 200`, or `CONFIRMED` counts is necessary, never sufficient. Real-venue and `ShadowExchange` gates must assert per-recording (`1..N`) numerical 1:1 fidelity across `notional/equity`, `leverage`, `margin_type`, `SL`/`TP`, and `isolated_margin` share, with every outlier root-caused before sign-off.
6. **Reporting**: report outcome first in concise Russian with exact verification scope labels and remaining limitations.

## Context pointers

| Branch | Read first |
|---|---|
| Product scope, Russian UI copy, visual baselines | [PRODUCT.md](PRODUCT.md) |
| Architecture, boot, journal, storage (`66` migrations `0..65`), live WS (`§§1-20`) | [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) |
| Aster V3 wire contracts, errors, EIP-712 signing, fees | [docs/ASTER_API_RESEARCH_2026-08.md](docs/ASTER_API_RESEARCH_2026-08.md) |
| External-close latch, Re-Entry Prompt, migrations `60` to `62`, `65` | [docs/EXTERNAL_FOLLOWER_CLOSE_POLICY.md](docs/EXTERNAL_FOLLOWER_CLOSE_POLICY.md) |
| Test counters, Testnet E2E status, bug registry (`#1` to `#27`) | [docs/ENGINE_TEST_STATUS_2026-08.md](docs/ENGINE_TEST_STATUS_2026-08.md) |
| Mini App 4-tab SPA, `27 POST /miniapp/api/*`, live WS, Vitest | [miniapp/AGENTS.md](miniapp/AGENTS.md) |
| Backend tests, fakes, `wallet.txt` format, signed Testnet protocol | [tests/AGENTS.md](tests/AGENTS.md) |
| Scripts (`dev-up.sh`), visual preview, load/soak, doc gates | [scripts/AGENTS.md](scripts/AGENTS.md) |
| Simplification rules, module migration map, downstream fork sync | [docs/SIMPLIFICATION_ALMANAC.md](docs/SIMPLIFICATION_ALMANAC.md) |
| Living docs index, workspace skills, visual screenshot directories | [docs/AGENTS.md](docs/AGENTS.md) |

## Non-obvious environment notes

- Run Python tools via `uv run` (`pyproject.toml` defines Python 3.12 and `ruff`); inspect `.env.example`, `uv run copytradeaster --help` (13 CLI subcommands), and `miniapp/package.json` instead of caching lists here.
- Mini App lints with Oxlint (`pnpm lint`), not ESLint; CSS layers live in `miniapp/src/index.css` plus `miniapp/src/styles/`.
- Keep `CT_SHADOW_ACCOUNTS_ENABLED=true` (app boot gate) distinct from `CT_LOAD=1` (scale test gate).
- In `telegram/runtime.py`, register `reentry_router` between `access` and `common` so `common`'s `StateFilter(None)` catch-all never swallows `/reentry` while `/start`, `/menu`, `/cancel`, `/help` still preempt `flow`; in `application/service.py`, guard `_call_optional()` against `_MISSING`.

## Verification toolbox

```bash
uv run pytest -q -m "not testnet"                                    # offline backend suite
uv run ruff check --extend-select RUF100 . && uv run ruff format --check .
cd miniapp && pnpm lint && pnpm test && pnpm build                   # Mini App lint, tests, 0-.map build
CT_TESTNET=1 uv run pytest tests/testnet/ -v                         # signed Aster Testnet (wallet.txt)
CT_LOAD=1 uv run pytest tests/integration/test_shadow_scale.py       # shadow scale preflight
uv run python scripts/check_doc_links.py --strict && uv run python scripts/check_doc_budgets.py && uv run python scripts/check_doc_facts.py
```
