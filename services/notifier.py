"""Owner notification service backed by Amazon SNS (simulated locally).

Important Limitation:
    SNS ``publish`` success confirms only that the message was accepted by the
    SNS topic. It does **not** guarantee that the resource owner actually
    received, opened, or read the email.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any

from scanners.base import ResourceCandidate
from utils.clients import ClientFactory
from utils.retry import call_with_retry


@dataclass(frozen=True)
class NotificationResult:
    """Outcome of attempting to notify a resource owner."""

    success: bool
    owner_email: str
    message_id: str | None = None
    error: str | None = None
    delivery_note: str = (
        "SNS publish success confirms topic acceptance only; "
        "it does not guarantee email receipt or reading."
    )


class SNSNotifier:
    """Publishes structured hygiene notifications to a configured SNS topic."""

    def __init__(
        self,
        *,
        config: dict[str, Any],
        client_factory: ClientFactory,
        region: str | None = None,
    ) -> None:
        self.config = config
        self.client_factory = client_factory
        self.region = region or config["regions"][0]
        self.topic_arn = str(config["notifications"]["sns_topic_arn"])

    def _retry_kwargs(self) -> dict[str, Any]:
        policy = self.config["retry_policy"]
        return {
            "max_attempts": policy["max_attempts"],
            "base_delay_seconds": policy["base_delay_seconds"],
            "max_delay_seconds": policy["max_delay_seconds"],
            "jitter_ratio": policy["jitter_ratio"],
        }

    def notify(
        self,
        *,
        account_id: str,
        candidate: ResourceCandidate,
        owner_email: str,
        grace_expires_at: str,
        cycle_id: int,
    ) -> NotificationResult:
        """Publish an owner warning message to SNS for an idle resource."""
        sns = self.client_factory.get("sns", self.region)
        action_word = "archived and removed from standard storage" if candidate.resource_type == "s3" else "snapshotted and deleted"
        subject = (
            f"[Cloud Hygiene] Action Scheduled ({self.config['grace_period_days']}d): "
            f"{candidate.resource_type.upper()} {candidate.resource_id}"
        )[:100]  # SNS subject max length is 100 characters

        payload = {
            "event": "cloud_hygiene_grace_period_started",
            "account_id": account_id,
            "region": candidate.region,
            "resource_type": candidate.resource_type,
            "resource_id": candidate.resource_id,
            "cycle_id": cycle_id,
            "owner_email": owner_email,
            "reason": candidate.reason,
            "estimated_monthly_savings_usd": candidate.estimated_monthly_savings_usd,
            "grace_period_days": self.config["grace_period_days"],
            "grace_expires_at": grace_expires_at,
            "planned_action": f"If still eligible after grace period, resource will be {action_word}.",
            "opt_out_instruction": "Add tag DoNotDelete=true (or reattach/activate the resource) before grace period expiry.",
            "pricing_disclaimer": self.config["pricing"]["disclaimer"],
            "delivery_disclaimer": self.config["notifications"].get(
                "delivery_disclaimer",
                "SNS publish does not guarantee email receipt or reading.",
            ),
        }

        try:
            resp = call_with_retry(
                lambda: sns.publish(
                    TopicArn=self.topic_arn,
                    Subject=subject,
                    Message=json.dumps(payload, indent=2),
                    MessageAttributes={
                        "owner_email": {"DataType": "String", "StringValue": owner_email},
                        "resource_type": {"DataType": "String", "StringValue": candidate.resource_type},
                        "resource_id": {"DataType": "String", "StringValue": candidate.resource_id[:256]},
                        "cycle_id": {"DataType": "String", "StringValue": str(cycle_id)},
                    },
                ),
                **self._retry_kwargs(),
            )
            return NotificationResult(
                success=True,
                owner_email=owner_email,
                message_id=str(resp.get("MessageId", "")),
            )
        except Exception as exc:
            return NotificationResult(
                success=False,
                owner_email=owner_email,
                error=f"{type(exc).__name__}: {exc}",
            )
