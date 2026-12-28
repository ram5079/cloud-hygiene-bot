"""Tests for the AWS Lambda-compatible entry point."""

from __future__ import annotations

from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import boto3
import pytest

from lambda_function import lambda_handler
from services.state_store import StateStore
from utils.clients import ClientFactory
from utils.clock import FakeClock


def test_lambda_handler_invalid_config_returns_500(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:  # type: ignore[name-defined]
    monkeypatch.setenv("CONFIG_PATH", str(tmp_path / "missing.json"))
    resp = lambda_handler({}, None, emit_stdout=False, write_reports=False)
    assert resp["statusCode"] == 500
    assert resp["body"]["status"] == "ABORTED"


def test_lambda_handler_rejects_production_account(base_config: dict[str, Any]) -> None:
    fake_sts = MagicMock()
    fake_sts.get_caller_identity.return_value = {
        "Account": "999999999999",
        "Arn": "arn:aws:iam::999999999999:user/prod",
        "UserId": "AIDAPROD",
    }
    cf = ClientFactory(overrides={("sts", "us-east-1"): fake_sts})
    resp = lambda_handler({}, None, config=base_config, client_factory=cf, emit_stdout=False, write_reports=False)
    assert resp["statusCode"] == 403
    assert resp["body"]["status"] == "ABORTED"


def test_lambda_handler_succeeds_in_mock_env(
    base_config: dict[str, Any], fake_clock: FakeClock, moto_env: None
) -> None:
    sns = boto3.client("sns", region_name="us-east-1")
    base_config["notifications"]["sns_topic_arn"] = sns.create_topic(Name="cloud-hygiene-notifications")["TopicArn"]
    base_config["enabled_scanners"] = ["ebs"]
    StateStore(config=base_config, client_factory=ClientFactory()).ensure_table_exists()

    resp = lambda_handler(
        {"source": "aws.events"},
        None,
        config=base_config,
        client_factory=ClientFactory(),
        clock=fake_clock,
        emit_stdout=False,
        write_reports=True,
    )
    assert resp["statusCode"] == 200
    assert resp["body"]["status"] == "SUCCESS"
    assert Path(resp["body"]["output_files"]["dashboard_html"]).exists()
