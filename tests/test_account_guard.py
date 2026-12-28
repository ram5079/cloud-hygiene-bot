"""Tests for STS account identity validation and production account guard."""

from __future__ import annotations

from typing import Any
from unittest.mock import MagicMock

import pytest
from botocore.exceptions import ClientError

from services.account_guard import AccountGuard, AccountGuardError
from utils.clients import ClientFactory


def test_allowlisted_mock_account_passes(base_config: dict[str, Any], moto_env: None) -> None:
    guard = AccountGuard(config=base_config, client_factory=ClientFactory())
    identity = guard.verify()
    assert identity.account_id == "123456789012"


def test_production_account_is_rejected(base_config: dict[str, Any]) -> None:
    fake_sts = MagicMock()
    fake_sts.get_caller_identity.return_value = {
        "Account": "999999999999",
        "Arn": "arn:aws:iam::999999999999:role/prod-admin",
        "UserId": "AROAEXAMPLE",
    }
    cf = ClientFactory(overrides={("sts", "us-east-1"): fake_sts})
    guard = AccountGuard(config=base_config, client_factory=cf)

    with pytest.raises(AccountGuardError, match="NOT in allowed"):
        guard.verify()


def test_sts_failure_fails_closed(base_config: dict[str, Any]) -> None:
    fake_sts = MagicMock()
    fake_sts.get_caller_identity.side_effect = ClientError(
        {"Error": {"Code": "AccessDenied", "Message": "denied"}},
        "GetCallerIdentity",
    )
    cf = ClientFactory(overrides={("sts", "us-east-1"): fake_sts})
    guard = AccountGuard(config=base_config, client_factory=cf)

    with pytest.raises(AccountGuardError, match="Failed to verify"):
        guard.verify()
