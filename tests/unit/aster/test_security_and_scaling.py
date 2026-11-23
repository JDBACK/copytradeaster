"""Regression tests for SEC-01/03/12, B2, B7.4, and S4 in aster/."""

from __future__ import annotations

import asyncio
import logging
from decimal import Decimal as D

import httpx
import pytest
import respx

from copytradeaster.aster.management_api import ManagementClient, ManagementError
from copytradeaster.aster.network_profile import AsterNetworkProfile
from copytradeaster.aster.rate_limits import RateLimits, SlidingWindowLimiter
from copytradeaster.aster.trading_api import AsterClient, AsterError, PlaceOrderRequest
from copytradeaster.aster.user_stream import UserStream
from copytradeaster.config import Settings
from copytradeaster.domain.models import Side
from tests.unit.aster.conftest import MAIN_KEY, FakeIdentities, FakeKeys

BASE = "https://fapi.asterdex.com"
BUILDER = "0x1111111111111111111111111111111111111111"


class _RecordingNonces:
    def __init__(self) -> None:
        self.calls: list[str] = []
        self._n = 10_000

    async def next_nonce(self, signer: str) -> int:
        self.calls.append(signer)
        self._n += 1
        return self._n


class TestSec03AndSec12AndB2ManagementApi:
    def test_network_profile_aster_chain_property(self):
        assert AsterNetworkProfile.mainnet().aster_chain == "Mainnet"
        assert AsterNetworkProfile.testnet().aster_chain == "Testnet"

    @pytest.mark.parametrize("bad_rate", ["0", "-0.0001", "0.0011", "NaN", "not-a-number", ""])
    async def test_approve_builder_rejects_invalid_or_overcap_fee_rate(self, bad_rate: str):
        cfg = Settings(_env_file=None, encryption_key="11" * 32, builder_address=BUILDER)
        nonces = _RecordingNonces()
        async with httpx.AsyncClient() as http:
            client = ManagementClient(
                http=http,
                base_url=cfg.rest_base_url,
                cfg=cfg,
                limiter=RateLimits(1000, 1000, 1000),
                identities=FakeIdentities(),
                keys=FakeKeys(MAIN_KEY),
                nonces=nonces,
            )
            with pytest.raises(ValueError, match="max_fee_rate"):
                await client.approve_builder("copyc1", max_fee_rate=bad_rate)
        assert nonces.calls == []

    @respx.mock
    async def test_management_client_uses_mainnet_chain_camelcase_and_user_nonce(self):
        route = respx.post(f"{BASE}/fapi/v3/approveBuilder").respond(json={"msg": "success"})
        cfg = Settings(
            _env_file=None,
            encryption_key="11" * 32,
            rest_base_url=BASE,
            ws_user_base="wss://fstream.asterdex.com/ws",
            trading_chain_id=1666,
            allow_mainnet=True,
            builder_address=BUILDER,
        )
        nonces = _RecordingNonces()
        acquired_weights: list[int] = []
        limiter = RateLimits(1000, 1000, 1000)
        orig_acquire = limiter.acquire_request

        async def track_acquire(weight: int = 1) -> None:
            acquired_weights.append(weight)
            await orig_acquire(weight)

        limiter.acquire_request = track_acquire  # type: ignore[method-assign]
        identities = FakeIdentities()
        async with httpx.AsyncClient() as http:
            client = ManagementClient(
                http=http,
                base_url=cfg.rest_base_url,
                cfg=cfg,
                limiter=limiter,
                identities=identities,
                keys=FakeKeys(MAIN_KEY),
                nonces=nonces,
            )
            await client.approve_builder("copyc1", max_fee_rate="0.0001")
        assert route.called
        sent = dict(route.calls[0].request.url.params)
        assert sent["asterChain"] == "Mainnet"
        assert sent["maxFeeRate"] == "0.0001"
        assert sent["builder"] == BUILDER
        assert "MaxFeeRate" not in sent
        assert "AsterChain" not in sent
        assert nonces.calls == [identities.identity("copyc1").user]
        assert acquired_weights == [50]  # charged once, not double

    @respx.mock
    async def test_management_client_raises_on_transport_error(self):
        respx.post("https://fapi.asterdex-testnet.com/fapi/v3/approveBuilder").mock(
            side_effect=httpx.ConnectTimeout("timed out")
        )
        cfg = Settings(_env_file=None, encryption_key="11" * 32, builder_address=BUILDER)
        async with httpx.AsyncClient() as http:
            client = ManagementClient(
                http=http,
                base_url=cfg.rest_base_url,
                cfg=cfg,
                limiter=RateLimits(1000, 1000, 1000),
                identities=FakeIdentities(),
                keys=FakeKeys(MAIN_KEY),
                nonces=_RecordingNonces(),
            )
            with pytest.raises(ManagementError) as exc_info:
                await client.approve_builder("copyc1", max_fee_rate="0.0001")
        assert exc_info.value.code == -1006
        assert exc_info.value.outcome_unknown is True


class TestSec01AndB74TradingApiAndStream:
    async def test_dry_run_mutation_does_not_burn_nonce(self):
        nonces = _RecordingNonces()
        async with httpx.AsyncClient() as http:
            client = AsterClient(
                http=http,
                base_url="https://fapi.test",
                limiter=RateLimits(1000, 1000, 1000),
                identities=FakeIdentities(),
                keys=FakeKeys(),
                nonces=nonces,
                dry_run=True,
            )
            req = PlaceOrderRequest(
                symbol="BTCUSDT",
                side=Side.BUY,
                type="MARKET",
                quantity=D("0.01"),
                new_client_order_id="ct-dry",
            )
            order = await client.place_order("copyc1", req)
        assert order.status == "DRY_RUN"
        assert nonces.calls == []

    @respx.mock
    async def test_wrap_transport_error_strips_signed_query_and_signature(self, caplog):
        respx.post("https://fapi.test/fapi/v3/order").mock(
            side_effect=httpx.ReadTimeout(
                "https://fapi.test/fapi/v3/order?symbol=BTCUSDT&signature=" + "ab" * 65
            )
        )
        async with httpx.AsyncClient() as http:
            client = AsterClient(
                http=http,
                base_url="https://fapi.test",
                limiter=RateLimits(1000, 1000, 1000),
                identities=FakeIdentities(),
                keys=FakeKeys(),
                nonces=_RecordingNonces(),
            )
            req = PlaceOrderRequest(
                symbol="BTCUSDT",
                side=Side.BUY,
                type="MARKET",
                quantity=D("0.01"),
                new_client_order_id="ct-sec",
            )
            with caplog.at_level(logging.WARNING), pytest.raises(AsterError) as exc_info:
                await client.place_order("copyc1", req)
        assert ("ab" * 65) not in exc_info.value.msg
        assert ("ab" * 65) not in caplog.text

    async def test_user_stream_does_not_log_raw_listen_key_on_failure(self, caplog):
        secret_key = "SecretListenKeyValue9876543210ABC"

        class Client:
            async def start_listen_key(self, _account_id: str) -> str:
                return secret_key

            async def keepalive_listen_key(self, _account_id: str) -> None:
                return None

        stop = asyncio.Event()

        def stopping_factory(url: str):
            stop.set()
            raise ConnectionError(f"handshake failed for {url}")

        stream = UserStream(
            client=Client(),  # type: ignore[arg-type]
            account_id="main",
            ws_base="wss://stream.test/ws",
            keepalive_min=50,
            on_event=lambda _e: asyncio.sleep(0),
            on_reconnect=lambda: asyncio.sleep(0),
            ws_factory=stopping_factory,
            backoff_base_s=0.01,
            backoff_max_s=0.02,
        )
        with caplog.at_level(logging.WARNING):
            await stream.run(stop)
        assert secret_key not in caplog.text


class TestS4SlidingWindowLimiterFifo:
    async def test_heavy_waiter_is_not_starved_by_later_light_requests(self):
        limiter = SlidingWindowLimiter(limit=10, window_s=0.15)
        await limiter.acquire(8)
        order: list[str] = []

        async def heavy() -> None:
            await limiter.acquire(5)
            order.append("heavy")

        async def light() -> None:
            await asyncio.sleep(0.01)
            await limiter.acquire(1)
            order.append("light")

        await asyncio.gather(heavy(), light())
        assert order == ["heavy", "light"]

    async def test_weight_exceeding_limit_raises_value_error(self):
        limiter = SlidingWindowLimiter(limit=10, window_s=1.0)
        with pytest.raises(ValueError, match="exceeds"):
            await limiter.acquire(11)
