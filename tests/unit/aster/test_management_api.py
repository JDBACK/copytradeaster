import pytest
import respx
from pydantic import ValidationError

from copytradeaster.config import Settings
from tests.conftest import make_settings
from tests.unit.aster.conftest import (
    BASE,
    MAIN_ADDRESS,
    SIGNER,
    USER,
    make_mgmt_client,
    query_of,
    recover_eip712,
    sent_pairs,
)

APPROVE_OK = {"code": 0, "msg": "success"}


def _typed(name: str, spec: str) -> dict[str, list[dict[str, str]]]:
    return {name: [{"name": f, "type": t} for p in spec.split() for f, t in [p.split(":")]]}


_AGENT_TYPES = _typed(
    "ApproveAgent",
    "AgentName:string AgentAddress:string IpWhitelist:string Expired:uint256 "
    "CanSpotTrade:bool CanPerpTrade:bool CanWithdraw:bool Builder:string "
    "MaxFeeRate:string BuilderName:string AsterChain:string User:string Nonce:uint256",
)
_BUILDER_TYPES = _typed(
    "ApproveBuilder",
    "Builder:string MaxFeeRate:string BuilderName:string "
    "AsterChain:string User:string Nonce:uint256",
)


class TestApproveAgent:
    @respx.mock
    async def test_typed_data_structure_and_recovery(self):
        route = respx.post(f"{BASE}/fapi/v3/approveAgent").respond(json=APPROVE_OK)
        body = await make_mgmt_client().approve_agent(
            "copyc1", agent_name="copytradeaster", expired_ms=1893456000000
        )
        assert body == APPROVE_OK
        sent = query_of(route.calls[0])
        assert sent["agentName"] == "copytradeaster" and sent["agentAddress"] == SIGNER
        assert sent["canPerpTrade"] == "true" and sent["canSpotTrade"] == "false"
        assert sent["canWithdraw"] == "false" and sent["expired"] == "1893456000000"
        assert sent["asterChain"] == "Testnet" and sent["user"] == USER and "nonce" in sent
        assert sent["signatureChainId"] == "56" and sent["builder"].lower() == "0x" + "bb" * 20
        assert sent["maxFeeRate"] == "0.0001" and sent["builderName"] == "copytradeaster"
        bools = ("canSpotTrade", "canPerpTrade", "canWithdraw")
        msg = {
            k[0].upper() + k[1:]: int(v)
            if k in ("expired", "nonce")
            else (v == "true" if k in bools else v)
            for k, v in sent.items()
            if k not in ("signature", "signatureChainId")
        }
        assert recover_eip712(_AGENT_TYPES, msg, sent["signature"]) == MAIN_ADDRESS

    @respx.mock
    async def test_with_builder_false_omits_builder_fields(self):
        route = respx.post(f"{BASE}/fapi/v3/approveAgent").respond(json=APPROVE_OK)
        await make_mgmt_client().approve_agent(
            "copyc1", agent_name="a", expired_ms=1, with_builder=False
        )
        sent = query_of(route.calls[0])
        assert not any(k.lower().startswith("builder") or k.lower() == "maxfeerate" for k in sent)

    @respx.mock
    async def test_empty_builder_address_omits_builder_fields(self):
        route = respx.post(f"{BASE}/fapi/v3/approveAgent").respond(json=APPROVE_OK)
        await make_mgmt_client(builder_address="").approve_agent(
            "copyc1", agent_name="a", expired_ms=1
        )
        assert "builder" not in query_of(route.calls[0])


class TestApproveBuilder:
    @respx.mock
    async def test_sends_official_eip712_field_order_builder_name_and_valid_signature(self):
        route = respx.post(f"{BASE}/fapi/v3/approveBuilder").respond(json=APPROVE_OK)
        await make_mgmt_client().approve_builder("copyc1", max_fee_rate="0.0005")
        pairs = sent_pairs(route.calls[0])
        expected = [
            "builder",
            "maxFeeRate",
            "builderName",
            "asterChain",
            "user",
            "nonce",
            "signature",
            "signatureChainId",
        ]
        assert [k for k, _ in pairs] == expected
        sent = dict(pairs)
        assert sent["builder"].lower() == "0x" + "bb" * 20 and sent["maxFeeRate"] == "0.0005"
        assert sent["builderName"] == "copytradeaster" and sent["asterChain"] == "Testnet"
        assert sent["signatureChainId"] == "56" and sent["user"] == USER
        msg = {
            "Builder": sent["builder"],
            "MaxFeeRate": sent["maxFeeRate"],
            "BuilderName": sent["builderName"],
            "AsterChain": sent["asterChain"],
            "User": sent["user"],
            "Nonce": int(sent["nonce"]),
        }
        assert recover_eip712(_BUILDER_TYPES, msg, sent["signature"]) == MAIN_ADDRESS

    async def test_rejects_empty_builder_name_fail_closed(self):
        cfg = make_settings(encryption_key="ab" * 32, builder_address="0x" + "bb" * 20).model_copy(
            update={"builder_name": "   "}
        )
        with pytest.raises(ValueError, match="builder_name"):
            await make_mgmt_client(cfg=cfg).approve_builder("copyc1", max_fee_rate="0.0001")

    async def test_requires_main_key(self):
        with pytest.raises(Exception, match="(?i)main"):
            await make_mgmt_client(with_main=False).approve_builder("copyc1")


class TestSettingsValidation:
    def test_encryption_key_required(self, monkeypatch):
        monkeypatch.delenv("CT_ENCRYPTION_KEY", raising=False)
        with pytest.raises(ValidationError):
            Settings(_env_file=None)
