from __future__ import annotations

from decimal import Decimal

import pytest

from copytradeaster.application.models import ValidationError
from tests.unit.miniapp.conftest import post_json


async def test_risk_read_requires_auth(client):
    assert (await post_json(client, "risk", {}, user_id=None))[0] == 401
    assert (await post_json(client, "risk/percent", {"risk_percent": "0.02"}, user_id=None))[
        0
    ] == 401


async def test_risk_read_returns_backend_owned_contract(client):
    st, body = await post_json(client, "risk", {})
    assert st == 200 and body == {
        "risk_percent": "0.01",
        "min": "0.005",
        "max": "0.05",
        "step": "0.005",
        "presets": ["0.01", "0.02", "0.03", "0.05"],
        "risk_base": "available_balance",
    }
    for key in ("max_leverage", "max_entry_deviation_pct", "account_id", "enabled"):
        assert key not in body


async def test_risk_update_round_trip_returns_authoritative_dto(client, fake_app):
    st, body = await post_json(client, "risk/percent", {"risk_percent": "0.02"})
    assert st == 200 and body["risk_percent"] == "0.02" and body["min"] == "0.005"
    assert body["presets"] == ["0.01", "0.02", "0.03", "0.05"]
    assert len(fake_app.updated_risk) == 1 and fake_app.updated_risk[0].risk_percent == Decimal(
        "0.02"
    )
    for key in ("max_leverage", "max_entry_deviation_pct", "account_id"):
        assert key not in body


@pytest.mark.parametrize(
    "payload",
    [
        {},
        {"risk_percent": "0.02", "max_leverage": 10},
        {"risk_percent": "0.02", "max_entry_deviation_pct": "0.01"},
        {"risk_percent": "0.02", "account_id": "tg-777"},
        {"risk_percent": "0.02", "extra": 1},
        {"max_leverage": 10},
        {"risk_percent": True},
        {"risk_percent": False},
        {"risk_percent": None},
        {"risk_percent": 0.02},
        {"risk_percent": 2},
        {"risk_percent": ["0.02"]},
        {"risk_percent": {"v": "0.02"}},
        {"risk_percent": ""},
        {"risk_percent": "   "},
        {"risk_percent": "abc"},
        {"risk_percent": "NaN"},
        {"risk_percent": "Infinity"},
        {"risk_percent": "-Infinity"},
        [1, 2],
    ],
)
async def test_risk_update_rejects_forged_malformed_and_non_object_bodies(
    client, fake_app, payload
):
    st, body = await post_json(client, "risk/percent", payload)
    assert st == 400 and body["error"] == "invalid_input" and fake_app.updated_risk == []


async def test_risk_update_maps_application_validation_error_to_safe_400(client, fake_app):
    fake_app.fail_with = ValidationError("boom-secret-must-not-leak")
    st, body = await post_json(client, "risk/percent", {"risk_percent": "0.02"})
    assert st == 400 and body["error"] == "invalid_input"
    assert "boom-secret-must-not-leak" not in str(body)
