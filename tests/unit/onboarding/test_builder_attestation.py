from __future__ import annotations

from typing import Any

import pytest

from copytradeaster.aster.models import BuilderDTO
from copytradeaster.onboarding.builder import validate_builder_record
from copytradeaster.onboarding.errors import OnboardingError
from copytradeaster.onboarding.errors import OnboardingErrorCode as Code
from tests.support.factories import TEST_CONFIG_FEE, make_builder_dto
from tests.unit.onboarding.conftest import BUILDER

USER = "0x1111111111111111111111111111111111111111"
OTHER_BUILDER = "0x9999999999999999999999999999999999999999"
OTHER_USER = "0x8888888888888888888888888888888888888888"


def _rec(**changes: Any) -> BuilderDTO:
    return make_builder_dto(**{"userAddress": USER, "builderAddress": BUILDER, **changes})


def _check(records: list[BuilderDTO], **overrides: Any) -> BuilderDTO:
    return validate_builder_record(
        records,
        **{
            "user_address": USER,
            "builder_address": BUILDER,
            "max_fee_rate": TEST_CONFIG_FEE,
            **overrides,
        },
    )


@pytest.mark.parametrize(
    ("changes", "expected_builder", "expected_fee"),
    [
        pytest.param({}, BUILDER, "0.0001", id="exact"),
        pytest.param(
            {"builderName": "totally-different-name"}, BUILDER, "0.0001", id="ignores_name"
        ),
        pytest.param({"maxFeeRate": "0.00010"}, BUILDER, "0.00010", id="equivalent_decimal"),
        pytest.param({"maxFeeRate": 0.0001}, BUILDER, "0.0001", id="numeric_wire_shape"),
        pytest.param(
            {"builderAddress": BUILDER.upper()}, BUILDER.upper(), "0.0001", id="case_norm"
        ),
    ],
)
def test_valid_builder_record_selection(
    changes: dict[str, Any], expected_builder: str, expected_fee: str
) -> None:
    record = _check([_rec(**changes)], max_fee_rate="0.0001")
    assert (record.builder_address, record.max_fee_rate) == (expected_builder, expected_fee)


@pytest.mark.parametrize(
    ("records", "expected"),
    [
        pytest.param([_rec(userAddress=OTHER_USER)], Code.BUILDER_NOT_CONFIRMED, id="missing_user"),
        pytest.param([], Code.BUILDER_NOT_CONFIRMED, id="empty_records"),
        pytest.param(
            [_rec(builderAddress=OTHER_BUILDER)], Code.BUILDER_MISMATCH, id="other_builder"
        ),
        pytest.param([_rec(maxFeeRate="0.0002")], Code.BUILDER_FEE_MISMATCH, id="fee_mismatch"),
        pytest.param(
            [_rec(maxFeeRate="not-a-number")], Code.BUILDER_FEE_MISMATCH, id="malformed_fee"
        ),
        pytest.param(
            [
                BuilderDTO.model_validate(
                    {"userAddress": None, "builderAddress": None, "maxFeeRate": None}
                )
            ],
            Code.BUILDER_NOT_CONFIRMED,
            id="null_critical_fields",
        ),
    ],
)
def test_invalid_builder_records_fail_closed(records: list[BuilderDTO], expected: Code) -> None:
    with pytest.raises(OnboardingError) as exc:
        _check(records)
    assert exc.value.code is expected


def test_expected_cap_must_be_numeric() -> None:
    with pytest.raises(OnboardingError):
        _check([_rec()], max_fee_rate="nan-evil")
    with pytest.raises(OnboardingError):
        _check([_rec(maxFeeRate="nan")], max_fee_rate="nan")


def test_error_carries_no_exchange_payload() -> None:
    with pytest.raises(OnboardingError) as exc:
        _check([_rec(builderAddress=OTHER_BUILDER)])
    assert OTHER_BUILDER.lower() not in str(exc.value).lower()
