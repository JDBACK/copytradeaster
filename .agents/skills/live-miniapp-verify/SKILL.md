---
name: live-miniapp-verify
description: Pre-release live QA checklist for Stage2Process, HTTP/WS security probes, Chromium CDP, Chrome visual check, and silent Telegram verification.
disable-model-invocation: true
---

Pre-release live QA runbook for the local stack, Mini App SPA, and Telegram bot. See [scripts/AGENTS.md](../../../scripts/AGENTS.md) and [miniapp/AGENTS.md](../../../miniapp/AGENTS.md) for launcher flags and UI invariants.

## Steps

1. **Build and boot**:
   - Verify `cd miniapp && pnpm lint && pnpm test && pnpm build` succeeds with `0` `.map` files.
   - Launch `./scripts/dev-up.sh` (waits on public DoH before local resolver to prevent 1800s NXDOMAIN caching). If external `trycloudflare.com` returns `429`, boot the local process directly on `127.0.0.1:8080` and record the fallback in the report.
   - Wait for `SystemState.READY` and verify `uv run python scripts/verify_menu_button.py --expected-url <url>`.
2. **Live HTTP/WS security probes**:
   - Verify CSP/`no-store` headers, `?ticket=` rejected `400`, foreign `Origin` `403`, first-frame `{"type":"auth","ticket":...}` `hello`, replay rejected `4001`, unsigned `/miniapp/api/*` `401`, dotfile `404`, and foreign `Host` `400`.
3. **Browser and Telegram checks**:
   - Run all 8 read-only Chromium CDP modes via `node scripts/audit_miniapp_browser.mjs <mode> --init <local_stub.js>` (never commit `<local_stub.js>`; confirm `churn liveSockets=1` and `jitter` 0 warnings).
   - Inspect all 4 tabs in Chrome (`#070707` canvas, `#F2C98D` accents, zero console/page/429 errors, zero manual refresh buttons).
   - Send **at most one** silent `/menu` via Telegram MCP (never flood), verify `< 1s` inline-button reply and zero bot errors in `data/logs/copytradeaster.log`.
4. **Teardown (completion criterion)**:
   - Run `./scripts/dev-up.sh stop` twice to verify idempotent shutdown, confirm ports `:8080`/`:8085` are closed, delete temporary QA DBs/stubs/logs, and verify `git status` is clean.
