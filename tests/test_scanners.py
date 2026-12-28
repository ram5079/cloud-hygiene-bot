"""Tests for EBS, RDS, and S3 scanners, exclusions, coverage, and pagination."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any
from unittest.mock import MagicMock

import boto3

from scanners.ebs_scanner import EBSScanner
from scanners.rds_scanner import RDSScanner
from scanners.s3_scanner import S3Scanner
from utils.clients import ClientFactory
from utils.clock import FakeClock


def _cw_datapoints(count: int, value: float, stat: str, start: datetime) -> list[dict[str, Any]]:
    return [
        {"Timestamp": start + timedelta(days=i), stat: value}
        for i in range(count)
    ]


def test_ebs_scanner_detects_unattached_attached_and_protected(
    base_config: dict[str, Any], fake_clock: FakeClock, moto_env: None
) -> None:
    ec2 = boto3.client("ec2", region_name="us-east-1")

    vol_idle = ec2.create_volume(
        AvailabilityZone="us-east-1a",
        Size=100,
        VolumeType="gp3",
        TagSpecifications=[
            {"ResourceType": "volume", "Tags": [{"Key": "Owner", "Value": "alice@example.com"}]}
        ],
    )["VolumeId"]

    vol_protected = ec2.create_volume(
        AvailabilityZone="us-east-1a",
        Size=50,
        VolumeType="gp3",
        TagSpecifications=[
            {"ResourceType": "volume", "Tags": [{"Key": "DoNotDelete", "Value": "true"}]}
        ],
    )["VolumeId"]

    vol_prod_env = ec2.create_volume(
        AvailabilityZone="us-east-1a",
        Size=25,
        VolumeType="gp3",
        TagSpecifications=[
            {"ResourceType": "volume", "Tags": [{"Key": "Environment", "Value": "Production"}]}
        ],
    )["VolumeId"]

    vol_attached = ec2.create_volume(AvailabilityZone="us-east-1a", Size=20, VolumeType="gp3")["VolumeId"]
    inst_id = ec2.run_instances(
        ImageId="ami-12345678", MinCount=1, MaxCount=1, InstanceType="t3.micro"
    )["Instances"][0]["InstanceId"]
    ec2.attach_volume(VolumeId=vol_attached, InstanceId=inst_id, Device="/dev/sdf")

    scanner = EBSScanner(config=base_config, client_factory=ClientFactory(), clock=fake_clock)
    results = {c.resource_id: c for c in scanner.scan("us-east-1")}

    assert results[vol_idle].status == "IDLE"
    assert results[vol_idle].estimated_monthly_savings_usd == 8.0
    assert results[vol_protected].status == "PROTECTED"
    assert results[vol_prod_env].status == "PROTECTED"
    assert vol_attached not in results  # status=in-use filtered out

    # Recheck confirms attached volume is ACTIVE
    assert scanner.recheck(vol_attached, "us-east-1").status == "ACTIVE"


def test_ebs_scanner_uses_paginator_across_multiple_pages(
    base_config: dict[str, Any], fake_clock: FakeClock
) -> None:
    fake_ec2 = MagicMock()
    fake_paginator = MagicMock()
    fake_paginator.paginate.return_value = [
        {"Volumes": [{"VolumeId": "vol-1", "State": "available", "Attachments": [], "Size": 10, "Tags": []}]},
        {"Volumes": [{"VolumeId": "vol-2", "State": "available", "Attachments": [], "Size": 20, "Tags": []}]},
    ]
    fake_ec2.get_paginator.return_value = fake_paginator

    cf = ClientFactory(overrides={("ec2", "us-east-1"): fake_ec2})
    scanner = EBSScanner(config=base_config, client_factory=cf, clock=fake_clock)
    results = scanner.scan("us-east-1")

    fake_ec2.get_paginator.assert_called_once_with("describe_volumes")
    assert {c.resource_id for c in results} == {"vol-1", "vol-2"}


def test_rds_scanner_idle_active_protected_and_insufficient_coverage(
    base_config: dict[str, Any], fake_clock: FakeClock
) -> None:
    now = fake_clock.now()
    start = now - timedelta(days=7)

    fake_rds = MagicMock()
    fake_paginator = MagicMock()
    fake_paginator.paginate.return_value = [
        {
            "DBInstances": [
                {
                    "DBInstanceIdentifier": "dev-idle-db",
                    "DBInstanceArn": "arn:aws:rds:us-east-1:123456789012:db:dev-idle-db",
                    "DBInstanceStatus": "available",
                    "DBInstanceClass": "db.t3.small",
                    "AllocatedStorage": 50,
                    "DeletionProtection": False,
                },
                {
                    "DBInstanceIdentifier": "dev-active-db",
                    "DBInstanceArn": "arn:aws:rds:us-east-1:123456789012:db:dev-active-db",
                    "DBInstanceStatus": "available",
                    "DBInstanceClass": "db.t3.small",
                    "AllocatedStorage": 50,
                    "DeletionProtection": False,
                },
                {
                    "DBInstanceIdentifier": "dev-sparse-db",
                    "DBInstanceArn": "arn:aws:rds:us-east-1:123456789012:db:dev-sparse-db",
                    "DBInstanceStatus": "available",
                    "DBInstanceClass": "db.t3.small",
                    "AllocatedStorage": 50,
                    "DeletionProtection": False,
                },
                {
                    "DBInstanceIdentifier": "dev-protected-db",
                    "DBInstanceArn": "arn:aws:rds:us-east-1:123456789012:db:dev-protected-db",
                    "DBInstanceStatus": "available",
                    "DBInstanceClass": "db.t3.small",
                    "AllocatedStorage": 50,
                    "DeletionProtection": True,
                },
            ]
        }
    ]
    fake_rds.get_paginator.return_value = fake_paginator
    fake_rds.list_tags_for_resource.return_value = {
        "TagList": [{"Key": "Owner", "Value": "db-owner@example.com"}]
    }

    fake_cw = MagicMock()

    def _get_metric_stats(**kwargs: Any) -> dict[str, Any]:
        db_id = kwargs["Dimensions"][0]["Value"]
        metric = kwargs["MetricName"]
        if db_id == "dev-idle-db":
            return {"Datapoints": _cw_datapoints(7, 1.5 if metric == "CPUUtilization" else 0.0, kwargs["Statistics"][0], start)}
        if db_id == "dev-active-db":
            return {"Datapoints": _cw_datapoints(7, 25.0 if metric == "CPUUtilization" else 4.0, kwargs["Statistics"][0], start)}
        if db_id == "dev-sparse-db":
            # Only 2 of 7 days present -> insufficient coverage -> INDETERMINATE
            return {"Datapoints": _cw_datapoints(2, 0.5 if metric == "CPUUtilization" else 0.0, kwargs["Statistics"][0], start)}
        return {"Datapoints": []}

    fake_cw.get_metric_statistics.side_effect = _get_metric_stats

    cf = ClientFactory(
        overrides={
            ("rds", "us-east-1"): fake_rds,
            ("cloudwatch", "us-east-1"): fake_cw,
        }
    )
    scanner = RDSScanner(config=base_config, client_factory=cf, clock=fake_clock)
    results = {c.resource_id: c for c in scanner.scan("us-east-1")}

    assert results["dev-idle-db"].status == "IDLE"
    assert results["dev-active-db"].status == "ACTIVE"
    assert results["dev-sparse-db"].status == "INDETERMINATE"
    assert results["dev-sparse-db"].reason == "insufficient_cloudwatch_datapoints"
    assert results["dev-protected-db"].status == "PROTECTED"
    assert results["dev-protected-db"].reason == "rds_deletion_protection_enabled"


def test_s3_scanner_stale_recent_archive_and_versioned_buckets(
    base_config: dict[str, Any], moto_env: None
) -> None:
    s3 = boto3.client("s3", region_name="us-east-1")
    s3.create_bucket(Bucket="dev-data-bucket")
    s3.create_bucket(Bucket="archive-only-bucket")
    s3.create_bucket(Bucket="versioned-bucket")
    s3.put_bucket_versioning(
        Bucket="versioned-bucket",
        VersioningConfiguration={"Status": "Enabled"},
    )

    # Put objects at T0
    s3.put_object(Bucket="dev-data-bucket", Key="logs/old.log", Body=b"x" * 1024)
    s3.put_object_tagging(
        Bucket="dev-data-bucket",
        Key="logs/old.log",
        Tagging={"TagSet": [{"Key": "Owner", "Value": "s3@example.com"}]},
    )
    s3.put_object(Bucket="dev-data-bucket", Key="logs/keep.log", Body=b"y" * 1024)
    s3.put_object_tagging(
        Bucket="dev-data-bucket",
        Key="logs/keep.log",
        Tagging={"TagSet": [{"Key": "DoNotDelete", "Value": "true"}]},
    )
    s3.put_object(Bucket="dev-data-bucket", Key="hygiene-archive/already.log", Body=b"z" * 1024)
    s3.put_object(Bucket="archive-only-bucket", Key="archived.log", Body=b"a" * 1024)

    base_config["s3"]["archive_bucket"] = "archive-only-bucket"

    # Clock at T0 + 10 days -> old.log is recent
    recent_clock = FakeClock(datetime.now(timezone.utc) + timedelta(days=10))
    scanner_recent = S3Scanner(config=base_config, client_factory=ClientFactory(), clock=recent_clock)
    res_recent = {c.resource_id: c for c in scanner_recent.scan("us-east-1")}
    assert res_recent["dev-data-bucket/logs/old.log"].status == "ACTIVE"

    # Clock at T0 + 95 days -> old.log is stale (LastModified proxy)
    stale_clock = FakeClock(datetime.now(timezone.utc) + timedelta(days=95))
    scanner_stale = S3Scanner(config=base_config, client_factory=ClientFactory(), clock=stale_clock)
    res_stale = {c.resource_id: c for c in scanner_stale.scan("us-east-1")}

    assert res_stale["dev-data-bucket/logs/old.log"].status == "IDLE"
    assert res_stale["dev-data-bucket/logs/old.log"].metadata["staleness_basis"] == "LastModified_proxy_not_last_access"
    assert res_stale["dev-data-bucket/logs/keep.log"].status == "PROTECTED"
    assert "dev-data-bucket/hygiene-archive/already.log" not in res_stale
    assert "archive-only-bucket/archived.log" not in res_stale
    assert res_stale["versioned-bucket/*"].status == "UNSUPPORTED"
