"""Proven episode money read port for notification copy."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Protocol, runtime_checkable

from copytradeaster.application.models import EpisodeMoneyView
from copytradeaster.history.accounting import EpisodeMoneyStale, load_episode_money
from copytradeaster.storage.episodes import EpisodeRepository
from copytradeaster.storage.history import HistoryRepository, HistoryScope


@runtime_checkable
class EpisodeMoneyReader(Protocol):
    async def money_for(
        self, scope: HistoryScope, trade_ref: str
    ) -> Mapping[str, EpisodeMoneyView]: ...


class SqliteEpisodeMoneyReader:
    """Batch accountant over durable storage; returns empty on stale/unprovable money."""

    def __init__(
        self,
        episodes: EpisodeRepository,
        history: HistoryRepository,
        *,
        quantity_assets: Mapping[str, str | None] | None = None,
    ) -> None:
        self._episodes, self._history = episodes, history
        self._quantity_assets = dict(quantity_assets or {})

    async def money_for(
        self, scope: HistoryScope, trade_ref: str
    ) -> Mapping[str, EpisodeMoneyView]:
        if (
            not isinstance(trade_ref, str)
            or not trade_ref
            or (stored := await self._episodes.get(scope, trade_ref)) is None
        ):
            return {}
        ref = stored.episode.public_ref
        try:
            batch = await load_episode_money(
                scope, (ref,), history_repo=self._history, episodes_repo=self._episodes
            )
        except (EpisodeMoneyStale, ValueError):
            return {}
        if (money := batch.money.get(ref)) is None:
            return {}
        from copytradeaster.application.trade_views import present_trade

        view = present_trade(
            stored.episode,
            quantity_asset=self._quantity_assets.get(stored.episode.symbol),
            money=money,
            revision=stored.revision,
        ).money
        return {} if view is None else {ref: view, trade_ref: view}
