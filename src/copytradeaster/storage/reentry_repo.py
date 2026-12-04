"""Durable single-use operator confirmation store for Re-Entry Prompts."""

from __future__ import annotations

import secrets
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from aiosqlite import Row

from copytradeaster.domain.coercion import as_utc_datetime
from copytradeaster.storage import sql_helpers as _sh

_INSERT_PROMPT = (
    "INSERT INTO reentry_prompts(token, account_id, telegram_user_id, symbol, pos_side,"
    " trade_id, generation, cause, status, leader_entry, leader_sl, leader_tp,"
    " deposit_share, created_at, expires_at)"
    " VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'PENDING', ?, ?, ?, ?, ?, ?)"
)
_SET_PROMPTED_SQL = (
    "UPDATE sync_basis SET reentry_prompted_trade_id=?, updated_at=?"
    " WHERE account_id=? AND symbol=? AND pos_side=? AND episode_trade_id=?"
)
_LATEST_LEG_SQL = (
    "SELECT * FROM reentry_prompts"
    " WHERE account_id=? AND symbol=? AND pos_side=? AND trade_id=?"
    " ORDER BY generation DESC LIMIT 1"
)


def _require_utc(value: Any) -> datetime:
    parsed = as_utc_datetime(value)
    if parsed is None:
        raise ValueError(f"invalid UTC timestamp: {value!r}")
    return parsed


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


def _row_to_prompt(row: Row) -> ReentryPromptRecord:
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
        created_at=_require_utc(row["created_at"]),
        expires_at=_require_utc(row["expires_at"]),
        decided_at=None if row["decided_at"] is None else _require_utc(row["decided_at"]),
        decided_by=None if row["decided_by"] is None else int(row["decided_by"]),
    )


class ReentryPromptRepo(_sh.Repo):
    """Durable dedup and atomic single-use confirmation store for Re-Entry Prompts."""

    DEFAULT_TTL_SECONDS = 600

    async def get(self, token: str) -> ReentryPromptRecord | None:
        row = await self._one("SELECT * FROM reentry_prompts WHERE token=?", (str(token),))
        return None if row is None else _row_to_prompt(row)

    async def latest_for_leg(
        self, account_id: str, symbol: str, pos_side: str, trade_id: int
    ) -> ReentryPromptRecord | None:
        row = await self._one(_LATEST_LEG_SQL, (account_id, symbol, pos_side, int(trade_id)))
        return None if row is None else _row_to_prompt(row)

    async def pending_for_account(
        self, account_id: str, *, now: datetime | None = None
    ) -> list[ReentryPromptRecord]:
        cutoff = _require_utc(now) if now is not None else datetime.now(UTC)
        rows = await self._all(
            "SELECT * FROM reentry_prompts WHERE account_id=? AND status='PENDING'"
            " ORDER BY created_at DESC",
            (account_id,),
        )
        return [rec for r in rows if (rec := _row_to_prompt(r)).expires_at > cutoff]

    async def _insert_prompt(
        self,
        conn: Any,
        *,
        account_id: str,
        telegram_user_id: int | None,
        symbol: str,
        pos_side: str,
        trade_id: int,
        generation: int,
        cause: str,
        leader_entry: str | None,
        leader_sl: str | None,
        leader_tp: str | None,
        deposit_share: str | None,
        created_iso: str,
        expires_iso: str,
    ) -> ReentryPromptRecord:
        uid = telegram_user_id
        if uid is None:
            owner = await _sh._conn_fetchone(
                conn,
                "SELECT telegram_user_id FROM telegram_users WHERE account_id=?",
                (account_id,),
            )
            if owner is not None:
                uid = int(owner["telegram_user_id"])
        token = secrets.token_urlsafe(12)
        await _sh._conn_execute(
            conn,
            _INSERT_PROMPT,
            (
                token,
                account_id,
                uid,
                symbol,
                pos_side,
                int(trade_id),
                int(generation),
                cause,
                leader_entry,
                leader_sl,
                leader_tp,
                deposit_share,
                created_iso,
                expires_iso,
            ),
        )
        await _sh._conn_execute(
            conn,
            _SET_PROMPTED_SQL,
            (int(trade_id), created_iso, account_id, symbol, pos_side, int(trade_id)),
        )
        created = await _sh._conn_fetchone(
            conn, "SELECT * FROM reentry_prompts WHERE token=?", (token,)
        )
        if created is None:
            raise RuntimeError("reentry prompt disappeared after insert")
        return _row_to_prompt(created)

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
        _sh.ensure(ttl_seconds > 0, "ttl_seconds must be positive")
        now_dt = _require_utc(now) if now is not None else datetime.now(UTC)
        created_iso = now_dt.isoformat()
        expires_iso = (now_dt + timedelta(seconds=int(ttl_seconds))).isoformat()
        cause_norm = str(cause).strip().upper() or "SL"
        leg = (account_id, symbol, pos_side, int(trade_id))

        async with self.db.transaction() as conn:
            existing = await _sh._conn_fetchone(
                conn,
                "SELECT * FROM reentry_prompts WHERE account_id=? AND symbol=? AND pos_side=?"
                " AND trade_id=? AND generation=?",
                (*leg, int(generation)),
            )
            if existing is not None:
                return _row_to_prompt(existing), False
            basis = await _sh._conn_fetchone(
                conn,
                "SELECT episode_trade_id, reentry_prompted_trade_id FROM sync_basis"
                " WHERE account_id=? AND symbol=? AND pos_side=?",
                (account_id, symbol, pos_side),
            )
            if (
                basis is not None
                and basis["episode_trade_id"] is not None
                and int(basis["episode_trade_id"]) == int(trade_id)
                and basis["reentry_prompted_trade_id"] is not None
                and int(basis["reentry_prompted_trade_id"]) == int(trade_id)
            ):
                prior = await _sh._conn_fetchone(conn, _LATEST_LEG_SQL, leg)
                if prior is not None:
                    return _row_to_prompt(prior), False
            rec = await self._insert_prompt(
                conn,
                account_id=account_id,
                telegram_user_id=telegram_user_id,
                symbol=symbol,
                pos_side=pos_side,
                trade_id=trade_id,
                generation=generation,
                cause=cause_norm,
                leader_entry=leader_entry,
                leader_sl=leader_sl,
                leader_tp=leader_tp,
                deposit_share=deposit_share,
                created_iso=created_iso,
                expires_iso=expires_iso,
            )
            return rec, True

    async def consume(
        self, token: str, *, user_id: int, new_status: str, now: datetime | None = None
    ) -> ReentryPromptRecord | None:
        """Atomically consume one PENDING, unexpired prompt for an authorized user."""
        _sh.ensure(new_status in {"CONFIRMED", "SKIPPED"}, "new_status must be CONFIRMED/SKIPPED")
        now_dt = _require_utc(now) if now is not None else datetime.now(UTC)
        now_iso = now_dt.isoformat()
        async with self.db.transaction() as conn:
            row = await _sh._conn_fetchone(
                conn, "SELECT * FROM reentry_prompts WHERE token=?", (str(token),)
            )
            if row is None:
                return None
            rec = _row_to_prompt(row)
            if rec.telegram_user_id is not None and rec.telegram_user_id != int(user_id):
                return None
            if rec.status != "PENDING":
                return None
            if rec.expires_at <= now_dt:
                await _sh._conn_execute(
                    conn,
                    "UPDATE reentry_prompts SET status='EXPIRED', decided_at=?"
                    " WHERE token=? AND status='PENDING'",
                    (now_iso, rec.token),
                )
                return None
            rc, _ = await _sh._conn_execute(
                conn,
                "UPDATE reentry_prompts SET status=?, decided_at=?, decided_by=?"
                " WHERE token=? AND status='PENDING'",
                (new_status, now_iso, int(user_id), rec.token),
            )
            if rc != 1:
                return None
            upd = await _sh._conn_fetchone(
                conn, "SELECT * FROM reentry_prompts WHERE token=?", (rec.token,)
            )
            return None if upd is None else _row_to_prompt(upd)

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
        _sh.ensure(ttl_seconds > 0, "ttl_seconds must be positive")
        now_dt = _require_utc(now) if now is not None else datetime.now(UTC)
        created_iso = now_dt.isoformat()
        expires_iso = (now_dt + timedelta(seconds=int(ttl_seconds))).isoformat()
        cause_norm = str(cause).strip().upper() or "SL"

        async with self.db.transaction() as conn:
            prior_row = await _sh._conn_fetchone(
                conn, _LATEST_LEG_SQL, (account_id, symbol, pos_side, int(trade_id))
            )
            prior = None if prior_row is None else _row_to_prompt(prior_row)
            if prior is not None:
                if prior.status == "SKIPPED" and not allow_after_skip:
                    return prior, False
                if prior.status == "PENDING":
                    if prior.expires_at > now_dt:
                        same = (
                            prior.leader_entry == leader_entry
                            and prior.leader_sl == leader_sl
                            and prior.leader_tp == leader_tp
                            and prior.deposit_share == deposit_share
                        )
                        if (reuse_pending_if_unchanged and same) or not allow_after_skip:
                            return prior, False
                    await _sh._conn_execute(
                        conn,
                        "UPDATE reentry_prompts SET status='EXPIRED', decided_at=?"
                        " WHERE token=? AND status='PENDING'",
                        (created_iso, prior.token),
                    )
            next_gen = max(int(min_generation), (prior.generation + 1) if prior else 0)
            rec = await self._insert_prompt(
                conn,
                account_id=account_id,
                telegram_user_id=telegram_user_id,
                symbol=symbol,
                pos_side=pos_side,
                trade_id=trade_id,
                generation=next_gen,
                cause=cause_norm,
                leader_entry=leader_entry,
                leader_sl=leader_sl,
                leader_tp=leader_tp,
                deposit_share=deposit_share,
                created_iso=created_iso,
                expires_iso=expires_iso,
            )
            return rec, True

    async def mark_expired(self, token: str, *, now: datetime | None = None) -> bool:
        now_iso = (_require_utc(now) if now is not None else datetime.now(UTC)).isoformat()
        rc, _ = await self._exec(
            "UPDATE reentry_prompts SET status='EXPIRED', decided_at=?"
            " WHERE token=? AND status='PENDING'",
            (now_iso, str(token)),
        )
        return rc == 1
