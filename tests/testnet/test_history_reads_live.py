"""Read-only history contract probe; never starts engine or places orders."""

from __future__ import annotations

import time
from decimal import Decimal

import httpx
import pytest

from copytradeaster.aster.rate_limits import RateLimits
from copytradeaster.aster.trading_api import AsterClient
from copytradeaster.domain.models import TradingIdentity
from copytradeaster.onboarding.providers import EphemeralIdentityProvider, EphemeralKeyProvider
from copytradeaster.storage.database import Database
from copytradeaster.storage.repositories import NonceStore
from tests.testnet.support.builder_live import load_api_wallet_section

pytestmark = pytest.mark.testnet


async def test_existing_follower_history_contract(tmp_path):
    user, signer, key = load_api_wallet_section("copyc1")
    identity = TradingIdentity("probe", user, signer, chain_id=714)
    async with (
        Database(tmp_path / "history-probe.sqlite3") as db,
        httpx.AsyncClient(timeout=20) as http,
    ):
        await db.migrate()
        client = AsterClient(
            http,
            "https://fapi.asterdex-testnet.com",
            RateLimits(1200, 1200, 1200),
            EphemeralIdentityProvider("probe", identity),
            EphemeralKeyProvider("probe", key),
            NonceStore(db),
        )
        info = await client.exchange_info(force=True)
        sym = next(row for row in info.symbols if row.symbol == "BTCUSDT")
        assert (sym.baseAsset, sym.quoteAsset, sym.marginAsset) == ("BTC", "USDT", "USDT")
        positions = await client.position_risk("probe", "BTCUSDT")
        assert positions
        print(
            {
                "position_update_time_present": all(p.update_time is not None for p in positions),
                "position_updates_nonzero": sum(bool(p.update_time) for p in positions),
            }
        )
        end = int(time.time() * 1000)
        fills = await client.user_trades(
            "probe", "BTCUSDT", start_time=end - 7 * 86400000, end_time=end
        )
        assert fills, "nonempty follower history required for evidence"
        start, end = fills[0].time, fills[0].time + 60000
        fills = await client.user_trades("probe", "BTCUSDT", start_time=start, end_time=end)
        income = await client.income_history("probe", start_time=start, end_time=end)
        assert fills
        assert len(fills) < 1000, "probe requires an unsaturated window"
        assert len(income) < 1000, "probe requires an unsaturated income window"
        assert all(start <= f.time <= end for f in fills)
        assert len({f.trade_id for f in fills}) == len(fills)
        tail = await client.user_trades("probe", "BTCUSDT", from_id=fills[-1].trade_id)
        assert any(f.trade_id == fills[-1].trade_id for f in tail)
        commissions = {
            r.trade_id: r.income
            for r in income
            if r.income_type == "COMMISSION" and r.symbol == "BTCUSDT"
        }
        matched = [f for f in fills if str(f.trade_id) in commissions]
        assert matched, "commission linkage must be observed"
        signs = set()
        for fill in matched:
            flow = commissions[str(fill.trade_id)]
            assert abs(fill.commission) == abs(flow)
            if fill.commission:
                signs.add("same" if fill.commission == flow else "opposite")
        assert len(signs) == 1
        print(
            {
                "fills": len(fills),
                "income": len(income),
                "matched": len(matched),
                "commission_sign_vs_income": sorted(signs),
                "income_types": sorted({r.income_type for r in income}),
                "commission_positive": sum(f.commission > Decimal(0) for f in fills),
            }
        )
