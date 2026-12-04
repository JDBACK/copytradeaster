"""Contract tests for signed GET /fapi/v3/builder (P2.6)."""

import pytest
import respx

from copytradeaster.aster.models import BuilderDTO
from copytradeaster.aster.trading_api import AsterError
from tests.unit.aster.conftest import MAIN_ADDRESS, SIGNER, make_client

BASE = "https://fapi.asterdex-testnet.com"
BUILDER = "0x2576e9E40A9280721CC15c57BA2F2E1C1c536EF8"


def _record(**changes: object) -> dict[str, object]:
    return {
        "userAddress": MAIN_ADDRESS,
        "builderAddress": BUILDER,
        "builderName": "copytradeaster",
        "maxFeeRate": "0.0001",
        **changes,
    }


def _client():
    return make_client(base_url=BASE)


@respx.mock
async def test_builder_returns_typed_records():
    route = respx.get(f"{BASE}/fapi/v3/builder").respond(json={"data": [_record()]})
    result = await _client().builder("copyc1")
    assert route.called and len(result) == 1 and isinstance(result[0], BuilderDTO)
    assert result[0].builder_address == BUILDER and result[0].max_fee_rate == "0.0001"
    sent = dict(route.calls[0].request.url.params)
    assert sent["signer"] == SIGNER and sent["nonce"] and sent["signature"]


@respx.mock
async def test_builder_accepts_bare_list_shape():
    respx.get(f"{BASE}/fapi/v3/builder").respond(json=[_record(), _record()])
    result = await _client().builder("copyc1")
    assert len(result) == 2 and all(isinstance(r, BuilderDTO) for r in result)


@respx.mock
async def test_builder_coerces_numeric_fee_rate_to_string():
    respx.get(f"{BASE}/fapi/v3/builder").respond(json={"data": [_record(maxFeeRate=0.0001)]})
    (record,) = await _client().builder("copyc1")
    assert record.max_fee_rate == "0.0001" and isinstance(record.max_fee_rate, str)


@respx.mock
async def test_builder_never_returns_raw_dicts():
    respx.get(f"{BASE}/fapi/v3/builder").respond(json={"data": [_record()]})
    (record,) = await _client().builder("copyc1")
    assert (
        not isinstance(record, dict)
        and record.model_dump(by_alias=True)["builderAddress"] == BUILDER
    )


@respx.mock
async def test_builder_unknown_shape_surfaces_as_empty_typed_record():
    respx.get(f"{BASE}/fapi/v3/builder").respond(json={"nope": True})
    (record,) = await _client().builder("copyc1")
    assert isinstance(record, BuilderDTO)
    assert (record.user_address, record.builder_address, record.max_fee_rate) == (None, None, None)


@respx.mock
async def test_builder_error_message_carries_no_secret():
    respx.get(f"{BASE}/fapi/v3/builder").respond(
        400, json={"code": -2015, "msg": "Invalid API-key, IP, or permissions for action."}
    )
    with pytest.raises(AsterError) as exc_info:
        await _client().builder("no-such-account")
    msg = str(exc_info.value).lower()
    assert "secret" not in msg and "private" not in msg


@respx.mock
@pytest.mark.parametrize(
    "respond_kwargs",
    [
        {"json": {"data": [_record(), {"userAddress": 123}]}},
        {"json": {"data": ["0xdead"]}},
        {"text": "42"},
    ],
    ids=["wrong-typed-record", "non-dict-record", "scalar-body"],
)
async def test_builder_malformed_body_fails_closed(respond_kwargs):
    respx.get(f"{BASE}/fapi/v3/builder").respond(**respond_kwargs)
    with pytest.raises(AsterError) as exc_info:
        await _client().builder("copyc1")
    assert exc_info.value.code == -1000
