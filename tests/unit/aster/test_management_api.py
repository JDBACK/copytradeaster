from urllib.parse import parse_qsl, urlsplit

import httpx
import respx
from eth_account import Account
from eth_account.messages import encode_typed_data

from copytradeaster.aster.management_api import ManagementClient
from copytradeaster.aster.rate_limits import RateLimits
from copytradeaster.config import Settings
from tests.unit.aster.conftest import (
    MAIN_ADDRESS,
    MAIN_KEY,
    SIGNER,
    USER,
    FakeIdentities,
    FakeKeys,
    FakeNonces,
)


def query_of(call) -> dict:
    return dict(parse_qsl(urlsplit(str(call.request.url)).query, keep_blank_values=True))


BASE = "https://fapi.test"


def make_client(builder_address="0x" + "bb" * 20, with_main=True):
    cfg = Settings(encryption_key="ab" * 32, builder_address=builder_address)
    http = httpx.AsyncClient()
    return ManagementClient(
        http=http,
        base_url=BASE,
        limiter=RateLimits(10**9, 10**9, 10**9),
        identities=FakeIdentities(),
        keys=FakeKeys(main_key=MAIN_KEY if with_main else None),
        nonces=FakeNonces(),
        cfg=cfg,
    )


APPROVE_OK = {"code": 0, "msg": "success"}


class TestApproveAgent:
    @respx.mock
    async def test_typed_data_structure_and_recovery(self):
        route = respx.post(f"{BASE}/fapi/v3/approveAgent").respond(json=APPROVE_OK)
        client = make_client()
        body = await client.approve_agent(
            "copyc1", agent_name="copytradeaster", expired_ms=1893456000000
        )
        assert body == APPROVE_OK
        sent = query_of(route.calls[0])
        # camelCase query parameters on the wire (B2 fix)
        assert sent["agentName"] == "copytradeaster"
        assert sent["agentAddress"] == SIGNER
        assert sent["canPerpTrade"] == "true"
        assert sent["canSpotTrade"] == "false"
        assert sent["canWithdraw"] == "false"
        assert sent["expired"] == "1893456000000"
        assert sent["asterChain"] == "Testnet"
        assert sent["user"] == USER
        assert "nonce" in sent
        assert sent["signatureChainId"] == "56"
        # builder fields included when configured
        assert sent["builder"].lower() == "0x" + "bb" * 20
        assert sent["maxFeeRate"] == "0.0001"
        assert sent["builderName"] == "copytradeaster"
        # signature recovers main wallet over capitalized EIP-712 message
        msg = {
            k[0].upper() + k[1:]: (
                int(v)
                if k in ("expired", "nonce")
                else (v == "true" if k in ("canSpotTrade", "canPerpTrade", "canWithdraw") else v)
            )
            for k, v in sent.items()
            if k not in ("signature", "signatureChainId")
        }
        # exact field order as built by approve_agent:
        # business fields, builder triple, asterChain, user, nonce
        types = {
            "ApproveAgent": [
                {"name": "AgentName", "type": "string"},
                {"name": "AgentAddress", "type": "string"},
                {"name": "IpWhitelist", "type": "string"},
                {"name": "Expired", "type": "uint256"},
                {"name": "CanSpotTrade", "type": "bool"},
                {"name": "CanPerpTrade", "type": "bool"},
                {"name": "CanWithdraw", "type": "bool"},
                {"name": "Builder", "type": "string"},
                {"name": "MaxFeeRate", "type": "string"},
                {"name": "BuilderName", "type": "string"},
                {"name": "AsterChain", "type": "string"},
                {"name": "User", "type": "string"},
                {"name": "Nonce", "type": "uint256"},
            ]
        }
        typed = encode_typed_data(
            domain_data={
                "name": "AsterSignTransaction",
                "version": "1",
                "chainId": 56,
                "verifyingContract": "0x0000000000000000000000000000000000000000",
            },
            message_types=types,
            message_data=msg,
        )
        recovered = Account.recover_message(typed, signature="0x" + sent["signature"])
        assert recovered == MAIN_ADDRESS

    @respx.mock
    async def test_with_builder_false_omits_builder_fields(self):
        route = respx.post(f"{BASE}/fapi/v3/approveAgent").respond(json=APPROVE_OK)
        client = make_client()
        await client.approve_agent("copyc1", agent_name="a", expired_ms=1, with_builder=False)
        sent = query_of(route.calls[0])
        assert not any(k.lower().startswith("builder") or k.lower() == "maxfeerate" for k in sent)

    @respx.mock
    async def test_empty_builder_address_omits_builder_fields(self):
        route = respx.post(f"{BASE}/fapi/v3/approveAgent").respond(json=APPROVE_OK)
        client = make_client(builder_address="")
        await client.approve_agent("copyc1", agent_name="a", expired_ms=1)
        sent = query_of(route.calls[0])
        assert "builder" not in sent


class TestApproveBuilder:
    @respx.mock
    async def test_sends_official_eip712_field_order_builder_name_and_valid_signature(self):
        route = respx.post(f"{BASE}/fapi/v3/approveBuilder").respond(json=APPROVE_OK)
        client = make_client(builder_address="0x" + "bb" * 20)
        await client.approve_builder("copyc1", max_fee_rate="0.0005")
        pairs = parse_qsl(urlsplit(str(route.calls[0].request.url)).query, keep_blank_values=True)
        keys = [k for k, _ in pairs]
        assert keys == [
            "builder",
            "maxFeeRate",
            "builderName",
            "asterChain",
            "user",
            "nonce",
            "signature",
            "signatureChainId",
        ]
        sent = dict(pairs)
        assert sent["builder"].lower() == "0x" + "bb" * 20
        assert sent["maxFeeRate"] == "0.0005"
        assert sent["builderName"] == "copytradeaster"
        assert sent["asterChain"] == "Testnet"
        assert sent["signatureChainId"] == "56"
        assert sent["user"] == USER

        # Recover MAIN_ADDRESS against official ApproveBuilder EIP-712 field order.
        types = {
            "ApproveBuilder": [
                {"name": "Builder", "type": "string"},
                {"name": "MaxFeeRate", "type": "string"},
                {"name": "BuilderName", "type": "string"},
                {"name": "AsterChain", "type": "string"},
                {"name": "User", "type": "string"},
                {"name": "Nonce", "type": "uint256"},
            ]
        }
        msg = {
            "Builder": sent["builder"],
            "MaxFeeRate": sent["maxFeeRate"],
            "BuilderName": sent["builderName"],
            "AsterChain": sent["asterChain"],
            "User": sent["user"],
            "Nonce": int(sent["nonce"]),
        }
        typed = encode_typed_data(
            domain_data={
                "name": "AsterSignTransaction",
                "version": "1",
                "chainId": 56,
                "verifyingContract": "0x0000000000000000000000000000000000000000",
            },
            message_types=types,
            message_data=msg,
        )
        recovered = Account.recover_message(typed, signature="0x" + sent["signature"])
        assert recovered == MAIN_ADDRESS

    async def test_rejects_empty_builder_name_fail_closed(self):
        import pytest

        cfg = Settings(
            _env_file=None,
            encryption_key="ab" * 32,
            builder_address="0x" + "bb" * 20,
        ).model_copy(update={"builder_name": "   "})
        client = ManagementClient(
            http=httpx.AsyncClient(),
            base_url=BASE,
            limiter=RateLimits(10**9, 10**9, 10**9),
            identities=FakeIdentities(),
            keys=FakeKeys(main_key=MAIN_KEY),
            nonces=FakeNonces(),
            cfg=cfg,
        )
        with pytest.raises(ValueError, match="builder_name"):
            await client.approve_builder("copyc1", max_fee_rate="0.0001")

    async def test_requires_main_key(self):
        client = make_client(with_main=False)
        try:
            await client.approve_builder("copyc1")
        except Exception as exc:
            assert "no main private key" in str(exc).lower() or "main" in str(exc).lower()
        else:
            raise AssertionError("must fail without main key")


class TestSettingsValidation:
    def test_encryption_key_required(self, monkeypatch):
        monkeypatch.delenv("CT_ENCRYPTION_KEY", raising=False)
        import pytest
        from pydantic import ValidationError

        with pytest.raises(ValidationError):
            Settings(_env_file=None)  # no encryption_key -> validation error
