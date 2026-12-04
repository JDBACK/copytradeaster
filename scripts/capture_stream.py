from __future__ import annotations

import asyncio
import json
import sys
import time
from pathlib import Path

_SCRIPTS = Path(__file__).resolve().parent
if str(_SCRIPTS) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS))

from _common import open_aster_client  # noqa: E402

from copytradeaster.aster.user_stream import UserStream  # noqa: E402
from copytradeaster.config import Settings  # noqa: E402


async def main() -> None:
    seconds = float(sys.argv[1]) if len(sys.argv) > 1 else 60.0
    out = (
        Path(sys.argv[2])
        if len(sys.argv) > 2
        else Path("tests/replay/fixtures/captured_stream.json")
    )
    cfg = Settings()
    events: list[dict] = []

    async def on_event(event) -> None:
        events.append({"received_at": event.received_at, "raw": event.raw})

    async with open_aster_client(cfg, timeout_s=10.0) as (_db, _creds, _http, client):
        stop = asyncio.Event()
        stream = UserStream(
            client=client,
            account_id="main",
            ws_base=cfg.ws_user_base,
            keepalive_min=cfg.listenkey_keepalive_min,
            on_event=on_event,
            on_reconnect=lambda: asyncio.sleep(0),
        )
        task = asyncio.create_task(stream.run(stop))
        print(f"capturing {seconds}s of master stream -> {out}")
        await asyncio.sleep(seconds)
        stop.set()
        await asyncio.wait_for(task, timeout=10)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(
        json.dumps({"captured_at": time.time(), "count": len(events), "events": events}, indent=2)
    )
    print(f"captured {len(events)} events")


if __name__ == "__main__":
    asyncio.run(main())
