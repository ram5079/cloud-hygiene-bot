"""Unit tests for config loading and strict safety validation."""

from __future__ import annotations

import copy
import json
from pathlib import Path

import pytest

from utils.config import ConfigError, load_config, validate_config

REPO_ROOT = Path(__file__).resolve().parent.parent


def test_repo_config_is_valid_and_dry_run_by_default() -> None:
    cfg = load_config(REPO_ROOT / "config.json")
    assert cfg["dry_run"] is True
    assert cfg["grace_period_days"] == 7
    assert cfg["allowed_accounts"] == ["123456789012"]
    assert set(cfg["enabled_scanners"]) == {"ebs", "rds", "s3"}


def test_missing_config_file_raises_config_error(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="not found"):
        load_config(tmp_path / "does_not_exist.json")


def test_malformed_json_raises_config_error(tmp_path: Path) -> None:
    bad = tmp_path / "bad.json"
    bad.write_text("{not valid json", encoding="utf-8")
    with pytest.raises(ConfigError, match="Malformed JSON"):
        load_config(bad)


def test_empty_allowed_accounts_rejected() -> None:
    raw = json.loads((REPO_ROOT / "config.json").read_text(encoding="utf-8"))
    raw["allowed_accounts"] = []
    with pytest.raises(ConfigError, match="allowed_accounts"):
        validate_config(raw)


def test_invalid_account_id_format_rejected() -> None:
    raw = json.loads((REPO_ROOT / "config.json").read_text(encoding="utf-8"))
    raw["allowed_accounts"] = ["12345"]
    with pytest.raises(ConfigError, match="12 digits"):
        validate_config(raw)


def test_unknown_scanner_rejected() -> None:
    raw = json.loads((REPO_ROOT / "config.json").read_text(encoding="utf-8"))
    raw["enabled_scanners"] = ["ebs", "lambda"]
    with pytest.raises(ConfigError, match="Unknown scanner"):
        validate_config(raw)


def test_negative_grace_period_rejected() -> None:
    raw = json.loads((REPO_ROOT / "config.json").read_text(encoding="utf-8"))
    raw["grace_period_days"] = 0
    with pytest.raises(ConfigError, match="grace_period_days"):
        validate_config(raw)


def test_non_bool_dry_run_rejected() -> None:
    raw = json.loads((REPO_ROOT / "config.json").read_text(encoding="utf-8"))
    raw["dry_run"] = "false"
    with pytest.raises(ConfigError, match="dry_run"):
        validate_config(raw)


def test_invalid_rds_coverage_ratio_rejected() -> None:
    raw = json.loads((REPO_ROOT / "config.json").read_text(encoding="utf-8"))
    raw["rds"]["min_datapoint_coverage_ratio"] = 1.5
    with pytest.raises(ConfigError, match="min_datapoint_coverage_ratio"):
        validate_config(raw)


def test_invalid_dry_run_env_var_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DRY_RUN", "maybe")
    with pytest.raises(ConfigError, match="DRY_RUN"):
        load_config(REPO_ROOT / "config.json")


def test_dry_run_env_var_override(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DRY_RUN", "false")
    cfg = copy.deepcopy(load_config(REPO_ROOT / "config.json"))
    assert cfg["dry_run"] is False
