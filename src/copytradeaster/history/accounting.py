"""Evidence-based episode cash accounting; no fee-cap estimates or FX guesses."""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal, localcontext
from typing import TYPE_CHECKING, Any, Literal

from copytradeaster.aster.models import IncomeDTO, UserTradeDTO
from copytradeaster.history.models import Episode
from copytradeaster.history.reader import merge_intervals as _merge_intervals

if TYPE_CHECKING:
    from copytradeaster.storage.episodes import StoredEpisode
    from copytradeaster.storage.history import HistoryScope

CashKey = tuple[str, str]
_STANDARD_CASHFLOWS = frozenset({"COMMISSION", "REALIZED_PNL", "FUNDING_FEE"})
_VALID_POLICIES = ("unknown", "included_in_commission", "separate")
_ZERO = Decimal(0)


@dataclass(frozen=True, slots=True)
class AccountingProof:
    income_complete: bool = False
    builder_policy: Literal["unknown", "included_in_commission", "separate"] = "unknown"
    builder_complete: bool = False


@dataclass(frozen=True, slots=True)
class EpisodeMoney:
    gross: Decimal
    commission: Decimal
    funding: Decimal
    builder: Decimal
    net: Decimal | None
    issues: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class EpisodeMoneyBatch:
    money: dict[str, EpisodeMoney]
    proof: AccountingProof
    facts_revision: int
    revisions: dict[str, int]


class EpisodeMoneyStale(ValueError):
    """Durable facts moved under a money read; caller must retry."""


def _index_unique[K, V](items: Sequence[V], key_fn: Callable[[V], K], error: str) -> dict[K, V]:
    indexed: dict[K, V] = {}
    for item in items:
        key = key_fn(item)
        if key in indexed and indexed[key] != item:
            raise ValueError(error)
        indexed[key] = item
    return indexed


def _trade_keys(episodes: Sequence[Episode]) -> list[tuple[str, str]]:
    return sorted({(ep.symbol, str(a.trade_id)) for ep in episodes for a in ep.allocations})


def account_episodes(
    episodes: Sequence[Episode],
    fills: Sequence[UserTradeDTO],
    cashflows: Sequence[IncomeDTO],
    *,
    proof: AccountingProof,
    income_complete_by_ref: Mapping[str, bool] | None = None,
    attributed_flows: Mapping[CashKey, str] | None = None,
    builder_income_types: frozenset[str] = frozenset(),
) -> dict[str, EpisodeMoney]:
    """Batch episode accounting with exact pro-rata remainder-preserving commission splits."""
    if builder_income_types & _STANDARD_CASHFLOWS:
        raise ValueError("builder flow types must be separate from standard cashflows")
    links = attributed_flows or {}
    facts = _index_unique(fills, lambda f: (f.symbol, str(f.trade_id)), "conflicting fill identity")
    flows = _index_unique(
        cashflows, lambda f: (f.income_type, f.tran_id), "conflicting cashflow identity"
    )
    commissions: dict[tuple[str, str], list[IncomeDTO]] = {}
    for flow in flows.values():
        if flow.income_type == "COMMISSION":
            commissions.setdefault((flow.symbol, flow.trade_id), []).append(flow)
    issues: dict[str, set[str]] = {}
    totals: dict[str, dict[str, Decimal]] = {}
    shares: dict[tuple[str, str], list[tuple[str, Decimal]]] = {}
    builder_unknown = proof.builder_policy == "unknown" or (
        proof.builder_policy == "separate" and not proof.builder_complete
    )
    for ep in episodes:
        ref = ep.public_ref
        ep_ok = (
            proof.income_complete
            if income_complete_by_ref is None
            else income_complete_by_ref.get(ref, proof.income_complete)
        )
        checks = (
            ("partial_history", ep.quality != "complete"),
            ("income_incomplete", not ep_ok),
            ("builder_unknown", builder_unknown),
        )
        issues[ref] = {tag for tag, bad in checks if bad}
        totals[ref] = dict.fromkeys(("commission", "funding", "builder"), _ZERO)
        for alloc in ep.allocations:
            shares.setdefault((ep.symbol, str(alloc.trade_id)), []).append((ref, alloc.quantity))

    def _flag(claimants: Sequence[tuple[str, Decimal]], tag: str) -> None:
        for ref, _ in claimants:
            issues[ref].add(tag)

    attributable = {"FUNDING_FEE", *builder_income_types}
    with localcontext(prec=80):
        for key, claimants in shares.items():
            fill = facts.get(key)
            if fill is None:
                _flag(claimants, "fill_missing")
                continue
            if sum((qty for _, qty in claimants), _ZERO) != fill.qty:
                _flag(claimants, "shared_fill_commission")
                continue
            matched = commissions.get(key, [])
            if not matched:
                if fill.commission != 0:
                    _flag(claimants, "commission_missing")
                continue
            if fill.commission_asset != "USDT" or any(f.asset != "USDT" for f in matched):
                _flag(claimants, "non_usdt_cost")
                continue
            signed = sum((f.income for f in matched), _ZERO)
            if abs(signed) != abs(fill.commission):
                _flag(claimants, "commission_mismatch")
            ordered, paid = sorted(claimants), _ZERO
            for ref, qty in ordered[:-1]:
                share = signed * qty / fill.qty if fill.qty != 0 else _ZERO
                totals[ref]["commission"] += share
                paid += share
            totals[ordered[-1][0]]["commission"] += signed - paid
        for ep in episodes:
            t, iss = totals[ep.public_ref], issues[ep.public_ref]
            for key, flow in flows.items():
                if flow.income_type not in attributable:
                    continue
                assigned = links.get(key)
                within = flow.symbol == ep.symbol and _contains(ep, flow.time)
                is_fund = flow.income_type == "FUNDING_FEE"
                if assigned != ep.public_ref:
                    if assigned is None and within:
                        iss.add("funding_unattributed" if is_fund else "builder_unattributed")
                    continue
                if not within:
                    raise ValueError("cashflow attribution outside episode")
                if flow.asset != "USDT":
                    iss.add("non_usdt_cost")
                    continue
                if not is_fund and proof.builder_policy != "separate":
                    iss.add("builder_policy_conflict")
                    continue
                t["funding" if is_fund else "builder"] += flow.income
        out: dict[str, EpisodeMoney] = {}
        for ep in episodes:
            t, iss = totals[ep.public_ref], issues[ep.public_ref]
            net = None if iss else ep.realized_pnl_gross + sum(t.values(), _ZERO)
            out[ep.public_ref] = EpisodeMoney(
                ep.realized_pnl_gross,
                t["commission"],
                t["funding"],
                t["builder"],
                net,
                tuple(sorted(iss)),
            )
        return out


def account_episode(
    episode: Episode,
    fills: Sequence[UserTradeDTO],
    cashflows: Sequence[IncomeDTO],
    *,
    proof: AccountingProof,
    attributed_flows: Mapping[CashKey, str] | None = None,
    builder_income_types: frozenset[str] = frozenset(),
) -> EpisodeMoney:
    """Single-episode view of the batch accountant."""
    return account_episodes(
        [episode],
        fills,
        cashflows,
        proof=proof,
        attributed_flows=attributed_flows,
        builder_income_types=builder_income_types,
    )[episode.public_ref]


async def load_episode_money(
    scope: HistoryScope,
    refs: Sequence[str],
    *,
    history_repo: Any,
    episodes_repo: Any,
    builder_income_types: frozenset[str] = frozenset(),
) -> EpisodeMoneyBatch:
    """Read one revision-consistent money slice with sibling splits and run batch accounting."""
    req = tuple(refs)
    if not req or any(not isinstance(r, str) or not r for r in req) or len(set(req)) != len(req):
        raise ValueError("episode refs must be unique nonempty strings")
    if builder_income_types & _STANDARD_CASHFLOWS:
        raise ValueError("builder flow types must be separate from standard cashflows")
    by_canon: dict[str, StoredEpisode] = {}
    req_canon: dict[str, str] = {}
    for ref in req:
        if (stored := await episodes_repo.get(scope, ref)) is None:
            raise ValueError("trade is unavailable")
        canon = stored.episode.public_ref
        by_canon[canon], req_canon[ref] = stored, canon

    async def _revs(syms: Iterable[str]) -> dict[str, int]:
        return {s: int(await history_repo.facts_revision(scope, s)) for s in syms}

    rev_before = await _revs(sorted({s.episode.symbol for s in by_canon.values()}))
    wanted = _trade_keys([s.episode for s in by_canon.values()])
    if wanted:
        for sib in await history_repo.sibling_refs(scope, wanted):
            if sib not in by_canon and (extra := await episodes_repo.get(scope, sib)) is not None:
                by_canon[extra.episode.public_ref] = extra
    all_eps = [stored.episode for _, stored in sorted(by_canon.items())]
    all_syms = sorted({ep.symbol for ep in all_eps})
    rev_before.update(await _revs([s for s in all_syms if s not in rev_before]))
    all_keys = _trade_keys(all_eps)
    fills = await history_repo.fills_by_trade_ids(scope, all_keys) if all_keys else []
    # Aster stamps COMMISSION up to ~1s off fill time; include matched trade span.
    tids = [t for _, t in all_keys]
    matched = await history_repo.cashflows_span_for_trades(scope, tids) if tids else None
    lo, hi = _merge_spans([_money_span(all_eps), *([matched] if matched is not None else [])])
    cflows = (
        await history_repo.cashflows_for_symbols(scope, all_syms, start_ms=lo, end_ms=hi)
        if all_syms
        else []
    )
    inc_rows = await history_repo.windows(scope, "income", "", start_ms=lo, end_ms=hi)
    raw_pol = await history_repo.builder_policy(scope)
    pol: Literal["unknown", "included_in_commission", "separate"] = (
        raw_pol if raw_pol in _VALID_POLICIES else "unknown"
    )
    merged_inc = _merge_complete_windows(inc_rows)
    inc_by_ref = {ep.public_ref: _episode_income_covered(merged_inc, ep) for ep in all_eps}
    proof = AccountingProof(bool(merged_inc) and all(inc_by_ref.values()), pol, False)
    attributed: dict[CashKey, str] = {}
    attr_types = {"FUNDING_FEE", *builder_income_types}
    attr_flows = [f for f in cflows if f.income_type in attr_types and f.asset == "USDT"]
    if attr_flows:
        universe = {
            sym: [item.episode for item in await episodes_repo.list_symbol(scope, sym)]
            for sym in sorted({f.symbol for f in attr_flows if f.symbol})
        }
        for flow in attr_flows:
            matches = [ep for ep in universe.get(flow.symbol, ()) if _contains(ep, flow.time)]
            if len(matches) == 1 and matches[0].public_ref in by_canon:
                attributed[(flow.income_type, flow.tran_id)] = matches[0].public_ref
    money_all = account_episodes(
        all_eps,
        fills,
        cflows,
        proof=proof,
        income_complete_by_ref=inc_by_ref,
        attributed_flows=attributed,
        builder_income_types=builder_income_types,
    )
    rev_after = await _revs(all_syms)
    if rev_after != rev_before:
        raise EpisodeMoneyStale("facts moved under money read")
    for canon in set(req_canon.values()):
        fresh = await episodes_repo.get(scope, canon)
        if fresh is None or fresh.revision != by_canon[canon].revision:
            raise EpisodeMoneyStale("episode moved under money read")
    return EpisodeMoneyBatch(
        {r: money_all[c] for r, c in req_canon.items() if c in money_all},
        proof,
        max(rev_after.values(), default=0),
        {c: by_canon[c].revision for c in req_canon.values()},
    )


def _contains(ep: Episode, ts: int) -> bool:
    return (ep.opened_at is None or ts >= ep.opened_at) and (
        ep.closed_at is None or ts <= ep.closed_at
    )


def _money_span(episodes: Sequence[Episode]) -> tuple[int | None, int | None]:
    return _merge_spans([(ep.opened_at, ep.closed_at) for ep in episodes])


def _merge_spans(spans: Sequence[tuple[int | None, int | None]]) -> tuple[int | None, int | None]:
    if not spans:
        return (None, None)
    lo = (
        None if any(s is None for s, _ in spans) else min(int(s) for s, _ in spans if s is not None)
    )
    hi = (
        None if any(e is None for _, e in spans) else max(int(e) for _, e in spans if e is not None)
    )
    return (lo, hi)


def _merge_complete_windows(rows: Sequence[Any]) -> list[tuple[int, int]]:
    complete: list[tuple[int, int]] = []
    for row in rows:
        try:
            state, start, end = row["state"], int(row["start_ms"]), int(row["end_ms"])
        except (TypeError, ValueError, KeyError):
            continue
        if state == "complete" and end >= start:
            complete.append((start, end))
    return _merge_intervals(complete)


def _episode_income_covered(merged: Sequence[tuple[int, int]], ep: Episode) -> bool:
    if not merged or ep.opened_at is None or ep.closed_at is None:
        return False
    cursor, end = int(ep.opened_at), int(ep.closed_at)
    for lo, hi in merged:
        if hi < cursor:
            continue
        if lo > cursor:
            return False
        cursor = hi + 1
        if cursor > end:
            return True
    return False
