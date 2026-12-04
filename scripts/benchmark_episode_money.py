from __future__ import annotations

import argparse
import asyncio
import sys
import tempfile
import time
from collections import Counter
from pathlib import Path

_SCRIPTS = Path(__file__).resolve().parent
if str(_SCRIPTS) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS))

from _common import backup_sqlite, recent_closed_refs  # noqa: E402

from copytradeaster.history.accounting import load_episode_money  # noqa: E402
from copytradeaster.storage.database import Database  # noqa: E402
from copytradeaster.storage.episodes import EpisodeRepository  # noqa: E402
from copytradeaster.storage.history import HistoryRepository, HistoryScope  # noqa: E402


class CountingDatabase(Database):
    def __init__(self, path: Path) -> None:
        super().__init__(path)
        self.rows_by_sql: Counter[str] = Counter()
        self.calls_by_sql: Counter[str] = Counter()

    async def fetchall(self, sql: str, params: tuple = ()) -> list:
        rows = await super().fetchall(sql, params)
        key = " ".join(sql.split())[:96]
        self.rows_by_sql[key] += len(rows)
        self.calls_by_sql[key] += 1
        return rows


async def main() -> None:
    p = argparse.ArgumentParser(description="Measure durable episode money reads on a DB copy.")
    p.add_argument("--source", type=Path, default=Path("data/copytrade.sqlite3"))
    p.add_argument("--account", default="copyc1")
    p.add_argument("--limit", type=int, default=20)
    args = p.parse_args()
    source = args.source.resolve()

    with tempfile.TemporaryDirectory(prefix="money-probe-") as folder:
        copy_path = Path(folder) / "probe.sqlite3"
        t0 = time.perf_counter()
        backup_sqlite(source, copy_path)
        bkp_s = time.perf_counter() - t0
        db = CountingDatabase(copy_path)
        await db.connect()
        try:
            hist, eps = HistoryRepository(db), EpisodeRepository(db)
            scope = HistoryScope(args.account, "testnet")
            refs = await recent_closed_refs(db, args.account, args.limit)
            if not refs:
                print(f"no closed episodes for account={args.account!r} in {source}")
                return
            db.rows_by_sql.clear()
            db.calls_by_sql.clear()
            lats, net_ok = [], 0
            for ref in refs:
                mark = time.perf_counter()
                b = await load_episode_money(scope, (ref,), history_repo=hist, episodes_repo=eps)
                lats.append(time.perf_counter() - mark)
                net_ok += int((m := b.money.get(ref)) is not None and m.net is not None)
            tot = sum(lats)
            print(f"source={source}\naccount={args.account} episodes={len(refs)} net={net_ok}")
            print(f"backup={bkp_s:.2f}s db_bytes={copy_path.stat().st_size}")
            mean_ms, max_ms = tot / len(lats) * 1000, max(lats) * 1000
            print(f"money total={tot:.3f}s mean={mean_ms:.1f}ms max={max_ms:.1f}ms")
            print(
                f"sql_calls={sum(db.calls_by_sql.values())} sql_rows={sum(db.rows_by_sql.values())}"
            )
            for sql, rows in db.rows_by_sql.most_common():
                print(f"  rows={rows:<8} calls={db.calls_by_sql[sql]:<6} {sql}")
            db.rows_by_sql.clear()
            db.calls_by_sql.clear()
            mark = time.perf_counter()
            page = await load_episode_money(
                scope, tuple(refs), history_repo=hist, episodes_repo=eps
            )
            dt = time.perf_counter() - mark
            done = sum(1 for m in page.money.values() if m.net is not None)
            sc, sr = sum(db.calls_by_sql.values()), sum(db.rows_by_sql.values())
            print(f"page refs={len(refs)} total={dt:.3f}s net={done} calls={sc} rows={sr}")
            for sql, rows in db.rows_by_sql.most_common(6):
                print(f"  page rows={rows:<8} calls={db.calls_by_sql[sql]:<6} {sql}")
        finally:
            await db.close()


if __name__ == "__main__":
    asyncio.run(main())
