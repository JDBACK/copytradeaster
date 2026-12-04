# Repository guidelines

## Working agreement

- Complete requested work through implementation and relevant verification. Make routine, reversible decisions within scope; ask only when missing input changes the outcome or exceeds authorization.
- Read this file and the nested `AGENTS.md` for your target directory, then load only the reference docs whose pointer below fires.
- Preserve existing user changes in the working tree. Keep edits scoped to the request and maintain all trading safety and security gates.
- Record non-obvious, debug-expensive learnings (hidden module links, API quirks, files that change together) in 1 to 3 lines in the nearest map in the same commit.
- Reply to the user in concise Russian, outcome first: what changed, exact verification with scope labels, and remaining limitations. Keep code, comments, commit messages, and English agent maps in English.

## System overview

`copytradeaster` is a single-process async copy-trading monolith for AsterDex Futures V3 (Python 3.12, aiogram 3.30, aiohttp, SQLite WAL, Vite 8 + React 19 Mini App). One master account replicates target position state to followers (v1 fail-closed cap `CT_MAX_FOLLOWERS=10`).

```text
Master WS -> MasterProjector (copy_trades) -> Coordinator (FollowerRegistry)
  -> LeverageManager + RiskEngine -> Planner (ExecutionPlan DAG) -> Executor (SQLite journal)
  -> AsterClient / ShadowExchange -> Reconciler (authoritative REST sweep every 15s)

Presentation (non-authoritative): FollowerSnapshotStore (revision + captured_at)
  -> MiniAppLiveHub -> first-frame auth /miniapp/api/live WS -> resource invalidation -> weak read
  on-demand follower private streams (active WS subscribers only); shared mark stream -> quotes only
```

## Core invariants

1. **State replication**: WebSocket events trigger fast updates, while REST snapshots and reconciliations hold authority. Steady state produces zero commands.
2. **Fail-closed safety**: new Stage-2/Mini App accounts start paused (`allow_new_entries=False`); resuming requires `SystemState.READY`, a fresh snapshot, and a 60s single-use confirmation token. Unknown leverage blocks `MARKET_OPEN` while allowing reductions and cancellations. Authoritative `non-zero` to `flat` without a covering engine close or own protective fill latches an episode-bound external-close block (migrations `60` to `62`); same-episode manual reopens close rather than adopt. Master `marginType` mirrors through `SET_MARGIN_TYPE` to `SET_LEVERAGE` to `MARKET_OPEN`; `ISOLATED` entries and growth require collateral of at least 2x fee-buffered Stop loss plus the liquidation guard. Journal transitions `PENDING` to `SENDING` to `SUBMITTED` to `CONFIRMED`/`UNKNOWN`/`FAILED` resolve `UNKNOWN` against exchange history before any retry; `-5026` is the sole authoritative Builder rejection (entry fails closed, reduction falls back to `DIRECT` once).
3. **Key isolation and security**: never log or store plaintext private keys or user signatures. Credentials and `builder_onboarding_attempts` (`PREPARED`, `APPROVAL_SENT`, `APPROVED`, `COMMITTED`) use `AESGCM-v2` with AAD (`CT_ENCRYPTION_KEY`); `data/` and DB files enforce `0700`/`0600`. Mini App onboarding uses one combined EIP-712 `ApproveAgent` (chain 56, `CT_MAX_FEE_RATE=0.0001`, hard Futures cap `0.001`); separate `approveBuilder` is legacy CLI only. Mainnet access stays fail-closed (`CT_ALLOW_MAINNET=false`).
4. **Concurrency and storage**: one Python process (`Stage2Process`) with SQLite WAL, `busy_timeout=30000`, `Database.write_lock`, and 65 migrations (`0..64` in `src/copytradeaster/storage/migrations.py`). Per-account `asyncio.Lock` serializes execution pipelines; `FollowerRegistry` uses copy-on-write snapshots.
5. **Presentation isolation**: `FollowerSnapshotStore`, on-demand private stream hints, and mark-price quotes invalidate Mini App DTOs only and never mutate trading targets, admission, or REST `captured_at`. No manual refresh button exists; pull-to-refresh is the sole manual path.

## Context pointers

Load only the reference matching your task branch:

| When your task touches | Read first |
|---|---|
| Product scope, Russian UI copy, user capabilities, or visual baselines | [PRODUCT.md](PRODUCT.md) |
| Core architecture, boot order, journal, concurrency, storage, or Mini App live protocol (`§§1-20`) | [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) |
| Aster Futures V3 HTTP/WS wire contracts, error codes, signing contexts, or fee accounting | [docs/ASTER_API_RESEARCH_2026-08.md](docs/ASTER_API_RESEARCH_2026-08.md) |
| External follower close latch, reopen handling, or migrations `60` to `62` | [docs/EXTERNAL_FOLLOWER_CLOSE_POLICY.md](docs/EXTERNAL_FOLLOWER_CLOSE_POLICY.md) |
| Current test counters, live Testnet E2E status, or closed bug registry (`#1` to `#27`) | [docs/ENGINE_TEST_STATUS_2026-08.md](docs/ENGINE_TEST_STATUS_2026-08.md) |
| Mini App 4-tab React SPA, 27 POST `/miniapp/api/*` client, live WS, or Vitest suites | [miniapp/AGENTS.md](miniapp/AGENTS.md) |
| Backend test structure, fakes, `wallet.txt` format, or signed Testnet protocol | [tests/AGENTS.md](tests/AGENTS.md) |
| Dev stack launch (`dev-up.sh`), visual preview, load/soak runners, or doc-gate scripts | [scripts/AGENTS.md](scripts/AGENTS.md) |
| Simplification conventions, module migration map, or downstream platform sync playbook | [docs/SIMPLIFICATION_ALMANAC.md](docs/SIMPLIFICATION_ALMANAC.md) |
| Complete living documentation index and visual screenshot directories | [docs/AGENTS.md](docs/AGENTS.md) |

## Code conventions

- **Python**: strict Python 3.12 via `uv` (`uv.lock` is authoritative; run tools through `uv run`). Use `Decimal` with `_DecimalStrict` for all money and prices (wire format `format(x, "f")`), `dataclass(slots=True)` for domain/storage rows, Pydantic V2 for settings/API DTOs, explicit `typing.Protocol` DI, and typed exceptions (`AsterError`, `OnboardingError`, `ApplicationError`). Lint and format with `ruff` (`line-length = 100`).
- **Frontend**: React 19, Vite 8, TypeScript, vanilla CSS tokens in `miniapp/src/index.css` plus `miniapp/src/styles/`, Oxlint (no ESLint), and Vitest.
- **Environment lookup**: inspect `.env.example` for all `CT_*` settings, `uv run copytradeaster --help` for the 13 CLI subcommands, and `miniapp/package.json` for frontend scripts. Keep `CT_SHADOW_ACCOUNTS_ENABLED=true` (app boot gate) distinct from `CT_LOAD=1` (scale test gate).

## Verification toolbox

Run checks proportionate to the change scope (docs-only edits run doc gates only; code changes run relevant suites, lint, and affected failure/recovery paths):

```bash
uv run pytest -q -m "not testnet"                          # offline backend suite (documentary coverage >= 87%)
uv run ruff check . && uv run ruff format --check .        # Python lint and format
cd miniapp && pnpm lint && pnpm test && pnpm build         # Mini App Oxlint, Vitest, and production build
CT_TESTNET=1 uv run pytest tests/testnet/ -v               # signed Aster Testnet suite (wallet.txt required)
CT_LOAD=1 uv run pytest tests/integration/test_shadow_scale.py  # 30x100 + 100x20 shadow scale preflight
uv run python scripts/check_doc_links.py --strict && uv run python scripts/check_doc_budgets.py && uv run python scripts/check_doc_facts.py
```

Update test counters only in [docs/ENGINE_TEST_STATUS_2026-08.md](docs/ENGINE_TEST_STATUS_2026-08.md), never duplicate them in other files.
