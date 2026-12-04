# Documentation map

Central index of the repository's living documentation. Historical plans, closed campaign journals, and archived reviews are removed from the working tree and preserved in git history.

## Living documents

| File | Purpose | When to read or update |
|---|---|---|
| [AGENTS.md](../AGENTS.md) | Root agent guardrails, context pointers, and verification toolbox | Always loaded; edit only when global rules or context pointers change |
| [PRODUCT.md](../PRODUCT.md) | Product model, Telegram/Mini App boundaries, UI principles | Before changing user flows or user-facing copy |
| [README.md](../README.md) | Project overview and developer quickstart | When install or startup commands change |
| [docs/ARCHITECTURE.md](ARCHITECTURE.md) | System architecture (`§§1-20`): modules, planner, journal, recovery, live mode | Before backend changes; keep path and `§§1-20` numbering (referenced by `src/` docstrings) |
| [docs/ASTER_API_RESEARCH_2026-08.md](ASTER_API_RESEARCH_2026-08.md) | Verified Aster Futures V3 API wire contracts, error codes, and fee accounting | When changing `src/copytradeaster/aster/`, EIP-712 signing, or fee math |
| [docs/EXTERNAL_FOLLOWER_CLOSE_POLICY.md](EXTERNAL_FOLLOWER_CLOSE_POLICY.md) | External follower close policy and durable latch (`#60` to `#62`) | Before editing `external_close.py`, `coordinator.py`, or `reconciler.py` |
| [docs/ENGINE_TEST_STATUS_2026-08.md](ENGINE_TEST_STATUS_2026-08.md) | Single home for current test counters, live E2E status, and bug registry (`#1` to `#27`) | Update after major runs; keep test counters exclusively here |
| [docs/SIMPLIFICATION_ALMANAC.md](SIMPLIFICATION_ALMANAC.md) | Post-simplification architecture guide, module migration map, and downstream fork sync playbook | When refactoring, adding modules, or syncing downstream forks from `main` |
| [docs/reports/PRE_MAINNET_AUDIT_REFACTOR_E2E_2026-11.md](reports/PRE_MAINNET_AUDIT_REFACTOR_E2E_2026-11.md) | Pre-mainnet hardening campaign report (`SEC-01..18`, `B1..B8`, `S1..S6`, `phase3-fix1..5`, 34/34 `FLAT-ALL`, Bend `2.0.40` audit) | Historical reference for closed pre-mainnet hardening |
| [miniapp/AGENTS.md](../miniapp/AGENTS.md) | Mini App architecture, live WS client, resource cache, and Vitest contracts | Before editing `miniapp/` |
| [miniapp/README.md](../miniapp/README.md) | Local Mini App dev server and WalletConnect build setup | When changing Mini App dev commands or build env vars |
| [tests/AGENTS.md](../tests/AGENTS.md) | Backend suite contracts, fakes, `wallet.txt` format, and signed Testnet protocol | Before adding or running tests |
| [scripts/AGENTS.md](../scripts/AGENTS.md) | Operational scripts, safety gates, DNS/DoH, and agent renewal recipe | Before running or editing scripts under `scripts/` |

## Workspace skills

| Skill | Trigger | Purpose |
|---|---|---|
| [.agents/skills/testnet-verify/SKILL.md](../.agents/skills/testnet-verify/SKILL.md) | Model-invoked | Signed Aster Testnet E2E, `SOLUSDT` soak, 30-day agent renewal, and mandatory `FLAT-ALL` audit |
| [.agents/skills/live-miniapp-verify/SKILL.md](../.agents/skills/live-miniapp-verify/SKILL.md) | User-invoked (`/live-miniapp-verify`) | Pre-release live stack, HTTP/WS security probes, Chromium CDP, Chrome visual QA, and silent Telegram check |

## Mini App visual baselines (binary artifacts)

| Directory | Contents |
|---|---|
| `docs/reports/acceptance-p27/` | 12 manual Telegram WebView acceptance PNGs (all tabs, Settings, Pause/Resume) |
| `docs/reports/acceptance-s3/` | 20 production-bundle acceptance PNGs (390x844, trade history, alias/split/partial, nested screens) |
| `docs/reports/assets/stage3-mini-app/` | 18 files: 8 screen reference templates (`01` to `08`) with prompts plus 2 verification screenshots |

## Documentation maintenance rules

- **Single home per fact**: live test counters belong solely in [docs/ENGINE_TEST_STATUS_2026-08.md](ENGINE_TEST_STATUS_2026-08.md); the doc index belongs solely in this file.
- **English-only prose**: all standing docs and workspace skills are written in English (`P-LANG` enforced by `scripts/check_doc_facts.py`); quote literal Russian UI strings in backticks only when documenting user-facing copy.
- Run all three doc gates before committing doc changes:

```bash
uv run python scripts/check_doc_links.py --strict
uv run python scripts/check_doc_budgets.py
uv run python scripts/check_doc_facts.py
```
