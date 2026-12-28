"""Production account guard using STS caller identity validation."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from utils.clients import ClientFactory
from utils.retry import call_with_retry


class AccountGuardError(RuntimeError):
    """Raised when account identity cannot be verified or is not allowlisted."""


@dataclass(frozen=True)
class AccountIdentity:
    """Verified AWS caller identity."""

    account_id: str
    arn: str
    user_id: str


class AccountGuard:
    """Enforces an explicit allowlist of non-production AWS account IDs."""

    def __init__(self, *, config: dict[str, Any], client_factory: ClientFactory) -> None:
        self.config = config
        self.client_factory = client_factory
        self.allowed_accounts = frozenset(config["allowed_accounts"])

    def verify(self, region: str | None = None) -> AccountIdentity:
        """Call ``sts:GetCallerIdentity`` and reject any disallowed or invalid account."""
        target_region = region or self.config["regions"][0]
        sts = self.client_factory.get("sts", target_region)
        policy = self.config["retry_policy"]

        try:
            resp = call_with_retry(
                lambda: sts.get_caller_identity(),
                max_attempts=policy["max_attempts"],
                base_delay_seconds=policy["base_delay_seconds"],
                max_delay_seconds=policy["max_delay_seconds"],
                jitter_ratio=policy["jitter_ratio"],
            )
        except Exception as exc:
            raise AccountGuardError(
                f"Failed to verify AWS account identity via STS: {type(exc).__name__}: {exc}"
            ) from exc

        account_id = str(resp.get("Account", "")).strip()
        if not (len(account_id) == 12 and account_id.isdigit()):
            raise AccountGuardError(
                f"Invalid account ID returned by STS: '{account_id}'."
            )

        if account_id not in self.allowed_accounts:
            raise AccountGuardError(
                f"Account '{account_id}' is NOT in allowed non-production accounts "
                f"{sorted(self.allowed_accounts)}. Aborting safely."
            )

        return AccountIdentity(
            account_id=account_id,
            arn=str(resp.get("Arn", "")),
            user_id=str(resp.get("UserId", "")),
        )
