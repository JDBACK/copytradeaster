"""Pydantic DTOs validating Aster V3 exchange responses."""

from __future__ import annotations

import math
from decimal import Decimal

from pydantic import BaseModel, ConfigDict, Field, StrictInt, field_validator
from pydantic.alias_generators import to_camel

from copytradeaster.domain.models import PosSide, Side, SymbolFilters


class _Camel(BaseModel):
    model_config = ConfigDict(populate_by_name=True, alias_generator=to_camel)


class BalanceDTO(_Camel):
    asset: str
    balance: Decimal
    cross_wallet_balance: Decimal
    cross_un_pnl: Decimal
    available_balance: Decimal
    max_withdraw_amount: Decimal


class _HistoryDTO(_Camel):
    @field_validator("*", mode="before")
    @classmethod
    def _reject_float(cls, value: object) -> object:
        if isinstance(value, float):
            raise ValueError("history numbers must be exact")
        return value


class UserTradeDTO(_HistoryDTO):
    trade_id: StrictInt = Field(alias="id", ge=0)
    order_id: StrictInt = Field(ge=0)
    symbol: str = Field(min_length=1)
    side: Side
    position_side: PosSide
    qty: Decimal = Field(gt=0, allow_inf_nan=False)
    price: Decimal = Field(gt=0, allow_inf_nan=False)
    quote_qty: Decimal = Field(ge=0, allow_inf_nan=False)
    realized_pnl: Decimal = Field(allow_inf_nan=False)
    commission: Decimal = Field(allow_inf_nan=False)
    commission_asset: str = Field(min_length=1)
    time: StrictInt = Field(ge=0)


class IncomeDTO(_HistoryDTO):
    symbol: str
    income_type: str = Field(min_length=1)
    income: Decimal = Field(allow_inf_nan=False)
    asset: str = Field(min_length=1)
    time: StrictInt = Field(ge=0)
    tran_id: str = Field(min_length=1)
    trade_id: str

    @field_validator("tran_id", "trade_id", mode="before")
    @classmethod
    def _exact_id(cls, value: object) -> object:
        if type(value) is int and value >= 0:
            return str(value)
        if isinstance(value, str) and (not value or (value.isascii() and value.isdigit())):
            return value
        raise ValueError("invalid history id")


class AgentDTO(_Camel):
    agent_address: str | None = None
    agent_name: str | None = None
    source: str | None = None
    expired: int | None = None
    ip_whitelist: str | list[str] | None = None
    can_read: bool | None = None
    can_spot_trade: bool | None = None
    can_perp_trade: bool | None = None
    can_withdraw: bool | None = None


class BuilderDTO(_Camel):
    user_address: str | None = None
    builder_address: str | None = None
    builder_name: str | None = None
    max_fee_rate: str | None = None
    approve_time: int | None = None

    @field_validator("max_fee_rate", mode="before")
    @classmethod
    def _coerce_fee_rate(cls, v: object) -> object:
        # Live wire sends maxFeeRate as a JSON number; keep shortest string for Decimal.
        if v is None or isinstance(v, str):
            return v
        ok_num = isinstance(v, int) or (isinstance(v, float) and math.isfinite(v))
        if not isinstance(v, bool) and ok_num:
            return str(v)
        raise ValueError("invalid maxFeeRate")


class LeverageBracketDTO(_Camel):
    # Aster testnet returns initialLeverage > 125 (e.g. 200x); only require > 0.
    bracket: int | None = None
    initial_leverage: StrictInt = Field(gt=0)
    notional_cap: Decimal | None = None
    notional_floor: Decimal | None = None
    maint_margin_ratio: Decimal | None = None
    cum: Decimal | None = None


class LeverageBracketResponse(_Camel):
    symbol: str
    brackets: list[LeverageBracketDTO]


class PositionDTO(_Camel):
    update_time: StrictInt | None = Field(default=None, ge=0)
    symbol: str
    position_amt: Decimal
    entry_price: Decimal
    mark_price: Decimal
    leverage: int
    liquidation_price: Decimal
    margin_type: str
    isolated_margin: Decimal | None = None
    isolated_wallet: Decimal | None = None
    position_side: PosSide
    un_realized_profit: Decimal


class OrderDTO(_Camel):
    order_id: int
    client_order_id: str
    symbol: str
    side: Side
    type: str
    status: str
    orig_qty: Decimal
    executed_qty: Decimal
    avg_price: Decimal
    price: Decimal
    stop_price: Decimal
    reduce_only: bool
    close_position: bool
    position_side: PosSide
    working_type: str
    time_in_force: str
    update_time: int


class RateLimitDTO(BaseModel):
    rateLimitType: str
    interval: str
    intervalNum: int
    limit: int


class SymbolFilterDTO(BaseModel):
    filterType: str
    minQty: Decimal | None = None
    maxQty: Decimal | None = None
    stepSize: Decimal | None = None
    minPrice: Decimal | None = None
    maxPrice: Decimal | None = None
    tickSize: Decimal | None = None
    notional: Decimal | None = None


class SymbolInfoDTO(BaseModel):
    symbol: str
    baseAsset: str | None = None
    quoteAsset: str | None = None
    marginAsset: str | None = None
    status: str
    contractType: str
    # Live testnet returns a decimal string (e.g. "0.0200"); mainnet may return bool.
    triggerProtect: Decimal | str | bool = False
    filters: list[SymbolFilterDTO]
    orderTypes: list[str] = []


class ExchangeInfo(BaseModel):
    symbols: list[SymbolInfoDTO]
    rateLimits: list[RateLimitDTO] = []

    def tradable_filters(self) -> dict[str, SymbolFilters]:
        out, z = {}, Decimal(0)
        for s in self.symbols:
            if s.status != "TRADING" or s.contractType != "PERPETUAL":
                continue
            by = {f.filterType: f for f in s.filters}
            if (lot := by.get("LOT_SIZE")) and (price := by.get("PRICE_FILTER")):
                mlot, notl = by.get("MARKET_LOT_SIZE", lot), by.get("MIN_NOTIONAL")
                mmax = (mlot.maxQty if mlot else lot.maxQty) or z
                args = (price.tickSize or z, lot.stepSize or z, lot.minQty or z, lot.maxQty or z)
                out[s.symbol] = SymbolFilters(s.symbol, *args, mmax, notl.notional if notl else z)
        return out
