"""Concrete Stage 2 runtime, emergency state adapters, and composition builder."""

from __future__ import annotations

import json
import time
from collections.abc import Awaitable, Callable
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from typing import Any

from copytradeaster.app import App
from copytradeaster.application.adapters_onboarding import (
    BuilderOnboardingAdapter,
    DirectOnboardingAdapter,
    SqliteOnboardingStore,
    prepare_follower_leverage,
    read_account_version,
)
from copytradeaster.application.control import EmergencyController, EmergencyReport
from copytradeaster.application.models import ServiceUnavailableError
from copytradeaster.application.service import (
    Stage2AccountLifecycle,
    Stage2RuntimeAdapter,
    UserApplicationService,
)
from copytradeaster.aster.models import AgentDTO, BuilderDTO
from copytradeaster.aster.trading_api import UNKNOWN_CODES, AsterError
from copytradeaster.domain.models import AccountState, PositionKey, PosSide
from copytradeaster.logging_utils import get_logger
from copytradeaster.onboarding.direct import validate_agent_permissions
from copytradeaster.onboarding.errors import OnboardingError, OnboardingErrorCode
from copytradeaster.onboarding.models import DirectOnboardingConfig, DirectOnboardingRequest
from copytradeaster.storage.repositories import AgentValidation
from copytradeaster.trading.leverage import LeverageError
from copytradeaster.trading.snapshots import FollowerSnapshotStore

log = get_logger(__name__)


class AppStage2RuntimeAdapter(Stage2RuntimeAdapter):
    """Concrete Stage 2 runtime port backed by one composed :class:`App`."""

    def __init__(self, app: App, *, clock: Callable[[], datetime] | None = None) -> None:
        self.app = app
        self.db = app.db
        self.cfg = app.cfg
        self.credentials = app.credentials
        self.basis = getattr(app, "basis", None)
        self.trades = getattr(app, "trades", None)
        self.reentry_prompts = getattr(app, "reentry_prompts", None)
        self._clock = clock or (lambda: datetime.now(UTC))
        self._snapshot_store = getattr(app, "follower_snapshots", None)
        if self._snapshot_store is None:
            self._snapshot_store = FollowerSnapshotStore(clock=self._clock)

    @property
    def testnet(self) -> bool:
        return self.cfg.is_testnet

    @property
    def ready(self) -> bool:
        return self.app.ready

    async def is_entry_admitted(self) -> bool:
        if not self.app.ready:
            return False
        admitted = getattr(self.app, "_master_entry_admitted", None)
        if callable(admitted):
            return bool(admitted())
        return True

    async def is_account_registered(self, account_id: str) -> bool:
        return self.app.follower_registry.get(account_id) is not None

    async def account_version(self, account_id: str) -> str | None:
        return await read_account_version(self.db, account_id)

    async def recover_account_runtime(
        self,
        account_id: str,
        user_address: str,
        signer_address: str,
    ) -> bool:
        if self.app.follower_registry.get(account_id) is not None:
            return False
        row = await self.db.fetchone(
            "SELECT role, enabled, execution_mode FROM accounts WHERE id=?",
            (account_id,),
        )
        policy = await self.app.settings.get_policy(account_id)
        identity = self.credentials.identity(account_id)
        if (
            row is None
            or str(row["role"]) != "follower"
            or not int(row["enabled"])
            or str(row["execution_mode"] or "REAL") != "REAL"
            or policy is None
            or policy.allow_new_entries
            or identity.user.casefold() != user_address.strip().casefold()
            or identity.signer.casefold() != signer_address.strip().casefold()
        ):
            return False
        await self.app.register_follower(account_id)
        try:
            await prepare_follower_leverage(self.app, account_id)
        except LeverageError as exc:
            log.warning("leverage prepare deferred for %s: %s", account_id, exc)
        return True

    async def cached_snapshot(
        self, account_id: str
    ) -> AccountState | tuple[AccountState, datetime] | None:
        entry = self._snapshot_store.get(account_id)
        if entry is None:
            return None
        return entry.state, entry.captured_at

    async def refresh_snapshot(
        self, account_id: str
    ) -> AccountState | tuple[AccountState, datetime]:
        snapshot = await self.app.snapshot_follower(account_id)
        entry = self._snapshot_store.get(account_id)
        if entry is None or entry.state is not snapshot:
            entry = self._snapshot_store.publish(snapshot, captured_at=self._clock())
        return (entry.state, entry.captured_at)

    async def symbol_assets(self, account_id: str, symbols: list[str]) -> dict[str, str | None]:
        """Base-asset units from cached exchange metadata."""
        unique = list(dict.fromkeys(symbols))
        if not unique:
            return {}
        runtime = self.app.follower_registry.get(account_id)
        if runtime is None:
            return dict.fromkeys(unique)
        try:
            info = await runtime.client.exchange_info()
        except Exception:  # noqa: BLE001 - units degrade to null, never 503
            return dict.fromkeys(unique)
        assets = {
            item.symbol: item.baseAsset
            for item in info.symbols
            if item.status == "TRADING" and item.contractType == "PERPETUAL"
        }
        return {symbol: assets.get(symbol) for symbol in unique}

    async def pause_account(self, account_id: str) -> None:
        await self.app.coordinator.close_generation_admission()
        await self.app.drain_master_deltas()
        # Closing drains the current generation.  Reopen before the targeted
        # reconcile so reduction actions can be admitted while the durable
        # account policy remains paused and therefore cannot create entries.
        await self.app.coordinator.open_generation_admission()
        await self.app.reconcile_follower(account_id, reason="account_pause")

    async def pause_global(self, timeout_s: float = 5.0) -> None:
        """Close global entry admission and drain pending master deltas (Seam E)."""
        await self.app.coordinator.close_generation_admission()
        await self.app.drain_master_deltas()
        await self.app.pause_entries(timeout_s=timeout_s)

    async def resume_account(self, account_id: str) -> None:
        await prepare_follower_leverage(self.app, account_id)
        await self.app.coordinator.open_generation_admission()

    def _current_master_state(self) -> Any | None:
        is_bridge_fn = getattr(self.app, "_is_signal_bridge_mode", None)
        if callable(is_bridge_fn) and is_bridge_fn():
            source = getattr(self.app, "bridge_source", None)
            if source is None or not source.has_initial_state:
                return None
            return source.state
        master_state_fn = getattr(self.app, "_master_state", None)
        if callable(master_state_fn):
            return master_state_fn()
        return self.app.projector.state

    async def reconcile_account(self, account_id: str) -> None:
        await self.app.reconcile_follower(account_id, reason="application")

    async def reconcile_all(self) -> None:
        state = self._current_master_state()
        if state is None:
            return
        snapshot_copy = getattr(state, "snapshot_copy", None)
        target_state = snapshot_copy() if callable(snapshot_copy) else state
        await self.app.reconciler.reconcile(target_state, reason="application")

    async def pause_entries(self, timeout_s: float = 5.0) -> None:
        await self.app.pause_entries(timeout_s=timeout_s)
        await self.app.drain_master_deltas()

    async def resume_entries(self) -> None:
        await self.app.resume_entries()

    async def reopen_entries_while_paused(self) -> None:
        await self.app.reopen_entries_while_paused()

    def _permission_config(self, *, require_whitelist: bool) -> DirectOnboardingConfig:
        return DirectOnboardingConfig(
            base_url=self.cfg.rest_base_url,
            trading_chain_id=self.cfg.network_profile.trading_chain_id,
            expected_egress_ips=tuple(self.cfg.aster_egress_ips),
            require_agent_ip_whitelist=require_whitelist,
            expiry_safety_margin_ms=5 * 60 * 1000,
            expected_position_mode=self.cfg.position_mode,
        )

    async def refresh_agent_permission(self, account_id: str) -> AgentValidation:
        runtime = self.app.follower_registry.get(account_id)
        if runtime is None:
            raise KeyError(f"follower runtime {account_id!r} not found")
        identity = self.credentials.identity(account_id)
        try:
            agent: AgentDTO = await runtime.client.agent(account_id)
        except AsterError as exc:
            if exc.code in UNKNOWN_CODES:
                raise ServiceUnavailableError(
                    "signed Agent permission read is unavailable"
                ) from None
            raise
        checked_at_ms = int(time.time() * 1000)
        status = "VALID"
        try:
            snapshot = validate_agent_permissions(
                agent,
                identity.signer,
                self._permission_config(require_whitelist=self.cfg.require_agent_ip_whitelist),
                checked_at_ms=checked_at_ms,
            )
        except OnboardingError as exc:
            if exc.code is not OnboardingErrorCode.AGENT_IP_WHITELIST:
                raise
            if not await self.permission_override_allowed(account_id):
                raise
            snapshot = validate_agent_permissions(
                agent,
                identity.signer,
                self._permission_config(require_whitelist=False),
                checked_at_ms=checked_at_ms,
            )
            status = "VALID_OVERRIDE"
        return AgentValidation(
            signer_address=snapshot.signer_address,
            can_read=snapshot.can_read,
            can_perp_trade=snapshot.can_perp_trade,
            can_withdraw=snapshot.can_withdraw,
            expired_ms=snapshot.expired_ms,
            ip_whitelist=snapshot.ip_whitelist,
            status=status,
            checked_at=datetime.fromtimestamp(checked_at_ms / 1000, tz=UTC).isoformat(),
        )

    async def permission_override_allowed(self, account_id: str) -> bool:
        return bool(
            self.cfg.testnet_ip_whitelist_override
            and self.cfg.is_testnet
            and await self.is_account_registered(account_id)
        )

    async def refresh_builder_record(self, account_id: str) -> list[BuilderDTO]:
        """Signed GET /fapi/v3/builder for the current identity."""
        runtime = self.app.follower_registry.get(account_id)
        if runtime is None:
            raise KeyError(f"follower runtime {account_id!r} not found")
        try:
            records = await runtime.client.builder(account_id)
        except AsterError as exc:
            if exc.code in UNKNOWN_CODES:
                raise ServiceUnavailableError(
                    "signed Builder attestation read is unavailable"
                ) from None
            raise
        if not isinstance(records, list):
            raise ServiceUnavailableError("signed Builder attestation read is unavailable")
        return records

    async def validate_resume_safety(self, account_id: str, snapshot: AccountState) -> None:
        if not isinstance(snapshot, AccountState) or snapshot.account_id != account_id:
            raise ValueError("resume snapshot is invalid")
        for order in snapshot.open_orders:
            if not str(order["client_order_id"]).startswith("ct"):
                raise RuntimeError("manual open order blocks resume")

        basis_rows = await self.db.fetchall(
            "SELECT symbol, pos_side, issued_target FROM sync_basis WHERE account_id=?",
            (account_id,),
        )
        issued: dict[tuple[str, str], Decimal] = {}
        for row in basis_rows:
            raw_target = row["issued_target"]
            if raw_target is None:
                continue
            try:
                target = json.loads(str(raw_target))
                if not isinstance(target, dict) or "qty" not in target:
                    raise ValueError("issued target is not an object with qty")
                quantity = Decimal(str(target["qty"]))
                if not quantity.is_finite():
                    raise ValueError("issued target quantity is not finite")
                issued[(str(row["symbol"]), str(row["pos_side"]))] = quantity
            except (InvalidOperation, TypeError, ValueError, json.JSONDecodeError):
                raise RuntimeError("sync basis issued target is invalid") from None
        for key, position in snapshot.positions.items():
            if position.qty == 0:
                continue
            target = issued.get((key.symbol, key.pos_side.value))
            if target is None:
                raise RuntimeError("manual position blocks resume")
            if key.pos_side is PosSide.BOTH:
                if target == 0 or position.qty * target < 0 or abs(position.qty) > abs(target):
                    raise RuntimeError("position exceeds issued target")
            elif key.pos_side is PosSide.LONG:
                if target <= 0 or position.qty <= 0 or position.qty > target:
                    raise RuntimeError("position exceeds issued target")
            elif key.pos_side is PosSide.SHORT:
                if target >= 0 or position.qty >= 0 or position.qty < target:
                    raise RuntimeError("position exceeds issued target")
            else:
                raise RuntimeError("position exceeds issued target")

    def follower_lifecycle(
        self, account_id: str
    ) -> AbstractAsyncContextManager[Stage2AccountLifecycle]:
        return self.app.follower_lifecycle(account_id)

    async def commit_disconnect(self, account_id: str) -> None:
        if not await self.credentials.remove_identity(account_id):
            raise KeyError(f"account {account_id!r} is not registered")
        self._snapshot_store.discard(account_id)

    async def build_replacement_runtime(
        self, account_id: str, request: DirectOnboardingRequest, preflight: Any
    ) -> Any:
        del request, preflight
        return self.app.new_real_follower_runtime(account_id)

    async def master_has_open_positions(self) -> bool:
        state = self._current_master_state()
        if state is None:
            return False
        return any(position.qty != 0 for position in state.positions.values())

    async def is_master_position_open(self, symbol: str, pos_side: str) -> bool:
        state = self._current_master_state()
        if state is None:
            return False
        try:
            key = PositionKey(symbol.strip().upper(), PosSide(pos_side.strip().upper()))
        except ValueError:
            return False
        position = state.positions.get(key)
        return position is not None and position.qty != 0

    async def current_master_state(self) -> Any | None:
        state = self._current_master_state()
        if state is None:
            return None
        snapshot_copy = getattr(state, "snapshot_copy", None)
        return snapshot_copy() if callable(snapshot_copy) else state

    async def follower_mark_price(self, account_id: str, symbol: str) -> Decimal | None:
        runtime = self.app.follower_registry.get(account_id)
        if runtime is None:
            return None
        mark_prices_fn = getattr(runtime.client, "mark_prices", None)
        if not callable(mark_prices_fn):
            return None
        try:
            marks = await mark_prices_fn([symbol])
            if isinstance(marks, dict) and marks.get(symbol) is not None:
                val = Decimal(str(marks[symbol]))
                return val if val.is_finite() and val > 0 else None
        except Exception:  # noqa: BLE001 - best-effort venue mark lookup
            return None
        return None


class AppEmergencyStateAdapter:
    """Persist emergency pause state through the existing settings repository."""

    def __init__(self, app: App) -> None:
        self._settings = app.settings

    async def pause_account(self, account_id: str) -> None:
        await self._settings.patch_policy(account_id, allow_new_entries=False)

    async def begin_global(self, operation_id: str) -> None:
        await self._settings.set_flag("emergency_active", "true")
        await self._settings.set_flag("allow_new_entries", "false")
        await self._settings.set_flag("emergency_operation_id", operation_id)

    async def record_result(self, report: EmergencyReport) -> None:
        status = "CONFIRMED" if report.success else "FAILED"
        await self._settings.set_flag("emergency_last_result", f"{status}:{report.operation_id}")


@dataclass(frozen=True, slots=True)
class Stage2Composition:
    """Concrete service/adapters assembled around one already-created App."""

    runtime: AppStage2RuntimeAdapter
    onboarding: DirectOnboardingAdapter
    builder_onboarding: BuilderOnboardingAdapter
    emergency_state: AppEmergencyStateAdapter
    emergency: EmergencyController
    application: UserApplicationService


def build_stage2_composition(
    app: App,
    *,
    admin_ids: list[int] | str | None = None,
    on_access_revoked: Callable[[int], Awaitable[Any]] | None = None,
    on_account_disconnected: Callable[[str], Awaitable[Any]] | None = None,
) -> Stage2Composition:
    """Build Stage 2 use cases without changing App startup or CLI wiring."""
    runtime = AppStage2RuntimeAdapter(app)
    store = SqliteOnboardingStore(
        app.db,
        app.credentials,
        permission_override=bool(app.cfg.testnet_ip_whitelist_override and app.cfg.is_testnet),
    )
    onboarding = DirectOnboardingAdapter(app, store)
    builder_onboarding = BuilderOnboardingAdapter(app, store)
    emergency_state = AppEmergencyStateAdapter(app)
    emergency = EmergencyController(
        lifecycle_factory=app.follower_lifecycle,
        executor=app.executor,
        state=emergency_state,
    )
    service_kwargs: dict[str, Any] = {}
    if on_access_revoked is not None:
        service_kwargs["on_access_revoked"] = on_access_revoked
    if on_account_disconnected is not None:
        service_kwargs["on_account_disconnected"] = on_account_disconnected
    application = UserApplicationService(
        runtime,
        admin_ids=app.cfg.telegram_admin_ids if admin_ids is None else admin_ids,
        onboarding=onboarding,
        builder_onboarding=builder_onboarding,
        emergency_controller=emergency,
        **service_kwargs,
    )

    async def _feed_entry_skip(
        account_id: str, symbol: str, reason: str, attempt_id: str, pos_side: str
    ) -> None:
        await application._record_entry_skipped(
            account_id,
            symbol=symbol,
            reason=reason,
            attempt_id=attempt_id,
            pos_side=pos_side,
        )

    app.coordinator.set_entry_skipped_hook(_feed_entry_skip)
    return Stage2Composition(
        runtime, onboarding, builder_onboarding, emergency_state, emergency, application
    )


__all__ = [
    "AppEmergencyStateAdapter",
    "AppStage2RuntimeAdapter",
    "Stage2Composition",
    "build_stage2_composition",
]
