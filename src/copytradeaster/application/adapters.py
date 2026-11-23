"""Concrete Stage 2 adapters over the existing application composition (facade)."""

from __future__ import annotations

from copytradeaster.application.adapters_onboarding import (
    BuilderOnboardingAdapter,
    DirectOnboardingAdapter,
    SqliteOnboardingStore,
)
from copytradeaster.application.adapters_onboarding import (
    prepare_follower_leverage as _prepare_follower_leverage,
)
from copytradeaster.application.adapters_runtime import (
    AppEmergencyStateAdapter,
    AppStage2RuntimeAdapter,
    Stage2Composition,
    build_stage2_composition,
)

__all__ = [
    "AppEmergencyStateAdapter",
    "AppStage2RuntimeAdapter",
    "BuilderOnboardingAdapter",
    "DirectOnboardingAdapter",
    "SqliteOnboardingStore",
    "Stage2Composition",
    "_prepare_follower_leverage",
    "build_stage2_composition",
]
