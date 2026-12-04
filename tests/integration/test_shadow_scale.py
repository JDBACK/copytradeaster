"""Non-certifying scale harness for the real coordinator/journal stack (requires CT_LOAD=1)."""

from __future__ import annotations

import os
import time
from decimal import Decimal as D

import pytest

from copytradeaster.aster.models import PositionDTO
from copytradeaster.aster.shadow import ShadowExchange
from copytradeaster.domain.models import RiskPolicy
from copytradeaster.storage.database import Database
from copytradeaster.storage.repositories import AccountRepo, SettingsRepo
from tests.integration.fake_aster import build_e2e_stack, order_trade, stop_new
from tests.support.factories import make_position

pytestmark = pytest.mark.skipif(
    os.environ.get("CT_LOAD") != "1", reason="explicit load run requires CT_LOAD=1"
)


class _MasterSnapshotClient:
    async def position_risk(self, _account_id: str, symbol: str | None = None) -> list[PositionDTO]:
        kw = {"entry_price": "65000", "mark_price": "65000", "leverage": 20}
        return [
            make_position(
                symbol or "BTCUSDT", "1", liquidation_price="61750", margin_type="cross", **kw
            )
        ]


def _fill(e: int, coid: str, qty: str, side: str = "BUY", **kw: str) -> dict:
    return order_trade(
        E=e, c=coid, S=side, x="TRADE", X="FILLED", l=qty, z=qty, ap="65000", L="65000", q=qty, **kw
    )


async def _assert_matched_protection(
    exchange: ShadowExchange, follower_ids: list[str], *, check_type: bool = False
) -> None:
    for aid in follower_ids:
        if check_type:
            audit = exchange.audit(aid)
            assert len(audit["positions"]) == 1 and len(audit["open_orders"]) == 1, aid
        pos = await exchange.position_risk(aid, "BTCUSDT")
        prot = await exchange.open_orders(aid, "BTCUSDT")
        assert len(pos) == len(prot) == 1
        assert (not check_type or prot[0].type == "STOP") and prot[0].orig_qty == abs(
            pos[0].position_amt
        )


@pytest.mark.parametrize(("follower_count", "cycle_count"), [(30, 100), (100, 20)])
async def test_shadow_protection_resize_profiles(
    db: Database, follower_count: int, cycle_count: int
) -> None:
    exchange = ShadowExchange(hedge=False, fill_price=D("65000"))
    follower_ids = [f"shadow-{index:03d}" for index in range(1, follower_count + 1)]
    await AccountRepo(db).upsert("main", "master", "main", "shadow://main")
    for aid in follower_ids:
        exchange.add_account(aid, D("1000"))
        await AccountRepo(db).upsert(
            aid, "follower", aid, f"shadow://{aid}", execution_mode="SHADOW"
        )
        await SettingsRepo(db).upsert_policy(RiskPolicy(D("0.01"), 20, D("0.01")), aid)

    projector, coordinator = build_e2e_stack(
        db,
        exchange,
        follower_ids,
        execution_mode="SHADOW",
        with_on_confirmed=True,
        master_client=_MasterSnapshotClient(),
    )
    try:
        started = time.monotonic()
        for cycle in range(1, cycle_count + 1):
            base = cycle * 10_000
            await projector.apply_raw(_fill(base, f"master-open-{cycle}", "1"))
            await projector.apply_raw(
                stop_new(
                    E=base + 1,
                    c=f"master-stop-{cycle}",
                    sp="64500",
                    i=cycle * 2,
                    o="STOP",
                    ot="STOP",
                )
            )
            await _assert_matched_protection(exchange, follower_ids, check_type=True)
            await projector.apply_raw(_fill(base + 2, f"master-reduce-{cycle}", "0.5", "SELL"))
            await _assert_matched_protection(exchange, follower_ids)
            await projector.apply_raw(_fill(base + 3, f"master-grow-{cycle}", "0.5", "BUY"))
            await _assert_matched_protection(exchange, follower_ids)
            await projector.apply_raw(
                order_trade(
                    E=base + 4,
                    c=f"master-stop-{cycle}",
                    o="STOP",
                    ot="STOP",
                    x="CANCELED",
                    X="CANCELED",
                    sp="64500",
                    i=cycle * 2,
                )
            )
            await projector.apply_raw(_fill(base + 5, f"master-close-{cycle}", "1", "SELL", rp="0"))
            for aid in follower_ids:
                assert exchange.audit(aid) == {"positions": [], "open_orders": []}

        elapsed = time.monotonic() - started
        rows = await db.fetchall(
            "SELECT status, COUNT(*) AS n FROM execution_commands GROUP BY status"
        )
        counts = {str(row["status"]): int(row["n"]) for row in rows}
        assert counts.get("FAILED", 0) == 0 and counts.get("UNKNOWN", 0) == 0
        assert exchange.signed_requests == 0
        assert elapsed < 60, f"shadow load took {elapsed:.2f}s"
    finally:
        await coordinator.close_postfill_admission()
        await coordinator.drain_postfill_tasks(timeout_s=5.0)
