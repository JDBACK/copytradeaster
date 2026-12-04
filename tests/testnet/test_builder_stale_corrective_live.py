"""Corrective live gate: stale Builder fee must not block risk reduction."""

from __future__ import annotations

import time
from datetime import UTC, datetime
from decimal import Decimal as D

import pytest

from copytradeaster.domain.models import PosSide, Side
from tests.testnet.support.live_acceptance import SYMBOL, flatten, place
from tests.testnet.support.live_matrix import assert_flat
from tests.testnet.test_builder_engine_attribution_live import (
    MASTER_QTY,
    _builder_engine_env,
    _open_master_with_stop,
    _order,
)

pytestmark = pytest.mark.testnet

BUILDER_USER_TG = 777_000_003
STALE_FEE = "0.0002"


async def test_stale_builder_fee_falls_back_direct_live(tmp_path, monkeypatch):
    async with _builder_engine_env(
        tmp_path, monkeypatch, name="p27-stale", tg_id=BUILDER_USER_TG
    ) as env:
        app, cli, seen, builder_aid = env.app, env.cli, env.seen, env.builder_aid
        long_side = PosSide.LONG if env.hedge else PosSide.BOTH
        ts = int(time.time() * 1000)
        mkt = {"position_side": long_side, "new_order_resp_type": "RESULT"}

        await _open_master_with_stop(
            cli, env.hedge, MASTER_QTY, f"stale-m-{ts}", f"stale-s-{ts}", open_resp="RESULT"
        )
        await app.projector.rebuild_full(cli, "main")
        for aid in ("copyc1", builder_aid):
            await place(
                cli, aid, _order(Side.BUY, "MARKET", MASTER_QTY, f"stale-f-{aid}-{ts}", **mkt)
            )
        seed_open = [s for s in seen if s["type"] == "MARKET"]
        assert len(seed_open) == 2 and all(s["builder"] is None for s in seed_open), seed_open
        for aid in ("copyc1", builder_aid):
            qty = next(
                (
                    p.position_amt
                    for p in await cli.position_risk(aid, SYMBOL)
                    if p.symbol == SYMBOL and p.position_side == long_side
                ),
                D("0"),
            )
            assert qty == MASTER_QTY, (aid, qty)

        seen.clear()
        assert (
            await app.db.fetchone("SELECT * FROM accounts WHERE id=?", (builder_aid,)) is not None
        )
        await app.db.execute_write(
            "UPDATE accounts SET builder_max_fee_rate=?, builder_verified_at=? WHERE id=?",
            (STALE_FEE, datetime.now(UTC).isoformat(), builder_aid),
        )
        app.builder_attribution._max_fee_rate = STALE_FEE
        decision = await app.builder_attribution.resolve(builder_aid)
        assert decision.kind.value == "BUILDER_VALID"
        assert str(decision.attribution.fee_rate) == STALE_FEE

        seen.clear()
        await place(
            cli,
            "main",
            _order(
                Side.SELL, "MARKET", MASTER_QTY, f"stale-c-{ts}", reduce_only=not env.hedge, **mkt
            ),
        )
        await app.projector.rebuild_full(cli, "main")
        await app.reconcile_follower(builder_aid, reason="stale-close")
        b_close = [s for s in seen if s["aid"] == builder_aid and s["type"] == "MARKET"]
        assert len(b_close) >= 2, b_close
        assert b_close[0]["builder"] is not None and b_close[0]["fee"] == STALE_FEE
        assert b_close[1]["builder"] is None and b_close[1]["fee"] is None
        assert b_close[0]["coid"] != b_close[1]["coid"]
        assert all(p.position_amt == 0 for p in await cli.position_risk(builder_aid, SYMBOL))

        snap2 = await app.db.fetchone("SELECT * FROM accounts WHERE id=?", (builder_aid,))
        assert str(snap2["identity_source"]) == "builder" and snap2["builder_address"] is None
        assert (await app.builder_attribution.resolve(builder_aid)).kind.value == (
            "BUILDER_UNAVAILABLE"
        )
        degraded = await env.repo.get_flag("degraded")
        assert degraded is not None and "builder-rejected" in degraded and "-5026" in degraded
        rows = await app.db.fetchall(
            "SELECT payload FROM execution_commands WHERE account_id=?", (builder_aid,)
        )
        for r in rows:
            assert "builder" not in str(r["payload"]) and "feeRate" not in str(r["payload"])

        seen.clear()
        ts2 = int(time.time() * 1000)
        await place(cli, "main", _order(Side.BUY, "MARKET", MASTER_QTY, f"stale-m2-{ts2}", **mkt))
        await app.projector.rebuild_full(cli, "main")
        await app.reconcile_follower(builder_aid, reason="stale-block")
        assert [s for s in seen if s["aid"] == builder_aid] == []
        assert all(p.position_amt == 0 for p in await cli.position_risk(builder_aid, SYMBOL))
        for aid in ("main", "copyc1", builder_aid):
            await flatten(cli, aid, await cli.get_position_mode(aid), "pre-final")
        await assert_flat(cli, ("main", "copyc1", builder_aid), symbol=SYMBOL)
