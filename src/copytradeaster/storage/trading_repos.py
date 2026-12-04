"""Trading journal, master events, copy trades, order links, nonces, and sync basis."""

from __future__ import annotations

import json
import secrets
import time
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

from aiosqlite import Row

from copytradeaster.storage.database import Database
from copytradeaster.storage.sql_helpers import (
    _as_iso,
    _conn_execute,
    _conn_fetchone,
    _now_iso,
)


class MasterEventRepo:
    def __init__(self, db: Database) -> None:
        self.db = db

    async def append(
        self, event_type: str, event_time: int, raw_json: str, dedup_key: str
    ) -> int | None:
        """Returns the new row id, or None when dedup_key already exists."""
        rowcount, lastrowid = await self.db.execute_write(
            "INSERT OR IGNORE INTO master_events(event_type, event_time, received_at, raw,"
            " dedup_key) VALUES (?, ?, ?, ?, ?)",
            (event_type, event_time, _now_iso(), raw_json, dedup_key),
        )
        if rowcount == 0:
            return None
        return int(lastrowid)

    async def mark_processed(self, event_id: int) -> None:
        await self.db.execute_write(
            "UPDATE master_events SET processed_at=? WHERE id=?", (_now_iso(), event_id)
        )


class CopyTradeRepo:
    def __init__(self, db: Database) -> None:
        self.db = db

    async def open_trade(
        self, symbol: str, pos_side: str, master_event_id: int | None, direction: int = 0
    ) -> int:
        key = (symbol, pos_side)
        active_cache = getattr(self.db, "_copy_trade_active_cache", None)
        latest_cache = getattr(self.db, "_copy_trade_latest_cache", None)

        def _invalidate() -> None:
            if active_cache is not None:
                active_cache.invalidate_key(key)
            if latest_cache is not None:
                latest_cache.invalidate_key(key)

        _, lastrowid = await self.db.execute_write(
            "INSERT INTO copy_trades(symbol, pos_side, direction, opened_at, master_event_id)"
            " VALUES (?, ?, ?, ?, ?)",
            (symbol, pos_side, int(direction), _now_iso(), master_event_id),
            _skip_cache_invalidation=True,
            _on_commit=_invalidate,
        )
        trade_id = int(lastrowid)
        # A NEW master episode invalidates both kinds of per-follower entry
        # refusal for this leg: intentional dust-flat and an external close of
        # the previous episode.  Reset the observation baseline too; otherwise
        # a follower still flat at the first snapshot of the new episode would
        # look like another non-zero -> flat transition from the old episode.
        await self.db.execute_write(
            "UPDATE sync_basis SET zero_target=0, episode_trade_id=?,"
            " last_observed_qty=NULL, last_engine_close_key=NULL,"
            " external_close_blocked=0, external_close_reason=NULL,"
            " own_protective_filled=0, own_protective_cause=NULL,"
            " own_protective_evidence=NULL, reentry_prompted_trade_id=NULL,"
            " reentry_link_floor_id=0, reentry_ack_evidence=NULL,"
            " reentry_generation=0, updated_at=?"
            " WHERE symbol=? AND pos_side=?",
            (trade_id, _now_iso(), symbol, pos_side),
        )
        return trade_id

    async def close_trade(self, trade_id: int) -> None:
        await self.db.execute_write(
            "UPDATE copy_trades SET closed_at=?, status='CLOSED' WHERE trade_id=?",
            (_now_iso(), trade_id),
        )

    async def set_direction(self, trade_id: int, direction: int) -> None:
        if direction not in {-1, 1}:
            raise ValueError("copy trade direction must be -1 or 1")
        await self.db.execute_write(
            "UPDATE copy_trades SET direction=? WHERE trade_id=? AND direction=0",
            (direction, trade_id),
        )

    async def active_trade(self, symbol: str, pos_side: str) -> Row | None:
        key = (symbol, pos_side)
        cache = getattr(self.db, "_copy_trade_active_cache", None)
        if cache is not None:
            hit, value = cache.get(key)
            if hit:
                return value
            token = cache.token(key)
        row = await self.db.fetchone(
            "SELECT * FROM copy_trades WHERE symbol=? AND pos_side=? AND status='OPEN'"
            " ORDER BY trade_id DESC LIMIT 1",
            (symbol, pos_side),
        )
        if cache is not None:
            cache.put_if_fresh(key, row, token)
        return row

    async def latest_trade(self, symbol: str, pos_side: str) -> Row | None:
        """Newest episode incl. CLOSED - attribution for late close actions."""
        key = (symbol, pos_side)
        cache = getattr(self.db, "_copy_trade_latest_cache", None)
        if cache is not None:
            hit, value = cache.get(key)
            if hit:
                return value
            token = cache.token(key)
        row = await self.db.fetchone(
            "SELECT * FROM copy_trades WHERE symbol=? AND pos_side=?"
            " ORDER BY trade_id DESC LIMIT 1",
            (symbol, pos_side),
        )
        if cache is not None:
            cache.put_if_fresh(key, row, token)
        return row

    async def all_open(self) -> list[Row]:
        return await self.db.fetchall(
            "SELECT * FROM copy_trades WHERE status='OPEN' ORDER BY trade_id"
        )


class OrderLinkRepo:
    def __init__(self, db: Database) -> None:
        self.db = db

    async def add(
        self,
        trade_id: int | None,
        account_id: str,
        kind: str,
        follower_coid: str,
        master_coid: str | None = None,
    ) -> None:
        cache = getattr(self.db, "_order_links_trade_cache", None)

        def _invalidate() -> None:
            if cache is None:
                return
            if trade_id is not None:
                cache.invalidate_key(trade_id)
            else:
                cache.invalidate_all()

        await self.db.execute_write(
            "INSERT OR IGNORE INTO order_links(trade_id, account_id, kind,"
            " master_client_order_id, follower_client_order_id) VALUES (?, ?, ?, ?, ?)",
            (trade_id, account_id, kind, master_coid, follower_coid),
            _skip_cache_invalidation=True,
            _on_commit=_invalidate,
        )

    async def by_follower_coid(self, account_id: str, coid: str) -> Row | None:
        return await self.db.fetchone(
            "SELECT * FROM order_links WHERE account_id=? AND follower_client_order_id=?",
            (account_id, coid),
        )

    async def by_trade(self, trade_id: int) -> list[Row]:
        cache = getattr(self.db, "_order_links_trade_cache", None)
        if cache is not None:
            hit, value = cache.get(trade_id)
            if hit:
                return list(value)
            token = cache.token(trade_id)
        rows = await self.db.fetchall(
            "SELECT * FROM order_links WHERE trade_id=? ORDER BY id", (trade_id,)
        )
        if cache is not None:
            cache.put_if_fresh(trade_id, list(rows), token)
        return rows


class CommandRepo:
    def __init__(self, db: Database) -> None:
        self.db = db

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
        now = _now_iso()
        record_meta = getattr(self.db, "_record_cmd_meta", None)
        await self.db.execute_write(
            "INSERT INTO execution_commands(command_key, account_id, trade_id, kind, payload,"
            " priority, status, attempts, client_order_id, operation_id, created_at, updated_at)"
            " VALUES (?, ?, ?, ?, ?, ?, 'PENDING', 0, ?, ?, ?, ?)",
            (
                command_key,
                account_id,
                trade_id,
                kind,
                payload_json,
                priority,
                client_order_id,
                operation_id,
                now,
                now,
            ),
            _skip_cache_invalidation=True,
            _on_commit=(
                (lambda: record_meta(command_key, account_id, kind))
                if callable(record_meta)
                else None
            ),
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
        params: list[Any] = [status, _now_iso(), last_error]
        if bump_attempts:
            sets.append("attempts=attempts+1")
        if client_order_id is not None:
            sets.append("client_order_id=?")
            params.append(client_order_id)
        if recovery_context is not None:
            sets.append("recovery_context=?")
            params.append(recovery_context)
        if executed_qty is not None:
            sets.append("executed_qty=?")
            params.append(format(executed_qty, "f"))
        params.append(command_key)
        skip_inv = status != "CONFIRMED"
        on_commit = None
        if status == "CONFIRMED":
            cmd_meta = getattr(self.db, "_cmd_meta", None)
            close_cache = getattr(self.db, "_close_leg_cache", None)
            meta = cmd_meta.get(command_key) if isinstance(cmd_meta, dict) else None
            if meta is not None:
                skip_inv = True
                if meta[1] == "MARKET_CLOSE" and close_cache is not None:
                    acct_id = meta[0]

                    def _invalidate_close_account() -> None:
                        close_cache.invalidate_group(acct_id)

                    on_commit = _invalidate_close_account
        await self.db.execute_write(
            f"UPDATE execution_commands SET {', '.join(sets)} WHERE command_key=?",
            tuple(params),
            _skip_cache_invalidation=skip_inv,
            _on_commit=on_commit,
        )

    async def set_recovery_context(self, command_key: str, context_json: str) -> None:
        """Persist pre-send economic evidence before a MARKET mutation leaves.

        The caller writes this while the command is still PENDING.  Therefore
        any SENDING/UNKNOWN row either carries the exact pre-position context
        needed for position-delta recovery or remains unresolved fail-closed.
        """
        await self.db.execute_write(
            "UPDATE execution_commands SET recovery_context=?, updated_at=? WHERE command_key=?",
            (context_json, _now_iso(), command_key),
            _skip_cache_invalidation=True,
        )

    async def get(self, command_key: str) -> Row | None:
        return await self.db.fetchone(
            "SELECT * FROM execution_commands WHERE command_key=?", (command_key,)
        )

    async def by_client_order_id(self, account_id: str, client_order_id: str) -> Row | None:
        """Newest command that owns one exchange client order id, if any."""
        if not account_id or not client_order_id:
            raise ValueError("command lookup requires an account and order id")
        return await self.db.fetchone(
            "SELECT * FROM execution_commands WHERE account_id=? AND client_order_id=? "
            "ORDER BY created_at DESC, command_key LIMIT 1",
            (account_id, client_order_id),
        )

    async def in_flight_for(self, account_id: str, *, limit: int = 20) -> list[Row]:
        """Unsettled commands of one account for the pending-operations block."""
        if not account_id:
            raise ValueError("pending operations require an account")
        if type(limit) is not int or not 1 <= limit <= 50:
            raise ValueError("pending operations page must be bounded")
        return await self.db.fetchall(
            "SELECT command_key, kind, status, payload, created_at, updated_at"
            " FROM execution_commands WHERE account_id=?"
            " AND status IN ('PENDING','SENDING','SUBMITTED','UNKNOWN')"
            " ORDER BY created_at, command_key LIMIT ?",
            (account_id, limit),
        )

    async def in_flight(self, account_id: str | None = None) -> list[Row]:
        """Commands whose exchange outcome is not settled: UNKNOWN/SENDING/SUBMITTED."""
        if account_id is not None:
            if not account_id:
                raise ValueError("in-flight lookup requires an account")
            return await self.db.fetchall(
                "SELECT * FROM execution_commands WHERE account_id=?"
                " AND status IN ('UNKNOWN','SENDING','SUBMITTED') ORDER BY created_at",
                (account_id,),
            )
        return await self.db.fetchall(
            "SELECT * FROM execution_commands"
            " WHERE status IN ('UNKNOWN','SENDING','SUBMITTED') ORDER BY created_at"
        )

    async def confirmed(
        self,
        *,
        since: datetime | str,
        limit: int = 1000,
    ) -> list[Row]:
        """Return terminal confirmed commands for notification recovery.

        ``since`` is mandatory so startup recovery cannot replay the entire
        Stage 1 command history. Only safe routing fields are selected; payload
        and last_error are not needed by the notification layer and must never
        reach Telegram.
        """
        if since is None:
            raise ValueError("confirmed recovery since cutoff is required")
        if limit <= 0:
            return []
        return await self.db.fetchall(
            "SELECT command_key, account_id, kind, status, created_at, updated_at "
            "FROM execution_commands WHERE status='CONFIRMED' AND updated_at>=? "
            "ORDER BY updated_at, command_key LIMIT ?",
            (_as_iso(since), int(limit)),
        )

    async def recent(self, limit: int) -> list[Row]:
        return await self.db.fetchall(
            "SELECT * FROM execution_commands ORDER BY created_at DESC, command_key LIMIT ?",
            (limit,),
        )

    async def latest_confirmed_market_close_for_leg(
        self,
        account_id: str,
        trade_id: int,
        symbol: str,
        pos_side: str,
    ) -> Row | None:
        """Newest confirmed engine reduction for one follower master episode.

        The caller stores this opaque key alongside every authoritative
        follower quantity.  A later non-zero -> flat observation is external
        only when this cursor did not advance.  Parsing in Python keeps the
        lookup compatible with SQLite builds where JSON1 is unavailable.
        """
        cache_key = (account_id, trade_id, symbol, pos_side)
        cache = getattr(self.db, "_close_leg_cache", None)
        if cache is not None:
            hit, value = cache.get(cache_key)
            if hit:
                return value
            token = cache.token(cache_key)
        rows = await self.db.fetchall(
            "SELECT rowid AS cmd_rowid, command_key, client_order_id, payload, executed_qty"
            " FROM execution_commands"
            " WHERE account_id=? AND trade_id=? AND kind='MARKET_CLOSE'"
            " AND status='CONFIRMED' ORDER BY rowid DESC",
            (account_id, trade_id),
        )
        matched: Row | None = None
        for row in rows:
            try:
                payload = json.loads(str(row["payload"]))
            except (TypeError, ValueError):
                continue
            if payload.get("symbol") != symbol:
                continue
            if str(payload.get("positionSide", "BOTH")) != pos_side:
                continue
            matched = row
            break
        if cache is not None:
            cache.put_if_fresh(cache_key, matched, token)
        return matched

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
        rows = await self.db.fetchall(
            "SELECT rowid AS cmd_rowid, command_key, client_order_id, payload, executed_qty"
            " FROM execution_commands"
            " WHERE account_id=? AND trade_id=? AND kind='MARKET_CLOSE'"
            " AND status='CONFIRMED' ORDER BY rowid ASC",
            (account_id, trade_id),
        )
        matched: list[Row] = []
        seen_anchor = after_command_key is None
        for row in rows:
            try:
                payload = json.loads(str(row["payload"]))
            except (TypeError, ValueError):
                continue
            if payload.get("symbol") != symbol:
                continue
            if str(payload.get("positionSide", "BOTH")) != pos_side:
                continue
            if not seen_anchor:
                if str(row["command_key"]) == after_command_key:
                    seen_anchor = True
                continue
            matched.append(row)
        return matched

    async def latest_confirmed_market_open_for_leg(
        self,
        account_id: str,
        trade_id: int,
        symbol: str,
        pos_side: str,
    ) -> Row | None:
        """Newest confirmed engine open for one follower master episode."""
        rows = await self.db.fetchall(
            "SELECT rowid AS cmd_rowid, command_key, client_order_id, payload, executed_qty"
            " FROM execution_commands"
            " WHERE account_id=? AND trade_id=? AND kind='MARKET_OPEN'"
            " AND status='CONFIRMED' ORDER BY rowid DESC",
            (account_id, trade_id),
        )
        for row in rows:
            try:
                payload = json.loads(str(row["payload"]))
            except (TypeError, ValueError):
                continue
            if payload.get("symbol") != symbol:
                continue
            if str(payload.get("positionSide", "BOTH")) != pos_side:
                continue
            return row
        return None


class NonceStore:
    """Persistent strictly-monotonic nonce per signer; commit happens before return.

    The caller MUST only send the HTTP request after next_nonce() returned
    (persist-before-send contract).
    """

    def __init__(self, db: Database) -> None:
        self.db = db

    async def next_nonce(self, signer_address: str) -> int:
        """Allocate a nonce atomically on the application DB connection."""
        floor = int(time.time()) * 1_000_000
        row = await self.db.execute_write_returning(
            "INSERT INTO nonce_store(signer_address, last_nonce, updated_at) VALUES (?, ?, ?)"
            " ON CONFLICT(signer_address) DO UPDATE SET"
            " last_nonce=CASE WHEN nonce_store.last_nonce + 1 > excluded.last_nonce"
            " THEN nonce_store.last_nonce + 1 ELSE excluded.last_nonce END,"
            " updated_at=excluded.updated_at"
            " RETURNING last_nonce",
            (signer_address, floor, _now_iso()),
            _skip_cache_invalidation=True,
        )
        if row is None:
            raise RuntimeError("nonce allocation returned no row")
        return int(row[0])


class SyncBasisRepo:
    """Persisted per-(account, symbol, leg) sizing basis for state reconciliation.

    master_ref_abs: the master magnitude the follower position was last brought
    into sync with. Survives restarts, so a master partial close missed while
    offline still produces scaled_reduce(current, ref, new) on the first sweep.
    revision: bumped whenever a NEW desired target is issued for the key;
    feeds command_key idempotency (transition identity, not payload identity).
    issued_target: canonical JSON of the last issued TargetPosition.
    """

    def __init__(self, db: Database) -> None:
        self.db = db

    async def all_for_account(self, account_id: str) -> dict[str, dict]:
        rows = await self.db.fetchall("SELECT * FROM sync_basis WHERE account_id=?", (account_id,))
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
        cache = getattr(self.db, "_sync_basis_cache", None)
        if cache is not None:
            hit, value = cache.get(key)
            if hit:
                return value
            token = cache.token(key)
        row = await self.db.fetchone(
            "SELECT * FROM sync_basis WHERE account_id=? AND symbol=? AND pos_side=?",
            (account_id, symbol, pos_side),
        )
        if cache is not None:
            cache.put_if_fresh(key, row, token)
        return row

    async def upsert_ref(
        self, account_id: str, symbol: str, pos_side: str, ref_abs: Decimal
    ) -> None:
        key = (account_id, symbol, pos_side)
        cache = getattr(self.db, "_sync_basis_cache", None)
        await self.db.execute_write_returning(
            "INSERT INTO sync_basis(account_id, symbol, pos_side, master_ref_abs, revision,"
            " updated_at) VALUES (?, ?, ?, ?, 0, ?)"
            " ON CONFLICT(account_id, symbol, pos_side) DO UPDATE SET"
            " master_ref_abs=excluded.master_ref_abs, updated_at=excluded.updated_at"
            " RETURNING *",
            (account_id, symbol, pos_side, str(ref_abs), _now_iso()),
            _skip_cache_invalidation=True,
            _on_commit=(lambda row: cache.set_after_commit(key, row))
            if cache is not None
            else None,
        )

    async def bump_revision(self, account_id: str, symbol: str, pos_side: str, issued: str) -> int:
        """Register `issued` as the current desired state; returns the new revision."""
        key = (account_id, symbol, pos_side)
        cache = getattr(self.db, "_sync_basis_cache", None)
        row = await self.db.execute_write_returning(
            "INSERT INTO sync_basis(account_id, symbol, pos_side, master_ref_abs, revision,"
            " issued_target, updated_at) VALUES (?, ?, ?, 0, 1, ?, ?)"
            " ON CONFLICT(account_id, symbol, pos_side) DO UPDATE SET"
            " revision=sync_basis.revision+1, issued_target=excluded.issued_target,"
            " updated_at=excluded.updated_at RETURNING *",
            (account_id, symbol, pos_side, issued, _now_iso()),
            _skip_cache_invalidation=True,
            _on_commit=(lambda r: cache.set_after_commit(key, r)) if cache is not None else None,
        )
        if row is None:
            raise RuntimeError("sync_basis bump_revision returned no row")
        return int(row["revision"])

    async def clear(self, account_id: str, symbol: str, pos_side: str) -> None:
        key = (account_id, symbol, pos_side)
        cache = getattr(self.db, "_sync_basis_cache", None)
        await self.db.execute_write(
            "DELETE FROM sync_basis WHERE account_id=? AND symbol=? AND pos_side=?",
            (account_id, symbol, pos_side),
            _skip_cache_invalidation=True,
            _on_commit=(lambda: cache.set_after_commit(key, None)) if cache is not None else None,
        )

    async def mark_zero_target(
        self, account_id: str, symbol: str, pos_side: str, *, zero: bool = True
    ) -> None:
        """Persist that the CURRENT desired target for an active master episode
        is zero (e.g. a proportional reduction rounded down to dust).

        The row itself must survive while the master episode stays open:
        deleting it (the old behavior) made the very next recompute see a
        non-zero master vs a flat follower and re-open the position the engine
        had just closed on purpose.
        """
        key = (account_id, symbol, pos_side)
        cache = getattr(self.db, "_sync_basis_cache", None)
        await self.db.execute_write_returning(
            "INSERT INTO sync_basis(account_id, symbol, pos_side, master_ref_abs,"
            " revision, issued_target, zero_target, updated_at)"
            " VALUES (?, ?, ?, 0, 0, NULL, ?, ?)"
            " ON CONFLICT(account_id, symbol, pos_side) DO UPDATE SET"
            " issued_target=NULL, zero_target=excluded.zero_target,"
            " updated_at=excluded.updated_at RETURNING *",
            (account_id, symbol, pos_side, int(zero), _now_iso()),
            _skip_cache_invalidation=True,
            _on_commit=(lambda row: cache.set_after_commit(key, row))
            if cache is not None
            else None,
        )

    async def is_zero_target(self, account_id: str, symbol: str, pos_side: str) -> bool:
        row = await self.get(account_id, symbol, pos_side)
        return row is not None and bool(row["zero_target"])

    async def clear_zero_target(self, account_id: str, symbol: str, pos_side: str) -> None:
        """Drop the intentional-flat marker without touching revision/ref state."""
        key = (account_id, symbol, pos_side)
        cache = getattr(self.db, "_sync_basis_cache", None)
        await self.db.execute_write(
            "UPDATE sync_basis SET zero_target=0, updated_at=?"
            " WHERE account_id=? AND symbol=? AND pos_side=?",
            (_now_iso(), account_id, symbol, pos_side),
            _skip_cache_invalidation=True,
            _on_commit=(lambda: cache.invalidate_key(key)) if cache is not None else None,
        )

    async def episode_observation(
        self,
        account_id: str,
        symbol: str,
        pos_side: str,
        trade_id: int,
    ) -> Row | None:
        """Observation state only when it belongs to this exact master episode."""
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
        """Persist one complete authoritative follower-position observation.

        An episode change clears the old block atomically.  Repeated snapshots
        of the same episode preserve its block until explicit re-arm.
        """
        key = (account_id, symbol, pos_side)
        cache = getattr(self.db, "_sync_basis_cache", None)
        await self.db.execute_write_returning(
            "INSERT INTO sync_basis(account_id, symbol, pos_side, master_ref_abs, revision,"
            " updated_at, episode_trade_id, last_observed_qty, last_engine_close_key,"
            " external_close_blocked, external_close_reason)"
            " VALUES (?, ?, ?, 0, 0, ?, ?, ?, ?, 0, NULL)"
            " ON CONFLICT(account_id, symbol, pos_side) DO UPDATE SET"
            " episode_trade_id=excluded.episode_trade_id,"
            " last_observed_qty=excluded.last_observed_qty,"
            " last_engine_close_key=excluded.last_engine_close_key,"
            " external_close_blocked=CASE"
            " WHEN sync_basis.episode_trade_id=excluded.episode_trade_id"
            " THEN sync_basis.external_close_blocked ELSE 0 END,"
            " external_close_reason=CASE"
            " WHEN sync_basis.episode_trade_id=excluded.episode_trade_id"
            " THEN sync_basis.external_close_reason ELSE NULL END,"
            " own_protective_filled=CASE"
            " WHEN sync_basis.episode_trade_id=excluded.episode_trade_id"
            " THEN sync_basis.own_protective_filled ELSE 0 END,"
            " own_protective_cause=CASE"
            " WHEN sync_basis.episode_trade_id=excluded.episode_trade_id"
            " THEN sync_basis.own_protective_cause ELSE NULL END,"
            " own_protective_evidence=CASE"
            " WHEN sync_basis.episode_trade_id=excluded.episode_trade_id"
            " THEN sync_basis.own_protective_evidence ELSE NULL END,"
            " reentry_prompted_trade_id=CASE"
            " WHEN sync_basis.episode_trade_id=excluded.episode_trade_id"
            " THEN sync_basis.reentry_prompted_trade_id ELSE NULL END,"
            " reentry_link_floor_id=CASE"
            " WHEN sync_basis.episode_trade_id=excluded.episode_trade_id"
            " THEN sync_basis.reentry_link_floor_id ELSE 0 END,"
            " reentry_ack_evidence=CASE"
            " WHEN sync_basis.episode_trade_id=excluded.episode_trade_id"
            " THEN sync_basis.reentry_ack_evidence ELSE NULL END,"
            " reentry_generation=CASE"
            " WHEN sync_basis.episode_trade_id=excluded.episode_trade_id"
            " THEN sync_basis.reentry_generation ELSE 0 END,"
            " updated_at=excluded.updated_at RETURNING *",
            (
                account_id,
                symbol,
                pos_side,
                _now_iso(),
                trade_id,
                format(qty, "f"),
                engine_close_key,
            ),
            _skip_cache_invalidation=True,
            _on_commit=(lambda row: cache.set_after_commit(key, row))
            if cache is not None
            else None,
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
        """Latch same-episode entry refusal after a proven external flat."""
        key = (account_id, symbol, pos_side)
        cache = getattr(self.db, "_sync_basis_cache", None)
        await self.db.execute_write(
            "UPDATE sync_basis SET external_close_blocked=1, external_close_reason=?,"
            " updated_at=? WHERE account_id=? AND symbol=? AND pos_side=?"
            " AND episode_trade_id=?",
            (reason, _now_iso(), account_id, symbol, pos_side, trade_id),
            _skip_cache_invalidation=True,
            _on_commit=(lambda: cache.invalidate_key(key)) if cache is not None else None,
        )

    async def is_external_close_blocked(
        self,
        account_id: str,
        symbol: str,
        pos_side: str,
        trade_id: int,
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
        self,
        account_id: str,
        symbol: str,
        pos_side: str,
        trade_id: int,
        *,
        cause: str | None = None,
        evidence: str | None = None,
    ) -> None:
        key = (account_id, symbol, pos_side)
        cache = getattr(self.db, "_sync_basis_cache", None)
        normalized_cause = str(cause).strip().upper() if cause else None
        normalized_evidence = str(evidence).strip() if evidence else None
        await self.db.execute_write_returning(
            "INSERT INTO sync_basis(account_id, symbol, pos_side, master_ref_abs, revision,"
            " updated_at, episode_trade_id, last_observed_qty, external_close_blocked,"
            " external_close_reason, own_protective_filled, own_protective_cause,"
            " own_protective_evidence, reentry_prompted_trade_id)"
            " VALUES (?, ?, ?, 0, 0, ?, ?, '0', 0, NULL, 1, ?, ?, NULL)"
            " ON CONFLICT(account_id, symbol, pos_side) DO UPDATE SET"
            " episode_trade_id=excluded.episode_trade_id,"
            " last_observed_qty=CASE"
            " WHEN sync_basis.episode_trade_id=excluded.episode_trade_id"
            " AND sync_basis.last_observed_qty IS NOT NULL"
            " THEN sync_basis.last_observed_qty ELSE '0' END,"
            " external_close_blocked=CASE"
            " WHEN sync_basis.episode_trade_id=excluded.episode_trade_id"
            " THEN sync_basis.external_close_blocked ELSE 0 END,"
            " external_close_reason=CASE"
            " WHEN sync_basis.episode_trade_id=excluded.episode_trade_id"
            " THEN sync_basis.external_close_reason ELSE NULL END,"
            " own_protective_filled=1,"
            " own_protective_cause=COALESCE(excluded.own_protective_cause,"
            " CASE WHEN sync_basis.episode_trade_id=excluded.episode_trade_id"
            " THEN sync_basis.own_protective_cause ELSE NULL END),"
            " own_protective_evidence=COALESCE(excluded.own_protective_evidence,"
            " CASE WHEN sync_basis.episode_trade_id=excluded.episode_trade_id"
            " THEN sync_basis.own_protective_evidence ELSE NULL END),"
            " reentry_prompted_trade_id=CASE"
            " WHEN sync_basis.episode_trade_id=excluded.episode_trade_id"
            " AND sync_basis.own_protective_filled=1"
            " THEN sync_basis.reentry_prompted_trade_id ELSE NULL END,"
            " reentry_link_floor_id=CASE"
            " WHEN sync_basis.episode_trade_id=excluded.episode_trade_id"
            " THEN sync_basis.reentry_link_floor_id ELSE 0 END,"
            " reentry_ack_evidence=CASE"
            " WHEN sync_basis.episode_trade_id=excluded.episode_trade_id"
            " THEN sync_basis.reentry_ack_evidence ELSE NULL END,"
            " reentry_generation=CASE"
            " WHEN sync_basis.episode_trade_id=excluded.episode_trade_id"
            " THEN sync_basis.reentry_generation ELSE 0 END,"
            " updated_at=excluded.updated_at RETURNING *",
            (
                account_id,
                symbol,
                pos_side,
                _now_iso(),
                int(trade_id),
                normalized_cause,
                normalized_evidence,
            ),
            _skip_cache_invalidation=True,
            _on_commit=(lambda row: cache.set_after_commit(key, row))
            if cache is not None
            else None,
        )

    async def is_own_protective_filled(
        self, account_id: str, symbol: str, pos_side: str, trade_id: int
    ) -> bool:
        row = await self.episode_observation(account_id, symbol, pos_side, trade_id)
        return row is not None and bool(row["own_protective_filled"])

    async def own_protective_cause(
        self, account_id: str, symbol: str, pos_side: str, trade_id: int
    ) -> str | None:
        row = await self.episode_observation(account_id, symbol, pos_side, trade_id)
        if row is None or not row["own_protective_filled"]:
            return None
        raw = row["own_protective_cause"]
        return str(raw) if raw else "SL"

    async def reentry_prompted_trade_id(
        self, account_id: str, symbol: str, pos_side: str
    ) -> int | None:
        row = await self.get(account_id, symbol, pos_side)
        if row is None or row["reentry_prompted_trade_id"] is None:
            return None
        return int(row["reentry_prompted_trade_id"])

    async def list_own_protective_blocked(self, account_id: str) -> list[Row]:
        """Return episode rows blocked by own SL/TP/liquidation (never manual external close)."""
        return await self.db.fetchall(
            "SELECT * FROM sync_basis"
            " WHERE account_id=? AND own_protective_filled<>0"
            " AND external_close_blocked=0 AND episode_trade_id IS NOT NULL"
            " ORDER BY updated_at DESC",
            (account_id,),
        )

    async def clear_episode_reentry_block(
        self,
        account_id: str,
        symbol: str,
        pos_side: str,
        trade_id: int,
    ) -> bool:
        """Atomically clear episode re-entry latches for one exact trade_id only.

        Clears external-close, own-protective/liquidation, and dust-flat latches,
        acknowledges prior protective links/liquidation evidence so immediate
        reconciliation can re-enter cleanly, bumps the episode re-entry
        generation, and marks any pending prompt for this trade confirmed so it
        cannot re-trigger unless a fresh stop-out occurs.
        """
        now = _now_iso()
        async with self.db.transaction() as conn:
            row = await _conn_fetchone(
                conn,
                "SELECT * FROM sync_basis WHERE account_id=? AND symbol=? AND pos_side=?",
                (account_id, symbol, pos_side),
            )
            if (
                row is None
                or row["episode_trade_id"] is None
                or int(row["episode_trade_id"]) != int(trade_id)
            ):
                return False
            link_row = await _conn_fetchone(
                conn,
                "SELECT COALESCE(MAX(id), 0) AS max_id FROM order_links"
                " WHERE trade_id=? AND account_id=?",
                (int(trade_id), account_id),
            )
            max_link_id = int(link_row["max_id"]) if link_row is not None else 0
            prev_floor = int(row["reentry_link_floor_id"] or 0)
            next_floor = max(prev_floor, max_link_id)

            ack_items: list[str] = []
            raw_ack = row["reentry_ack_evidence"]
            if raw_ack:
                try:
                    parsed = json.loads(str(raw_ack))
                    if isinstance(parsed, list):
                        ack_items = [str(item) for item in parsed if str(item)]
                except (TypeError, ValueError):
                    ack_items = []
            current_evidence = row["own_protective_evidence"]
            if current_evidence:
                ev_str = str(current_evidence).strip()
                if ev_str and ev_str not in ack_items:
                    ack_items.append(ev_str)
            ack_json = json.dumps(ack_items) if ack_items else None

            gen_row = await _conn_fetchone(
                conn,
                "SELECT COALESCE(MAX(generation), -1) AS max_gen FROM reentry_prompts"
                " WHERE account_id=? AND symbol=? AND pos_side=? AND trade_id=?",
                (account_id, symbol, pos_side, int(trade_id)),
            )
            max_prompt_gen = int(gen_row["max_gen"]) if gen_row is not None else -1
            next_reentry_gen = max(int(row["reentry_generation"] or 0) + 1, max_prompt_gen + 1)

            rowcount, _ = await _conn_execute(
                conn,
                "UPDATE sync_basis SET external_close_blocked=0, external_close_reason=NULL,"
                " own_protective_filled=0, own_protective_cause=NULL,"
                " own_protective_evidence=NULL, zero_target=0, issued_target=NULL,"
                " last_observed_qty='0', reentry_link_floor_id=?, reentry_ack_evidence=?,"
                " reentry_generation=?, reentry_prompted_trade_id=?,"
                " updated_at=?"
                " WHERE account_id=? AND symbol=? AND pos_side=? AND episode_trade_id=?",
                (
                    next_floor,
                    ack_json,
                    next_reentry_gen,
                    int(trade_id),
                    now,
                    account_id,
                    symbol,
                    pos_side,
                    int(trade_id),
                ),
            )
            if rowcount > 0:
                await _conn_execute(
                    conn,
                    "UPDATE reentry_prompts SET status='CONFIRMED',"
                    " decided_at=COALESCE(decided_at, ?)"
                    " WHERE account_id=? AND symbol=? AND pos_side=? AND trade_id=?"
                    " AND status='PENDING'",
                    (now, account_id, symbol, pos_side, int(trade_id)),
                )
            return rowcount > 0

    async def rearm_external_close(
        self,
        account_id: str,
        symbol: str,
        pos_side: str,
        trade_id: int,
    ) -> bool:
        """Core persistence seam for a separately confirmed operator re-arm."""
        key = (account_id, symbol, pos_side)
        cache = getattr(self.db, "_sync_basis_cache", None)
        rowcount, _ = await self.db.execute_write(
            "UPDATE sync_basis SET external_close_blocked=0, external_close_reason=NULL,"
            " last_observed_qty='0', updated_at=?"
            " WHERE account_id=? AND symbol=? AND pos_side=? AND episode_trade_id=?"
            " AND external_close_blocked<>0",
            (_now_iso(), account_id, symbol, pos_side, trade_id),
            _skip_cache_invalidation=True,
            _on_commit=(lambda: cache.invalidate_key(key)) if cache is not None else None,
        )
        return rowcount > 0


def _parse_utc(value: Any) -> datetime:
    if isinstance(value, datetime):
        dt = value
    else:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


@dataclass(frozen=True, slots=True)
class ReentryPromptRecord:
    """Durable single-use operator confirmation record for a Re-Entry Prompt."""

    token: str
    account_id: str
    telegram_user_id: int | None
    symbol: str
    pos_side: str
    trade_id: int
    generation: int
    cause: str
    status: str
    leader_entry: str | None
    leader_sl: str | None
    leader_tp: str | None
    deposit_share: str | None
    created_at: datetime
    expires_at: datetime
    decided_at: datetime | None = None
    decided_by: int | None = None


def _row_to_reentry_prompt(row: Row) -> ReentryPromptRecord:
    return ReentryPromptRecord(
        token=str(row["token"]),
        account_id=str(row["account_id"]),
        telegram_user_id=(
            None if row["telegram_user_id"] is None else int(row["telegram_user_id"])
        ),
        symbol=str(row["symbol"]),
        pos_side=str(row["pos_side"]),
        trade_id=int(row["trade_id"]),
        generation=int(row["generation"]),
        cause=str(row["cause"]),
        status=str(row["status"]),
        leader_entry=None if row["leader_entry"] is None else str(row["leader_entry"]),
        leader_sl=None if row["leader_sl"] is None else str(row["leader_sl"]),
        leader_tp=None if row["leader_tp"] is None else str(row["leader_tp"]),
        deposit_share=None if row["deposit_share"] is None else str(row["deposit_share"]),
        created_at=_parse_utc(row["created_at"]),
        expires_at=_parse_utc(row["expires_at"]),
        decided_at=None if row["decided_at"] is None else _parse_utc(row["decided_at"]),
        decided_by=None if row["decided_by"] is None else int(row["decided_by"]),
    )


class ReentryPromptRepo:
    """Durable dedup & atomic single-use confirmation store for Re-Entry Prompts."""

    DEFAULT_TTL_SECONDS = 600

    def __init__(self, db: Database) -> None:
        self.db = db

    async def get(self, token: str) -> ReentryPromptRecord | None:
        row = await self.db.fetchone("SELECT * FROM reentry_prompts WHERE token=?", (str(token),))
        return None if row is None else _row_to_reentry_prompt(row)

    async def latest_for_leg(
        self, account_id: str, symbol: str, pos_side: str, trade_id: int
    ) -> ReentryPromptRecord | None:
        row = await self.db.fetchone(
            "SELECT * FROM reentry_prompts"
            " WHERE account_id=? AND symbol=? AND pos_side=? AND trade_id=?"
            " ORDER BY generation DESC LIMIT 1",
            (account_id, symbol, pos_side, int(trade_id)),
        )
        return None if row is None else _row_to_reentry_prompt(row)

    async def pending_for_account(
        self, account_id: str, *, now: datetime | None = None
    ) -> list[ReentryPromptRecord]:
        cutoff = _parse_utc(now) if now is not None else datetime.now(UTC)
        rows = await self.db.fetchall(
            "SELECT * FROM reentry_prompts WHERE account_id=? AND status='PENDING'"
            " ORDER BY created_at DESC",
            (account_id,),
        )
        result: list[ReentryPromptRecord] = []
        for row in rows:
            record = _row_to_reentry_prompt(row)
            if record.expires_at > cutoff:
                result.append(record)
        return result

    async def create_if_absent(
        self,
        *,
        account_id: str,
        symbol: str,
        pos_side: str,
        trade_id: int,
        generation: int,
        cause: str,
        ttl_seconds: int = DEFAULT_TTL_SECONDS,
        telegram_user_id: int | None = None,
        leader_entry: str | None = None,
        leader_sl: str | None = None,
        leader_tp: str | None = None,
        deposit_share: str | None = None,
        now: datetime | None = None,
    ) -> tuple[ReentryPromptRecord, bool]:
        """Atomically create at most one prompt per (account, symbol, side, trade, generation)."""
        if ttl_seconds <= 0:
            raise ValueError("ttl_seconds must be positive")
        now_dt = _parse_utc(now) if now is not None else datetime.now(UTC)
        created_iso = now_dt.isoformat()
        expires_iso = (now_dt + timedelta(seconds=int(ttl_seconds))).isoformat()
        cause_norm = str(cause).strip().upper() or "SL"

        async with self.db.transaction() as conn:
            existing = await _conn_fetchone(
                conn,
                "SELECT * FROM reentry_prompts"
                " WHERE account_id=? AND symbol=? AND pos_side=? AND trade_id=? AND generation=?",
                (account_id, symbol, pos_side, int(trade_id), int(generation)),
            )
            if existing is not None:
                return _row_to_reentry_prompt(existing), False

            basis_row = await _conn_fetchone(
                conn,
                "SELECT episode_trade_id, reentry_prompted_trade_id FROM sync_basis"
                " WHERE account_id=? AND symbol=? AND pos_side=?",
                (account_id, symbol, pos_side),
            )
            if (
                basis_row is not None
                and basis_row["episode_trade_id"] is not None
                and int(basis_row["episode_trade_id"]) == int(trade_id)
                and basis_row["reentry_prompted_trade_id"] is not None
                and int(basis_row["reentry_prompted_trade_id"]) == int(trade_id)
            ):
                prior = await _conn_fetchone(
                    conn,
                    "SELECT * FROM reentry_prompts"
                    " WHERE account_id=? AND symbol=? AND pos_side=? AND trade_id=?"
                    " ORDER BY generation DESC LIMIT 1",
                    (account_id, symbol, pos_side, int(trade_id)),
                )
                if prior is not None:
                    return _row_to_reentry_prompt(prior), False

            resolved_user_id = telegram_user_id
            if resolved_user_id is None:
                owner = await _conn_fetchone(
                    conn,
                    "SELECT telegram_user_id FROM telegram_users WHERE account_id=?",
                    (account_id,),
                )
                if owner is not None:
                    resolved_user_id = int(owner["telegram_user_id"])

            token = secrets.token_urlsafe(12)
            await _conn_execute(
                conn,
                "INSERT INTO reentry_prompts("
                "token, account_id, telegram_user_id, symbol, pos_side, trade_id, generation,"
                " cause, status, leader_entry, leader_sl, leader_tp, deposit_share,"
                " created_at, expires_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'PENDING', ?, ?, ?, ?, ?, ?)",
                (
                    token,
                    account_id,
                    resolved_user_id,
                    symbol,
                    pos_side,
                    int(trade_id),
                    int(generation),
                    cause_norm,
                    leader_entry,
                    leader_sl,
                    leader_tp,
                    deposit_share,
                    created_iso,
                    expires_iso,
                ),
            )
            await _conn_execute(
                conn,
                "UPDATE sync_basis SET reentry_prompted_trade_id=?, updated_at=?"
                " WHERE account_id=? AND symbol=? AND pos_side=? AND episode_trade_id=?",
                (int(trade_id), created_iso, account_id, symbol, pos_side, int(trade_id)),
            )
            created = await _conn_fetchone(
                conn,
                "SELECT * FROM reentry_prompts WHERE token=?",
                (token,),
            )
            if created is None:
                raise RuntimeError("reentry prompt disappeared after insert")
            return _row_to_reentry_prompt(created), True

    async def consume(
        self,
        token: str,
        *,
        user_id: int,
        new_status: str,
        now: datetime | None = None,
    ) -> ReentryPromptRecord | None:
        """Atomically consume one PENDING, unexpired prompt for an authorized user."""
        if new_status not in {"CONFIRMED", "SKIPPED"}:
            raise ValueError("new_status must be CONFIRMED or SKIPPED")
        now_dt = _parse_utc(now) if now is not None else datetime.now(UTC)
        now_iso = now_dt.isoformat()
        async with self.db.transaction() as conn:
            row = await _conn_fetchone(
                conn,
                "SELECT * FROM reentry_prompts WHERE token=?",
                (str(token),),
            )
            if row is None:
                return None
            record = _row_to_reentry_prompt(row)
            if record.telegram_user_id is not None and record.telegram_user_id != int(user_id):
                return None
            if record.status != "PENDING":
                return None
            if record.expires_at <= now_dt:
                await _conn_execute(
                    conn,
                    "UPDATE reentry_prompts SET status='EXPIRED', decided_at=?"
                    " WHERE token=? AND status='PENDING'",
                    (now_iso, record.token),
                )
                return None
            rowcount, _ = await _conn_execute(
                conn,
                "UPDATE reentry_prompts SET status=?, decided_at=?, decided_by=?"
                " WHERE token=? AND status='PENDING'",
                (new_status, now_iso, int(user_id), record.token),
            )
            if rowcount != 1:
                return None
            updated = await _conn_fetchone(
                conn,
                "SELECT * FROM reentry_prompts WHERE token=?",
                (record.token,),
            )
            return None if updated is None else _row_to_reentry_prompt(updated)

    async def create_refresh_prompt(
        self,
        *,
        account_id: str,
        symbol: str,
        pos_side: str,
        trade_id: int,
        min_generation: int = 0,
        cause: str,
        ttl_seconds: int = DEFAULT_TTL_SECONDS,
        telegram_user_id: int | None = None,
        leader_entry: str | None = None,
        leader_sl: str | None = None,
        leader_tp: str | None = None,
        deposit_share: str | None = None,
        allow_after_skip: bool = False,
        reuse_pending_if_unchanged: bool = True,
        now: datetime | None = None,
    ) -> tuple[ReentryPromptRecord, bool]:
        """Atomically issue a fresh prompt generation for refreshed terms or manual /reentry."""
        if ttl_seconds <= 0:
            raise ValueError("ttl_seconds must be positive")
        now_dt = _parse_utc(now) if now is not None else datetime.now(UTC)
        created_iso = now_dt.isoformat()
        expires_iso = (now_dt + timedelta(seconds=int(ttl_seconds))).isoformat()
        cause_norm = str(cause).strip().upper() or "SL"

        async with self.db.transaction() as conn:
            prior_row = await _conn_fetchone(
                conn,
                "SELECT * FROM reentry_prompts"
                " WHERE account_id=? AND symbol=? AND pos_side=? AND trade_id=?"
                " ORDER BY generation DESC LIMIT 1",
                (account_id, symbol, pos_side, int(trade_id)),
            )
            prior = None if prior_row is None else _row_to_reentry_prompt(prior_row)
            if prior is not None:
                if prior.status == "SKIPPED" and not allow_after_skip:
                    return prior, False
                if prior.status == "PENDING":
                    if prior.expires_at > now_dt:
                        same_terms = (
                            prior.leader_entry == leader_entry
                            and prior.leader_sl == leader_sl
                            and prior.leader_tp == leader_tp
                            and prior.deposit_share == deposit_share
                        )
                        if reuse_pending_if_unchanged and same_terms:
                            return prior, False
                        if not allow_after_skip:
                            return prior, False
                    await _conn_execute(
                        conn,
                        "UPDATE reentry_prompts SET status='EXPIRED', decided_at=?"
                        " WHERE token=? AND status='PENDING'",
                        (created_iso, prior.token),
                    )

            next_generation = max(int(min_generation), (prior.generation + 1) if prior else 0)
            resolved_user_id = telegram_user_id
            if resolved_user_id is None:
                owner = await _conn_fetchone(
                    conn,
                    "SELECT telegram_user_id FROM telegram_users WHERE account_id=?",
                    (account_id,),
                )
                if owner is not None:
                    resolved_user_id = int(owner["telegram_user_id"])

            token = secrets.token_urlsafe(12)
            await _conn_execute(
                conn,
                "INSERT INTO reentry_prompts("
                "token, account_id, telegram_user_id, symbol, pos_side, trade_id, generation,"
                " cause, status, leader_entry, leader_sl, leader_tp, deposit_share,"
                " created_at, expires_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'PENDING', ?, ?, ?, ?, ?, ?)",
                (
                    token,
                    account_id,
                    resolved_user_id,
                    symbol,
                    pos_side,
                    int(trade_id),
                    int(next_generation),
                    cause_norm,
                    leader_entry,
                    leader_sl,
                    leader_tp,
                    deposit_share,
                    created_iso,
                    expires_iso,
                ),
            )
            await _conn_execute(
                conn,
                "UPDATE sync_basis SET reentry_prompted_trade_id=?, updated_at=?"
                " WHERE account_id=? AND symbol=? AND pos_side=? AND episode_trade_id=?",
                (int(trade_id), created_iso, account_id, symbol, pos_side, int(trade_id)),
            )
            created = await _conn_fetchone(
                conn,
                "SELECT * FROM reentry_prompts WHERE token=?",
                (token,),
            )
            if created is None:
                raise RuntimeError("reentry prompt disappeared after refresh insert")
            return _row_to_reentry_prompt(created), True

    async def mark_expired(self, token: str, *, now: datetime | None = None) -> bool:
        now_iso = (_parse_utc(now) if now is not None else datetime.now(UTC)).isoformat()
        rowcount, _ = await self.db.execute_write(
            "UPDATE reentry_prompts SET status='EXPIRED', decided_at=?"
            " WHERE token=? AND status='PENDING'",
            (now_iso, str(token)),
        )
        return rowcount == 1


__all__ = [
    "CommandRepo",
    "CopyTradeRepo",
    "MasterEventRepo",
    "NonceStore",
    "OrderLinkRepo",
    "ReentryPromptRecord",
    "ReentryPromptRepo",
    "SyncBasisRepo",
]
