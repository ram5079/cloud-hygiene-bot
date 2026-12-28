"""Base interface and standardized data model for pluggable resource scanners."""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any

from utils.clock import Clock
from utils.clients import ClientFactory


def make_resource_key(account_id: str, region: str, resource_type: str, resource_id: str) -> str:
    """Build the canonical DynamoDB partition key for a tracked resource."""
    return f"{account_id}#{region}#{resource_type}#{resource_id}"


@dataclass
class ResourceCandidate:
    """Standardized evaluation result emitted by every resource scanner.

    ``status`` values:
    - ``"IDLE"``: Eligible for hygiene workflow (if unprotected and owner valid).
    - ``"PROTECTED"``: Excluded by tag, deletion protection, or safety rule.
    - ``"ACTIVE"``: Exists and is currently in use / recently modified.
    - ``"INDETERMINATE"``: Cannot verify state safely (e.g., sparse RDS metrics).
    - ``"UNSUPPORTED"``: Explicitly skipped unsafe resource type (e.g., versioned S3).
    - ``"NOT_FOUND"``: Resource no longer exists.
    """

    resource_type: str
    resource_id: str
    region: str
    status: str
    reason: str
    tags: dict[str, str] = field(default_factory=dict)
    size_gb: float = 0.0
    estimated_monthly_savings_usd: float = 0.0
    estimated_backup_monthly_cost_usd: float = 0.0
    protected_reason: str | None = None
    metadata: dict[str, Any] = field(default_factory=dict)

    @property
    def is_idle(self) -> bool:
        return self.status == "IDLE"

    @property
    def is_protected(self) -> bool:
        return self.status == "PROTECTED"


class BaseScanner(ABC):
    """Abstract base class implemented by all independent resource scanners."""

    resource_type: str

    def __init__(
        self,
        *,
        config: dict[str, Any],
        client_factory: ClientFactory,
        clock: Clock,
    ) -> None:
        self.config = config
        self.client_factory = client_factory
        self.clock = clock

    def _retry_kwargs(self) -> dict[str, Any]:
        policy = self.config["retry_policy"]
        return {
            "max_attempts": policy["max_attempts"],
            "base_delay_seconds": policy["base_delay_seconds"],
            "max_delay_seconds": policy["max_delay_seconds"],
            "jitter_ratio": policy["jitter_ratio"],
        }

    @abstractmethod
    def scan(self, region: str) -> list[ResourceCandidate]:
        """Discover resources in ``region`` and classify each candidate."""

    @abstractmethod
    def recheck(self, resource_id: str, region: str) -> ResourceCandidate:
        """Re-fetch a single resource's live state and protection tags."""
