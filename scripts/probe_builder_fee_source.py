from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import sys
import time
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from typing import Any

_SCRIPTS = Path(__file__).resolve().parent
if str(_SCRIPTS) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS))

import _common as _cm  # noqa: E402
import httpx  # noqa: E402

from copytradeaster.aster.rate_limits import RateLimits  # noqa: E402
from copytradeaster.aster.signing import next_nonce, prepare_signed_request  # noqa: E402
from copytradeaster.config import Settings  # noqa: E402
from copytradeaster.domain.models import PosSide, Side  # noqa: E402


@dataclass(frozen=True, slots=True)
class Actor:
    label: str
    user: str
    signer: str
    key: str
    chain_id: int = 714


def _dec(v: Any) -> Decimal:
    return Decimal(str(v))


def _load_sections() -> dict[str, dict[str, str]]:
    wf = Path("wallet.txt")
    if not wf.exists():
        raise SystemExit("wallet.txt not found")
    secs: dict[str, dict[str, str]] = {}
    cur: str | None = None
    for raw in wf.read_text(encoding="utf-8").splitlines():
        if not (line := raw.strip()):
            continue
        if not line.startswith(("evm", "api", "privte")):
            cur = line
            secs.setdefault(cur, {})
        elif cur is not None and ":" in line:
            k, v = line.split(":", 1)
            secs[cur][k.strip().lower()] = v.strip()
    return secs


def _actor(secs: dict[str, dict[str, str]], name: str) -> Actor:
    from eth_account import Account

    sec = secs.get(name) or {}
    user = sec.get("evm adress", "")
    if not user.startswith("0x"):
        raise SystemExit(f"wallet.txt missing section/evm adress for {name!r}")
    signer = sec.get("api wallet adress", "")
    wanted = signer if signer.startswith("0x") else user
    for val in sec.values():
        if val.startswith("0x") and len(val) == 66:
            with contextlib.suppress(Exception):
                if Account.from_key(val).address.casefold() == wanted.casefold():
                    return Actor(name, user, wanted, val)
    raise SystemExit(f"section {name!r} has no key matching {wanted[:8]}…")


class Client:
    def __init__(self, http: httpx.AsyncClient, base: str, actor: Actor) -> None:
        self._http, self._base, self._actor = http, base.rstrip("/"), actor
        self._lim = RateLimits(2400, 1200, 100)

    async def req(self, method: str, path: str, params: dict[str, str], weight: int = 5) -> Any:
        await self._lim.acquire_request(weight)
        _, full = prepare_signed_request(params, self._actor, self._actor.key, next_nonce())
        kw = {"content": b""} if method != "GET" else {}
        resp = await self._http.request(method, f"{self._base}{path}?{full}", **kw)
        body = resp.json()
        if resp.status_code >= 400 or (isinstance(body, dict) and body.get("code", 0) < 0):
            raise SystemExit(f"{method} {path} rejected: {body}")
        return body

    async def rows(self, path: str, params: dict[str, str], weight: int = 5) -> list[dict]:
        body = await self.req("GET", path, params, weight)
        out = body.get("rows", body) if isinstance(body, dict) else body
        return list(out) if isinstance(out, list) else []

    async def open_pos(self, sym: str) -> Decimal:
        body = await self.req("GET", "/fapi/v3/positionRisk", {"symbol": sym})
        items = body if isinstance(body, list) else [body]
        return sum((_dec(r.get("positionAmt", "0")) for r in items), Decimal(0))

    async def market(
        self,
        sym: str,
        side: Side,
        qty: Decimal,
        ps: PosSide,
        coid: str,
        b_addr: str | None = None,
        rate: Decimal | None = None,
        ro: bool = False,
    ) -> dict:
        p = {
            "symbol": sym,
            "side": side.value,
            "type": "MARKET",
            "quantity": format(qty, "f"),
            "positionSide": ps.value,
            "newOrderRespType": "RESULT",
            "newClientOrderId": coid,
        }
        if b_addr and rate is not None:
            p.update(builder=b_addr, feeRate=format(rate, "f"))
        # Aster rejects reduceOnly in Hedge mode with -1106.
        if ro and ps is PosSide.BOTH:
            p["reduceOnly"] = "true"
        return await self.req("POST", "/fapi/v3/order", p, 1)

    async def flatten(self, sym: str, ps: PosSide) -> None:
        for o in await self.rows("/fapi/v3/openOrders", {"symbol": sym}, 1):
            with contextlib.suppress(Exception):
                await self.req(
                    "DELETE",
                    "/fapi/v3/order",
                    {"symbol": sym, "origClientOrderId": str(o["clientOrderId"])},
                    1,
                )
        if (amt := await self.open_pos(sym)) != 0:
            await self.market(
                sym, _cm.close_side(amt), abs(amt), ps, f"probeflat-{int(time.time())}", ro=True
            )


def _verdict(rows: list[dict], fee_rate: Decimal) -> str:
    found = [r for r in rows if r["builder_fee"] is not None]
    if not rows or not found or not all(_dec(r["builder_fee"]) >= 0 for r in found):
        return "inconclusive"
    if any(
        r["income_commission"] and _dec(r["commission"]) != -_dec(r["income_commission"])
        for r in rows
    ):
        return "sign-or-amount-mismatch"
    fee_sum = sum((_dec(r["builder_fee"]) for r in found), Decimal(0))
    exp = sum((_dec(r["notional"]) * fee_rate for r in found), Decimal(0))
    return (
        "separate"
        if abs(fee_sum - exp) > Decimal("0.00000001") and fee_sum > 0
        else "included_in_commission"
    )


async def main() -> int:
    p = argparse.ArgumentParser(description="Probe Aster Builder fee source on testnet.")
    p.add_argument("--section", default="copyc2")
    p.add_argument("--symbol", default="BTCUSDT")
    p.add_argument("--qty", type=Decimal, default=Decimal("0.001"))
    p.add_argument("--skip-precheck", action="store_true")
    p.add_argument("--no-builder", action="store_true")
    p.add_argument("--report", type=Path, default=Path("data/builder-fee-probe.json"))
    args = p.parse_args()

    cfg = _cm.require_testnet(Settings(), "probe_builder_fee_source.py", use_system_exit=True)
    base, fee_rate, secs = str(cfg.rest_base_url), _dec(cfg.max_fee_rate), _load_sections()
    b_cfg = (secs.get("builder") or {}).get("evm adress", "")
    if not b_cfg.startswith("0x"):
        raise SystemExit("wallet.txt has no builder address")
    actor, b_actor = _actor(secs, args.section), _actor(secs, "builder")

    async with httpx.AsyncClient(timeout=httpx.Timeout(20)) as http:
        client, builder = Client(http, base, actor), Client(http, base, b_actor)
        try:
            u_rows = await builder.rows("/fapi/v3/builder/approvedUserList", {"limit": "1000"})
            approved = {str(r.get("userAddress", "")).casefold() for r in u_rows if r}
        except SystemExit as exc:
            if args.skip_precheck:
                raise
            print(f"builder-side list unavailable ({exc}); scanning follower sections")
            approved = set()
            for name in (s for s in secs if s.startswith("copyc")):
                with contextlib.suppress(SystemExit):
                    who = _actor(secs, name)
                    for row in await Client(http, base, who).rows("/fapi/v3/builder", {}):
                        if str(row.get("builderAddress", "")).casefold() == b_cfg.casefold():
                            approved.add(who.user.casefold())
        is_ok, pos = actor.user.casefold() in approved, await client.open_pos(args.symbol)
        orders = await client.rows("/fapi/v3/openOrders", {"symbol": args.symbol}, 1)
        print(f"section={args.section} approved={is_ok} position={pos} open_orders={len(orders)}")
        if pos != 0 or orders:
            raise SystemExit("account is not flat with no open orders; refusing to probe")
        if not is_ok:
            listed = ", ".join(sorted({f"{a[:8]}…" for a in approved if a})) or "none"
            raise SystemExit(
                f"section {args.section!r} not approved by builder; approved: {listed}"
            )

        info = await client.req("GET", "/fapi/v3/exchangeInfo", {}, 1)
        sym_info = next(
            (e for e in info.get("symbols", []) if e.get("symbol") == args.symbol), None
        )
        if not sym_info:
            raise SystemExit(f"no exchangeInfo filters for {args.symbol}")
        step = _dec(
            {f["filterType"]: f for f in sym_info.get("filters", [])}["LOT_SIZE"]["stepSize"]
        )
        qty = (args.qty // step) * step
        if qty <= 0:
            raise SystemExit(f"quantity below step {step}")
        px = _dec(
            (await client.req("GET", "/fapi/v3/ticker/price", {"symbol": args.symbol}, 2))["price"]
        )
        dual = await client.req("GET", "/fapi/v3/positionSide/dual", {}, 30)
        ps = PosSide.LONG if bool(dual.get("dualSidePosition")) else PosSide.BOTH
        start_ms, opened = int(time.time() * 1000) - 60_000, False
        b_addr, b_rate = (None, None) if args.no_builder else (b_cfg, fee_rate)
        try:
            c1 = f"probe-open-{int(time.time())}"
            entry = await client.market(args.symbol, Side.BUY, qty, ps, c1, b_addr, b_rate)
            opened = True
            print(f"opened {args.symbol} {qty} @~{px} order={entry.get('orderId')}")
            await asyncio.sleep(4)
            c2 = f"probe-close-{int(time.time())}"
            closed = await client.market(args.symbol, Side.SELL, qty, ps, c2, b_addr, b_rate, True)
            print(f"closed order={closed.get('orderId')}")
        finally:
            if opened and await client.open_pos(args.symbol) != 0:
                await client.flatten(args.symbol, ps)
                print("flattened")

        await asyncio.sleep(12.0)
        end_ms = int(time.time() * 1000) + 1_000
        win = {"startTime": str(start_ms), "endTime": str(end_ms), "limit": "1000"}
        fills = await client.rows("/fapi/v3/userTrades", {"symbol": args.symbol, **win})
        flows = await client.rows("/fapi/v3/income", win, 30)
        b_rows, reader_used = [], "none"
        for label, reader in (("follower-agent", client), ("builder-main", builder)):
            try:
                b_rows, reader_used = await reader.rows("/fapi/v3/builder/userTrades", win), label
                break
            except SystemExit as exc:
                print(f"builder/userTrades via {label} unavailable ({exc})")

        comm, other = {}, {}
        for f in flows:
            kind, amt = str(f.get("incomeType")), _dec(f.get("income", "0"))
            dst, key = (comm, str(f.get("tradeId", ""))) if kind == "COMMISSION" else (other, kind)
            dst[key] = dst.get(key, Decimal(0)) + amt
        b_map = {str(r.get("tradeId")): r for r in b_rows}
        fkeys = ("side", "qty", "price", "realizedPnl", "commission", "commissionAsset")
        rows = [
            {
                "tradeId": tid,
                "notional": f.get("quoteQty"),
                **{k: f.get(k) for k in fkeys},
                "income_commission": str(comm.get(tid, "")),
                "builder_fee": brow.get("builderFee"),
                "builder_fee_side_fee": brow.get("fee"),
            }
            for f in fills
            for tid, brow in ((str(f.get("id")), b_map.get(str(f.get("id"))) or {}),)
        ]
        report = dict(
            section=args.section,
            symbol=args.symbol,
            quantity=format(qty, "f"),
            fee_rate=format(fee_rate, "f"),
            builder=b_cfg,
            builder_attributed=not args.no_builder,
            approved_by_builder=is_ok,
            window_ms=[start_ms, end_ms],
            verdict=_verdict(rows, fee_rate),
            builder_reader=reader_used,
            fills=rows,
            income_other_types={k: str(v) for k, v in other.items()},
            builder_trade_rows=len(b_rows),
        )
        args.report.parent.mkdir(parents=True, exist_ok=True)
        payload = json.dumps(report, indent=2, ensure_ascii=False)
        args.report.write_text(payload, encoding="utf-8")
        print(payload)
        return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
