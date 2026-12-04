"""Contract tests for signed GET /fapi/v3/agent."""

import pytest
import respx

from copytradeaster.aster.models import AgentDTO
from copytradeaster.aster.trading_api import AsterError
from tests.unit.aster.conftest import SIGNER, make_client

BASE = "https://fapi.asterdex-testnet.com"
AGENT = {
    "agentAddress": SIGNER,
    "agentName": "copytradeaster",
    "expired": 1_900_000_000_000,
    "ipWhitelist": "203.0.113.7/32",
    "canRead": True,
    "canSpotTrade": False,
    "canPerpTrade": True,
    "canWithdraw": False,
}


@respx.mock
async def test_agent_returns_matching_typed_record():
    route = respx.get(f"{BASE}/fapi/v3/agent").respond(json={"data": [AGENT]})
    result = await make_client(base_url=BASE).agent("copyc1")
    assert route.called and isinstance(result, AgentDTO)
    assert (
        result.agent_address == SIGNER
        and result.can_perp_trade is True
        and result.can_withdraw is False
    )
    sent = dict(route.calls[0].request.url.params)
    assert sent["user"] and sent["signer"] == SIGNER and sent["nonce"] and sent["signature"]


@respx.mock
async def test_agent_does_not_return_a_different_signer():
    route = respx.get(f"{BASE}/fapi/v3/agent").respond(
        json=[{**AGENT, "agentAddress": "0x" + "11" * 20}]
    )
    with pytest.raises(AsterError) as exc_info:
        await make_client(base_url=BASE).agent("copyc1")
    assert (
        exc_info.value.code == -2015
        and "secret" not in str(exc_info.value).lower()
        and route.called
    )
