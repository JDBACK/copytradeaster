"""Aster V3 futures REST adapter (query-mode signed requests; dry-run never sends HTTP)."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable, Iterable
from decimal import Decimal
from urllib.parse import urlencode

import httpx
from pydantic import BaseModel, ValidationError

from copytradeaster.aster import models as m
from copytradeaster.aster import requests as reqs
from copytradeaster.aster.ports import IdentityProvider, KeyProvider, NonceSource
from copytradeaster.aster.rate_limits import RateLimits
from copytradeaster.aster.requests import GET_MAX_RETRIES as GET_MAX_RETRIES
from copytradeaster.aster.requests import GET_RETRY_BACKOFF_S as GET_RETRY_BACKOFF_S
from copytradeaster.aster.requests import UNKNOWN_ASTER_CODES as UNKNOWN_ASTER_CODES
from copytradeaster.aster.requests import UNKNOWN_CODES as UNKNOWN_CODES
from copytradeaster.aster.requests import UNKNOWN_HTTP_STATUSES as UNKNOWN_HTTP_STATUSES
from copytradeaster.aster.requests import AsterError as AsterError
from copytradeaster.aster.requests import PlaceOrderRequest as PlaceOrderRequest
from copytradeaster.aster.requests import RateLimitError as RateLimitError
from copytradeaster.aster.requests import is_unknown_outcome as is_unknown_outcome
from copytradeaster.aster.signing import prepare_signed_request
from copytradeaster.domain.coercion import decimal_or_none, parse_strict_bool
from copytradeaster.domain.models import PosSide, normalize_margin_type
from copytradeaster.logging_utils import get_logger

log = get_logger(__name__)


class AsterClient:
    """Async Aster V3 Futures REST client."""

    EXCHANGE_INFO_TTL_S = 3600.0
    GET_MAX_RETRIES = GET_MAX_RETRIES
    GET_RETRY_BACKOFF_S = GET_RETRY_BACKOFF_S

    def __init__(
        self,
        http: httpx.AsyncClient,
        base_url: str,
        limiter: RateLimits,
        identities: IdentityProvider,
        keys: KeyProvider,
        nonces: NonceSource,
        dry_run: bool = False,
    ) -> None:
        self._http, self._base_url, self._dry_run = http, base_url.rstrip("/"), dry_run
        self._limiter, self._identities = limiter, identities
        self._keys, self._nonces = keys, nonces
        self._exchange_info: m.ExchangeInfo | None = None
        self._exchange_info_at = 0.0

    async def _send(self, method: str, url: str) -> dict | list:
        try:
            resp = await self._http.request(method, url, content=b"")
        except httpx.TransportError as exc:
            raise reqs.wrap_transport_error(exc) from exc
        body = reqs.safe_json(resp)
        is_neg = isinstance(body, dict) and isinstance(body.get("code"), int) and body["code"] < 0
        if resp.status_code >= 400 or is_neg:
            d = body if isinstance(body, dict) else {}
            code, msg, st = int(d.get("code", 0) or 0), str(d.get("msg", "")), resp.status_code
            if st in (429, 418):
                raise RateLimitError(code or st, msg or "rate limited", st)
            raise AsterError(code, msg, st)
        return body

    async def _with_get_retry(
        self, is_get: bool, label: str, call: Callable[[], Awaitable[dict | list]]
    ) -> dict | list:
        max_attempts = (1 + self.GET_MAX_RETRIES) if is_get else 1
        for attempt in range(max_attempts):
            try:
                return await call()
            except AsterError as exc:
                retry = is_get and attempt + 1 < max_attempts and reqs.is_retryable_get_error(exc)
                if not retry:
                    raise
                delay = self.GET_RETRY_BACKOFF_S[min(attempt, len(self.GET_RETRY_BACKOFF_S) - 1)]
                log.warning(
                    "transient GET retry %s attempt=%d/%d code=%s status=%s",
                    label,
                    attempt + 1,
                    max_attempts,
                    exc.code,
                    exc.http_status,
                )
                if delay > 0:
                    await asyncio.sleep(delay)
        raise AssertionError("unreachable")  # pragma: no cover

    async def _request(
        self, method: str, ep: str, params: dict[str, str], weight: int
    ) -> dict | list:
        qs = f"?{urlencode(list(params.items()))}" if params else ""
        url = f"{self._base_url}/fapi/v3/{ep}{qs}"

        async def _once() -> dict | list:
            await self._limiter.acquire_request(weight)
            return await self._send(method, url)

        return await self._with_get_retry(method.upper() == "GET", f"{method} /fapi/v3/{ep}", _once)

    async def _signed(
        self,
        aid: str,
        method: str,
        path: str,
        params: dict[str, str],
        weight: int,
        is_order: bool = False,
    ) -> dict | list:
        is_get = method.upper() == "GET"
        if self._dry_run and not is_get:
            await self._limiter.acquire_request(weight)
            if is_order:
                await self._limiter.acquire_order(aid)
            log.info("DRY-RUN signed request method=%s path=%s account_id=%s", method, path, aid)
            return {}

        async def _once() -> dict | list:
            await self._limiter.acquire_request(weight)
            if is_order:
                await self._limiter.acquire_order(aid)
            ident = self._identities.identity(aid)
            nonce = await self._nonces.next_nonce(ident.signer)
            _, full = prepare_signed_request(params, ident, self._keys.private_key(aid), nonce)
            body = await self._send(method, f"{self._base_url}{path}?{full}")
            log.debug("signed request method=%s path=%s account_id=%s", method, path, aid)
            return body

        return await self._with_get_retry(is_get, f"{method} {path} account_id={aid}", _once)

    async def _post(self, aid: str, ep: str, params: dict[str, str]) -> dict | list:
        return await self._signed(aid, "POST", f"/fapi/v3/{ep}", params, 1)

    async def _order_req(
        self, aid: str, method: str, params: dict[str, str], is_order: bool = True
    ) -> m.OrderDTO:
        body = await self._signed(aid, method, "/fapi/v3/order", params, 1, is_order=is_order)
        return m.OrderDTO.model_validate(body)

    async def _list[T: BaseModel](
        self,
        dto: type[T],
        aid: str,
        ep: str,
        params: dict[str, str],
        weight: int,
        err_label: str | None = None,
    ) -> list[T]:
        body = await self._signed(aid, "GET", f"/fapi/v3/{ep}", params, weight=weight)
        if err_label is None:
            return [dto.model_validate(x) for x in body]
        err = f"invalid {err_label} response"
        if not isinstance(body, list):
            raise AsterError(-1000, err)
        try:
            return [dto.model_validate(row) for row in body]
        except (ValidationError, ValueError):
            raise AsterError(-1000, err) from None

    async def _bool_flag(self, aid: str, ep: str, key: str, label: str, strict: bool) -> bool:
        body = await self._signed(aid, "GET", f"/fapi/v3/{ep}", {}, 30)
        raw = body.get(key) if isinstance(body, dict) else None
        if strict and type(raw) is bool:
            return raw
        if not strict and raw is not None:
            try:
                return parse_strict_bool(raw)
            except ValueError:
                pass
        raise ValueError(f"invalid {label} mode response")

    async def server_time(self) -> int:
        return int((await self._request("GET", "time", {}, 1))["serverTime"])

    async def exchange_info(self, force: bool = False) -> m.ExchangeInfo:
        now, info = time.monotonic(), self._exchange_info
        if force or info is None or now - self._exchange_info_at > self.EXCHANGE_INFO_TTL_S:
            body = await self._request("GET", "exchangeInfo", {}, 1)
            info = m.ExchangeInfo.model_validate(body)
            self._exchange_info, self._exchange_info_at = info, now
        return info

    async def mark_prices(self, symbols: Iterable[str]) -> dict[str, Decimal]:
        """Unsigned all-symbol mark prices for display quotes only (never trading inputs)."""
        if not (wanted := {s for x in symbols if (s := str(x).strip().upper())}):
            return {}
        body = await self._request("GET", "premiumIndex", {}, 10)
        out: dict[str, Decimal] = {}
        for r in body if isinstance(body, list) else [body]:
            if isinstance(r, dict):
                sym = str(r.get("symbol") or "").strip().upper()
                p = decimal_or_none(str(r.get("markPrice") or ""))
                if sym in wanted and p is not None and p > 0:
                    out[sym] = p
        return out

    async def balance(self, account_id: str) -> list[m.BalanceDTO]:
        return await self._list(m.BalanceDTO, account_id, "balance", {}, 5)

    async def position_risk(
        self, account_id: str, symbol: str | None = None
    ) -> list[m.PositionDTO]:
        p = {"symbol": symbol} if symbol else {}
        return await self._list(m.PositionDTO, account_id, "positionRisk", p, 5)

    async def open_orders(self, account_id: str, symbol: str | None = None) -> list[m.OrderDTO]:
        p, w = ({"symbol": symbol} if symbol else {}), (1 if symbol else 40)
        try:
            return await self._list(m.OrderDTO, account_id, "openOrders", p, w)
        except AsterError as exc:
            # Aster testnet intermittently returns -1000 on openOrders; fall back per symbol.
            if symbol is None or exc.code not in UNKNOWN_ASTER_CODES:
                raise
            log.warning("openOrders fallback account_id=%s symbol=%s", account_id, symbol)
            orders = await self.all_orders(account_id, symbol)
            return [o for o in orders if o.status in {"NEW", "PARTIALLY_FILLED"}]

    async def all_orders(
        self, account_id: str, symbol: str, *, limit: int = 1000
    ) -> list[m.OrderDTO]:
        if not isinstance(symbol, str) or not symbol.strip():
            raise AsterError(-1000, "symbol is required for allOrders")
        if type(limit) is not int or not 1 <= limit <= 1000:
            raise ValueError("allOrders limit must be in [1, 1000]")
        p = {"symbol": symbol.strip(), "limit": str(limit)}
        return await self._list(m.OrderDTO, account_id, "allOrders", p, 5, "allOrders")

    async def query_order_history(
        self, account_id: str, symbol: str, *, orig_client_order_id: str
    ) -> m.OrderDTO | None:
        orders = await self.all_orders(account_id, symbol, limit=1000)
        if matches := [o for o in orders if o.client_order_id == orig_client_order_id]:
            return max(matches, key=lambda o: o.update_time)
        if len(orders) >= 1000:
            raise AsterError(-1000, "allOrders recovery window saturated")
        return None

    async def agent(self, account_id: str) -> m.AgentDTO:
        """Return the typed Agent record matching this account's configured signer."""
        body = await self._signed(account_id, "GET", "/fapi/v3/agent", {}, 5)
        expected = self._identities.identity(account_id).signer.lower()
        for dto in reqs.iter_records(m.AgentDTO, body, ("data", "agents", "agent"), "agent", True):
            if dto.agent_address and dto.agent_address.strip().lower() == expected:
                return dto
        raise AsterError(-2015, "agent not found")

    async def builder(self, account_id: str) -> list[m.BuilderDTO]:
        """Return all typed approved-Builder records; any malformed element fails closed."""
        body = await self._signed(account_id, "GET", "/fapi/v3/builder", {}, 5)
        keys = ("data", "rows", "builders", "builder")
        return list(reqs.iter_records(m.BuilderDTO, body, keys, "builder"))

    async def leverage_bracket(self, account_id: str, symbol: str) -> m.LeverageBracketResponse:
        if not isinstance(symbol, str) or not (sym := symbol.strip()):
            raise AsterError(-1000, "symbol is required for leverage bracket")
        body = await self._signed(account_id, "GET", "/fapi/v3/leverageBracket", {"symbol": sym}, 1)
        # Aster testnet returns a 1-element list where docs show a single object.
        dto, empty = m.LeverageBracketResponse, "empty leverage bracket response"
        for res in reqs.iter_records(dto, body, (), "leverage bracket", False, empty):
            if res.symbol == sym:
                return res
        raise AsterError(-1000, "leverage bracket symbol mismatch")

    async def query_order(
        self,
        account_id: str,
        symbol: str,
        *,
        orig_client_order_id: str | None = None,
        order_id: int | None = None,
    ) -> m.OrderDTO | None:
        try:
            p = reqs.order_id_params(symbol, orig_client_order_id, order_id)
            return await self._order_req(account_id, "GET", p, False)
        except AsterError as exc:
            if exc.code == -2013:
                return None
            raise

    async def user_trades(
        self,
        account_id: str,
        symbol: str,
        *,
        start_time: int | None = None,
        end_time: int | None = None,
        from_id: int | None = None,
        limit: int = 1000,
    ) -> list[m.UserTradeDTO]:
        p = reqs.history_params(start_time, end_time, limit, symbol, True, from_id)
        rows = await self._list(m.UserTradeDTO, account_id, "userTrades", p, 5, "user trades")
        if any(row.symbol != symbol for row in rows):
            raise AsterError(-1000, "invalid user trades response")
        return rows

    async def income_history(
        self,
        account_id: str,
        *,
        start_time: int,
        end_time: int,
        symbol: str | None = None,
        income_type: str | None = None,
        limit: int = 1000,
    ) -> list[m.IncomeDTO]:
        p = reqs.history_params(start_time, end_time, limit, symbol, False, None, income_type)
        rows = await self._list(m.IncomeDTO, account_id, "income", p, 30, "income history")
        bad_sym = symbol is not None and any(r.symbol != symbol for r in rows)
        bad_typ = income_type is not None and any(r.income_type != income_type for r in rows)
        if bad_sym or bad_typ:
            raise AsterError(-1000, "invalid income history response")
        return rows

    async def place_order(self, account_id: str, req: PlaceOrderRequest) -> m.OrderDTO:
        if self._dry_run:
            log.info("DRY-RUN place_order %s %s %s", account_id, req.symbol, req.type)
            return reqs.order_dto_from_request(req.symbol, req.new_client_order_id, req)
        return await self._order_req(account_id, "POST", req.to_params())

    async def cancel_order(
        self,
        account_id: str,
        symbol: str,
        *,
        orig_client_order_id: str | None = None,
        order_id: int | None = None,
    ) -> m.OrderDTO:
        if self._dry_run:
            return reqs.order_dto_from_request(symbol, orig_client_order_id or "")
        p = reqs.order_id_params(symbol, orig_client_order_id, order_id)
        return await self._order_req(account_id, "DELETE", p)

    async def set_leverage(self, account_id: str, symbol: str, leverage: int) -> None:
        await self._post(account_id, "leverage", {"symbol": symbol, "leverage": str(leverage)})

    async def set_margin_type(self, account_id: str, symbol: str, margin_type: str) -> None:
        if (norm := normalize_margin_type(margin_type)) is None:
            raise ValueError("margin_type must be CROSSED or ISOLATED")
        try:
            await self._post(account_id, "marginType", {"symbol": symbol, "marginType": norm})
        except AsterError as exc:
            if exc.code != -4046:  # Aster "no need to change margin type"
                raise

    async def modify_position_margin(
        self,
        account_id: str,
        symbol: str,
        amount: Decimal,
        *,
        add: bool,
        position_side: PosSide | str | None = None,
    ) -> dict:
        """Add or reduce isolated margin via ``POST /fapi/v3/positionMargin``."""
        p = reqs.position_margin_params(symbol, amount, add=add, position_side=position_side)
        if self._dry_run:
            log.info(
                "DRY-RUN modify_position_margin %s %s %s", account_id, p["symbol"], p["amount"]
            )
            return {"amount": p["amount"], "code": 200, "msg": "DRY_RUN", "type": int(p["type"])}
        try:
            body = await self._post(account_id, "positionMargin", p)
        except AsterError as exc:
            if exc.code == -4046:
                return {"code": -4046, "msg": exc.msg, "noop": True}
            raise
        return body if isinstance(body, dict) else {"result": body}

    async def get_multi_assets_mode(self, account_id: str) -> bool:
        k = "multiAssetsMargin"
        return await self._bool_flag(account_id, k, k, "multi-assets", True)

    async def set_multi_assets_mode(self, account_id: str, enabled: bool) -> None:
        p = {"multiAssetsMargin": str(enabled).lower()}
        await self._post(account_id, "multiAssetsMargin", p)

    async def get_position_mode(self, account_id: str) -> bool:
        ep, key = "positionSide/dual", "dualSidePosition"
        return await self._bool_flag(account_id, ep, key, "position", False)

    async def set_position_mode(self, account_id: str, dual: bool) -> None:
        await self._post(account_id, "positionSide/dual", {"dualSidePosition": str(dual).lower()})

    async def start_listen_key(self, account_id: str) -> str:
        return str((await self._post(account_id, "listenKey", {}))["listenKey"])

    async def keepalive_listen_key(self, account_id: str) -> None:
        await self._signed(account_id, "PUT", "/fapi/v3/listenKey", {}, 1)

    async def close_listen_key(self, account_id: str) -> None:
        await self._signed(account_id, "DELETE", "/fapi/v3/listenKey", {}, 1)
