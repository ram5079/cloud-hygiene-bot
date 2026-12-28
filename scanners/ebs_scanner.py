"""Independent paginated EBS volume scanner."""

from __future__ import annotations

from datetime import timedelta, timezone
from typing import Any

from botocore.exceptions import ClientError

from scanners.base import BaseScanner, ResourceCandidate
from utils.retry import call_with_retry
from utils.tags import find_exclusion_reason, normalize_tags


class EBSScanner(BaseScanner):
    """Detects unattached EBS volumes (`State == 'available'`, zero attachments)."""

    resource_type = "ebs"

    def _pricing(self, size_gb: float) -> tuple[float, float]:
        pricing = self.config["pricing"]
        monthly_savings = round(size_gb * float(pricing["ebs_gp3_gb_month_usd"]), 4)
        backup_cost = round(size_gb * float(pricing["ebs_snapshot_gb_month_usd"]), 4)
        return monthly_savings, backup_cost

    def _evaluate_volume(self, vol: dict[str, Any], region: str) -> ResourceCandidate:
        volume_id = str(vol["VolumeId"])
        state = str(vol.get("State", "unknown"))
        attachments = vol.get("Attachments") or []
        size_gb = float(vol.get("Size", 0))
        tags = normalize_tags(vol.get("Tags"))
        savings, backup_cost = self._pricing(size_gb)

        exclusion = find_exclusion_reason(tags, self.config["exclusion_tags"])
        if exclusion:
            return ResourceCandidate(
                resource_type=self.resource_type,
                resource_id=volume_id,
                region=region,
                status="PROTECTED",
                reason=exclusion,
                protected_reason=exclusion,
                tags=tags,
                size_gb=size_gb,
                estimated_monthly_savings_usd=savings,
                estimated_backup_monthly_cost_usd=backup_cost,
                metadata={"state": state, "volume_type": vol.get("VolumeType", "unknown")},
            )

        if state != "available" or len(attachments) > 0:
            return ResourceCandidate(
                resource_type=self.resource_type,
                resource_id=volume_id,
                region=region,
                status="ACTIVE",
                reason=f"volume_state_{state}_attachments_{len(attachments)}",
                tags=tags,
                size_gb=size_gb,
                estimated_monthly_savings_usd=0.0,
                estimated_backup_monthly_cost_usd=0.0,
                metadata={"state": state, "attachment_count": len(attachments)},
            )

        min_age_days = int(self.config["ebs"].get("min_volume_age_days", 0))
        create_time = vol.get("CreateTime")
        if min_age_days > 0 and create_time is not None:
            if create_time.tzinfo is None:
                create_time = create_time.replace(tzinfo=timezone.utc)
            if (self.clock.now() - create_time) < timedelta(days=min_age_days):
                return ResourceCandidate(
                    resource_type=self.resource_type,
                    resource_id=volume_id,
                    region=region,
                    status="ACTIVE",
                    reason=f"volume_newer_than_{min_age_days}d",
                    tags=tags,
                    size_gb=size_gb,
                    metadata={"state": state},
                )

        return ResourceCandidate(
            resource_type=self.resource_type,
            resource_id=volume_id,
            region=region,
            status="IDLE",
            reason="unattached_available_volume",
            tags=tags,
            size_gb=size_gb,
            estimated_monthly_savings_usd=savings,
            estimated_backup_monthly_cost_usd=backup_cost,
            metadata={
                "state": state,
                "volume_type": vol.get("VolumeType", "gp3"),
                "availability_zone": vol.get("AvailabilityZone", ""),
                "pricing_basis": "illustrative_gp3_rate",
            },
        )

    def scan(self, region: str) -> list[ResourceCandidate]:
        ec2 = self.client_factory.get("ec2", region)
        paginator = ec2.get_paginator("describe_volumes")

        def _fetch_all() -> list[dict[str, Any]]:
            volumes: list[dict[str, Any]] = []
            for page in paginator.paginate(
                Filters=[{"Name": "status", "Values": ["available"]}]
            ):
                volumes.extend(page.get("Volumes", []))
            return volumes

        raw_volumes = call_with_retry(_fetch_all, **self._retry_kwargs())
        return [self._evaluate_volume(v, region) for v in raw_volumes]

    def recheck(self, resource_id: str, region: str) -> ResourceCandidate:
        ec2 = self.client_factory.get("ec2", region)
        try:
            resp = call_with_retry(
                lambda: ec2.describe_volumes(VolumeIds=[resource_id]),
                **self._retry_kwargs(),
            )
        except ClientError as exc:
            code = exc.response.get("Error", {}).get("Code", "")
            if code == "InvalidVolume.NotFound":
                return ResourceCandidate(
                    resource_type=self.resource_type,
                    resource_id=resource_id,
                    region=region,
                    status="NOT_FOUND",
                    reason="volume_not_found",
                )
            return ResourceCandidate(
                resource_type=self.resource_type,
                resource_id=resource_id,
                region=region,
                status="INDETERMINATE",
                reason=f"recheck_error:{code or type(exc).__name__}",
            )

        volumes = resp.get("Volumes", [])
        if not volumes:
            return ResourceCandidate(
                resource_type=self.resource_type,
                resource_id=resource_id,
                region=region,
                status="NOT_FOUND",
                reason="volume_not_found",
            )
        return self._evaluate_volume(volumes[0], region)
