from urllib.parse import parse_qsl

from eth_account import Account

from copytradeaster.aster.signing import (
    TRADING_CHAIN_ID_MAINNET,
    TRADING_CHAIN_ID_TESTNET,
    build_query_string,
    next_nonce,
    prepare_signed_request,
    sign_registration,
    sign_trading,
)
from copytradeaster.domain.models import TradingIdentity
from tests.unit.aster.conftest import recover_eip712

KEY, MAIN_KEY = "0x" + "11" * 32, "0x" + "22" * 32
ADDRESS, MAIN_ADDRESS = Account.from_key(KEY).address, Account.from_key(MAIN_KEY).address
IDENTITY = TradingIdentity(
    account_id="copyc1", user="0xuser", signer=ADDRESS, chain_id=TRADING_CHAIN_ID_TESTNET
)


class TestBuildQueryString:
    def test_preserves_insertion_order(self):
        pairs = [("symbol", "BTCUSDT"), ("side", "SELL"), ("quantity", "0.002")]
        assert list(parse_qsl(build_query_string(pairs), keep_blank_values=True)) == pairs

    def test_encodes_specials(self):
        qs = build_query_string([("a b", "c&d=e")])
        assert dict(parse_qsl(qs)) == {"a b": "c&d=e"}
        assert "+" not in qs.split("=", 1)[1].replace("%26", "").replace("+", " ")

    def test_matches_urlencode_of_dict_order(self):
        d = {"symbol": "ETHUSDT", "type": "MARKET", "quantity": "1"}
        assert build_query_string(list(d.items())) == "symbol=ETHUSDT&type=MARKET&quantity=1"


class TestSignTrading:
    def test_deterministic(self):
        qs = "symbol=BTCUSDT&side=BUY&nonce=1"
        assert sign_trading(qs, KEY, 714) == sign_trading(qs, KEY, 714)

    def test_recovers_signer_address(self):
        qs = "symbol=BTCUSDT&side=BUY&nonce=2"
        sig = sign_trading(qs, KEY, TRADING_CHAIN_ID_TESTNET)
        assert not sig.startswith("0x")
        recovered = recover_eip712(
            {"Message": [{"name": "msg", "type": "string"}]},
            {"msg": qs},
            sig,
            chain_id=TRADING_CHAIN_ID_TESTNET,
        )
        assert recovered == ADDRESS

    def test_chain_id_changes_signature(self):
        qs = "symbol=BTCUSDT&side=BUY"
        assert sign_trading(qs, KEY, TRADING_CHAIN_ID_TESTNET) != sign_trading(
            qs, KEY, TRADING_CHAIN_ID_MAINNET
        )


class TestPrepareSignedRequest:
    def test_canonical_order_user_signer_nonce_last(self):
        qs, full = prepare_signed_request(
            {"symbol": "BTCUSDT", "side": "BUY"}, IDENTITY, KEY, nonce=42
        )
        assert [k for k, _ in parse_qsl(qs)] == ["symbol", "side", "user", "signer", "nonce"]
        assert full.startswith(qs + "&signature=") and len(full.split("&signature=")[1]) == 130

    def test_signature_covers_params(self):
        params = {"symbol": "BTCUSDT", "side": "BUY"}
        qs, _ = prepare_signed_request(params, IDENTITY, KEY, nonce=1)
        _, full = prepare_signed_request(params, IDENTITY, KEY, nonce=1)
        assert full.endswith(sign_trading(qs, KEY, IDENTITY.chain_id))


class TestNextNonce:
    def test_monotonic_in_memory(self):
        assert next_nonce() < next_nonce()


class TestSignRegistration:
    def test_structure_and_recovery(self):
        params = {
            "agentName": "copytradeaster",
            "agentAddress": ADDRESS,
            "expired": 1893456000000,
            "canPerpTrade": True,
            "canSpotTrade": False,
            "asterChain": "Testnet",
            "user": "0xuser",
            "nonce": 123,
        }
        out, qs = sign_registration(params, MAIN_KEY, primary_type="ApproveAgent")
        assert out["agentName"] == "copytradeaster" and "AgentName" not in out
        assert out["signatureChainId"] == "56" and "signature" in out
        sent = dict(parse_qsl(qs))
        assert (sent["canPerpTrade"], sent["nonce"], sent["expired"]) == (
            "true",
            "123",
            "1893456000000",
        )
        types = {
            "ApproveAgent": [
                {"name": n, "type": t}
                for n, t in (
                    ("AgentName", "string"),
                    ("AgentAddress", "string"),
                    ("Expired", "uint256"),
                    ("CanPerpTrade", "bool"),
                    ("CanSpotTrade", "bool"),
                    ("AsterChain", "string"),
                    ("User", "string"),
                    ("Nonce", "uint256"),
                )
            ]
        }
        msg = {k[0].upper() + k[1:]: v for k, v in params.items()}
        assert recover_eip712(types, msg, out["signature"]) == MAIN_ADDRESS

    def test_builder_fields_pass_through(self):
        params = {
            "builder": "0xbuilder",
            "maxFeeRate": "0.0001",
            "builderName": "x",
            "asterChain": "Testnet",
            "user": "0xu",
            "nonce": 5,
        }
        out, _ = sign_registration(params, MAIN_KEY, primary_type="ApproveBuilder")
        assert (out["builder"], out["maxFeeRate"], out["builderName"], out["signatureChainId"]) == (
            "0xbuilder",
            "0.0001",
            "x",
            "56",
        )
