# Aster DEX Futures V3 API: Verified Reference

Factual reference for Aster Futures V3 used when modifying `src/copytradeaster/aster/`, EIP-712 signing, Agent/Builder lifecycle, or fee accounting. Contains only doc-verified and live-tested facts. Product boundaries and copy-trading architecture live in [ARCHITECTURE.md](ARCHITECTURE.md).

## 1. API version and V3 cryptographic model

- Active API version: **V3** (`Recommended`); V1 is `Legacy` and no new V1 keys have been issued since 2026-03-25.
- V3 authentication does not use `apiKey + apiSecret`. Every signed call sends `user` (main wallet address), `signer` (API/Agent wallet address), `nonce` (unique integer in microseconds), and an EIP-712 signature from `signer`'s private key.
- Two isolated EIP-712 contexts:
  - **Trading context** (signed by `signer`): `chainId = 1666` on mainnet, `chainId = 714` on testnet;
  - **Registration context** (`ApproveAgent`, `ApproveBuilder`, signed by user's main wallet): domain `AsterSignTransaction`, `signatureChainId = 56` (BSC EVM; copy trading uses EVM only). Never substitute `1666` into a registration signature.
- Agent permissions: `canSpotTrade`, `canPerpTrade`, `canWithdraw`, `expired`, `ipWhitelist`. Copy trading requires `canPerpTrade=true` and `canWithdraw=false`.
- Agent management endpoints: `POST /fapi/v3/approveAgent`, `POST /fapi/v3/updateAgent`, `GET /fapi/v3/agent`, `DELETE /fapi/v3/agent` (`POST /fapi/v3/registerAndApproveAgent` also exists at weight 50).

## 2. Trading endpoints and verified quirks

Base mainnet REST URL: `https://fapi.asterdex.com` (the `fapi3` host seen in some third-party examples returns HTTP 403 and is unused).

| Domain | Endpoint | Verified behavior |
|---|---|---|
| Balance & account | `GET /fapi/v3/balance`, `GET /fapi/v3/accountWithJoinMargin` | Returns wallet/cross balance, `availableBalance`, `unrealizedProfit`, margin, and positions. |
| Positions | `GET /fapi/v3/positionRisk` | Returns `positionAmt`, `entryPrice`, `markPrice`, `liquidationPrice`, `leverage`, `marginType`, `isolatedMargin`, `unRealizedProfit`. Even an untouched wallet returns a flat row (`positionAmt="0.00"`, `updateTime=0`), so `rows == []` is treated fail-closed. |
| Orders | `POST /fapi/v3/order`, `DELETE /fapi/v3/order`, `GET /fapi/v3/order`, `GET /fapi/v3/openOrders` | `MARKET`, `LIMIT`, `STOP`, `STOP_MARKET`, `TAKE_PROFIT`, `TAKE_PROFIT_MARKET`, `TRAILING_STOP_MARKET`. `PUT /fapi/v3/order` modifies `LIMIT` only; SL/TP replacement uses `DELETE` then `POST`. |
| Position mode | `POST /fapi/v3/positionSide/dual` | One-way: closing requires `reduceOnly=true` with no `positionSide`. Hedge: pass `positionSide=LONG/SHORT`; sending `reduceOnly` fails with `-1106`. |
| Leverage & brackets | `GET /fapi/v3/leverageBracket`, `POST /fapi/v3/leverage` | Even with `symbol` specified, Aster returns a 1-element list (adapter accepts list or dict). Live testnet confirmed ceilings of `200x` (BTCUSDT, ETHUSDT) and `100x` (SOLUSDT), not the older spec's 125x. |
| Margin mode | `POST /fapi/v3/marginType`, `GET/POST /fapi/v3/multiAssetsMargin` | Only `-4046` means "no need to change margin type" (`-4045` is never suppressed). Switching to `ISOLATED` while Multi-Assets is enabled fails with `-4168`; the engine never toggles Multi-Assets automatically. |
| Filters & quotes | `GET /fapi/v3/exchangeInfo`, `GET /fapi/v3/premiumIndex` | `tickSize`, `stepSize`, `minQty`, `maxQty`, `minNotional`, order caps (200 normal, 10 algo per symbol); `premiumIndex` (weight 10, unsigned) provides REST fallback for presentation mark prices. |
| Account history | `GET /fapi/v3/allOrders`, `GET /fapi/v3/userTrades`, `GET /fapi/v3/income` | All three cap each query at 7 days (`limit <= 1000`) and cover the whole account rather than one `signer`. Canceled zero-fill orders drop from `allOrders` after 7 days. |

Conditional-order constraints:

- `closePosition=true` applies only to `STOP_MARKET` and `TAKE_PROFIT_MARKET` and is incompatible with `quantity` or `reduceOnly`;
- `priceProtect` stays `false` because volatile markets can delay protective Stop triggers;
- Strategy OCO/OTOCO orders are unused in copy trading (`weight 50`, no `IOC`/`FOK`, no documented WS update event).

## 3. User Data Stream and state recovery

Lifecycle: signed `POST /fapi/v3/listenKey`, connect `wss://fstream.asterdex.com/ws/<listenKey>`, keepalive `PUT /fapi/v3/listenKey` under 60 min, reconnect at least every 24 hours, mandatory REST snapshot after any disconnect.

Core events: `ORDER_TRADE_UPDATE` (authoritative fills `x=TRADE` and order status), `ACCOUNT_UPDATE` (informational balance/position update), `ACCOUNT_CONFIG_UPDATE` (leverage and modes), `MARGIN_CALL`, `listenKeyExpired`.

Verified stream quirks:

- the stream is account-wide rather than per API wallet, so the bot tags its orders with deterministic `newClientOrderId` values and reconciles against its journal;
- ordering is not guaranteed under load: on live Aster, `ACCOUNT_UPDATE` arrives ~7 ms before `ORDER_TRADE_UPDATE(x=TRADE)` carrying the same server `E`;
- `TRADE_PRO` is a public `<symbol>@tradepro` subscription, not a private audit event.

## 4. Rate limits, error codes, and idempotency

- `REQUEST_WEIGHT`: `2,400`/min per IP (primary scaling bottleneck); `ORDERS`: `1,200`/min and `300`/10s per account.
- `429` requires backoff; ignoring it triggers IP ban `418`.
- `502`, `503`, `504`, non-JSON `500` (`code == 0`), timeouts, and `-1000`, `-1006`, `-1007` mean an unknown outcome (`UNKNOWN`), not a guaranteed rejection. `GET /fapi/v3/order` is insufficient negative proof for MARKET; proving non-execution requires unsaturated (< 1000 rows) `allOrders` reads plus `positionRisk` delta verification.
- `-4131 PERCENT_PRICE`: price deviates beyond mark corridor on thin books; excluded from `UNKNOWN_CODES` (fail-closed on entry, one bounded retry on close).
- `-4014`: price not aligned to `tickSize` (align by division on `tickSize`, not `quantize`).
- `-4015`: duplicate `clientOrderId` at unchanged price; generate a fresh `clientOrderId` per submission attempt (including manual scripts).
- `-2015`, `-2016`: signed Agent permission rejection (classified as `StaleOperationError`, not transient `ServiceUnavailableError`).
- `-2022`: reduce-only rejected because position is already flat (`executed_qty = 0`).
- `-5026`: sole authoritative Builder attribution rejection.
- `nonce`: server tracks the last 100 nonces per agent address; clock drift and delivery window must stay within 10s (boot check caps drift at `2000 ms`).
- `newClientOrderId` is unique only among open orders; durable idempotency is owned by SQLite `execution_commands.command_key`.
- WebSocket caps: max 10 inbound client messages/sec and 200 streams per connection.

## 5. Futures Testnet

- REST: `https://fapi.asterdex-testnet.com`, User Data WS: `wss://fstream.asterdex-testnet.com/ws/<listenKey>`, trading `chainId = 714`.
- Faucet (`https://www.asterdex-testnet.com/en/faucet`, `POST /bapi/futures/v1/public/future/faucet/claim`, EIP-712 `ClaimTestnetToken` chainId 56): mints 1,000 test USDT and 1,000 test ASTER daily; transient `099050` clears after ~1 min pause.
- All Agent and Builder REST endpoints match mainnet 1:1 on testnet, even though the testnet web UI lacks a Builder Center tab.
- Testnet quirks: `exchangeInfo` can emit sentinel `-2` in some rate-limit entries; public mark-price WS can go silent (covered by `premiumIndex` fallback); `BTCUSDT` book frequently diverges > +/-2% from mark (`-4131`), so multi-cycle soak runs target `SOLUSDT`.
- Testnet agent expiry is typically ~30 days (returns `-1000 Agent expired` or `No agent found` once expired).

## 6. Builder (Aster Code)

- Builder requirements: registered Web3 wallet holding at least **100 ASTER** on Futures. Hard Futures `maxFeeRate` ceiling: **0.001** (0.1%); project default `CT_MAX_FEE_RATE=0.0001`. No Builder fee is charged on ADL or liquidation.
- **Mini App flow**: user signs one combined EIP-712 `POST /fapi/v3/approveAgent` (`builder`, `maxFeeRate`, `builderName` included, chainId 56) while backend generates and encrypts the signer. Separate `POST /fapi/v3/approveBuilder` is legacy CLI only (`copytradeaster approve-builder`, requires camelCase parameters and `builderName`).
- **Trading**: orders are signed by `signer` (trading chainId `714`/`1666`) with `builder` and `feeRate`.
- **Verification**: `GET /fapi/v3/builder/approvedUserList` and `/builder/userTrades` require the Builder's own agent wallet (otherwise `-1000 No agent found`, or `Internal error: 1` via follower agent). The authoritative follower-side check is signed `GET /fapi/v3/builder`.

## 7. Measured commission and PnL facts (live Testnet)

Measured on `fapi.asterdex-testnet.com` via `scripts/probe_builder_fee_source.py` and `tests/testnet/test_builder_fee_accounting_live.py`:

- `positionRisk.unRealizedProfit` equals `Size * (Mark Price - Entry Price) * Direction` excluding fees and funding (same for `totalUnrealizedProfit` and `crossUnPnl`).
- `userTrades.realizedPnl` excludes fees; `userTrades.commission` is positive while the matching `income` row (`incomeType = COMMISSION`) is negative with the same magnitude. Never sum both sources.
- `GET /fapi/v3/income` returns canonical signed cash flows (`COMMISSION`, `FUNDING_FEE`, `REALIZED_PNL`) in windows up to 7 days (`limit <= 1000`); a saturated millisecond slice counts as a gap.
- **Builder fee settles inside `COMMISSION`**: comparing attributed (`feeRate = 0.0001`) vs control showed an effective rate of `0.000500` vs `0.000400` (exact `feeRate` delta) with no separate `incomeType`. Therefore `net = gross + COMMISSION + FUNDING_FEE` is complete for Builder accounts once gated by durable `accounts.builder_fee_policy` (migration `63`).
- **Commission timestamp lead**: Aster timestamps `COMMISSION` **500 to 850 ms earlier** than the entry fill `time`. Queries must union the episode window with matched `exchange_trade_id` cash-flow timestamps (`idx_follower_cash_trade`, migration `64`) rather than filtering strictly by `[opened_at, closed_at]`.
- **Non-USDT commissions**: when fees settle in `ASTER` (`commissionAsset = "ASTER"`), the API returns no historical conversion rate; accounting flags `non_usdt_cost` and refuses to fabricate net PnL.

## Official sources

- [Aster API Docs index](https://github.com/asterdex/api-docs/blob/master/README.md) and [Changelog](https://github.com/asterdex/api-docs/blob/master/CHANGELOG.md)
- [Aster Futures API V3](https://github.com/asterdex/api-docs/blob/master/V3%28Recommended%29/EN/aster-finance-futures-api-v3.md) and [Testnet V3](https://github.com/asterdex/api-docs/blob/master/V3%28Recommended%29/EN/aster-finance-futures-api-testnet.md)
- [Aster Code docs](https://docs.asterdex.com/program-and-rewards/aster-code), [Futures Integration Flow](https://asterdex.github.io/aster-api-website/asterCode/integration-flow/), [Endpoints](https://asterdex.github.io/aster-api-website/asterCode/endpoints/), [API demo](https://github.com/asterdex/API-demo/tree/main/aster-code-demo)
- [Aster Sub Accounts](https://docs.asterdex.com/trading/sub-accounts) and [Testnet Faucet](https://www.asterdex-testnet.com/en/faucet)
