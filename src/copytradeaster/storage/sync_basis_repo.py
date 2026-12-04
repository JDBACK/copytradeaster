"""Per-(account, symbol, leg) sync basis and episode external-close persistence."""

from __future__ import annotations

from decimal import Decimal
from functools import partial
from typing import Any

from aiosqlite import Row

from copytradeaster.storage import sql_helpers as _sh

_KEY_COLS = "account_id, symbol, pos_side"
_WK = "account_id=? AND symbol=? AND pos_side=?"
_SAME_EP = "sync_basis.episode_trade_id=excluded.episode_trade_id"


def _keep_ep(col: str, default: str) -> str:
    return f"{col}=CASE WHEN {_SAME_EP} THEN sync_basis.{col} ELSE {default} END"


class SyncBasisRepo(_sh.Repo):
    def _cache(self) -> Any:
        return getattr(self.db, "_sync_basis_cache", None)

    async def _write(
        self,
        key: tuple[str, str, str],
        sql: str,
        params: tuple[Any, ...],
        *,
        returning: bool = False,
        set_none: bool = False,
    ) -> Any:
        c, kw = self._cache(), {"_skip_cache_invalidation": True}
        if returning:
            cb = partial(c.set_after_commit, key) if c is not None else None
            return await self.db.execute_write_returning(sql, params, _on_commit=cb, **kw)
        args = (
            None
            if c is None
            else ((c.set_after_commit, key, None) if set_none else (c.invalidate_key, key))
        )
        rc, _ = await self._exec(sql, params, _on_commit=partial(*args) if args else None, **kw)
        return rc

    async def _upsert(
        self, key: tuple[str, str, str], cols: str, vals: str, upd: str, params: tuple[Any, ...]
    ) -> Any:
        sql = (
            f"INSERT INTO sync_basis({_KEY_COLS}, {cols}, updated_at) VALUES (?,?,?,{vals},?)"
            f" ON CONFLICT({_KEY_COLS}) DO UPDATE SET {upd}, updated_at=excluded.updated_at"
            " RETURNING *"
        )
        return await self._write(key, sql, (*key, *params, _sh.now_iso()), returning=True)

    async def _upd_ep(
        self, key: tuple[str, str, str], tid: int, set_sql: str, extra: tuple = (), where: str = ""
    ) -> int:
        sql = (
            f"UPDATE sync_basis SET {set_sql}, updated_at=?"
            f" WHERE {_WK} AND episode_trade_id=?{where}"
        )
        return int(await self._write(key, sql, (*extra, _sh.now_iso(), *key, tid)))

    async def all_for_account(self, account_id: str) -> dict[str, dict]:
        rows = await self._all("SELECT * FROM sync_basis WHERE account_id=?", (account_id,))
        return {
            f"{r['symbol']}:{r['pos_side']}": {
                "master_ref_abs": Decimal(str(r["master_ref_abs"])),
                "revision": int(r["revision"]),
                "issued_target": r["issued_target"],
            }
            for r in rows
        }

    async def get(self, account_id: str, symbol: str, pos_side: str) -> Row | None:
        key = (account_id, symbol, pos_side)
        sql = f"SELECT * FROM sync_basis WHERE {_WK}"
        return await _sh.cached_read(self._cache(), key, lambda: self._one(sql, key))

    async def upsert_ref(
        self, account_id: str, symbol: str, pos_side: str, ref_abs: Decimal
    ) -> None:
        key = (account_id, symbol, pos_side)
        upd = "master_ref_abs=excluded.master_ref_abs"
        await self._upsert(key, "master_ref_abs, revision", "?, 0", upd, (str(ref_abs),))

    async def bump_revision(self, account_id: str, symbol: str, pos_side: str, issued: str) -> int:
        key = (account_id, symbol, pos_side)
        cols = "master_ref_abs, revision, issued_target"
        upd = "revision=sync_basis.revision+1, issued_target=excluded.issued_target"
        row = await self._upsert(key, cols, "0, 1, ?", upd, (issued,))
        if row is None:
            raise RuntimeError("sync_basis bump_revision returned no row")
        return int(row["revision"])

    async def clear(self, account_id: str, symbol: str, pos_side: str) -> None:
        key = (account_id, symbol, pos_side)
        await self._write(key, f"DELETE FROM sync_basis WHERE {_WK}", key, set_none=True)

    async def mark_zero_target(
        self, account_id: str, symbol: str, pos_side: str, *, zero: bool = True
    ) -> None:
        key = (account_id, symbol, pos_side)
        cols = "master_ref_abs, revision, issued_target, zero_target"
        upd = "issued_target=NULL, zero_target=excluded.zero_target"
        await self._upsert(key, cols, "0, 0, NULL, ?", upd, (int(zero),))

    async def is_zero_target(self, account_id: str, symbol: str, pos_side: str) -> bool:
        row = await self.get(account_id, symbol, pos_side)
        return row is not None and bool(row["zero_target"])

    async def clear_zero_target(self, account_id: str, symbol: str, pos_side: str) -> None:
        key = (account_id, symbol, pos_side)
        sql = f"UPDATE sync_basis SET zero_target=0, updated_at=? WHERE {_WK}"
        await self._write(key, sql, (_sh.now_iso(), *key))

    async def episode_observation(
        self, account_id: str, symbol: str, pos_side: str, trade_id: int
    ) -> Row | None:
        row = await self.get(account_id, symbol, pos_side)
        if row is None or row["episode_trade_id"] is None or row["last_observed_qty"] is None:
            return None
        return row if int(row["episode_trade_id"]) == trade_id else None

    async def observe_episode_qty(
        self,
        account_id: str,
        symbol: str,
        pos_side: str,
        trade_id: int,
        qty: Decimal,
        engine_close_key: str | None,
    ) -> None:
        cols = (
            "master_ref_abs, revision, episode_trade_id, last_observed_qty,"
            " last_engine_close_key, external_close_blocked, external_close_reason"
        )
        upd_parts = [
            *(
                f"{c}=excluded.{c}"
                for c in ("episode_trade_id", "last_observed_qty", "last_engine_close_key")
            ),
            _keep_ep("external_close_blocked", "0"),
            _keep_ep("external_close_reason", "NULL"),
            _keep_ep("own_protective_filled", "0"),
        ]
        key, vals = (account_id, symbol, pos_side), "0, 0, ?, ?, ?, 0, NULL"
        await self._upsert(
            key, cols, vals, ", ".join(upd_parts), (trade_id, format(qty, "f"), engine_close_key)
        )

    async def mark_external_close(
        self,
        account_id: str,
        symbol: str,
        pos_side: str,
        trade_id: int,
        *,
        reason: str = "EXTERNAL_OR_UNKNOWN",
    ) -> None:
        key = (account_id, symbol, pos_side)
        set_s = "external_close_blocked=1, external_close_reason=?"
        await self._upd_ep(key, trade_id, set_s, (reason,))

    async def is_external_close_blocked(
        self, account_id: str, symbol: str, pos_side: str, trade_id: int
    ) -> bool:
        row = await self.episode_observation(account_id, symbol, pos_side, trade_id)
        return row is not None and bool(row["external_close_blocked"])

    async def external_close_block_reason(
        self, account_id: str, symbol: str, pos_side: str, trade_id: int
    ) -> str | None:
        row = await self.episode_observation(account_id, symbol, pos_side, trade_id)
        if row is None or not row["external_close_blocked"]:
            return None
        return str(row["external_close_reason"] or "EXTERNAL_OR_UNKNOWN")

    async def mark_own_protective_filled(
        self, account_id: str, symbol: str, pos_side: str, trade_id: int
    ) -> None:
        await self._upd_ep((account_id, symbol, pos_side), trade_id, "own_protective_filled=1")

    async def is_own_protective_filled(
        self, account_id: str, symbol: str, pos_side: str, trade_id: int
    ) -> bool:
        row = await self.episode_observation(account_id, symbol, pos_side, trade_id)
        return row is not None and bool(row["own_protective_filled"])

    async def rearm_external_close(
        self, account_id: str, symbol: str, pos_side: str, trade_id: int
    ) -> bool:
        key = (account_id, symbol, pos_side)
        set_s = "external_close_blocked=0, external_close_reason=NULL, last_observed_qty='0'"
        rc = await self._upd_ep(key, trade_id, set_s, where=" AND external_close_blocked<>0")
        return rc > 0
