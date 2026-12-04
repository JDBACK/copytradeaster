"""Compatibility re-exports for onboarding validation and submission helpers."""

from .submission import (
    activate_account,
    advance_builder_attempt,
    open_ephemeral_client,
    read_signed_bundle,
    recover_approval_sent,
    submit_approve_agent,
    verify_agent_with_client,
)
from .validation import (
    attempt_matches_config,
    build_approve_agent_params,
    build_builder_prepare_result,
    check_identity_conflict,
    datetime_from_ms,
    normalize_address,
    validate_agent_permissions,
    validate_builder_config,
    validate_builder_record,
    validate_master_not_same,
    validate_signed_bundle,
    validate_telegram_user_id,
    verify_wallet_signature,
)

__all__ = (
    ("activate_account", "advance_builder_attempt", "attempt_matches_config")
    + ("build_approve_agent_params", "build_builder_prepare_result", "check_identity_conflict")
    + ("datetime_from_ms", "normalize_address", "open_ephemeral_client")
    + ("read_signed_bundle", "recover_approval_sent")
    + ("submit_approve_agent", "validate_agent_permissions", "validate_builder_config")
    + ("validate_builder_record", "validate_master_not_same", "validate_signed_bundle")
    + ("validate_telegram_user_id", "verify_agent_with_client", "verify_wallet_signature")
)
