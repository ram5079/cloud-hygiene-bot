"""Execution metrics tracking and CloudWatch PutMetricData publishing."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from utils.clients import ClientFactory
from utils.retry import call_with_retry


@dataclass
class RunMetrics:
    """Aggregated counters and cost figures for a single bot execution."""

    discovered_total: int = 0
    discovered_by_type: dict[str, int] = field(default_factory=dict)
    notifications_succeeded: int = 0
    notifications_failed: int = 0
    in_grace_period: int = 0
    grace_periods_reset: int = 0
    snapshots_pending: int = 0
    snapshots_completed: int = 0
    snapshots_failed: int = 0
    cleanup_succeeded: int = 0
    cleanup_failed: int = 0
    resources_skipped: int = 0
    resources_protected: int = 0
    resources_indeterminate: int = 0
    resources_unsupported: int = 0
    estimated_gross_monthly_savings_usd: float = 0.0
    estimated_backup_cost_monthly_usd: float = 0.0
    estimated_net_monthly_savings_usd: float = 0.0
    actual_realized_monthly_savings_usd: float = 0.0
    run_aborted: int = 0
    run_succeeded: int = 0

    def record_discovery(self, resource_type: str) -> None:
        self.discovered_total += 1
        self.discovered_by_type[resource_type] = self.discovered_by_type.get(resource_type, 0) + 1

    def to_dict(self) -> dict[str, Any]:
        return {
            "discovered_total": self.discovered_total,
            "discovered_by_type": dict(self.discovered_by_type),
            "notifications_succeeded": self.notifications_succeeded,
            "notifications_failed": self.notifications_failed,
            "in_grace_period": self.in_grace_period,
            "grace_periods_reset": self.grace_periods_reset,
            "snapshots_pending": self.snapshots_pending,
            "snapshots_completed": self.snapshots_completed,
            "snapshots_failed": self.snapshots_failed,
            "cleanup_succeeded": self.cleanup_succeeded,
            "cleanup_failed": self.cleanup_failed,
            "resources_skipped": self.resources_skipped,
            "resources_protected": self.resources_protected,
            "resources_indeterminate": self.resources_indeterminate,
            "resources_unsupported": self.resources_unsupported,
            "estimated_gross_monthly_savings_usd": round(self.estimated_gross_monthly_savings_usd, 4),
            "estimated_backup_cost_monthly_usd": round(self.estimated_backup_cost_monthly_usd, 4),
            "estimated_net_monthly_savings_usd": round(self.estimated_net_monthly_savings_usd, 4),
            "actual_realized_monthly_savings_usd": round(self.actual_realized_monthly_savings_usd, 4),
            "run_aborted": self.run_aborted,
            "run_succeeded": self.run_succeeded,
        }


class CloudWatchPublisher:
    """Publishes execution metrics to Amazon CloudWatch (mocked locally)."""

    def __init__(self, *, config: dict[str, Any], client_factory: ClientFactory) -> None:
        self.config = config
        self.client_factory = client_factory
        self.namespace = str(config["cloudwatch_namespace"])

    def publish(
        self,
        *,
        metrics: RunMetrics,
        account_id: str,
        region: str,
        dry_run: bool,
    ) -> int:
        """Send metric data points to CloudWatch in batches of <= 20 items."""
        base_dims = [
            {"Name": "AccountId", "Value": account_id},
            {"Name": "DryRun", "Value": str(dry_run).lower()},
        ]
        metric_data: list[dict[str, Any]] = [
            {"MetricName": "ResourcesDiscovered", "Dimensions": base_dims, "Unit": "Count", "Value": float(metrics.discovered_total)},
            {"MetricName": "NotificationsSucceeded", "Dimensions": base_dims, "Unit": "Count", "Value": float(metrics.notifications_succeeded)},
            {"MetricName": "NotificationsFailed", "Dimensions": base_dims, "Unit": "Count", "Value": float(metrics.notifications_failed)},
            {"MetricName": "ResourcesInGracePeriod", "Dimensions": base_dims, "Unit": "Count", "Value": float(metrics.in_grace_period)},
            {"MetricName": "GracePeriodsReset", "Dimensions": base_dims, "Unit": "Count", "Value": float(metrics.grace_periods_reset)},
            {"MetricName": "SnapshotsPending", "Dimensions": base_dims, "Unit": "Count", "Value": float(metrics.snapshots_pending)},
            {"MetricName": "SnapshotsCompleted", "Dimensions": base_dims, "Unit": "Count", "Value": float(metrics.snapshots_completed)},
            {"MetricName": "SnapshotsFailed", "Dimensions": base_dims, "Unit": "Count", "Value": float(metrics.snapshots_failed)},
            {"MetricName": "CleanupSucceeded", "Dimensions": base_dims, "Unit": "Count", "Value": float(metrics.cleanup_succeeded)},
            {"MetricName": "CleanupFailed", "Dimensions": base_dims, "Unit": "Count", "Value": float(metrics.cleanup_failed)},
            {"MetricName": "ResourcesSkipped", "Dimensions": base_dims, "Unit": "Count", "Value": float(metrics.resources_skipped)},
            {"MetricName": "ResourcesProtected", "Dimensions": base_dims, "Unit": "Count", "Value": float(metrics.resources_protected)},
            {"MetricName": "ResourcesIndeterminate", "Dimensions": base_dims, "Unit": "Count", "Value": float(metrics.resources_indeterminate)},
            {"MetricName": "EstimatedGrossMonthlySavingsUSD", "Dimensions": base_dims, "Unit": "None", "Value": round(metrics.estimated_gross_monthly_savings_usd, 4)},
            {"MetricName": "EstimatedBackupCostUSD", "Dimensions": base_dims, "Unit": "None", "Value": round(metrics.estimated_backup_cost_monthly_usd, 4)},
            {"MetricName": "EstimatedNetMonthlySavingsUSD", "Dimensions": base_dims, "Unit": "None", "Value": round(metrics.estimated_net_monthly_savings_usd, 4)},
            {"MetricName": "RunAborted", "Dimensions": base_dims, "Unit": "Count", "Value": float(metrics.run_aborted)},
            {"MetricName": "RunSucceeded", "Dimensions": base_dims, "Unit": "Count", "Value": float(metrics.run_succeeded)},
        ]

        for rtype, count in metrics.discovered_by_type.items():
            metric_data.append(
                {
                    "MetricName": "ResourcesDiscoveredByType",
                    "Dimensions": base_dims + [{"Name": "ResourceType", "Value": rtype}],
                    "Unit": "Count",
                    "Value": float(count),
                }
            )

        cw = self.client_factory.get("cloudwatch", region)
        policy = self.config["retry_policy"]
        published = 0
        for idx in range(0, len(metric_data), 20):
            batch = metric_data[idx : idx + 20]
            call_with_retry(
                lambda b=batch: cw.put_metric_data(Namespace=self.namespace, MetricData=b),
                max_attempts=policy["max_attempts"],
                base_delay_seconds=policy["base_delay_seconds"],
                max_delay_seconds=policy["max_delay_seconds"],
                jitter_ratio=policy["jitter_ratio"],
            )
            published += len(batch)
        return published
