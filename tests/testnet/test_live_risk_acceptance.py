"""Signed live acceptance gate for Stage 3 Part 2 Risk on Stop."""

from __future__ import annotations

import contextlib
import hashlib
import sqlite3
import time
from decimal import Decimal as D
from pathlib import Path

import pytest
from aiohttp.test_utils import TestClient

from copytradeaster.app import App
from copytradeaster.aster.trading_api import AsterClient
from copytradeaster.config import Settings
from copytradeaster.domain.models import RiskPolicy
from copytradeaster.risk.engine import entry_quantity
from tests.testnet.support.live_acceptance import SYMBOL, flatten, wait_qty
from tests.testnet.support.live_acceptance import live_app_stack as _live_app_stack
from tests.testnet.test_builder_engine_attribution_live import _open_master_with_stop

pytestmark = pytest.mark.testnet

TEST_USER_ID = 8264892202
FOLLOWER_ACCOUNT = "tg-8264892202"
RISK_A, RISK_B = D("0.01"), D("0.03")
_TABLES = (
    "copy_settings",
    "telegram_users",
    "accounts",
    "execution_commands",
    "notification_outbox",
)


def _fingerprint_db(path: Path) -> str:
    with contextlib.closing(sqlite3.connect(path)) as conn:
        digest = hashlib.sha256()
        for table in _TABLES:
            with contextlib.suppress(sqlite3.Error):
                rows = conn.execute(f"SELECT * FROM {table} ORDER BY rowid").fetchall()
                digest.update(repr(sorted(map(repr, rows))).encode())
        return digest.hexdigest()


def _settings_rows(path: Path) -> list[tuple]:
    with contextlib.closing(sqlite3.connect(path)) as conn:
        return [
            tuple(r)
            for r in conn.execute(
                "SELECT account_id, risk_percent FROM copy_settings ORDER BY account_id"
            ).fetchall()
        ]


async def _available_usdt(client: AsterClient, account_id: str) -> D:
    return next(
        (D(b.available_balance) for b in await client.balance(account_id) if b.asset == "USDT"),
        D(0),
    )


@pytest.fixture
async def live_app_stack(tmp_path):
    async with _live_app_stack(
        tmp_path,
        name="live-risk",
        follower=FOLLOWER_ACCOUNT,
        telegram_user_id=TEST_USER_ID,
        policy=None,
        require_existing_owner=True,
        with_notifier=True,
        composition="stage2",
        clear_journal=True,
        clear_basis=False,
    ) as stack:
        src = stack["base_settings"].db_path
        yield {
            **stack,
            "prod_fingerprint": _fingerprint_db(src),
            "prod_settings_row": _settings_rows(src),
        }


async def test_live_production_risk_acceptance_gate(live_app_stack):
    app: App = live_app_stack["app"]
    client: AsterClient = live_app_stack["client"]
    http_client: TestClient = live_app_stack["http_client"]
    hedge_master = live_app_stack["hedge_master"]
    headers = {"X-Dev-User-Id": str(TEST_USER_ID), "Content-Type": "application/json"}

    async def post_ok(path: str, body: dict) -> dict:
        resp = await http_client.post(path, headers=headers, json=body)
        assert resp.status == 200, await resp.text()
        return await resp.json()

    policy = await post_ok("/miniapp/api/risk", {})
    assert policy == {
        "risk_percent": policy["risk_percent"],
        "min": "0.005",
        "max": "0.05",
        "step": "0.005",
        "presets": ["0.01", "0.02", "0.03", "0.05"],
        "risk_base": "available_balance",
    }
    for forbidden in ("max_leverage", "max_entry_deviation_pct", "account_id", "enabled"):
        assert forbidden not in policy

    filters = app._filters_cache.get(SYMBOL)
    assert filters is not None, "exchange filters required for sizing math"
    fee_buffer = app.cfg.fee_buffer_pct

    async def run_leg(risk: D, tag: str) -> dict:
        saved = await post_ok("/miniapp/api/risk/percent", {"risk_percent": str(risk)})
        assert D(saved["risk_percent"]) == risk
        ts = int(time.time() * 1000)
        ref_mark, stop_price = await _open_master_with_stop(
            client, hedge_master, D("0.002"), f"live-risk-{tag}-o-{ts}", f"live-risk-{tag}-s-{ts}"
        )
        await app.projector.rebuild_full(client, "main")
        equity_before = await _available_usdt(client, FOLLOWER_ACCOUNT)
        await app.reconcile_follower(FOLLOWER_ACCOUNT, reason=f"test_live_risk_{tag}")
        actual = await wait_qty(
            client,
            FOLLOWER_ACCOUNT,
            lambda q: q > 0,
            timeout_s=60.0,
            interval_s=2.0,
            what=f"follower leg {tag}",
        )
        assert actual > 0, f"copy engine must open the follower leg {tag}"
        live = next(
            p for p in await client.position_risk(FOLLOWER_ACCOUNT, SYMBOL) if p.position_amt != 0
        )
        entry = abs(D(live.entry_price)) if D(live.entry_price) > 0 else ref_mark
        distance = abs(entry - stop_price)
        assert distance > 0
        equity = (
            equity_before if equity_before > 0 else await _available_usdt(client, FOLLOWER_ACCOUNT)
        )
        expected = entry_quantity(
            RiskPolicy(risk, 20, D("1")), equity, entry, stop_price, filters, fee_buffer
        )
        print(
            f"\nleg={tag} risk={risk} equity={equity} entry={entry} "
            f"stop={stop_price} actual={actual} expected={expected.qty}"
        )
        return {
            "risk": risk,
            "equity": equity,
            "distance": distance,
            "actual": actual,
            "expected": expected.qty,
        }

    leg_a = await run_leg(RISK_A, "a")
    assert leg_a["expected"] is not None and leg_a["actual"] == leg_a["expected"], leg_a
    await flatten(client, "main", hedge_master, "mid-m")
    await flatten(client, FOLLOWER_ACCOUNT, live_app_stack["hedge_follower"], "mid-f")

    leg_b = await run_leg(RISK_B, "b")
    assert leg_b["expected"] is not None and leg_b["actual"] == leg_b["expected"], leg_b

    for leg in (leg_a, leg_b):
        realized = leg["actual"] * leg["distance"] * (D(1) + fee_buffer) / leg["equity"]
        step_loss = filters.step_size * leg["distance"] * (D(1) + fee_buffer) / leg["equity"]
        assert abs(realized - leg["risk"]) <= step_loss + D("0.000000001"), (
            f"realized stop-loss {realized} must track configured {leg['risk']}"
        )
    ratio = leg_b["actual"] / leg_a["actual"]
    assert D("2.0") <= ratio <= D("4.0"), f"risk change must move size, ratio={ratio}"

    forged = await http_client.post(
        "/miniapp/api/risk/percent",
        headers=headers,
        json={"risk_percent": "0.02", "max_leverage": 50},
    )
    assert forged.status == 400 and (await forged.json())["error"] == "invalid_input"
    forged2 = await http_client.post(
        "/miniapp/api/risk/percent",
        headers=headers,
        json={"risk_percent": "0.02", "max_entry_deviation_pct": "0.5"},
    )
    assert forged2.status == 400

    await flatten(client, "main", hedge_master, "final-m")
    await flatten(client, FOLLOWER_ACCOUNT, live_app_stack["hedge_follower"], "final-f")
    base_settings: Settings = live_app_stack["base_settings"]
    assert _fingerprint_db(base_settings.db_path) == live_app_stack["prod_fingerprint"]
    assert _settings_rows(base_settings.db_path) == live_app_stack["prod_settings_row"]
