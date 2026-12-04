from __future__ import annotations

import argparse
import asyncio
import json
import statistics
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

_SCRIPTS = Path(__file__).resolve().parent
if str(_SCRIPTS) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS))

from _common import backup_sqlite  # noqa: E402

from copytradeaster.aster.models import IncomeDTO, OrderDTO, PositionDTO, UserTradeDTO  # noqa: E402
from copytradeaster.history.capture import HistoryCapture  # noqa: E402
from copytradeaster.history.reader import Window, WindowRead  # noqa: E402
from copytradeaster.history.sync import HistorySynchronizer  # noqa: E402
from copytradeaster.storage.database import Database  # noqa: E402
from copytradeaster.storage.episodes import EpisodeRepository  # noqa: E402
from copytradeaster.storage.events import EventRepository  # noqa: E402
from copytradeaster.storage.history import HistoryRepository, HistoryScope  # noqa: E402

FILLS_PER_ACCOUNT, ASSUMED_FILLS_DAY, FORECAST_ACCOUNTS = 1000, 20, 100
FIRST_FILL_MS = 1788000000000
_FLAT_POS = dict(
    positionAmt="0",
    entryPrice="0",
    markPrice="65000",
    leverage=10,
    liquidationPrice="0",
    marginType="cross",
    positionSide="BOTH",
    unRealizedProfit="0",
    updateTime=FIRST_FILL_MS,
)
_FILL_BASE = dict(
    symbol="BTCUSDT",
    positionSide="BOTH",
    qty="0.002",
    price="65000.12345678",
    quoteQty="130.00024691356",
    commission="0.06500012345678",
    commissionAsset="USDT",
)
_ORD_BASE = dict(
    symbol="BTCUSDT",
    side="BUY",
    type="MARKET",
    status="FILLED",
    origQty="0.004",
    executedQty="0.004",
    avgPrice="65000.12345678",
    price="0",
    stopPrice="0",
    reduceOnly=False,
    closePosition=False,
    positionSide="BOTH",
    workingType="MARK_PRICE",
    timeInForce="GTC",
)


class _FlatSnapshots:
    async def position_risk(self, _aid, symbol):
        return [PositionDTO.model_validate({"symbol": symbol, **_FLAT_POS})]


class _CoveredReader:
    async def fills(self, _aid, _sym, window, request_budget=8):
        return WindowRead((), (window,), (), (), 1)

    async def income(self, _aid, window, request_budget=8):
        return WindowRead((), (window,), (), (), 1)


async def _seed(repo: HistoryRepository, db: Database, a: int) -> float:
    lbl = f"synthetic-{a:03d}"
    await db.execute_write(
        "INSERT INTO accounts(id,role,label,user_address) VALUES (?,'follower',?,?)",
        (lbl, lbl, lbl),
    )
    scope = HistoryScope(lbl, "testnet")
    fills = tuple(
        UserTradeDTO.model_validate(
            {
                **_FILL_BASE,
                "id": 9007199254740993 + n,
                "orderId": 9007199254700000 + n // 2,
                "side": "BUY" if n % 2 == 0 else "SELL",
                "realizedPnl": "0" if n % 2 == 0 else "0.12345678",
                "time": FIRST_FILL_MS + n,
            }
        )
        for n in range(FILLS_PER_ACCOUNT)
    )
    win = Window(fills[0].time, fills[-1].time)
    t0 = time.perf_counter()
    await repo.commit_fills(
        scope, "BTCUSDT", win, WindowRead(fills, (win,), (), (), 1), checked_at=win.end
    )
    lat = (time.perf_counter() - t0) * 1000
    flows = tuple(
        IncomeDTO(
            symbol="BTCUSDT",
            incomeType="COMMISSION",
            income="-0.06500012345678",
            asset="USDT",
            time=f.time,
            tranId=str(f.trade_id),
            tradeId=str(f.trade_id),
        )
        for f in fills
    )
    await repo.commit_income(scope, win, WindowRead(flows, (win,), (), (), 1), checked_at=win.end)
    for n in range(500):
        order = OrderDTO.model_validate(
            {
                **_ORD_BASE,
                "orderId": 9007199254700000 + n,
                "clientOrderId": f"ct-{a}-{n}",
                "updateTime": win.end,
            }
        )
        await repo.observe_order(
            scope, order, kind="MARKET_OPEN", command_key=f"cmd-{a}-{n}", observed_at=win.end
        )
    return lat


async def main() -> None:
    p = argparse.ArgumentParser(
        description="Offline history capacity probe on synthetic SQLite DB."
    )
    p.add_argument("--accounts", type=int, default=30)
    accounts = p.parse_args().accounts

    with tempfile.TemporaryDirectory(prefix="history-capacity-") as folder:
        path, bkp = Path(folder) / "history.sqlite3", Path(folder) / "backup.sqlite3"
        db = Database(path)
        await db.connect()
        await db.migrate()
        repo = HistoryRepository(db)
        try:
            lats = [await _seed(repo, db, a) for a in range(accounts)]
            pub_ms, reads, eps_n = [], [0], 0
            ep_repo, ev_repo = EpisodeRepository(db), EventRepository(db)
            last = FIRST_FILL_MS + FILLS_PER_ACCOUNT - 1
            for a in range(accounts):
                scope = HistoryScope(f"synthetic-{a:03d}", "testnet")
                cap = HistoryCapture(
                    repo,
                    ep_repo,
                    events=ev_repo,
                    clock_margin_ms=1,
                    on_request=lambda: reads.__setitem__(0, reads[0] + 1),
                )
                reader: Any = _CoveredReader()
                sync = HistorySynchronizer(reader, repo)
                it = iter((last, last, last + 1, last + 1))
                t0 = time.perf_counter()
                stored, _ = await cap.capture_and_publish(
                    scope,
                    "BTCUSDT",
                    Window(FIRST_FILL_MS, last),
                    snapshots=_FlatSnapshots(),
                    synchronizer=sync,
                    clock_ms=lambda i=it: next(i, last),
                    notify_eligible=True,
                )
                pub_ms.append((time.perf_counter() - t0) * 1000)
                eps_n += len(stored)

            ev_n = (await db.fetchone("SELECT COUNT(*) AS n FROM user_activity_events"))["n"]
            al_n = (await db.fetchone("SELECT COUNT(*) AS n FROM follower_episode_allocations"))[
                "n"
            ]
            alloc = await db.fetchall("SELECT name,sum(pgsize) bytes FROM dbstat GROUP BY name")
            wal = Path(f"{path}-wal")
            wal_b = wal.stat().st_size if wal.exists() else 0
            await (await db.execute("PRAGMA wal_checkpoint(TRUNCATE)")).close()
            backup_sqlite(path, bkp)
            db_b, fills_n = path.stat().st_size, accounts * FILLS_PER_ACCOUNT
            bpf = db_b / fills_n
            daily = FORECAST_ACCOUNTS * ASSUMED_FILLS_DAY * bpf
            fc = {f"{d}d_gb": round(daily * d / 1e9, 3) for d in (30, 90, 365)}
            p95 = statistics.quantiles(pub_ms, n=20)[-1] if len(pub_ms) >= 20 else max(pub_ms)
            out = {
                "accounts": accounts,
                "fills": fills_n,
                "cashflows": fills_n,
                "observations": accounts * 500,
                "episodes_published": eps_n,
                "events_stored": ev_n,
                "allocations_indexed": al_n,
                "db_bytes": db_b,
                "wal_before_checkpoint_bytes": wal_b,
                "backup_bytes": bkp.stat().st_size,
                "fill_batch_1000_ms_p50": round(statistics.median(lats), 2),
                "fill_batch_1000_ms_max": round(max(lats), 2),
                "publish_per_account_ms_p50": round(statistics.median(pub_ms), 2),
                "publish_per_account_ms_p95": round(p95, 2),
                "snapshot_reads_total": reads[0],
                "allocation": {r["name"]: r["bytes"] for r in alloc},
                "assumptions": {
                    "fills_per_day_per_account": ASSUMED_FILLS_DAY,
                    "forecast_accounts": FORECAST_ACCOUNTS,
                    "events_per_fill_measured": round(ev_n / fills_n, 3),
                    "bytes_per_fill_measured": round(bpf, 1),
                },
                "forecast_gb": fc,
                "free_space_threshold_gb": round(max(fc["365d_gb"] * 0.5, 1.0), 2),
            }
            print(json.dumps(out, indent=2))
        finally:
            await db.close()


if __name__ == "__main__":
    asyncio.run(main())
