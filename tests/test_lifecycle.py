"""End-to-end lifecycle, safety, idempotency, async snapshot, and S3 archive tests."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any
from unittest.mock import MagicMock

import boto3
from botocore.exceptions import ClientError

from services.backup_cleanup import BackupCleanupService
from services.orchestrator import CloudHygieneOrchestrator
from services.state_store import StateStore
from utils.clients import ClientFactory
from utils.clock import FakeClock, to_iso_utc


def _bootstrap_local_env(base_config: dict[str, Any]) -> dict[str, Any]:
    """Create Moto SNS topic and DynamoDB table inside active mock_aws."""
    sns = boto3.client("sns", region_name="us-east-1")
    topic_arn = sns.create_topic(Name="cloud-hygiene-notifications")["TopicArn"]
    base_config["notifications"]["sns_topic_arn"] = topic_arn

    StateStore(config=base_config, client_factory=ClientFactory()).ensure_table_exists()
    return base_config


def test_dry_run_makes_zero_mutations(
    base_config: dict[str, Any], fake_clock: FakeClock, moto_env: None
) -> None:
    cfg = _bootstrap_local_env(base_config)
    cfg["dry_run"] = True
    cfg["enabled_scanners"] = ["ebs"]

    ec2 = boto3.client("ec2", region_name="us-east-1")
    vol_id = ec2.create_volume(
        AvailabilityZone="us-east-1a",
        Size=40,
        VolumeType="gp3",
        TagSpecifications=[
            {"ResourceType": "volume", "Tags": [{"Key": "Owner", "Value": "owner@example.com"}]}
        ],
    )["VolumeId"]

    fake_sns = MagicMock()
    cf = ClientFactory(overrides={("sns", "us-east-1"): fake_sns})

    orch = CloudHygieneOrchestrator(config=cfg, client_factory=cf, clock=fake_clock, emit_stdout=False)
    report = orch.run()

    assert report["status"] == "SUCCESS"
    assert report["dry_run"] is True
    assert report["metrics"]["discovered_total"] == 1
    fake_sns.publish.assert_not_called()

    # Zero DynamoDB records created
    store = StateStore(config=cfg, client_factory=ClientFactory())
    assert store.list_records() == []
    # Zero bot snapshots created (Moto pre-populates AMI snapshots) and volume still exists
    bot_snaps = ec2.describe_snapshots(
        OwnerIds=["self"],
        Filters=[{"Name": "tag:CreatedBy", "Values": ["cloud-hygiene-bot"]}],
    )["Snapshots"]
    assert bot_snaps == []
    assert ec2.describe_volumes(VolumeIds=[vol_id])["Volumes"][0]["State"] == "available"


def test_ebs_full_lifecycle_grace_async_snapshot_and_idempotency(
    base_config: dict[str, Any], fake_clock: FakeClock, moto_env: None
) -> None:
    cfg = _bootstrap_local_env(base_config)
    cfg["dry_run"] = False
    cfg["enabled_scanners"] = ["ebs"]

    ec2 = boto3.client("ec2", region_name="us-east-1")
    vol_id = ec2.create_volume(
        AvailabilityZone="us-east-1a",
        Size=50,
        VolumeType="gp3",
        TagSpecifications=[
            {"ResourceType": "volume", "Tags": [{"Key": "Owner", "Value": "owner@example.com"}]}
        ],
    )["VolumeId"]

    real_sns = boto3.client("sns", region_name="us-east-1")
    sns_spy = MagicMock(wraps=real_sns)
    cf = ClientFactory(overrides={("sns", "us-east-1"): sns_spy})

    # Day 0: Discover & notify
    orch = CloudHygieneOrchestrator(config=cfg, client_factory=cf, clock=fake_clock, emit_stdout=False)
    r0 = orch.run()
    assert r0["metrics"]["notifications_succeeded"] == 1
    assert sns_spy.publish.call_count == 1

    # Day 0 repeat: idempotent (no duplicate notification)
    r0_dup = orch.run()
    assert r0_dup["metrics"]["notifications_succeeded"] == 0
    assert r0_dup["metrics"]["in_grace_period"] == 1
    assert sns_spy.publish.call_count == 1

    # Day 3: still within 7-day grace period
    fake_clock.advance(days=3)
    r3 = orch.run()
    assert r3["metrics"]["in_grace_period"] == 1
    bot_snaps_d3 = ec2.describe_snapshots(
        OwnerIds=["self"],
        Filters=[{"Name": "tag:CreatedBy", "Values": ["cloud-hygiene-bot"]}],
    )["Snapshots"]
    assert bot_snaps_d3 == []

    # Day 7: grace expired -> start snapshot (simulate async pending first!)
    fake_clock.advance(days=4)
    r7 = orch.run()
    assert r7["metrics"]["snapshots_pending"] == 1
    snaps = ec2.describe_snapshots(
        OwnerIds=["self"],
        Filters=[{"Name": "tag:CreatedBy", "Values": ["cloud-hygiene-bot"]}],
    )["Snapshots"]
    assert len(snaps) == 1
    # Volume must NOT be deleted on snapshot-start run
    assert ec2.describe_volumes(VolumeIds=[vol_id])["Volumes"][0]["State"] == "available"

    # Day 7 repeat while snapshot is still 'pending' -> wait, do NOT delete or create 2nd snapshot
    real_ec2 = boto3.client("ec2", region_name="us-east-1")
    ec2_pending = MagicMock(wraps=real_ec2)
    ec2_pending.describe_snapshots.return_value = {
        "Snapshots": [{"SnapshotId": snaps[0]["SnapshotId"], "State": "pending", "Progress": "45%"}]
    }
    cf_pending = ClientFactory(overrides={("ec2", "us-east-1"): ec2_pending})
    r7_pending = CloudHygieneOrchestrator(config=cfg, client_factory=cf_pending, clock=fake_clock, emit_stdout=False).run()
    assert r7_pending["metrics"]["snapshots_pending"] == 1
    bot_snaps_pending = real_ec2.describe_snapshots(
        OwnerIds=["self"],
        Filters=[{"Name": "tag:CreatedBy", "Values": ["cloud-hygiene-bot"]}],
    )["Snapshots"]
    assert len(bot_snaps_pending) == 1
    assert real_ec2.describe_volumes(VolumeIds=[vol_id])["Volumes"][0]["State"] == "available"

    # Day 8: snapshot completed -> verify, final recheck, delete volume
    fake_clock.advance(days=1)
    r8 = CloudHygieneOrchestrator(config=cfg, client_factory=ClientFactory(), clock=fake_clock, emit_stdout=False).run()
    assert r8["metrics"]["snapshots_completed"] == 1
    assert r8["metrics"]["cleanup_succeeded"] == 1
    assert ec2.describe_volumes(Filters=[{"Name": "volume-id", "Values": [vol_id]}])["Volumes"] == []

    # Day 9 repeat: CLEANED_UP resource is not re-notified or re-snapshotted
    fake_clock.advance(days=1)
    r9 = CloudHygieneOrchestrator(config=cfg, client_factory=cf, clock=fake_clock, emit_stdout=False).run()
    assert r9["metrics"]["cleanup_succeeded"] == 0
    assert sns_spy.publish.call_count == 1


def test_failed_snapshot_blocks_ebs_deletion(
    base_config: dict[str, Any], fake_clock: FakeClock, moto_env: None
) -> None:
    cfg = _bootstrap_local_env(base_config)
    cfg["dry_run"] = False
    cfg["enabled_scanners"] = ["ebs"]

    ec2 = boto3.client("ec2", region_name="us-east-1")
    vol_id = ec2.create_volume(
        AvailabilityZone="us-east-1a",
        Size=10,
        VolumeType="gp3",
        TagSpecifications=[
            {"ResourceType": "volume", "Tags": [{"Key": "Owner", "Value": "owner@example.com"}]}
        ],
    )["VolumeId"]

    orch = CloudHygieneOrchestrator(config=cfg, client_factory=ClientFactory(), clock=fake_clock, emit_stdout=False)
    orch.run()  # Day 0 notify
    fake_clock.advance(days=7)
    orch.run()  # Day 7 start snapshot

    snap_id = ec2.describe_snapshots(
        OwnerIds=["self"],
        Filters=[{"Name": "tag:CreatedBy", "Values": ["cloud-hygiene-bot"]}],
    )["Snapshots"][0]["SnapshotId"]
    ec2_err = MagicMock(wraps=ec2)
    ec2_err.describe_snapshots.return_value = {
        "Snapshots": [{"SnapshotId": snap_id, "State": "error", "StateMessage": "simulated failure"}]
    }
    cf_err = ClientFactory(overrides={("ec2", "us-east-1"): ec2_err})
    r8 = CloudHygieneOrchestrator(config=cfg, client_factory=cf_err, clock=fake_clock, emit_stdout=False).run()
    assert r8["metrics"]["snapshots_failed"] == 1
    assert r8["metrics"]["cleanup_succeeded"] == 0
    # Volume MUST still exist!
    assert ec2.describe_volumes(VolumeIds=[vol_id])["Volumes"][0]["State"] == "available"


def test_resource_becoming_active_resets_grace_period(
    base_config: dict[str, Any], fake_clock: FakeClock, moto_env: None
) -> None:
    cfg = _bootstrap_local_env(base_config)
    cfg["dry_run"] = False
    cfg["enabled_scanners"] = ["ebs"]

    ec2 = boto3.client("ec2", region_name="us-east-1")
    vol_id = ec2.create_volume(
        AvailabilityZone="us-east-1a",
        Size=10,
        VolumeType="gp3",
        TagSpecifications=[
            {"ResourceType": "volume", "Tags": [{"Key": "Owner", "Value": "owner@example.com"}]}
        ],
    )["VolumeId"]

    orch = CloudHygieneOrchestrator(config=cfg, client_factory=ClientFactory(), clock=fake_clock, emit_stdout=False)
    orch.run()  # Day 0 notify

    # Attach volume on day 3 -> active again!
    fake_clock.advance(days=3)
    inst_id = ec2.run_instances(
        ImageId="ami-12345678", MinCount=1, MaxCount=1, InstanceType="t3.micro"
    )["Instances"][0]["InstanceId"]
    ec2.attach_volume(VolumeId=vol_id, InstanceId=inst_id, Device="/dev/sdf")

    r3 = orch.run()
    assert r3["metrics"]["grace_periods_reset"] == 1

    store = StateStore(config=cfg, client_factory=ClientFactory())
    rec = store.get_record(f"123456789012#us-east-1#ebs#{vol_id}")
    assert rec is not None
    assert rec["state"] == "RESET"
    assert rec.get("notified_at") is None
    assert rec.get("grace_expires_at") is None


def test_failed_notification_prevents_grace_start_and_cleanup(
    base_config: dict[str, Any], fake_clock: FakeClock, moto_env: None
) -> None:
    cfg = _bootstrap_local_env(base_config)
    cfg["dry_run"] = False
    cfg["enabled_scanners"] = ["ebs"]

    ec2 = boto3.client("ec2", region_name="us-east-1")
    vol_id = ec2.create_volume(
        AvailabilityZone="us-east-1a",
        Size=10,
        VolumeType="gp3",
        TagSpecifications=[
            {"ResourceType": "volume", "Tags": [{"Key": "Owner", "Value": "owner@example.com"}]}
        ],
    )["VolumeId"]

    failing_sns = MagicMock()
    failing_sns.publish.side_effect = ClientError(
        {"Error": {"Code": "InternalError", "Message": "SNS outage"}},
        "Publish",
    )
    cf = ClientFactory(overrides={("sns", "us-east-1"): failing_sns})
    orch = CloudHygieneOrchestrator(config=cfg, client_factory=cf, clock=fake_clock, emit_stdout=False)
    r0 = orch.run()
    assert r0["metrics"]["notifications_failed"] == 1

    store = StateStore(config=cfg, client_factory=ClientFactory())
    rec = store.get_record(f"123456789012#us-east-1#ebs#{vol_id}")
    assert rec is not None
    assert rec["state"] == "NOTIFICATION_FAILED"
    assert rec.get("grace_expires_at") is None

    # Advance 10 days with SNS still failing -> still NEVER deleted
    fake_clock.advance(days=10)
    orch.run()
    assert ec2.describe_volumes(VolumeIds=[vol_id])["Volumes"][0]["State"] == "available"


def test_s3_archive_no_overwrite_and_non_md5_etag_handling(
    base_config: dict[str, Any], moto_env: None
) -> None:
    s3 = boto3.client("s3", region_name="us-east-1")
    s3.create_bucket(Bucket="src-bucket")
    s3.create_bucket(Bucket="arc-bucket")
    base_config["s3"]["archive_bucket"] = "arc-bucket"

    body = b"hello archival world!"
    s3.put_object(Bucket="src-bucket", Key="data/report.csv", Body=body)
    head = s3.head_object(Bucket="src-bucket", Key="data/report.csv")
    svc = BackupCleanupService(config=base_config, client_factory=ClientFactory())

    # Pre-create destination archive object -> MUST refuse to overwrite and keep source!
    s3.put_object(Bucket="arc-bucket", Key="hygiene-archive/src-bucket/data/report.csv", Body=b"existing")
    res_exists = svc.archive_s3_object(
        region="us-east-1",
        resource_id="src-bucket/data/report.csv",
        expected_size_bytes=head["ContentLength"],
        expected_last_modified=to_iso_utc(head["LastModified"]),
        expected_etag=head["ETag"].strip('"'),
    )
    assert res_exists.status == "ARCHIVE_FAILED"
    assert res_exists.reason == "archive_target_already_exists_no_overwrite"
    assert s3.get_object(Bucket="arc-bucket", Key="hygiene-archive/src-bucket/data/report.csv")["Body"].read() == b"existing"
    assert s3.head_object(Bucket="src-bucket", Key="data/report.csv")["ContentLength"] == len(body)

    # Remove conflicting archive -> simulate multipart/KMS ETag (non-MD5) -> verifies by ContentLength
    s3.delete_object(Bucket="arc-bucket", Key="hygiene-archive/src-bucket/data/report.csv")
    res_ok = svc.archive_s3_object(
        region="us-east-1",
        resource_id="src-bucket/data/report.csv",
        expected_size_bytes=head["ContentLength"],
        expected_last_modified=to_iso_utc(head["LastModified"]),
        expected_etag=head["ETag"].strip('"'),
        expected_sse="aws:kms",
    )
    assert res_ok.status == "CLEANED_UP"
    assert res_ok.details["integrity_method"] == "content_length_only_non_md5_etag"


def test_s3_archive_aborts_delete_when_source_modified(
    base_config: dict[str, Any], moto_env: None
) -> None:
    s3 = boto3.client("s3", region_name="us-east-1")
    s3.create_bucket(Bucket="src-mod-bucket")
    s3.put_object(Bucket="src-mod-bucket", Key="file.txt", Body=b"original")
    head = s3.head_object(Bucket="src-mod-bucket", Key="file.txt")
    svc = BackupCleanupService(config=base_config, client_factory=ClientFactory())

    res = svc.archive_s3_object(
        region="us-east-1",
        resource_id="src-mod-bucket/file.txt",
        expected_size_bytes=head["ContentLength"],
        expected_last_modified=to_iso_utc(head["LastModified"] - timedelta(days=1)),  # simulates change!
        expected_etag=head["ETag"].strip('"'),
    )
    assert res.status == "SOURCE_MODIFIED"
    # Source object MUST NOT be deleted
    assert s3.get_object(Bucket="src-mod-bucket", Key="file.txt")["Body"].read() == b"original"


def test_disabling_scanner_in_config_skips_it(
    base_config: dict[str, Any], fake_clock: FakeClock, moto_env: None
) -> None:
    cfg = _bootstrap_local_env(base_config)
    cfg["enabled_scanners"] = ["ebs"]
    fake_rds = MagicMock()
    cf = ClientFactory(overrides={("rds", "us-east-1"): fake_rds})
    report = CloudHygieneOrchestrator(config=cfg, client_factory=cf, clock=fake_clock, emit_stdout=False).run()
    assert report["status"] == "SUCCESS"
    fake_rds.get_paginator.assert_not_called()
