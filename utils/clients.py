"""Boto3 client factory allowing dependency injection for local mocking."""

from __future__ import annotations

from typing import Any

import boto3
from botocore.config import Config

DEFAULT_BOTO_CONFIG = Config(
    connect_timeout=5,
    read_timeout=15,
    retries={"max_attempts": 1, "mode": "standard"},  # Retries handled by utils.retry
)


class ClientFactory:
    """Creates regional Boto3 clients or returns pre-injected mock clients."""

    def __init__(self, overrides: dict[tuple[str, str], Any] | None = None) -> None:
        self._overrides: dict[tuple[str, str], Any] = dict(overrides or {})
        self._cache: dict[tuple[str, str], Any] = {}

    def register_override(self, service_name: str, region: str, client: Any) -> None:
        """Inject a stubbed or mocked client for a specific service and region."""
        self._overrides[(service_name, region)] = client

    def get(self, service_name: str, region: str) -> Any:
        """Return a Boto3 client for ``service_name`` and ``region``."""
        key = (service_name, region)
        if key in self._overrides:
            return self._overrides[key]
        if key not in self._cache:
            self._cache[key] = boto3.client(
                service_name,
                region_name=region,
                config=DEFAULT_BOTO_CONFIG,
            )
        return self._cache[key]
