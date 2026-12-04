from __future__ import annotations

from datetime import UTC, datetime

import pytest

from copytradeaster.application import models as m
from tests.unit.miniapp.conftest import MiniAppFake, post_json

AT = datetime(2026, 9, 6, 12, 0, tzinfo=UTC)


@pytest.fixture
def fake_app() -> MiniAppFake:
    app = MiniAppFake()
    fill = m.FillFacts("2", "2", "SELL", "3", "110", "20", AT, "2", "exit", "20", "BOTH")
    event = m.TradeEventItem("e1", "POSITION_CLOSED", "ref-1", AT, {"symbol": "BTCUSDT"})
    app.trade_events_page = m.TradeEventsPage((fill,), (event,), None, None, None, None, None)
    return app


async def test_split_cursors_pass_through_and_serialize(client, fake_app):
    st, body = await post_json(
        client,
        "trade/events",
        {
            "trade_ref": "ref-1",
            "fills_cursor": "ZmlsbHM",
            "events_cursor": "9",
            "fills_limit": 10,
            "events_limit": 5,
        },
    )
    assert st == 200
    assert fake_app.history_calls[0][3] == {
        "cursor": 0,
        "limit": None,
        "fills_cursor": "ZmlsbHM",
        "events_cursor": 9,
        "fills_limit": 10,
        "events_limit": 5,
    }
    assert body["fills"][0]["allocated_quantity"] == "2" and body["fills"][0]["role"] == "exit"
    assert body["fills_cursor"] is None and body["next_fills_cursor"] is None


async def test_legacy_cursor_still_pages_events(client, fake_app):
    fake_app.trade_events_page = m.TradeEventsPage((), (), "42", None, "42", None, "42")
    st, body = await post_json(client, "trade/events", {"trade_ref": "ref-1", "cursor": "42"})
    assert st == 200 and fake_app.history_calls[0][3]["cursor"] == 42
    assert fake_app.history_calls[0][3]["events_cursor"] is None
    assert body["next_cursor"] == "42" and body["events_cursor"] == "42"


@pytest.mark.parametrize(
    ("err", "payload", "expected"),
    [
        (
            m.HistoryPageChangedError("trade history changed"),
            {"trade_ref": "ref-1", "fills_cursor": "ZmlsbHM"},
            "history_page_changed",
        ),
        (m.TradeSplitError("trade split"), {"trade_ref": "old-split"}, "trade_split"),
        (m.TradeUnavailableError("trade unavailable"), {"trade_ref": "nope"}, "trade_unavailable"),
    ],
)
async def test_typed_history_errors_map_to_400(client, fake_app, err, payload, expected):
    fake_app.fail_with = err
    st, body = await post_json(client, "trade/events", payload)
    assert st == 400 and body["error"] == expected


@pytest.mark.parametrize(
    "payload",
    [
        {"trade_ref": "ref-1", "fills_cursor": ""},
        {"trade_ref": "ref-1", "fills_cursor": 7},
        {"trade_ref": "ref-1", "events_cursor": "7x"},
        {"trade_ref": "ref-1", "events_cursor": 2.5},
        {"trade_ref": "ref-1", "fills_limit": "10"},
        {"trade_ref": "ref-1", "events_limit": True},
    ],
)
async def test_invalid_split_params_rejected_before_application(client, fake_app, payload):
    assert (await post_json(client, "trade/events", payload))[0] == 400
    assert fake_app.history_calls == []
