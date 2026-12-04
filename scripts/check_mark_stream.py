from __future__ import annotations

import argparse
import asyncio
import json
import sys
import time
from decimal import Decimal, InvalidOperation
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

import httpx
from websockets.asyncio.client import connect

from copytradeaster.aster.network_profile import AsterNetworkProfile


def read_frame(payload: str | bytes, wanted: set[str]) -> tuple[bool, dict[str, Decimal]]:
    if isinstance(payload, bytes):
        payload = payload.decode("utf-8", "replace")
    try:
        raw = json.loads(payload)
    except ValueError:
        return False, {}
    if isinstance(raw, dict) and "data" in raw:
        raw = raw["data"]
    if isinstance(raw, dict) and "result" in raw and "s" not in raw and "symbol" not in raw:
        return True, {}
    prices: dict[str, Decimal] = {}
    for row in raw if isinstance(raw, list) else [raw]:
        if not isinstance(row, dict):
            continue
        sym = str(row.get("s") or row.get("symbol") or "").strip().upper()
        if sym not in wanted:
            continue
        try:
            price = Decimal(str(row.get("p") or row.get("markPrice") or ""))
        except (InvalidOperation, ValueError):
            continue
        if price.is_finite() and price > 0:
            prices[sym] = price
    return False, prices


async def probe_stream(
    url: str, subs: list[str], symbols: list[str], seconds: float
) -> tuple[bool, dict[str, list[float]]]:
    wanted, frames, acked, t0 = set(symbols), {}, False, time.monotonic()
    async with connect(url) as ws:
        if subs:
            await ws.send(json.dumps({"method": "SUBSCRIBE", "params": subs, "id": 1}))
        while (rem := seconds - (time.monotonic() - t0)) > 0:
            try:
                raw = await asyncio.wait_for(ws.recv(), timeout=rem)
            except TimeoutError:
                break
            is_ack, prices = read_frame(raw, wanted)
            acked = acked or is_ack
            for sym in prices:
                frames.setdefault(sym, []).append(time.monotonic() - t0)
    return acked, frames


def report(label: str, acked: bool, frames: dict[str, list[float]], seconds: float) -> None:
    total = sum(len(ts) for ts in frames.values())
    per = ", ".join(f"{s}={len(ts)}" for s, ts in sorted(frames.items())) or "none"
    print(f"{label}: ack={acked} frames={total} ({per}) over {seconds:g}s")
    for sym, ts in sorted(frames.items()):
        if len(ts) > 1:
            gaps = [b - a for a, b in zip(ts, ts[1:], strict=False)]
            print(
                f"  {sym}: gaps min={min(gaps):.2f}s max={max(gaps):.2f}s"
                "  (expected ~1s for @1s stream)"
            )


def verdict(
    symbols: list[str], frames: dict[str, list[float]], prices: dict[str, Decimal]
) -> tuple[int, list[str]]:
    streamed = [s for s in symbols if frames.get(s)]
    missing = [s for s in symbols if not frames.get(s)]
    if not missing:
        return 0, ["VERDICT: STREAMING — the cluster pushes mark-price frames."]
    covered = [s for s in missing if s in prices]
    cov = ", ".join(covered) or (
        "none of the silent symbols" if streamed else "none of the symbols"
    )
    if streamed:
        return 3, [
            f"VERDICT: PARTIAL — {len(streamed)}/{len(symbols)} symbols streamed "
            f"({', '.join(streamed)}); no frames for {', '.join(missing)}.",
            f"  REST fallback covers: {cov}",
        ]
    return 1, [
        "VERDICT: SILENT — presentation quotes depend on the REST fallback here.",
        f"  REST fallback covers: {cov}",
    ]


async def main() -> int:
    p = argparse.ArgumentParser(description="Pre-mainnet public mark-price stream gate.")
    p.add_argument("--network", choices=("testnet", "mainnet"), default="testnet")
    p.add_argument("--symbols", default="BTCUSDT,ETHUSDT")
    p.add_argument("--seconds", type=float, default=30.0)
    args = p.parse_args()
    prof = (
        AsterNetworkProfile.testnet()
        if args.network == "testnet"
        else AsterNetworkProfile.mainnet()
    )
    symbols = [s.strip().upper() for s in args.symbols.split(",") if s.strip()]
    if not symbols:
        print("no symbols to probe", file=sys.stderr)
        return 2
    ws_base = prof.ws_user_base.rstrip("/")
    print(f"network: {prof.name}  ws={ws_base}  rest={prof.rest_base_url}")
    try:
        subs = [f"{s.lower()}@markPrice@1s" for s in symbols]
        acked, frames = await probe_stream(ws_base, subs, symbols, args.seconds)
        report("subscribe path", acked, frames, args.seconds)
        if not frames and len(symbols) == 1:
            raw = f"{ws_base}/{symbols[0].lower()}@markPrice@1s"
            raw_ack, frames = await probe_stream(raw, [], symbols, args.seconds)
            report(f"raw path ({raw})", raw_ack, frames, args.seconds)
        async with httpx.AsyncClient(timeout=httpx.Timeout(10.0)) as client:
            t0 = time.monotonic()
            resp = await client.get(f"{prof.rest_base_url.rstrip('/')}/fapi/v3/premiumIndex")
            latency = time.monotonic() - t0
            resp.raise_for_status()
            prices = read_frame(resp.text, set(symbols))[1]
    except Exception as exc:
        print(f"probe failed class={type(exc).__name__}", file=sys.stderr)
        return 2
    shown = ", ".join(f"{s}={p}" for s, p in sorted(prices.items())) or "none"
    print(f"rest fallback: {latency * 1000:.0f} ms  marks={shown}")
    code, lines = verdict(symbols, frames, prices)
    print("\n".join(lines))
    return code


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
