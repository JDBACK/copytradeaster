"""Heartbeat validation, mismatch resync transitions, and liveness updates for Signal Bridge."""

from __future__ import annotations

from typing import TYPE_CHECKING

from copytradeaster.bridge.projection import BridgeHeartbeatResult
from copytradeaster.bridge.protocol import BridgeHeartbeatPayload
from copytradeaster.logging_utils import get_logger
from copytradeaster.master.projector import MasterDelta

if TYPE_CHECKING:
    from copytradeaster.bridge.source import SignalBridgeSource

log = get_logger(__name__)


def is_stale_heartbeat(src: SignalBridgeSource, payload: BridgeHeartbeatPayload) -> bool:
    stale_same = (
        src._epoch is not None and payload.epoch == src._epoch and payload.seq < src._last_seq
    )
    stale_resync = (
        src._resync_required
        and src._resync_expected_seq is not None
        and (
            (src._resync_expected_epoch is not None and payload.epoch == src._resync_expected_epoch)
            or (
                src._resync_expected_epoch is None
                and src._epoch is not None
                and payload.epoch == src._epoch
            )
        )
        and payload.seq < src._resync_expected_seq
    )
    stale_ahead = (
        src._pending_hb_ahead is not None
        and payload.epoch == src._pending_hb_ahead[0]
        and payload.seq < src._pending_hb_ahead[1]
    )
    return payload.epoch in src._retired_epochs or stale_same or stale_resync or stale_ahead


def mark_heartbeat_mismatch(
    src: SignalBridgeSource,
    payload: BridgeHeartbeatPayload,
    *,
    epoch_mismatch: bool,
    count_mismatch: bool,
    seq_ahead: bool,
) -> None:
    src._resync_required = True
    if epoch_mismatch:
        same_exp = src._resync_expected_epoch == payload.epoch
        if src._epoch is not None and src._epoch != payload.epoch:
            src._retire_epoch(src._epoch)
        if src._resync_expected_epoch is not None and src._resync_expected_epoch != payload.epoch:
            src._retire_epoch(src._resync_expected_epoch)
        src._resync_expected_epoch = payload.epoch
        if payload.seq > 0:
            prev_exp = src._resync_expected_seq if same_exp else None
            src._resync_expected_seq = max(prev_exp or 0, payload.seq)
            if prev_exp is None or payload.seq >= prev_exp:
                src._resync_expected_active = payload.active_positions
        elif not same_exp:
            src._resync_expected_seq = src._resync_expected_active = None
        src._resync_allow_same_seq = False
    else:
        prev_exp = src._resync_expected_seq
        src._resync_expected_seq = max(prev_exp or 0, payload.seq)
        if count_mismatch and not seq_ahead and payload.seq == src._last_seq:
            src._resync_allow_same_seq = True
        elif seq_ahead:
            src._resync_allow_same_seq = False
        if prev_exp is None or payload.seq >= prev_exp:
            src._resync_expected_active = payload.active_positions
    src._pending_hb_ahead = None
    src._stream_is_live = payload.stream_is_live
    if src._has_initial_state:
        src.state.stream_is_live = payload.stream_is_live
    log.warning(
        "bridge heartbeat mismatch (epoch=%s/%s seq=%s/%s active=%s/%s); "
        "marking stale until master-state resync",
        payload.epoch,
        src._epoch,
        payload.seq,
        src._last_seq,
        payload.active_positions,
        src.active_position_count(),
    )


def apply_heartbeat_locked(
    src: SignalBridgeSource,
    payload: BridgeHeartbeatPayload,
    *,
    now_mono: float,
    now_ms: int,
) -> tuple[BridgeHeartbeatResult, tuple[bool, bool] | None, MasterDelta | None]:
    was_fresh = src.is_fresh(now_mono)
    if is_stale_heartbeat(src, payload):
        return (
            BridgeHeartbeatResult(
                payload.epoch,
                payload.seq,
                not src.is_fresh(now_mono),
                src._last_seq,
                src.active_position_count(),
                src._stream_is_live,
                False,
            ),
            None,
            None,
        )
    epoch_mismatch = src._epoch is not None and payload.epoch != src._epoch
    local_active = src.active_position_count()
    count_mismatch = src._has_initial_state and (
        local_active > payload.active_positions
        if src.state.is_scrolled
        else local_active != payload.active_positions
    )
    seq_ahead = (
        src._epoch is not None and payload.epoch == src._epoch and payload.seq > src._last_seq
    )
    single_tick = (
        not epoch_mismatch
        and not src._resync_required
        and src._has_initial_state
        and src._epoch is not None
        and payload.epoch == src._epoch
        and payload.seq == src._last_seq + 1
    )
    if single_tick:
        if (
            src._pending_hb_ahead is None
            or src._pending_hb_ahead[0] != payload.epoch
            or src._pending_hb_ahead[1] != payload.seq
        ):
            src._pending_hb_ahead = (payload.epoch, payload.seq, now_mono)
        if not src._hb_ahead_expired(now_mono):
            src._stream_is_live = src.state.stream_is_live = payload.stream_is_live
            return (
                BridgeHeartbeatResult(
                    payload.epoch,
                    payload.seq,
                    src.is_contact_stale(now_mono),
                    src._last_seq,
                    src.active_position_count(),
                    src._stream_is_live,
                    False,
                ),
                None,
                None,
            )
    if epoch_mismatch or count_mismatch or seq_ahead:
        mark_heartbeat_mismatch(
            src,
            payload,
            epoch_mismatch=epoch_mismatch,
            count_mismatch=count_mismatch,
            seq_ahead=seq_ahead,
        )
        return (
            BridgeHeartbeatResult(
                payload.epoch,
                payload.seq,
                True,
                src._last_seq,
                src.active_position_count(),
                src._stream_is_live,
                False,
            ),
            None,
            None,
        )
    if src._pending_hb_ahead is None:
        src._last_contact_monotonic = now_mono
        if src._has_initial_state:
            src.state.event_time = now_ms
    src._stream_is_live = payload.stream_is_live
    if src._has_initial_state:
        src.state.stream_is_live = payload.stream_is_live
    recovered = (not was_fresh) and src.is_fresh(now_mono)
    notify = (False, True) if recovered else None
    delta = MasterDelta(frozenset({"*"}), src.state.snapshot_copy()) if recovered else None
    res = BridgeHeartbeatResult(
        payload.epoch,
        payload.seq,
        src.is_contact_stale(now_mono),
        src._last_seq,
        src.active_position_count(),
        src._stream_is_live,
        recovered,
    )
    return res, notify, delta


def classify_state_duplicate(src: SignalBridgeSource, payload) -> tuple[bool, bool]:
    """Return ``(is_duplicate, is_exact_current_duplicate)``."""
    stale_old_epoch = payload.epoch in src._retired_epochs or (
        src._resync_required
        and src._resync_expected_epoch is not None
        and src._epoch is not None
        and payload.epoch == src._epoch
        and payload.epoch != src._resync_expected_epoch
    )
    same_epoch = src._epoch is not None and payload.epoch == src._epoch
    same_seq_resync = (
        same_epoch
        and src._resync_required
        and src._resync_allow_same_seq
        and payload.seq == src._last_seq
        and (src._resync_expected_seq is None or payload.seq >= src._resync_expected_seq)
    )
    exact_dup = (
        not stale_old_epoch and same_epoch and payload.seq == src._last_seq and not same_seq_resync
    )
    stale_seq = same_epoch and payload.seq < src._last_seq
    return (stale_old_epoch or stale_seq or exact_dup), exact_dup


def commit_state_watermark(
    src: SignalBridgeSource,
    *,
    payload_epoch: str,
    payload_seq: int,
    stream_is_live: bool,
    next_gen: int,
    now_mono: float,
    still_resync: bool,
    same_seq_retry: bool,
    next_scrolled_closed: set,
    next_ratios: dict,
    next_state,
) -> None:
    if src._epoch is not None and payload_epoch != src._epoch:
        src._retire_epoch(src._epoch)
    if src._resync_expected_epoch is not None and payload_epoch != src._resync_expected_epoch:
        src._retire_epoch(src._resync_expected_epoch)
    src._epoch, src._last_seq, src._generation = payload_epoch, payload_seq, next_gen
    src._last_contact_monotonic, src._stream_is_live = now_mono, stream_is_live
    src._resync_required = still_resync
    if not still_resync:
        src._resync_expected_epoch = src._resync_expected_seq = src._resync_expected_active = None
        src._resync_allow_same_seq = False
    else:
        src._resync_allow_same_seq = same_seq_retry
    src._pending_hb_ahead = None
    src._scrolled_closed_keys, src._episode_alias_ratios = next_scrolled_closed, next_ratios
    src.state, src._has_initial_state = next_state, True
    if src._on_state_change is not None:
        src._on_state_change(src.state)
