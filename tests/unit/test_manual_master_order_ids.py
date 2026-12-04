"""Manual testnet helper: client order ids must never repeat (-4015)."""

from __future__ import annotations

import importlib.util
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import pytest

from copytradeaster.domain.models import PosSide

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "manual_master_order.py"


@pytest.fixture(scope="module")
def manual():
    spec = importlib.util.spec_from_file_location("manual_master_order", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


async def test_protective_ids_stay_unique_for_one_price_at_one_instant(manual):
    order_ids: list[str] = []

    async def place_order(_aid: str, request) -> None:
        order_ids.append(request.new_client_order_id)

    client = SimpleNamespace(place_order=place_order)
    pos = SimpleNamespace(position_amt=Decimal("1"), position_side=PosSide.BOTH)
    price, tick = Decimal("78000"), Decimal("0.1")
    await manual._place_protective(client, "BTCUSDT", pos, "STOP_MARKET", price, tick)
    await manual._place_protective(client, "BTCUSDT", pos, "STOP_MARKET", price, tick)
    assert len(order_ids) == 2 and order_ids[0] != order_ids[1]
    assert all(item.startswith("manual-STOP_MARKET-78000-") for item in order_ids)


def test_order_marker_is_not_the_old_second_counter(manual):
    markers = {manual._order_marker() for _ in range(50)}
    assert len(markers) == 50 and all(len(m) == 8 for m in markers)
