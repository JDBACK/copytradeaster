from __future__ import annotations

import argparse
import asyncio
import sys
import tempfile
import time
from pathlib import Path

_SCRIPTS = Path(__file__).resolve().parent
if str(_SCRIPTS) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS))

from _common import backup_sqlite, recent_closed_refs  # noqa: E402

from copytradeaster.history.accounting import load_episode_money  # noqa: E402
from copytradeaster.storage.database import Database  # noqa: E402
from copytradeaster.storage.episodes import EpisodeRepository  # noqa: E402
from copytradeaster.storage.history import HistoryRepository, HistoryScope  # noqa: E402


class WholeHistoryRepository(HistoryRepository):
    async def cashflows_for_symbols(self, scope, symbols, *, start_ms=None, end_ms=None):
        return await super().cashflows_for_symbols(scope, symbols)

    async def windows(self, scope, stream, symbol, *, start_ms=None, end_ms=None):
        return await super().windows(scope, stream, symbol)


async def main() -> None:
    p = argparse.ArgumentParser(description="Compare bounded vs unbounded episode money reads.")
    p.add_argument("--source", type=Path, default=Path("data/copytrade.sqlite3"))
    p.add_argument("--account", default="copyc1")
    p.add_argument("--limit", type=int, default=20)
    args = p.parse_args()
    source = args.source.resolve()

    with tempfile.TemporaryDirectory(prefix="money-bounds-") as folder:
        copy_path = Path(folder) / "probe.sqlite3"
        backup_sqlite(source, copy_path)
        db = Database(copy_path)
        await db.connect()
        try:
            bounded_r, legacy_r = HistoryRepository(db), WholeHistoryRepository(db)
            eps, scope = EpisodeRepository(db), HistoryScope(args.account, "testnet")
            refs = await recent_closed_refs(db, args.account, args.limit)
            if not refs:
                print(f"no closed episodes for account={args.account!r}")
                return
            mismatches, bs, ls, net_ok = [], 0.0, 0.0, 0
            for ref in refs:
                t0 = time.perf_counter()
                new = await load_episode_money(
                    scope, (ref,), history_repo=bounded_r, episodes_repo=eps
                )
                bs += time.perf_counter() - t0
                t0 = time.perf_counter()
                old = await load_episode_money(
                    scope, (ref,), history_repo=legacy_r, episodes_repo=eps
                )
                ls += time.perf_counter() - t0
                fresh = new.money.get(ref)
                if fresh is not None and fresh.net is not None:
                    net_ok += 1
                if new.money != old.money or new.proof != old.proof:
                    mismatches.append(ref)
                    print(
                        f"MISMATCH {ref}\n  bounded={fresh} proof={new.proof}\n"
                        f"  legacy={old.money.get(ref)} proof={old.proof}"
                    )
            print(f"source={source}")
            print(f"account={args.account} episodes={len(refs)} mismatches={len(mismatches)}")
            bm, lm = bs / len(refs) * 1000, ls / len(refs) * 1000
            print(
                f"bounded total={bs:.3f}s mean={bm:.1f}ms | legacy total={ls:.3f}s mean={lm:.1f}ms"
            )
            print(f"net_complete(bounded)={net_ok}")
        finally:
            await db.close()


if __name__ == "__main__":
    asyncio.run(main())
