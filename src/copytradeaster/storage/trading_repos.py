"""Trading journal, master events, copy trades, order links, and nonce repositories."""

from __future__ import annotations

import json
import time
from datetime import datetime
from decimal import Decimal
from functools import partial

from aiosqlite import Row

from copytradeaster.storage import sql_helpers as _sh
from copytradeaster.storage.reentry_repo import (
    ReentryPromptRecord as ReentryPromptRecord,
)
from copytradeaster.storage.reentry_repo import (
    ReentryPromptRepo as ReentryPromptRepo,
)
from copytradeaster.storage.sync_basis_repo import SyncBasisRepo as SyncBasisRepo

_SKIP = {"_skip_cache_invalidation": True}
_INS_CMD = (
    "INSERT INTO execution_commands(command_key, account_id, trade_id, kind, payload,"
    " priority, status, attempts, client_order_id, operation_id, created_at, updated_at)"
    " VALUES (?,?,?,?,?,?,'PENDING',0,?,?,?,?)"
)
_RST_SYNC = (
    "UPDATE sync_basis SET zero_target=0, episode_trade_id=?, last_observed_qty=NULL,"
    " last_engine_close_key=NULL, external_close_blocked=0, external_close_reason=NULL,"
    " own_protective_filled=0, own_protective_cause=NULL, own_protective_evidence=NULL,"
    " reentry_prompted_trade_id=NULL, reentry_link_floor_id=0, reentry_ack_evidence=NULL,"
    " reentry_generation=0, updated_at=? WHERE symbol=? AND pos_side=?"
)
_NEXT_NONCE = (
    "INSERT INTO nonce_store(signer_address, last_nonce, updated_at) VALUES (?,?,?)"
    " ON CONFLICT(signer_address) DO UPDATE SET"
    " last_nonce=CASE WHEN nonce_store.last_nonce + 1 > excluded.last_nonce"
    " THEN nonce_store.last_nonce + 1 ELSE excluded.last_nonce END,"
    " updated_at=excluded.updated_at RETURNING last_nonce"
)


class MasterEventRepo(_sh.Repo):
    async def append(
        self, event_type: str, event_time: int, raw_json: str, dedup_key: str
    ) -> int | None:
        sql = (
            "INSERT OR IGNORE INTO master_events(event_type, event_time, received_at, raw,"
            " dedup_key) VALUES (?,?,?,?,?)"
        )
        rc, last_id = await self._exec(
            sql, (event_type, event_time, _sh.now_iso(), raw_json, dedup_key)
        )
        return None if rc == 0 else int(last_id)

    async def mark_processed(self, event_id: int) -> None:
        await self._exec(
            "UPDATE master_events SET processed_at=? WHERE id=?", (_sh.now_iso(), event_id)
        )


class CopyTradeRepo(_sh.Repo):
    async def open_trade(
        self, symbol: str, pos_side: str, master_event_id: int | None, direction: int = 0
    ) -> int:
        key = (symbol, pos_side)
        names = ("_copy_trade_active_cache", "_copy_trade_latest_cache")
        caches = [c for n in names if (c := getattr(self.db, n, None)) is not None]

        def _inv() -> None:
            for c in caches:
                c.invalidate_key(key)

        ins = (
            "INSERT INTO copy_trades(symbol, pos_side, direction, opened_at, master_event_id)"
            " VALUES (?,?,?,?,?)"
        )
        params = (symbol, pos_side, int(direction), _sh.now_iso(), master_event_id)
        _, last_id = await self._exec(ins, params, _on_commit=_inv if caches else None, **_SKIP)
        trade_id = int(last_id)
        await self._exec(_RST_SYNC, (trade_id, _sh.now_iso(), symbol, pos_side))
        return trade_id

    async def close_trade(self, trade_id: int) -> None:
        sql = "UPDATE copy_trades SET closed_at=?, status='CLOSED' WHERE trade_id=?"
        await self._exec(sql, (_sh.now_iso(), trade_id))

    async def set_direction(self, trade_id: int, direction: int) -> None:
        _sh.ensure(direction in {-1, 1}, "copy trade direction must be -1 or 1")
        sql = "UPDATE copy_trades SET direction=? WHERE trade_id=? AND direction=0"
        await self._exec(sql, (direction, trade_id))

    async def _lookup(
        self, cache_attr: str, symbol: str, pos_side: str, *, open_only: bool = False
    ) -> Row | None:
        extra = " AND status='OPEN'" if open_only else ""
        sql = (
            f"SELECT * FROM copy_trades WHERE symbol=? AND pos_side=?{extra}"
            " ORDER BY trade_id DESC LIMIT 1"
        )
        cache, key = getattr(self.db, cache_attr, None), (symbol, pos_side)
        return await _sh.cached_read(cache, key, lambda: self._one(sql, key))

    async def active_trade(self, symbol: str, pos_side: str) -> Row | None:
        return await self._lookup("_copy_trade_active_cache", symbol, pos_side, open_only=True)

    async def latest_trade(self, symbol: str, pos_side: str) -> Row | None:
        return await self._lookup("_copy_trade_latest_cache", symbol, pos_side)

    async def all_open(self) -> list[Row]:
        return await self._all("SELECT * FROM copy_trades WHERE status='OPEN' ORDER BY trade_id")


class OrderLinkRepo(_sh.Repo):
    async def add(
        self,
        trade_id: int | None,
        account_id: str,
        kind: str,
        follower_coid: str,
        master_coid: str | None = None,
    ) -> None:
        c = getattr(self.db, "_order_links_trade_cache", None)
        cb = None
        if c is not None:
            cb = c.invalidate_all if trade_id is None else partial(c.invalidate_key, trade_id)
        sql = (
            "INSERT OR IGNORE INTO order_links(trade_id, account_id, kind,"
            " master_client_order_id, follower_client_order_id) VALUES (?,?,?,?,?)"
        )
        await self._exec(
            sql, (trade_id, account_id, kind, master_coid, follower_coid), _on_commit=cb, **_SKIP
        )

    async def by_follower_coid(self, account_id: str, coid: str) -> Row | None:
        sql = "SELECT * FROM order_links WHERE account_id=? AND follower_client_order_id=?"
        return await self._one(sql, (account_id, coid))

    async def by_trade(self, trade_id: int) -> list[Row]:
        sql = "SELECT * FROM order_links WHERE trade_id=? ORDER BY id"
        c = getattr(self.db, "_order_links_trade_cache", None)
        return await _sh.cached_read(
            c, trade_id, lambda: self._all(sql, (trade_id,)), copy_list=True
        )


class CommandRepo(_sh.Repo):
    async def insert(
        self,
        command_key: str,
        account_id: str,
        trade_id: int | None,
        kind: str,
        payload_json: str,
        priority: int,
        client_order_id: str | None,
        operation_id: str | None = None,
    ) -> None:
        now, rec = _sh.now_iso(), getattr(self.db, "_record_cmd_meta", None)
        cb = partial(rec, command_key, account_id, kind) if callable(rec) else None
        head = (command_key, account_id, trade_id, kind, payload_json, priority)
        await self._exec(
            _INS_CMD, (*head, client_order_id, operation_id, now, now), _on_commit=cb, **_SKIP
        )

    async def set_status(
        self,
        command_key: str,
        status: str,
        last_error: str | None = None,
        bump_attempts: bool = False,
        client_order_id: str | None = None,
        recovery_context: str | None = None,
        executed_qty: Decimal | None = None,
    ) -> None:
        sets = ["status=?", "updated_at=?", "last_error=?"]
        params: list[object] = [status, _sh.now_iso(), last_error]
        if bump_attempts:
            sets.append("attempts=attempts+1")
        qty_s = None if executed_qty is None else format(executed_qty, "f")
        opt = (("client_order_id", client_order_id), ("recovery_context", recovery_context))
        for col, val in (*opt, ("executed_qty", qty_s)):
            if val is not None:
                sets.append(f"{col}=?")
                params.append(val)
        skip_inv, cb = status != "CONFIRMED", None
        if status == "CONFIRMED":
            m = getattr(self.db, "_cmd_meta", None)
            meta = m.get(command_key) if isinstance(m, dict) else None
            if meta is not None:
                skip_inv = True
                cc = getattr(self.db, "_close_leg_cache", None)
                if meta[1] == "MARKET_CLOSE" and cc is not None:
                    cb = partial(cc.invalidate_group, meta[0])
        sql = f"UPDATE execution_commands SET {', '.join(sets)} WHERE command_key=?"
        await self._exec(
            sql, (*params, command_key), _skip_cache_invalidation=skip_inv, _on_commit=cb
        )

    async def set_recovery_context(self, command_key: str, context_json: str) -> None:
        sql = "UPDATE execution_commands SET recovery_context=?, updated_at=? WHERE command_key=?"
        await self._exec(sql, (context_json, _sh.now_iso(), command_key), **_SKIP)

    async def get(self, command_key: str) -> Row | None:
        sql = "SELECT * FROM execution_commands WHERE command_key=?"
        return await self._one(sql, (command_key,))

    async def by_client_order_id(self, account_id: str, client_order_id: str) -> Row | None:
        _sh.ensure(
            account_id and client_order_id, "command lookup requires an account and order id"
        )
        sql = (
            "SELECT * FROM execution_commands WHERE account_id=? AND client_order_id=?"
            " ORDER BY created_at DESC, command_key LIMIT 1"
        )
        return await self._one(sql, (account_id, client_order_id))

    async def in_flight_for(self, account_id: str, *, limit: int = 20) -> list[Row]:
        _sh.ensure(account_id, "pending operations require an account")
        _sh.check_int(limit, "pending operations page must be bounded", 1, 50)
        sql = (
            "SELECT command_key, kind, status, payload, created_at, updated_at"
            " FROM execution_commands WHERE account_id=?"
            " AND status IN ('PENDING','SENDING','SUBMITTED','UNKNOWN')"
            " ORDER BY created_at, command_key LIMIT ?"
        )
        return await self._all(sql, (account_id, limit))

    async def in_flight(self, account_id: str | None = None) -> list[Row]:
        _sh.ensure(account_id is None or account_id, "in-flight lookup requires an account")
        pre, params = ("account_id=? AND ", (account_id,)) if account_id is not None else ("", ())
        sql = (
            f"SELECT * FROM execution_commands WHERE {pre}"
            "status IN ('UNKNOWN','SENDING','SUBMITTED') ORDER BY created_at"
        )
        return await self._all(sql, params)

    async def confirmed(self, *, since: datetime | str, limit: int = 1000) -> list[Row]:
        _sh.ensure(since is not None, "confirmed recovery since cutoff is required")
        if limit <= 0:
            return []
        sql = (
            "SELECT command_key, account_id, kind, status, created_at, updated_at"
            " FROM execution_commands WHERE status='CONFIRMED' AND updated_at>=?"
            " ORDER BY updated_at, command_key LIMIT ?"
        )
        return await self._all(sql, (_sh.as_iso(since), int(limit)))

    async def recent(self, limit: int) -> list[Row]:
        sql = "SELECT * FROM execution_commands ORDER BY created_at DESC, command_key LIMIT ?"
        return await self._all(sql, (limit,))

    @staticmethod
    def _matches_leg(row: Row, symbol: str, pos_side: str) -> bool:
        try:
            p = json.loads(str(row["payload"]))
        except (TypeError, ValueError):
            return False
        return p.get("symbol") == symbol and str(p.get("positionSide", "BOTH")) == pos_side

    async def latest_confirmed_market_close_for_leg(
        self, account_id: str, trade_id: int, symbol: str, pos_side: str
    ) -> Row | None:
        async def _load() -> Row | None:
            sql = (
                "SELECT rowid AS cmd_rowid, command_key, client_order_id, payload, executed_qty"
                " FROM execution_commands WHERE account_id=? AND trade_id=?"
                " AND kind='MARKET_CLOSE' AND status='CONFIRMED' ORDER BY rowid DESC"
            )
            for row in await self._all(sql, (account_id, trade_id)):
                if self._matches_leg(row, symbol, pos_side):
                    return row
            return None

        cache = getattr(self.db, "_close_leg_cache", None)
        return await _sh.cached_read(cache, (account_id, trade_id, symbol, pos_side), _load)

    async def confirmed_market_closes_since_for_leg(
        self,
        account_id: str,
        trade_id: int,
        symbol: str,
        pos_side: str,
        *,
        after_command_key: str | None = None,
    ) -> list[Row]:
        """Confirmed engine MARKET_CLOSE rows for one leg after ``after_command_key``."""
        sql = (
            "SELECT rowid AS cmd_rowid, command_key, client_order_id, payload, executed_qty"
            " FROM execution_commands WHERE account_id=? AND trade_id=?"
            " AND kind='MARKET_CLOSE' AND status='CONFIRMED' ORDER BY rowid ASC"
        )
        matched: list[Row] = []
        seen_anchor = after_command_key is None
        for row in await self._all(sql, (account_id, trade_id)):
            if not self._matches_leg(row, symbol, pos_side):
                continue
            if not seen_anchor:
                if str(row["command_key"]) == after_command_key:
                    seen_anchor = True
                continue
            matched.append(row)
        return matched

    async def latest_confirmed_market_open_for_leg(
        self, account_id: str, trade_id: int, symbol: str, pos_side: str
    ) -> Row | None:
        """Newest confirmed engine open for one follower master episode."""
        sql = (
            "SELECT rowid AS cmd_rowid, command_key, client_order_id, payload, executed_qty"
            " FROM execution_commands WHERE account_id=? AND trade_id=?"
            " AND kind='MARKET_OPEN' AND status='CONFIRMED' ORDER BY rowid DESC"
        )
        for row in await self._all(sql, (account_id, trade_id)):
            if self._matches_leg(row, symbol, pos_side):
                return row
        return None


class NonceStore(_sh.Repo):
    async def next_nonce(self, signer_address: str) -> int:
        params = (signer_address, int(time.time()) * 1_000_000, _sh.now_iso())
        row = await self.db.execute_write_returning(_NEXT_NONCE, params, **_SKIP)
        if row is None:
            raise RuntimeError("nonce allocation returned no row")
        return int(row[0])
