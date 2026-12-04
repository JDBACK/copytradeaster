"""S10 crash sequence parser and secret-safe Markdown/file report renderer."""

from __future__ import annotations

import os
import re
from decimal import Decimal as D
from pathlib import Path
from typing import Any

from _mainnet_e2e_guards import (
    HARD_MAX_LOSS_USDT,
    LIVE_CRASH_LOG_PATH,
    CrashReplayStep,
    enforce_qty_cap,
)

# ---------------------------------------------------------------------------
# Real-data loader for S10 (today's 17:42–18:08 MSK crash sequence)
# ---------------------------------------------------------------------------
_PLAN_RE = re.compile(
    r"^(2026-11-27 (?:17:4[2-9]|17:5\d|18:0[0-2]):\d{2}),\d+\s+INFO\s+"
    r"copytradeaster\.trading\.coordinator:.*plan:\s*(\[.*\])$"
)
_BRIDGE_CLOSE_RE = re.compile(
    r"^(2026-11-27 18:01:\d{2}),\d+\s+INFO\s+copytradeaster\.bridge\.source:\s*"
    r"bridge closed episode 5"
)

_FALLBACK_CRASH_STEPS: tuple[CrashReplayStep, ...] = (
    CrashReplayStep(
        1,
        "2026-11-27 17:42:38",
        "open",
        "MARKET_OPEN 0.202 + SL",
        D("0.002"),
        D("0.035"),
        D("2.80"),
    ),
    CrashReplayStep(
        2,
        "2026-11-27 17:43:44",
        "partial_close",
        "MARKET_CLOSE 0.101 (-50%)",
        D("0.001"),
        D("0.035"),
    ),
    CrashReplayStep(
        3,
        "2026-11-27 17:44:00",
        "scale_in",
        "MARKET_OPEN +0.210",
        D("0.002"),
        D("0.035"),
        D("2.00"),
    ),
    CrashReplayStep(
        4,
        "2026-11-27 17:47:51",
        "scale_in",
        "MARKET_OPEN +0.189",
        D("0.003"),
        D("0.035"),
        D("2.00"),
    ),
    CrashReplayStep(5, "2026-11-27 17:48:55", "sl_trail", "SL trail #1", D("0.003"), D("0.038")),
    CrashReplayStep(6, "2026-11-27 17:51:54", "sl_trail", "SL trail #2", D("0.003"), D("0.041")),
    CrashReplayStep(7, "2026-11-27 17:53:13", "sl_trail", "SL trail #3", D("0.003"), D("0.044")),
    CrashReplayStep(
        8,
        "2026-11-27 18:00:17",
        "add_margin",
        "ADJUST_MARGIN +100 -> +1.50",
        D("0.003"),
        D("0.044"),
        D("1.50"),
    ),
    CrashReplayStep(9, "2026-11-27 18:00:30", "sl_trail", "SL trail #4", D("0.003"), D("0.047")),
    CrashReplayStep(
        10,
        "2026-11-27 18:01:48",
        "close",
        "CANCEL_ORDER + MARKET_CLOSE 0.500",
        D("0"),
        None,
    ),
)


def load_crash_sequence_steps(
    log_path: Path = LIVE_CRASH_LOG_PATH,
) -> tuple[str, list[CrashReplayStep]]:
    """Parse today's real 17:42–18:02 MSK crash sequence from live bridge logs.

    Scales Rast's 0.20 -> 0.10 -> 0.31 -> 0.50 BTC episode safely onto
    ``0.001–0.003 BTC`` (strictly <= ``QTY_CAPS['BTCUSDT']``).
    """
    if not log_path.exists():
        return "embedded-fallback", list(_FALLBACK_CRASH_STEPS)

    parsed: list[CrashReplayStep] = []
    opened = False
    scale_count = 0
    trail_count = 0
    current_qty = D("0")
    current_sl_offset = D("0.035")

    for line in log_path.read_text(encoding="utf-8", errors="replace").splitlines():
        if "post-open isolated margin parity plan" in line:
            continue
        m = _PLAN_RE.match(line.strip())
        if not m:
            continue
        ts_msk, plan_str = m.group(1), m.group(2)
        if not opened and "'MARKET_OPEN'" in plan_str and "'PLACE_STOP'" in plan_str:
            opened = True
            current_qty = D("0.002")
            parsed.append(
                CrashReplayStep(
                    len(parsed) + 1,
                    ts_msk,
                    "open",
                    plan_str,
                    current_qty,
                    current_sl_offset,
                    D("2.80"),
                )
            )
        elif opened and "'MARKET_CLOSE'" in plan_str and "'CANCEL_ORDER'" not in plan_str:
            current_qty = D("0.001")
            parsed.append(
                CrashReplayStep(
                    len(parsed) + 1,
                    ts_msk,
                    "partial_close",
                    plan_str,
                    current_qty,
                    current_sl_offset,
                )
            )
        elif opened and "'MARKET_OPEN'" in plan_str and "'PLACE_STOP'" not in plan_str:
            scale_count += 1
            current_qty = min(D("0.003"), current_qty + D("0.001"))
            parsed.append(
                CrashReplayStep(
                    len(parsed) + 1,
                    ts_msk,
                    "scale_in",
                    plan_str,
                    current_qty,
                    current_sl_offset,
                    D("2.00"),
                )
            )
        elif opened and "'PLACE_STOP'" in plan_str and "'CANCEL_ORDER'" in plan_str:
            trail_count += 1
            current_sl_offset = (current_sl_offset + D("0.003")).quantize(D("0.001"))
            parsed.append(
                CrashReplayStep(
                    len(parsed) + 1,
                    ts_msk,
                    "sl_trail",
                    f"trail #{trail_count}: {plan_str}",
                    current_qty,
                    current_sl_offset,
                )
            )
        elif opened and "'ADJUST_MARGIN'" in plan_str:
            parsed.append(
                CrashReplayStep(
                    len(parsed) + 1,
                    ts_msk,
                    "add_margin",
                    plan_str,
                    current_qty,
                    current_sl_offset,
                    D("1.50"),
                )
            )
        elif opened and "'CANCEL_ORDER'" in plan_str and "'MARKET_CLOSE'" in plan_str:
            current_qty = D("0")
            parsed.append(
                CrashReplayStep(
                    len(parsed) + 1,
                    ts_msk,
                    "close",
                    plan_str,
                    D("0"),
                    None,
                )
            )
            break

    actions = [s.action for s in parsed]
    if (
        len(parsed) >= 9
        and actions[0] == "open"
        and "partial_close" in actions
        and actions.count("scale_in") >= 2
        and actions.count("sl_trail") >= 3
        and "add_margin" in actions
        and actions[-1] == "close"
    ):
        for step in parsed:
            if step.target_btc_qty > 0:
                enforce_qty_cap("BTCUSDT", step.target_btc_qty)
        return str(log_path), parsed
    return "embedded-fallback", list(_FALLBACK_CRASH_STEPS)


# ---------------------------------------------------------------------------
# Report rendering (Markdown + secret-scrubbed JSON)
# ---------------------------------------------------------------------------
def render_markdown_report(results: dict[str, Any]) -> str:
    """Render clean human-readable Mainnet E2E Markdown report."""
    summary = results.get("summary", {})
    scenarios = results.get("scenarios", {})
    flat_audit = results.get("flat_audit", {})

    lines = [
        "# AsterDex Mainnet Real-Money E2E Report (S0–S10)",
        "",
        f"- **Generated (UTC):** `{results.get('finished_at_utc', '')}`",
        f"- **Account:** `{results.get('user_address', '')}` "
        f"(signer `{results.get('signer_address', '')}`, agent `{results.get('agent_name', '')}`)",
        f"- **Verdict:** **{summary.get('verdict', 'UNKNOWN')}**",
        f"- **Start Equity:** `{summary.get('start_equity_usdt', '?')} USDT` | "
        f"**End Equity:** `{summary.get('end_equity_usdt', '?')} USDT` | "
        f"**Net Delta:** `{summary.get('net_delta_usdt', '?')} USDT`",
        f"- **Total Commissions (`/fapi/v3/userTrades`):** "
        f"`{summary.get('total_commission_usdt', '?')} USDT` | "
        f"**Max Drawdown:** `{summary.get('max_drawdown_usdt', '?')} USDT` "
        f"(hard cap `<= {HARD_MAX_LOSS_USDT} USDT`)",
        f"- **Circuit Breaker Tripped:** `{summary.get('circuit_breaker_tripped', False)}`",
        f"- **Final Flat Audit:** `is_flat={flat_audit.get('is_flat')}` "
        f"(`remaining_positions={len(flat_audit.get('remaining_positions', []))}`, "
        f"`remaining_orders={len(flat_audit.get('remaining_orders', []))}`, "
        f"`verification_rounds={flat_audit.get('verification_rounds', 0)}`)",
        "",
        "## Scenario Matrix (S0–S10)",
        "",
        "| Scenario | Status | Duration (ms) | Key Metrics / Evidence |",
        "| --- | --- | ---: | --- |",
    ]

    for key in [f"S{i}" for i in range(11)]:
        sc = scenarios.get(key)
        if not isinstance(sc, dict):
            lines.append(f"| {key} | NOT_RUN | - | - |")
            continue
        status = sc.get("status", "UNKNOWN")
        dur = sc.get("duration_ms", "-")
        note = str(sc.get("summary", "")).replace("|", "/")
        lines.append(f"| {key} | **{status}** | {dur} | {note} |")

    slip = summary.get("slippage_summary", {})
    lat = summary.get("latency_summary_ms", {})
    lines.extend(
        [
            "",
            "## Execution Quality (Mainnet Measured)",
            "",
            f"- **End-to-End Bridge -> Exchange Latency (ms):** "
            f"min=`{lat.get('min', '-')}`, median=`{lat.get('median', '-')}`, "
            f"max=`{lat.get('max', '-')}` (n=`{lat.get('count', 0)}`)",
            f"- **Small Fill Slippage (`~$60`, `0.001 BTC`):** "
            f"`{slip.get('small_btc_bps', [])}` bps",
            f"- **Tier-2 Fill Slippage (`~$480`, `0.008 BTC`):** "
            f"`{slip.get('tier2_btc_bps', [])}` bps",
            f"- **Post-Only (`GTX`) Maker Fee Proof:** "
            f"`{scenarios.get('S0', {}).get('gtx_open_commission', '?')}` USDT (open) / "
            f"`{scenarios.get('S0', {}).get('gtx_close_commission', '?')}` USDT (close)",
            "",
            "## Equity Circuit-Breaker Checkpoints",
            "",
            "| Stage | Equity (USDT) | Wallet (USDT) | Cumulative Loss (USDT) | Breached |",
            "| --- | ---: | ---: | ---: | --- |",
        ]
    )
    for cp in results.get("equity_checkpoints", []):
        lines.append(
            f"| {cp['stage']} | {cp['equity_usdt']} | {cp['wallet_balance_usdt']} | "
            f"{cp['loss_usdt']} | {cp['breached']} |"
        )

    if results.get("error"):
        lines.extend(["", "## Error", "", f"```\n{results['error']}\n```"])

    lines.append("")
    return "\n".join(lines)


def _write_secure_file(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    if os.name == "posix":
        os.chmod(path, 0o600)
