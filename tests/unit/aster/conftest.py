"""Shared fakes and helpers for aster adapter unit tests."""

from __future__ import annotations

from urllib.parse import parse_qsl, urlsplit

import httpx
import pytest
from eth_account import Account
from eth_account.messages import encode_typed_data

from copytradeaster.aster.management_api import ManagementClient
from copytradeaster.aster.rate_limits import RateLimits
from copytradeaster.aster.signing import EIP712_DOMAIN_BASE
from copytradeaster.domain.models import TradingIdentity
from tests.conftest import make_settings
from tests.support.factories import (
    TEST_BASE_URL,
    TEST_KEY,
    TEST_MAIN_KEY,
    TEST_SIGNER_ADDR,
    TEST_USER_ADDR,
    make_aster_client,
)

KEY, MAIN_KEY, USER, SIGNER = TEST_KEY, TEST_MAIN_KEY, TEST_USER_ADDR, TEST_SIGNER_ADDR
MAIN_ADDRESS = Account.from_key(MAIN_KEY).address
BASE = TEST_BASE_URL
_ORD_A = {"orderId": 1, "clientOrderId": "ct-x", "symbol": "BTCUSDT", "side": "BUY"}
_ORD_B = {"type": "MARKET", "status": "FILLED", "origQty": "0.002", "executedQty": "0.002"}
_ORD_C = {"avgPrice": "65000", "price": "0", "stopPrice": "0", "reduceOnly": False}
_ORD_D = {"closePosition": False, "positionSide": "BOTH", "workingType": "MARK_PRICE"}
ORDER_RESPONSE = {**_ORD_A, **_ORD_B, **_ORD_C, **_ORD_D, "timeInForce": "GTC", "updateTime": 123}


class FakeIdentities:
    def identity(self, aid: str) -> TradingIdentity:
        return TradingIdentity(account_id=aid, user=USER, signer=SIGNER, chain_id=714)


class FakeKeys:
    def __init__(self, main_key: str | None = None) -> None:
        self._main = main_key

    def private_key(self, _aid: str) -> str:
        return KEY

    def main_private_key(self, _aid: str) -> str | None:
        return self._main


class FakeNonces:
    def __init__(self) -> None:
        self.n = 10_000

    async def next_nonce(self, _signer: str) -> int:
        self.n += 1
        return self.n


def sent_pairs(call) -> list[tuple[str, str]]:
    return parse_qsl(urlsplit(str(call.request.url)).query, keep_blank_values=True)


def query_of(call) -> dict[str, str]:
    return dict(sent_pairs(call))


def recover_eip712(types: dict, data: dict, sig_hex: str, *, chain_id: int = 56) -> str:
    dom = {**EIP712_DOMAIN_BASE, "chainId": chain_id}
    typed = encode_typed_data(domain_data=dom, message_types=types, message_data=data)
    return Account.recover_message(typed, signature="0x" + sig_hex)


def make_client(limiter=None, dry_run: bool = False, *, base_url: str = BASE, nonces=None):
    return make_aster_client(limiter=limiter, dry_run=dry_run, base_url=base_url, nonces=nonces)


def make_mgmt_client(
    builder_address: str = "0x" + "bb" * 20, *, with_main: bool = True, base_url: str = BASE, **kw
) -> ManagementClient:
    settings = kw.get("cfg") or make_settings(
        encryption_key="ab" * 32, builder_address=builder_address
    )
    lim = kw.get("limiter") or RateLimits(10**9, 10**9, 10**9)
    return ManagementClient(
        http=kw.get("http") or httpx.AsyncClient(),
        base_url=base_url,
        limiter=lim,
        identities=kw.get("identities") or FakeIdentities(),
        keys=FakeKeys(main_key=MAIN_KEY if with_main else None),
        nonces=kw.get("nonces") or FakeNonces(),
        cfg=settings,
    )


@pytest.fixture
def limiter() -> RateLimits:
    return RateLimits(weight_per_min=10**9, orders_per_min=10**9, orders_per_10s=10**9)
