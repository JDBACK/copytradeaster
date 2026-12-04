"""PentagonStream loader, Mainnet REST helpers, isolated DB prep, and GTX maker retries."""

from __future__ import annotations

import asyncio
import contextlib
import os
import re
import sys
import time
from decimal import Decimal as D
from pathlib import Path
from typing import Any

import httpx
from _mainnet_e2e_guards import (
    FOLLOWER_ID,
    MAINNET_REST_URL,
    MAINNET_TRADING_CHAIN_ID,
    OWNER_TG_ID,
    PENTAGON_SRC,
    MainnetAgentCreds,
    enforce_qty_cap,
    round_tick,
    validate_isolated_db_path,
)

from copytradeaster.aster.trading_api import AsterClient, AsterError, PlaceOrderRequest
from copytradeaster.credentials.service import SqliteCredentials
from copytradeaster.domain.models import PosSide, RiskPolicy, Side
from copytradeaster.storage.database import Database
from copytradeaster.storage.repositories import SettingsRepo, TelegramUserRepo


# ---------------------------------------------------------------------------
# PentagonStream import + Mainnet REST helpers
# ---------------------------------------------------------------------------
def _import_pentagonstream():
    if not PENTAGON_SRC.exists():
        raise FileNotFoundError(f"pentagonstream src not found at {PENTAGON_SRC}")
    src_str = str(PENTAGON_SRC)
    if src_str not in sys.path:
        sys.path.insert(0, src_str)
    from pentagonstream.models import MarginMode, PositionData, PositionSnapshot, ScreenState
    from pentagonstream.models import Side as PentagonSide
    from pentagonstream.signal_bridge import SignalBridgePublisher, select_bridge_positions
    from pentagonstream.state import PositionTracker

    return (
        MarginMode,
        PositionData,
        PositionSnapshot,
        ScreenState,
        PentagonSide,
        SignalBridgePublisher,
        select_bridge_positions,
        PositionTracker,
    )


async def _fetch_live_mark(http: httpx.AsyncClient, symbol: str) -> D:
    resp = await http.get(
        f"{MAINNET_REST_URL}/fapi/v3/premiumIndex",
        params={"symbol": symbol},
    )
    resp.raise_for_status()
    return D(str(resp.json()["markPrice"]))


async def _fetch_book_ticker(http: httpx.AsyncClient, symbol: str) -> tuple[D, D]:
    for path in ("/fapi/v1/ticker/bookTicker", "/fapi/v3/ticker/bookTicker"):
        try:
            resp = await http.get(f"{MAINNET_REST_URL}{path}", params={"symbol": symbol})
            resp.raise_for_status()
            data = resp.json()
            bid = D(str(data["bidPrice"]))
            ask = D(str(data["askPrice"]))
            if bid > 0 and ask > 0:
                return bid, ask
        except Exception:
            continue
    raise RuntimeError(f"Failed to fetch bookTicker for {symbol}")


async def _find_pos(client: AsterClient, account_id: str, symbol: str, side: PosSide):
    for p in await client.position_risk(account_id, symbol):
        if p.symbol == symbol and p.position_side == side and p.position_amt != 0:
            return p
    return None


async def _leg_orders(
    client: AsterClient, account_id: str, symbol: str, side: PosSide, order_type: str
) -> list:
    return [
        o
        for o in await client.open_orders(account_id, symbol)
        if o.position_side == side and o.type == order_type and o.client_order_id.startswith("ct")
    ]


async def _fetch_order_fills(
    client: AsterClient,
    account_id: str,
    symbol: str,
    *,
    start_ms: int,
    order_id: int | None = None,
    retries: int = 3,
) -> list[Any]:
    for attempt in range(max(1, retries)):
        trades = await client.user_trades(account_id, symbol, start_time=start_ms, limit=1000)
        matched = (
            trades if order_id is None else [t for t in trades if int(t.order_id) == int(order_id)]
        )
        if matched or order_id is None or attempt == retries - 1:
            return matched
        await asyncio.sleep(0.5)
    return []


def _summarize_fills(fills: list[Any]) -> dict[str, Any]:
    if not fills:
        return {
            "fill_count": 0,
            "qty": "0",
            "quote_qty": "0",
            "avg_price": "0",
            "commission": "0",
            "commission_asset": "USDT",
            "realized_pnl": "0",
        }
    total_qty = sum((D(str(f.qty)) for f in fills), D("0"))
    total_quote = sum((D(str(f.quote_qty)) for f in fills), D("0"))
    total_comm = sum((D(str(f.commission)) for f in fills), D("0"))
    total_rpnl = sum((D(str(f.realized_pnl)) for f in fills), D("0"))
    avg_px = (total_quote / total_qty) if total_qty > 0 else D(str(fills[-1].price))
    return {
        "fill_count": len(fills),
        "qty": format(total_qty, "f"),
        "quote_qty": format(total_quote.quantize(D("0.0001")), "f"),
        "avg_price": format(avg_px.quantize(D("0.01")), "f"),
        "commission": format(total_comm, "f"),
        "commission_asset": str(fills[0].commission_asset),
        "realized_pnl": format(total_rpnl, "f"),
    }


async def _prepare_isolated_mainnet_db(
    db_path: Path,
    encryption_key_bytes: bytes,
    creds: MainnetAgentCreds,
) -> None:
    """Create a fresh 0600 isolated SQLite DB containing ONLY our Mainnet follower."""
    resolved = validate_isolated_db_path(db_path)
    for suffix in ("", "-wal", "-shm"):
        candidate = Path(f"{resolved}{suffix}")
        if candidate.exists():
            candidate.unlink()

    resolved.parent.mkdir(parents=True, exist_ok=True)
    db = Database(resolved)
    await db.connect()
    try:
        await db.migrate()
        store = SqliteCredentials(
            db,
            encryption_key_bytes,
            trading_chain_id=MAINNET_TRADING_CHAIN_ID,
        )
        await store.import_identity(
            account_id=FOLLOWER_ID,
            user=creds.user_address,
            signer_private_key_hex=creds.signer_key,
            role="follower",
            label=FOLLOWER_ID,
        )
        await SettingsRepo(db).upsert_policy(
            RiskPolicy(
                risk_percent=D("0.01"),
                max_leverage=50,
                max_entry_deviation_pct=D("0.10"),
                enabled=True,
                allow_new_entries=True,
            ),
            FOLLOWER_ID,
        )
        await TelegramUserRepo(db).upsert(
            OWNER_TG_ID,
            OWNER_TG_ID,
            role="USER",
            account_id=FOLLOWER_ID,
            notifications_enabled=True,
            access_enabled=True,
        )
    finally:
        await db.close()

    if os.name == "posix":
        for suffix in ("", "-wal", "-shm"):
            candidate = Path(f"{resolved}{suffix}")
            if candidate.exists():
                os.chmod(candidate, 0o600)


async def _place_gtx_with_retries(
    client: AsterClient,
    pub_http: httpx.AsyncClient,
    account_id: str,
    *,
    symbol: str,
    side: Side,
    pos_side: PosSide,
    quantity: D,
    tick_size: D,
    max_attempts: int = 12,
    per_attempt_timeout_s: float = 5.0,
    total_timeout_s: float = 45.0,
    repeg_drift_s: float = 1.2,
    allow_market_fallback: bool = False,
) -> dict[str, Any]:
    """Place a Post-Only (GTX) limit order at top-of-book with active drift re-peg."""
    enforce_qty_cap(symbol, quantity)
    started = time.perf_counter()
    overall_deadline = time.monotonic() + total_timeout_s
    attempts_log: list[dict[str, Any]] = []
    filled_order = None

    for attempt in range(1, max_attempts + 1):
        if time.monotonic() >= overall_deadline:
            break
        bid, ask = await _fetch_book_ticker(pub_http, symbol)
        raw_px = bid if side == Side.BUY else ask
        px = round_tick(raw_px, tick_size, down=(side == Side.BUY))
        if side == Side.BUY and px >= ask:
            px = round_tick(ask - tick_size, tick_size, down=True)
        if side == Side.SELL and px <= bid:
            px = round_tick(bid + tick_size, tick_size, down=False)

        coid = f"mnet-gtx-{side.value.lower()}-{attempt}-{time.time_ns()}"[:36]
        try:
            placed = await client.place_order(
                account_id,
                PlaceOrderRequest(
                    symbol=symbol,
                    side=side,
                    type="LIMIT",
                    quantity=quantity,
                    price=px,
                    position_side=pos_side,
                    time_in_force="GTX",
                    new_client_order_id=coid,
                    new_order_resp_type="RESULT",
                ),
            )
        except AsterError as exc:
            attempts_log.append(
                {
                    "attempt": attempt,
                    "price": format(px, "f"),
                    "bid": format(bid, "f"),
                    "ask": format(ask, "f"),
                    "error_code": exc.code,
                }
            )
            if exc.code == -5022:
                await asyncio.sleep(0.25)
                continue
            raise

        attempt_rec: dict[str, Any] = {
            "attempt": attempt,
            "order_id": int(placed.order_id),
            "price": format(px, "f"),
            "bid": format(bid, "f"),
            "ask": format(ask, "f"),
            "initial_status": placed.status,
        }
        attempts_log.append(attempt_rec)
        if placed.status == "FILLED":
            filled_order = placed
            break
        if placed.status in {"EXPIRED", "CANCELED", "REJECTED"}:
            await asyncio.sleep(0.25)
            continue

        attempt_deadline = min(time.monotonic() + per_attempt_timeout_s, overall_deadline)
        drift_since: float | None = None
        while time.monotonic() < attempt_deadline:
            await asyncio.sleep(0.4)
            queried = await client.query_order(
                account_id, symbol, orig_client_order_id=placed.client_order_id
            )
            if queried is not None and queried.status == "FILLED":
                filled_order = queried
                break
            if queried is not None and queried.status in {"EXPIRED", "CANCELED", "REJECTED"}:
                break
            live_bid, live_ask = await _fetch_book_ticker(pub_http, symbol)
            drifted = (side == Side.BUY and live_bid > px) or (side == Side.SELL and live_ask < px)
            now_mono = time.monotonic()
            if drifted:
                if drift_since is None:
                    drift_since = now_mono
                elif (now_mono - drift_since) >= repeg_drift_s:
                    attempt_rec["repeg_reason"] = (
                        f"book_drift bid={format(live_bid, 'f')} ask={format(live_ask, 'f')}"
                    )
                    break
            else:
                drift_since = None
        if filled_order is not None:
            break

        # Cancel resting unfilled GTX cleanly (checking race where it just filled).
        with contextlib.suppress(AsterError):
            await client.cancel_order(
                account_id, symbol, orig_client_order_id=placed.client_order_id
            )
        post_cancel = await client.query_order(
            account_id, symbol, orig_client_order_id=placed.client_order_id
        )
        if post_cancel is not None and post_cancel.status == "FILLED":
            filled_order = post_cancel
            break
        if post_cancel is not None and post_cancel.executed_qty > 0:
            filled_order = post_cancel
            break

    used_market_fallback = False
    if filled_order is None and allow_market_fallback:
        live_pos = await _find_pos(client, account_id, symbol, pos_side)
        rem_qty = abs(live_pos.position_amt) if live_pos is not None else quantity
        if rem_qty > 0:
            used_market_fallback = True
            filled_order = await client.place_order(
                account_id,
                PlaceOrderRequest(
                    symbol=symbol,
                    side=side,
                    type="MARKET",
                    quantity=rem_qty,
                    position_side=pos_side,
                    new_client_order_id=f"mnet-gtx-fb-{time.time_ns()}"[:36],
                    new_order_resp_type="RESULT",
                ),
            )

    elapsed_ms = round((time.perf_counter() - started) * 1000.0, 1)
    return {
        "filled": filled_order is not None and filled_order.executed_qty > 0,
        "order_id": int(filled_order.order_id) if filled_order is not None else None,
        "client_order_id": filled_order.client_order_id if filled_order is not None else None,
        "status": filled_order.status if filled_order is not None else "UNFILLED",
        "avg_price": format(filled_order.avg_price, "f") if filled_order is not None else None,
        "executed_qty": (
            format(filled_order.executed_qty, "f") if filled_order is not None else "0"
        ),
        "used_market_fallback": used_market_fallback,
        "fill_time_ms": elapsed_ms,
        "attempts": attempts_log,
    }


def _parse_ip_whitelist(raw: str | list[str] | None) -> list[str]:
    if raw is None:
        return []
    if isinstance(raw, list):
        tokens = [str(item).strip() for item in raw]
    else:
        tokens = re.split(r"[\s,]+", str(raw).strip())
    return [tok for tok in tokens if tok]
