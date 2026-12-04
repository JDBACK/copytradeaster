"""P2.7 signed engine proof: Builder + direct routing via production copy core."""

from __future__ import annotations

import asyncio
import contextlib
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from decimal import Decimal as D
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from copytradeaster.app import App
from copytradeaster.application.adapters import SqliteOnboardingStore
from copytradeaster.aster.rate_limits import RateLimits
from copytradeaster.aster.trading_api import AsterClient, AsterError, PlaceOrderRequest
from copytradeaster.config import Settings
from copytradeaster.domain.models import PosSide, Side, TradingIdentity
from copytradeaster.onboarding.builder import BuilderOnboardingService
from copytradeaster.onboarding.errors import OnboardingError
from copytradeaster.onboarding.models import (
    BuilderOnboardingConfig,
    BuilderPrepareRequest,
    BuilderSubmitRequest,
)
from copytradeaster.storage.repositories import NonceStore, SettingsRepo, TelegramUserRepo
from tests.testnet.support.builder_live import (
    ensure_testnet_guard,
    load_wallet_section,
    signed_read_json,
)
from tests.testnet.support.live_acceptance import (
    DEFAULT_POLICY,
    SYMBOL,
    copy_sqlite,
    flatten,
    place,
)
from tests.testnet.support.live_matrix import PROD_DB, assert_flat
from tests.testnet.test_live_account_builder_acceptance import _sign_eip712

pytestmark = pytest.mark.testnet

MASTER_QTY = D("0.004")
BUILDER_USER_TG = 777_000_002
_PURGE_TABLES = ("credentials", "agent_validations", "copy_settings", "sync_basis")


def _order(side: Side, kind: str, qty: D | None, coid: str, **kw) -> PlaceOrderRequest:
    return PlaceOrderRequest(SYMBOL, side, kind, qty, new_client_order_id=coid[:36], **kw)


async def _open_master_with_stop(
    client: AsterClient,
    hedge_master: bool,
    qty: D,
    open_coid: str,
    stop_coid: str,
    *,
    open_resp: str = "ACK",
    stop_resp: str = "ACK",
) -> tuple[D, D]:
    pos_side = PosSide.LONG if hedge_master else PosSide.BOTH
    risks = await client.position_risk("main", SYMBOL)
    mark = risks[0].mark_price if risks and risks[0].mark_price > 0 else D("60000")
    stop_price = (mark * D("0.95")).quantize(D("0.1"))
    await place(
        client,
        "main",
        _order(
            Side.BUY,
            "MARKET",
            qty,
            open_coid,
            position_side=pos_side,
            new_order_resp_type=open_resp,
        ),
    )
    await place(
        client,
        "main",
        _order(
            Side.SELL,
            "STOP_MARKET",
            None,
            stop_coid,
            stop_price=stop_price,
            close_position=True,
            position_side=pos_side,
            new_order_resp_type=stop_resp,
        ),
    )
    return mark, stop_price


@asynccontextmanager
async def _builder_engine_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, name: str, tg_id: int
) -> AsyncIterator[SimpleNamespace]:
    if not PROD_DB.exists():
        pytest.skip("need data/copytrade.sqlite3")
    db_path = tmp_path / f"{name}.sqlite3"
    copy_sqlite(PROD_DB, db_path)
    settings = Settings(db_path=db_path)
    ensure_testnet_guard(settings.rest_base_url, 714, settings.registration_chain_id)

    builder_aid: str | None = None
    http = httpx.AsyncClient(timeout=httpx.Timeout(20.0))
    app = App(settings)
    await app.db.connect()
    try:
        await app.db.migrate()
        await app.credentials.load()
        for need in ("main", "copyc1", "copyc2"):
            if need not in app.credentials.account_ids():
                pytest.skip(f"need {need} in prod backup")

        await TelegramUserRepo(app.db).upsert(tg_id, tg_id)
        user_address, user_key = load_wallet_section("copyc2")
        builder_address, builder_key = load_wallet_section("builder")
        store = SqliteOnboardingStore(app.db, app.credentials)
        await app.db.execute_write(
            "UPDATE telegram_users SET account_id=NULL WHERE account_id=?", ("copyc2",)
        )
        for table in _PURGE_TABLES:
            await app.db.execute_write(f"DELETE FROM {table} WHERE account_id=?", ("copyc2",))
        await app.db.execute_write("DELETE FROM accounts WHERE id=?", ("copyc2",))

        limiter = RateLimits(
            settings.weight_limit_per_min,
            settings.orders_limit_per_min,
            settings.orders_limit_per_10s,
        )
        cfg = BuilderOnboardingConfig.from_profile(
            settings.network_profile,
            builder_address=builder_address,
            builder_name=settings.builder_name,
            max_fee_rate=settings.max_fee_rate,
            agent_expiry_days=settings.builder_agent_expiry_days,
            approval_ttl_s=settings.builder_approval_ttl_s,
            require_agent_ip_whitelist=False,
            expected_position_mode=settings.position_mode,
        )

        def factory(ids, keys):
            return AsterClient(
                http, settings.rest_base_url, limiter, ids, keys, NonceStore(app.db), dry_run=False
            )

        svc = BuilderOnboardingService(http, limiter, factory, store, config=cfg)
        try:
            prepared = await svc.prepare(BuilderPrepareRequest(tg_id, user_address))
        except OnboardingError as exc:
            pytest.skip(f"builder prepare unavailable: {exc.code.value}")
        sig = _sign_eip712(prepared.eip712, user_key)
        for _ in range(12):
            try:
                result = await svc.submit(BuilderSubmitRequest(tg_id, prepared.pending_id, sig))
                break
            except OnboardingError as exc:
                if exc.code.value in {"agent_not_confirmed", "signed_read_failed"}:
                    await asyncio.sleep(1.5)
                    continue
                if exc.code.value == "agent_submit_failed":
                    pytest.skip("builder address not registered in Aster")
                raise
        else:
            pytest.fail("builder onboarding not confirmed")
        assert result.paused is True

        await app.credentials.load()
        app.builder_attribution._builder_address = settings.builder_address
        app.builder_attribution._max_fee_rate = settings.max_fee_rate
        builder_aid = result.account_id
        cli = app.master_client
        for aid in ("copyc1", builder_aid):
            await app.register_follower(aid)
        app._filters_cache.update((await cli.exchange_info(force=True)).tradable_filters())
        await app.leverage.refresh_catalog()
        for aid in ("copyc1", builder_aid):
            await app.leverage.prepare_account(aid, [SYMBOL])
        repo = SettingsRepo(app.db)
        await repo.set_flags(
            {"allow_new_entries": "true", "emergency_active": "false", "ready": "true"}
        )
        for aid in ("copyc1", builder_aid):
            await repo.upsert_policy(DEFAULT_POLICY, aid)
        hedge = await cli.get_position_mode("main")
        for aid in ("main", "copyc1", builder_aid):
            await flatten(cli, aid, await cli.get_position_mode(aid), "pre")

        seen: list[dict] = []
        orig_place = AsterClient.place_order

        async def _spy(self, account_id, req):
            if account_id in ("copyc1", builder_aid):
                seen.append(
                    {
                        "aid": account_id,
                        "type": req.type,
                        "builder": req.builder,
                        "fee": None if req.fee_rate is None else str(req.fee_rate),
                        "coid": req.new_client_order_id,
                    }
                )
            placed = await orig_place(self, account_id, req)
            if (
                account_id in ("copyc1", builder_aid)
                and seen
                and seen[-1].get("coid") == req.new_client_order_id
            ):
                seen[-1]["order_id"] = str(getattr(placed, "order_id", ""))
            return placed

        monkeypatch.setattr(AsterClient, "place_order", _spy)
        yield SimpleNamespace(
            app=app,
            cli=cli,
            http=http,
            settings=settings,
            repo=repo,
            limiter=limiter,
            builder_aid=builder_aid,
            builder_address=builder_address,
            builder_key=builder_key,
            approved_fee=settings.max_fee_rate,
            hedge=hedge,
            seen=seen,
        )
    finally:
        if builder_aid is not None:
            with contextlib.suppress(Exception):
                for aid in ("main", "copyc1", builder_aid):
                    await flatten(
                        app.master_client,
                        aid,
                        await app.master_client.get_position_mode(aid),
                        "post",
                    )
        await http.aclose()
        await app.http.aclose()
        await app.db.close()


async def test_builder_and_direct_routing_via_production_engine(tmp_path, monkeypatch):
    async with _builder_engine_env(
        tmp_path, monkeypatch, name="p27-engine", tg_id=BUILDER_USER_TG
    ) as env:
        app, cli, seen, builder_aid = env.app, env.cli, env.seen, env.builder_aid
        hedge, builder_address = env.hedge, env.builder_address
        window_start = ts = int(time.time() * 1000)
        long_side = PosSide.LONG if hedge else PosSide.BOTH
        mkt = {"position_side": long_side, "new_order_resp_type": "RESULT"}

        async def reconcile(*aids: str, reason: str) -> None:
            await app.projector.rebuild_full(cli, "main")
            for aid in aids:
                await app.reconcile_follower(aid, reason=reason)

        mark, _ = await _open_master_with_stop(
            cli, hedge, MASTER_QTY, f"p27-m-{ts}", f"p27-s-{ts}", open_resp="RESULT"
        )
        tp_px = (mark * D("1.05")).quantize(D("0.1"))
        for aid in (builder_aid, "copyc1"):
            await reconcile(aid, reason="p27")
        b_orders = [s for s in seen if s["aid"] == builder_aid]
        d_orders = [s for s in seen if s["aid"] == "copyc1"]
        assert any(s["type"] == "MARKET" for s in b_orders), seen
        assert any(s["type"] == "STOP_MARKET" for s in b_orders), seen
        for s in b_orders:
            assert s["builder"] is not None and s["builder"].lower() == builder_address.lower()
            assert D(str(s["fee"])) == D(str(env.approved_fee))
        assert all(s["builder"] is None and s["fee"] is None for s in d_orders)

        seen.clear()
        await place(
            cli,
            "main",
            _order(
                Side.SELL, "MARKET", MASTER_QTY / 2, f"p27-p-{ts}", reduce_only=not hedge, **mkt
            ),
        )
        await reconcile(builder_aid, reason="p27-part")
        assert any(
            s["type"] == "MARKET" and s["builder"] is not None
            for s in seen
            if s["aid"] == builder_aid
        )

        seen.clear()
        for o in await cli.open_orders("main", symbol=SYMBOL):
            with contextlib.suppress(Exception):
                await cli.cancel_order("main", SYMBOL, orig_client_order_id=o.client_order_id)
        await place(
            cli,
            "main",
            _order(
                Side.SELL,
                "TAKE_PROFIT_MARKET",
                None,
                f"p27-t-{ts}",
                stop_price=tp_px,
                close_position=True,
                position_side=long_side,
            ),
        )
        await reconcile(builder_aid, reason="p27-tp")
        tp_seen = [s for s in seen if s["aid"] == builder_aid and s["type"] == "TAKE_PROFIT_MARKET"]
        assert tp_seen and all(s["builder"] is not None for s in tp_seen), seen

        await place(
            cli,
            "main",
            _order(Side.SELL, "MARKET", MASTER_QTY, f"p27-c-{ts}", reduce_only=not hedge, **mkt),
        )
        for reason in ("p27-close", "p27-close-verify"):
            await reconcile("copyc1", builder_aid, reason=reason)
        await assert_flat(cli, ("copyc1", builder_aid), symbol=SYMBOL)
        rows = await app.db.fetchall(
            "SELECT payload FROM execution_commands WHERE account_id IN (?,?)",
            ("copyc1", builder_aid),
        )
        for r in rows:
            assert "builder" not in str(r["payload"]) and "feeRate" not in str(r["payload"])

        filt = app._filters_cache[SYMBOL]
        px_resp = await env.http.get(
            f"{env.settings.rest_base_url}/fapi/v1/premiumIndex", params={"symbol": SYMBOL}
        )
        live_mark = D(str(px_resp.json()["markPrice"]))
        assert live_mark > 0
        cap_price = ((live_mark * D("0.5")) // filt.tick_size) * filt.tick_size
        raw_qty = max(filt.min_qty, (filt.min_notional * D("2")) / cap_price)
        steps = raw_qty // filt.step_size
        cap_qty = (steps if steps * filt.step_size == raw_qty else steps + 1) * filt.step_size
        assert cap_price * cap_qty >= filt.min_notional
        b_side = PosSide.LONG if await cli.get_position_mode(builder_aid) else PosSide.BOTH
        approved = D(str(env.approved_fee))
        over_fee = approved + D("0.0001")
        assert over_fee <= D("0.001")
        cap_ts = int(time.time() * 1000)

        lim = {
            "price": cap_price,
            "position_side": b_side,
            "time_in_force": "GTC",
            "builder": builder_address,
        }
        ctl = await cli.place_order(
            builder_aid,
            _order(Side.BUY, "LIMIT", cap_qty, f"p27-capctl-{cap_ts}", fee_rate=approved, **lim),
        )
        try:
            assert ctl.status in {"NEW", "PARTIALLY_FILLED"}
        finally:
            with contextlib.suppress(Exception):
                await cli.cancel_order(
                    builder_aid, SYMBOL, orig_client_order_id=ctl.client_order_id
                )

        try:
            probe = await cli.place_order(
                builder_aid,
                _order(
                    Side.BUY, "LIMIT", cap_qty, f"p27-capprb-{cap_ts}", fee_rate=over_fee, **lim
                ),
            )
        except AsterError as exc:
            assert exc.code == -5026 and "maxFeeRate" in exc.msg, exc
        except Exception as exc:
            pytest.fail(f"above-cap probe failed with a non-fee error: {exc!r}")
        else:
            with contextlib.suppress(Exception):
                await cli.cancel_order(
                    builder_aid, SYMBOL, orig_client_order_id=probe.client_order_id
                )
            pytest.fail("above-approved feeRate was unexpectedly accepted")

        b_ident = TradingIdentity("builder", builder_address, builder_address, chain_id=714)
        challenged = {
            s.get("order_id") for s in seen if s["aid"] == builder_aid and s.get("order_id")
        }
        trades_body = await signed_read_json(
            env.http,
            env.settings.rest_base_url,
            "/fapi/v3/builder/userTrades",
            {
                "symbol": SYMBOL,
                "limit": "10",
                "startTime": str(window_start),
                "endTime": str(int(time.time() * 1000)),
            },
            b_ident,
            env.builder_key,
            NonceStore(app.db),
            env.limiter,
            weight=5,
            allowed_error_codes=frozenset({-2015, -2016}),
            optional_after_retries=True,
        )
        if trades_body is None:
            print(
                "WARNING: /builder/userTrades not queryable with bare builder identity (non-gating)"
            )
        else:
            rows_bt = (
                trades_body
                if isinstance(trades_body, list)
                else trades_body.get("rows", trades_body.get("data", []))
            )
            matched = [r for r in rows_bt if str(r.get("orderId", "")) in challenged]
            if matched:
                assert all("builderFee" in r for r in matched), matched
                print(
                    f"userTrades matched {len(matched)} acceptance orders with builderFee present"
                )
            else:
                print("WARNING: userTrades unmatched window (non-gating)")
