"""Independent paginated RDS instance scanner with strict metric coverage checks."""

from __future__ import annotations

import math
from datetime import timedelta
from typing import Any

from botocore.exceptions import ClientError

from scanners.base import BaseScanner, ResourceCandidate
from utils.retry import call_with_retry
from utils.tags import find_exclusion_reason, normalize_tags


class RDSScanner(BaseScanner):
    """Detects idle standalone RDS DB instances using CloudWatch metrics.

    Safety rule: If CloudWatch returns fewer datapoints than required by
    ``min_datapoint_coverage_ratio`` across the configured observation window,
    the instance is classified as ``INDETERMINATE`` and skipped safely.
    """

    resource_type = "rds"

    def _pricing(self, instance_class: str, allocated_gb: float) -> tuple[float, float]:
        pricing = self.config["pricing"]
        hourly_map = pricing["rds_instance_hourly_usd"]
        hourly_usd = float(hourly_map.get(instance_class, hourly_map["default"]))
        storage_rate = float(pricing["rds_storage_gb_month_usd"])
        snapshot_rate = float(pricing["rds_snapshot_gb_month_usd"])
        monthly_savings = round((hourly_usd * 730.0) + (allocated_gb * storage_rate), 4)
        backup_cost = round(allocated_gb * snapshot_rate, 4)
        return monthly_savings, backup_cost

    def _fetch_tags(self, rds_client: Any, db_arn: str) -> dict[str, str]:
        if not db_arn:
            return {}
        resp = call_with_retry(
            lambda: rds_client.list_tags_for_resource(ResourceName=db_arn),
            **self._retry_kwargs(),
        )
        return normalize_tags(resp.get("TagList"))

    def _fetch_metric(
        self,
        cw_client: Any,
        *,
        db_id: str,
        metric_name: str,
        statistic: str,
    ) -> list[float]:
        rds_cfg = self.config["rds"]
        obs_days = int(rds_cfg["observation_period_days"])
        period = int(rds_cfg["metric_period_seconds"])
        end_time = self.clock.now()
        start_time = end_time - timedelta(days=obs_days)

        resp = call_with_retry(
            lambda: cw_client.get_metric_statistics(
                Namespace="AWS/RDS",
                MetricName=metric_name,
                Dimensions=[{"Name": "DBInstanceIdentifier", "Value": db_id}],
                StartTime=start_time,
                EndTime=end_time,
                Period=period,
                Statistics=[statistic],
            ),
            **self._retry_kwargs(),
        )
        values: list[float] = []
        for dp in resp.get("Datapoints", []):
            val = dp.get(statistic)
            if isinstance(val, (int, float)) and not isinstance(val, bool):
                values.append(float(val))
        return values

    def _evaluate_instance(self, inst: dict[str, Any], region: str) -> ResourceCandidate:
        db_id = str(inst["DBInstanceIdentifier"])
        db_arn = str(inst.get("DBInstanceArn", ""))
        db_status = str(inst.get("DBInstanceStatus", "unknown"))
        instance_class = str(inst.get("DBInstanceClass", "default"))
        allocated_gb = float(inst.get("AllocatedStorage", 0))
        deletion_protection = bool(inst.get("DeletionProtection", False))
        savings, backup_cost = self._pricing(instance_class, allocated_gb)

        rds_client = self.client_factory.get("rds", region)
        cw_client = self.client_factory.get("cloudwatch", region)

        try:
            tags = self._fetch_tags(rds_client, db_arn)
        except Exception as exc:
            return ResourceCandidate(
                resource_type=self.resource_type,
                resource_id=db_id,
                region=region,
                status="INDETERMINATE",
                reason=f"tag_lookup_failed:{type(exc).__name__}",
                size_gb=allocated_gb,
            )

        if self.config["rds"].get("skip_if_deletion_protection", True) and deletion_protection:
            return ResourceCandidate(
                resource_type=self.resource_type,
                resource_id=db_id,
                region=region,
                status="PROTECTED",
                reason="rds_deletion_protection_enabled",
                protected_reason="rds_deletion_protection_enabled",
                tags=tags,
                size_gb=allocated_gb,
                estimated_monthly_savings_usd=savings,
                estimated_backup_monthly_cost_usd=backup_cost,
                metadata={"instance_class": instance_class, "db_status": db_status},
            )

        exclusion = find_exclusion_reason(tags, self.config["exclusion_tags"])
        if exclusion:
            return ResourceCandidate(
                resource_type=self.resource_type,
                resource_id=db_id,
                region=region,
                status="PROTECTED",
                reason=exclusion,
                protected_reason=exclusion,
                tags=tags,
                size_gb=allocated_gb,
                estimated_monthly_savings_usd=savings,
                estimated_backup_monthly_cost_usd=backup_cost,
                metadata={"instance_class": instance_class, "db_status": db_status},
            )

        if db_status != "available":
            return ResourceCandidate(
                resource_type=self.resource_type,
                resource_id=db_id,
                region=region,
                status="ACTIVE",
                reason=f"db_status_{db_status}",
                tags=tags,
                size_gb=allocated_gb,
                metadata={"instance_class": instance_class, "db_status": db_status},
            )

        # Require sufficient CloudWatch metric coverage across observation window
        rds_cfg = self.config["rds"]
        obs_days = int(rds_cfg["observation_period_days"])
        period = int(rds_cfg["metric_period_seconds"])
        coverage_ratio = float(rds_cfg["min_datapoint_coverage_ratio"])
        expected_buckets = max(1, math.ceil((obs_days * 86400) / period))
        min_required = max(1, math.ceil(expected_buckets * coverage_ratio))

        try:
            cpu_values = self._fetch_metric(
                cw_client,
                db_id=db_id,
                metric_name="CPUUtilization",
                statistic="Average",
            )
            conn_values = self._fetch_metric(
                cw_client,
                db_id=db_id,
                metric_name="DatabaseConnections",
                statistic="Maximum",
            )
        except Exception as exc:
            return ResourceCandidate(
                resource_type=self.resource_type,
                resource_id=db_id,
                region=region,
                status="INDETERMINATE",
                reason=f"cloudwatch_query_failed:{type(exc).__name__}",
                tags=tags,
                size_gb=allocated_gb,
                metadata={"instance_class": instance_class},
            )

        if len(cpu_values) < min_required or len(conn_values) < min_required:
            return ResourceCandidate(
                resource_type=self.resource_type,
                resource_id=db_id,
                region=region,
                status="INDETERMINATE",
                reason="insufficient_cloudwatch_datapoints",
                tags=tags,
                size_gb=allocated_gb,
                metadata={
                    "instance_class": instance_class,
                    "cpu_datapoints": len(cpu_values),
                    "conn_datapoints": len(conn_values),
                    "min_required_datapoints": min_required,
                    "expected_buckets": expected_buckets,
                },
            )

        avg_cpu = sum(cpu_values) / len(cpu_values)
        max_conn = max(conn_values)
        cpu_threshold = float(rds_cfg["max_avg_cpu_percent"])
        conn_threshold = float(rds_cfg["max_connections"])

        if avg_cpu < cpu_threshold and max_conn <= conn_threshold:
            return ResourceCandidate(
                resource_type=self.resource_type,
                resource_id=db_id,
                region=region,
                status="IDLE",
                reason="idle_cpu_and_connections",
                tags=tags,
                size_gb=allocated_gb,
                estimated_monthly_savings_usd=savings,
                estimated_backup_monthly_cost_usd=backup_cost,
                metadata={
                    "instance_class": instance_class,
                    "avg_cpu_percent": round(avg_cpu, 2),
                    "max_connections": max_conn,
                    "cpu_datapoints": len(cpu_values),
                    "conn_datapoints": len(conn_values),
                    "observation_period_days": obs_days,
                },
            )

        return ResourceCandidate(
            resource_type=self.resource_type,
            resource_id=db_id,
            region=region,
            status="ACTIVE",
            reason="active_cpu_or_connections",
            tags=tags,
            size_gb=allocated_gb,
            metadata={
                "instance_class": instance_class,
                "avg_cpu_percent": round(avg_cpu, 2),
                "max_connections": max_conn,
            },
        )

    def scan(self, region: str) -> list[ResourceCandidate]:
        rds = self.client_factory.get("rds", region)
        paginator = rds.get_paginator("describe_db_instances")

        def _fetch_all() -> list[dict[str, Any]]:
            instances: list[dict[str, Any]] = []
            for page in paginator.paginate():
                instances.extend(page.get("DBInstances", []))
            return instances

        raw_instances = call_with_retry(_fetch_all, **self._retry_kwargs())
        return [self._evaluate_instance(inst, region) for inst in raw_instances]

    def recheck(self, resource_id: str, region: str) -> ResourceCandidate:
        rds = self.client_factory.get("rds", region)
        try:
            resp = call_with_retry(
                lambda: rds.describe_db_instances(DBInstanceIdentifier=resource_id),
                **self._retry_kwargs(),
            )
        except ClientError as exc:
            code = exc.response.get("Error", {}).get("Code", "")
            if code in {"DBInstanceNotFound", "DBInstanceNotFoundFault"}:
                return ResourceCandidate(
                    resource_type=self.resource_type,
                    resource_id=resource_id,
                    region=region,
                    status="NOT_FOUND",
                    reason="db_instance_not_found",
                )
            return ResourceCandidate(
                resource_type=self.resource_type,
                resource_id=resource_id,
                region=region,
                status="INDETERMINATE",
                reason=f"recheck_error:{code or type(exc).__name__}",
            )

        instances = resp.get("DBInstances", [])
        if not instances:
            return ResourceCandidate(
                resource_type=self.resource_type,
                resource_id=resource_id,
                region=region,
                status="NOT_FOUND",
                reason="db_instance_not_found",
            )
        return self._evaluate_instance(instances[0], region)
