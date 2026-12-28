"""Shared Pytest fixtures enforcing offline AWS isolation."""

from __future__ import annotations

import copy
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

import pytest
from moto import mock_aws

from utils.clock import FakeClock
from utils.config import load_config
from utils.isolation import block_outbound_network, isolated_aws_env

REPO_ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture(autouse=True)
def _enforce_isolated_aws_environment() -> Iterator[None]:
    """Guarantee every test runs with dummy credentials and no outbound network."""
    with isolated_aws_env(), block_outbound_network():
        yield


@pytest.fixture()
def base_config(tmp_path: Path) -> dict[str, Any]:
    """Return a fresh copy of repo config.json pointing outputs to tmp_path."""
    cfg = copy.deepcopy(load_config(REPO_ROOT / "config.json"))
    cfg["output_dir"] = str(tmp_path / "output")
    return cfg


@pytest.fixture()
def fake_clock() -> FakeClock:
    """Return a deterministic clock starting at a fixed UTC date."""
    return FakeClock(datetime(2026, 6, 1, 9, 0, 0, tzinfo=timezone.utc))


@pytest.fixture()
def moto_env() -> Iterator[None]:
    """Activate Moto mock_aws for the duration of a test."""
    with mock_aws():
        yield
