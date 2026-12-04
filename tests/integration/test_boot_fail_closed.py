"""App-level recovery gate: unresolved exchange outcomes block READY/writes."""

from __future__ import annotations

import json
import time
from pathlib import Path

import pytest
import respx

from copytradeaster.app import App
from copytradeaster.credentials.service import SqliteCredentials
from copytradeaster.storage.database import Database
from copytradeaster.storage.repositories import CommandRepo
from tests.conftest import make_settings

BASE = "https://fapi.asterdex-testnet.com"


@respx.mock
async def test_app_does_not_reconcile_or_publish_ready_with_unresolved_sending(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "boot.sqlite3"
    async with Database(db_path) as db:
        await db.migrate()
        creds = SqliteCredentials(db, bytes.fromhex("ab" * 32))
        await creds.import_identity("main", "0x" + "aa" * 20, "0x" + "11" * 32, "master", "main")
        await creds.import_identity(
            "copyc1", "0x" + "bb" * 20, "0x" + "22" * 32, "follower", "copyc1"
        )
        commands = CommandRepo(db)
        payload = json.dumps(
            {
                "symbol": "BTCUSDT",
                "side": "BUY",
                "type": "MARKET",
                "quantity": "0.001",
                "newOrderRespType": "RESULT",
            }
        )
        await commands.insert(
            "boot-unresolved-key", "copyc1", None, "MARKET_OPEN", payload, 1, "ct-unresolved-app"
        )
        await commands.set_status("boot-unresolved-key", "SENDING")

    respx.get(f"{BASE}/fapi/v3/time").respond(json={"serverTime": int(time.time() * 1000)})
    respx.get(f"{BASE}/fapi/v3/order").respond(
        status_code=503, json={"code": -1006, "msg": "transport unavailable"}
    )
    mutation = respx.post(f"{BASE}/fapi/v3/order").respond(json={})
    cfg = make_settings(
        tmp_path,
        name="boot",
        encryption_key="ab" * 32,
        rest_base_url=BASE,
        ws_user_base="wss://fstream.asterdex-testnet.com/ws",
    )
    app = App(cfg)
    try:
        with pytest.raises(RuntimeError, match="boot recovery required"):
            await app.start()
        assert len(mutation.calls) == 0
        assert await app.settings.get_flag("ready") == "false"
        assert (await app.settings.get_flag("degraded_reason")).startswith("boot-unresolved")
    finally:
        await app.stop()
