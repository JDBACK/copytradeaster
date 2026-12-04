"""Regression tests for SEC-01/03/12, B2, B7.4, and S4 in aster/."""

from __future__ import annotations

import asyncio
import logging
from decimal import Decimal as D

import httpx
import pytest
import respx

from copytradeaster.aster.management_api import ManagementError
from copytradeaster.aster.network_profile import AsterNetworkProfile
from copytradeaster.aster.rate_limits import RateLimits, SlidingWindowLimiter
from copytradeaster.aster.trading_api import AsterError, PlaceOrderRequest
from copytradeaster.aster.user_stream import UserStream
from copytradeaster.domain.models import Side
from tests.conftest import make_settings
from tests.unit.aster.conftest import FakeIdentities, make_client, make_mgmt_client

BASE = "https://fapi.asterdex.com"
BUILDER = "0x1111111111111111111111111111111111111111"


class _RecNonces:
    def __init__(self) -> None:
        self.calls, self._n = [], 10_000

    async def next_nonce(self, signer: str) -> int:
        self.calls.append(signer)
        self._n += 1
        return self._n


def _mkt(coid: str) -> PlaceOrderRequest:
    return PlaceOrderRequest("BTCUSDT", Side.BUY, "MARKET", D("0.01"), new_client_order_id=coid)


class TestSec03AndSec12AndB2ManagementApi:
    def test_network_profile_aster_chain_property(self):
        assert AsterNetworkProfile.mainnet().aster_chain == "Mainnet"
        assert AsterNetworkProfile.testnet().aster_chain == "Testnet"

    @pytest.mark.parametrize("bad_rate", ["0", "-0.0001", "0.0011", "NaN", "not-a-number", ""])
    async def test_approve_builder_rejects_invalid_or_overcap_fee_rate(self, bad_rate: str):
        cfg, nonces = make_settings(encryption_key="11" * 32, builder_address=BUILDER), _RecNonces()
        async with httpx.AsyncClient() as http:
            cli = make_mgmt_client(base_url=cfg.rest_base_url, cfg=cfg, nonces=nonces, http=http)
            with pytest.raises(ValueError, match="max_fee_rate"):
                await cli.approve_builder("copyc1", max_fee_rate=bad_rate)
        assert nonces.calls == []

    @respx.mock
    async def test_management_client_uses_mainnet_chain_camelcase_and_user_nonce(self, monkeypatch):
        route = respx.post(f"{BASE}/fapi/v3/approveBuilder").respond(json={"msg": "success"})
        cfg = make_settings(
            encryption_key="11" * 32,
            rest_base_url=BASE,
            ws_user_base="wss://fstream.asterdex.com/ws",
            trading_chain_id=1666,
            allow_mainnet=True,
            builder_address=BUILDER,
        )
        nonces, weights, lim = _RecNonces(), [], RateLimits(1000, 1000, 1000)
        orig = lim.acquire_request

        async def track(w: int = 1) -> None:
            weights.append(w)
            await orig(w)

        monkeypatch.setattr(lim, "acquire_request", track)
        ids = FakeIdentities()
        async with httpx.AsyncClient() as http:
            cli = make_mgmt_client(
                base_url=cfg.rest_base_url,
                cfg=cfg,
                limiter=lim,
                identities=ids,
                nonces=nonces,
                http=http,
            )
            await cli.approve_builder("copyc1", max_fee_rate="0.0001")
        sent = dict(route.calls[0].request.url.params)
        assert route.called and sent["asterChain"] == "Mainnet" and sent["maxFeeRate"] == "0.0001"
        assert sent["builder"] == BUILDER and "MaxFeeRate" not in sent and "AsterChain" not in sent
        assert nonces.calls == [ids.identity("copyc1").user] and weights == [50]

    @respx.mock
    async def test_management_client_raises_on_transport_error(self):
        respx.post("https://fapi.asterdex-testnet.com/fapi/v3/approveBuilder").mock(
            side_effect=httpx.ConnectTimeout("timed out")
        )
        cfg = make_settings(encryption_key="11" * 32, builder_address=BUILDER)
        async with httpx.AsyncClient() as http:
            cli = make_mgmt_client(
                base_url=cfg.rest_base_url, cfg=cfg, nonces=_RecNonces(), http=http
            )
            with pytest.raises(ManagementError) as exc:
                await cli.approve_builder("copyc1", max_fee_rate="0.0001")
        assert exc.value.code == -1006 and exc.value.outcome_unknown is True


class TestSec01AndB74TradingApiAndStream:
    async def test_dry_run_mutation_does_not_burn_nonce(self):
        nonces = _RecNonces()
        order = await make_client(nonces=nonces, dry_run=True).place_order("copyc1", _mkt("ct-dry"))
        assert order.status == "DRY_RUN" and nonces.calls == []

    @respx.mock
    async def test_wrap_transport_error_strips_signed_query_and_signature(self, caplog):
        sig = "ab" * 65
        respx.post("https://fapi.test/fapi/v3/order").mock(
            side_effect=httpx.ReadTimeout(
                f"https://fapi.test/fapi/v3/order?symbol=BTCUSDT&signature={sig}"
            )
        )
        cli = make_client(nonces=_RecNonces())
        with caplog.at_level(logging.WARNING), pytest.raises(AsterError) as exc:
            await cli.place_order("copyc1", _mkt("ct-sec"))
        assert sig not in exc.value.msg and sig not in caplog.text

    async def test_user_stream_does_not_log_raw_listen_key_on_failure(self, caplog):
        secret, stop = "SecretListenKeyValue9876543210ABC", asyncio.Event()

        class Client:
            async def start_listen_key(self, _aid: str) -> str:
                return secret

            async def keepalive_listen_key(self, _aid: str) -> None:
                return None

        def fail(url: str):
            stop.set()
            raise ConnectionError(f"handshake failed for {url}")

        st = UserStream(
            Client(),
            "main",
            "wss://stream.test/ws",
            50,
            lambda _e: asyncio.sleep(0),
            lambda: asyncio.sleep(0),
            ws_factory=fail,
            backoff_base_s=0.01,
            backoff_max_s=0.02,
        )
        with caplog.at_level(logging.WARNING):
            await st.run(stop)
        assert secret not in caplog.text


class TestS4SlidingWindowLimiterFifo:
    async def test_heavy_waiter_is_not_starved_by_later_light_requests(self):
        lim, order = SlidingWindowLimiter(limit=10, window_s=0.15), []
        await lim.acquire(8)

        async def heavy():
            await lim.acquire(5)
            order.append("heavy")

        async def light():
            await asyncio.sleep(0.01)
            await lim.acquire(1)
            order.append("light")

        await asyncio.gather(heavy(), light())
        assert order == ["heavy", "light"]

    async def test_weight_exceeding_limit_raises_value_error(self):
        with pytest.raises(ValueError, match="exceeds"):
            await SlidingWindowLimiter(limit=10, window_s=1.0).acquire(11)
