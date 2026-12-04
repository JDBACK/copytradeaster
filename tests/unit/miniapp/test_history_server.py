from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal

import pytest

from copytradeaster.application import models as m
from tests.unit.miniapp.conftest import post_json

AT = datetime(2026, 9, 6, 12, 0, tzinfo=UTC)


async def test_history_routes_require_auth(client):
    for path in ("trades", "trade", "trade/events", "activity/feed"):
        assert (await post_json(client, path, {}, user_id=None))[0] == 401


async def test_trades_passes_filters_and_serializes_money(client, fake_app):
    st, body = await post_json(
        client, "trades", {"period": "30d", "limit": 20, "symbol": "BTCUSDT"}
    )
    assert st == 200
    assert fake_app.history_calls[0][2] == {
        "period": "30d",
        "cursor": None,
        "limit": 20,
        "symbol": "BTCUSDT",
    }
    (item,) = body["items"]
    assert item["executed_qty"] == "2" and item["realized_pnl_gross_usdt"] == "40"
    assert item["net_pnl_usdt"] is None and item["side"] == "LONG"
    assert item["opened_at"] == "2026-08-31T12:41:00+00:00"


@pytest.mark.parametrize(
    "payload", [{"period": "1y"}, {"cursor": 5}, {"limit": "20"}, {"symbol": ""}]
)
async def test_trades_rejects_invalid_bodies(client, fake_app, payload):
    st, body = await post_json(client, "trades", payload)
    assert st == 400 and body["error"] == "invalid_input" and fake_app.history_calls == []


async def test_trade_requires_ref_and_maps_unavailable(client, fake_app):
    assert (await post_json(client, "trade", {}))[0] == 400
    fake_app.fail_with = m.TradeUnavailableError("trade is unavailable")
    st, body = await post_json(client, "trade", {"trade_ref": "x"})
    assert st == 400 and body["error"] == "trade_unavailable"


async def test_trade_events_validates_cursor_and_limit(client, fake_app):
    assert (await post_json(client, "trade/events", {"trade_ref": "ref-1"}))[0] == 200
    assert fake_app.history_calls[0][3] == {
        "cursor": 0,
        "limit": None,
        "fills_cursor": None,
        "events_cursor": None,
        "fills_limit": None,
        "events_limit": None,
    }
    assert (await post_json(client, "trade/events", {"trade_ref": "ref-1", "cursor": "7"}))[
        0
    ] == 200
    assert fake_app.history_calls[-1][3]["cursor"] == 7
    st, _ = await post_json(
        client, "trade/events", {"trade_ref": "ref-1", "fills_cursor": "abc", "events_cursor": "9"}
    )
    assert st == 200
    assert (
        fake_app.history_calls[-1][3]["fills_cursor"],
        fake_app.history_calls[-1][3]["events_cursor"],
    ) == ("abc", 9)
    assert (await post_json(client, "trade/events", {"trade_ref": "ref-1", "cursor": "7x"}))[
        0
    ] == 400
    assert (await post_json(client, "trade/events", {}))[0] == 400


async def test_activity_feed_validates_filter_and_cursor(client, fake_app):
    assert (await post_json(client, "activity/feed", {"filter": "trade"}))[0] == 200
    assert fake_app.history_calls[0][2] == {"filter": "trade", "cursor": 0, "limit": None}
    assert (await post_json(client, "activity/feed", {"filter": "bogus"}))[0] == 400
    assert fake_app.history_calls[-1][2]["filter"] == "trade"


async def test_risk_preview_requires_auth_and_serializes_steps(client, fake_app):
    assert (await post_json(client, "risk/preview", {}, user_id=None))[0] == 401
    fake_app.risk_preview_dto = m.RiskPreviewDTO(
        available_usdt=Decimal("1240"),
        steps=(m.RiskPreviewStep(Decimal("0.02"), Decimal("24.80")),),
        snapshot_captured_at=AT,
        freshness=m.SnapshotFreshness.FRESH,
    )

    async def fake_begin(user_id, action):
        assert user_id == 777
        return m.Confirmation(
            token="tok",
            action=action,
            account_id="h1",
            expires_at=AT,
            resume_context=m.ResumeContextDTO(
                master_in_position=True,
                snapshot_freshness=m.SnapshotFreshness.FRESH,
                permission_ok=None,
            ),
        )

    fake_app.begin_confirmation = fake_begin
    st, body = await post_json(client, "risk/preview", {})
    assert st == 200 and fake_app.user_id_seen == 777
    assert body["available_usdt"] == "1240" and body["freshness"] == "fresh"
    assert body["steps"] == [{"risk_percent": "0.02", "budget_usdt": "24.80"}]

    st, begun = await post_json(client, "confirmation/begin", {"action": "resume"})
    assert st == 200 and begun["resume_context"] == {
        "master_in_position": True,
        "snapshot_freshness": "fresh",
        "permission_ok": None,
    }
