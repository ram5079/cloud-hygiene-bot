"""Isolated local multi-day demonstration runner for Cloud Hygiene Bot.

Runs 100% locally inside:
- ``isolated_aws_env()`` (dummy credentials, EC2 metadata disabled, profiles ignored)
- ``block_outbound_network()`` (outbound TCP/UDP sockets blocked)
- Moto ``mock_aws()`` (in-memory mocked AWS services)

Simulates:
1. Production account guard rejection (account 999999999999)
2. Day 0 Dry-Run (read-only, default config)
3. Day 0 Apply (mock environment only — sends SNS notifications, starts 7-day grace)
4. Day 0 Repeat (idempotency check — no duplicate notifications)
5. Day 3 (grace waiting + EBS volume reactivated -> grace reset)
6. Day 7 (grace expired -> async EBS/RDS snapshots started + S3 safely archived)
7. Day 7 Repeat (snapshots still pending/creating -> deletion deferred)
8. Day 8 (snapshots completed/available -> verified & eligible resources deleted)
9. Day 9 Repeat (idempotency check — no duplicate cleanup)
"""

from __future__ import annotations

import copy
import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import boto3
from moto import mock_aws

from services.orchestrator import CloudHygieneOrchestrator
from services.state_store import StateStore
from utils.clients import ClientFactory
from utils.clock import FakeClock
from utils.config import load_config
from utils.isolation import block_outbound_network, isolated_aws_env


class SimulatedRDS:
    """In-memory RDS mock supporting deterministic snapshot state transitions."""

    def __init__(self) -> None:
        self.instances: dict[str, dict[str, Any]] = {
            "dev-idle-db": {
                "DBInstanceIdentifier": "dev-idle-db",
                "DBInstanceArn": "arn:aws:rds:us-east-1:123456789012:db:dev-idle-db",
                "DBInstanceStatus": "available",
                "DBInstanceClass": "db.t3.small",
                "AllocatedStorage": 50,
                "DeletionProtection": False,
                "Tags": [{"Key": "Team", "Value": "platform"}],
            },
            "dev-active-db": {
                "DBInstanceIdentifier": "dev-active-db",
                "DBInstanceArn": "arn:aws:rds:us-east-1:123456789012:db:dev-active-db",
                "DBInstanceStatus": "available",
                "DBInstanceClass": "db.t3.medium",
                "AllocatedStorage": 100,
                "DeletionProtection": False,
                "Tags": [{"Key": "Owner", "Value": "app-team@example.com"}],
            },
            "dev-sparse-db": {
                "DBInstanceIdentifier": "dev-sparse-db",
                "DBInstanceArn": "arn:aws:rds:us-east-1:123456789012:db:dev-sparse-db",
                "DBInstanceStatus": "available",
                "DBInstanceClass": "db.t3.micro",
                "AllocatedStorage": 20,
                "DeletionProtection": False,
                "Tags": [{"Key": "Owner", "Value": "qa@example.com"}],
            },
            "dev-protected-db": {
                "DBInstanceIdentifier": "dev-protected-db",
                "DBInstanceArn": "arn:aws:rds:us-east-1:123456789012:db:dev-protected-db",
                "DBInstanceStatus": "available",
                "DBInstanceClass": "db.t3.small",
                "AllocatedStorage": 40,
                "DeletionProtection": True,
                "Tags": [{"Key": "Owner", "Value": "dba@example.com"}],
            },
        }
        self.snapshots: dict[str, dict[str, Any]] = {}
        self.next_snapshot_state = "creating"

    def get_paginator(self, name: str) -> Any:
        assert name == "describe_db_instances"
        pager = MagicMock()
        pager.paginate.side_effect = lambda **_: [{"DBInstances": list(self.instances.values())}]
        return pager

    def describe_db_instances(self, DBInstanceIdentifier: str) -> dict[str, Any]:
        if DBInstanceIdentifier not in self.instances:
            from botocore.exceptions import ClientError

            raise ClientError(
                {"Error": {"Code": "DBInstanceNotFound", "Message": "Not found"}},
                "DescribeDBInstances",
            )
        return {"DBInstances": [self.instances[DBInstanceIdentifier]]}

    def list_tags_for_resource(self, ResourceName: str) -> dict[str, Any]:
        for inst in self.instances.values():
            if inst["DBInstanceArn"] == ResourceName:
                return {"TagList": inst["Tags"]}
        return {"TagList": []}

    def create_db_snapshot(
        self,
        DBSnapshotIdentifier: str,
        DBInstanceIdentifier: str,
        Tags: list[dict[str, str]] | None = None,
    ) -> dict[str, Any]:
        if DBSnapshotIdentifier in self.snapshots:
            from botocore.exceptions import ClientError

            raise ClientError(
                {"Error": {"Code": "DBSnapshotAlreadyExistsFault", "Message": "Exists"}},
                "CreateDBSnapshot",
            )
        snap = {
            "DBSnapshotIdentifier": DBSnapshotIdentifier,
            "DBInstanceIdentifier": DBInstanceIdentifier,
            "Status": self.next_snapshot_state,
            "PercentProgress": 35 if self.next_snapshot_state == "creating" else 100,
            "Tags": Tags or [],
        }
        self.snapshots[DBSnapshotIdentifier] = snap
        return {"DBSnapshot": snap}

    def describe_db_snapshots(self, DBSnapshotIdentifier: str) -> dict[str, Any]:
        if DBSnapshotIdentifier not in self.snapshots:
            from botocore.exceptions import ClientError

            raise ClientError(
                {"Error": {"Code": "DBSnapshotNotFoundFault", "Message": "Not found"}},
                "DescribeDBSnapshots",
            )
        snap = dict(self.snapshots[DBSnapshotIdentifier])
        snap["Status"] = self.next_snapshot_state
        snap["PercentProgress"] = 45 if self.next_snapshot_state == "creating" else 100
        return {"DBSnapshots": [snap]}

    def delete_db_instance(self, DBInstanceIdentifier: str, SkipFinalSnapshot: bool = False) -> dict[str, Any]:
        assert SkipFinalSnapshot is True
        inst = self.instances.pop(DBInstanceIdentifier, None)
        if inst is None:
            from botocore.exceptions import ClientError

            raise ClientError(
                {"Error": {"Code": "DBInstanceNotFound", "Message": "Not found"}},
                "DeleteDBInstance",
            )
        return {"DBInstance": inst}


def _make_simulated_cw(real_cw: Any, clock: FakeClock) -> Any:
    """Wrap Moto CloudWatch so put_metric_data hits Moto while RDS queries return mock stats."""
    wrapper = MagicMock(wraps=real_cw)

    def _get_stats(**kwargs: Any) -> dict[str, Any]:
        db_id = kwargs["Dimensions"][0]["Value"]
        metric = kwargs["MetricName"]
        stat = kwargs["Statistics"][0]
        start = clock.now() - timedelta(days=7)
        if db_id == "dev-idle-db":
            val = 1.2 if metric == "CPUUtilization" else 0.0
            return {"Datapoints": [{"Timestamp": start + timedelta(days=i), stat: val} for i in range(7)]}
        if db_id == "dev-active-db":
            val = 32.5 if metric == "CPUUtilization" else 7.0
            return {"Datapoints": [{"Timestamp": start + timedelta(days=i), stat: val} for i in range(7)]}
        if db_id == "dev-sparse-db":
            val = 0.8 if metric == "CPUUtilization" else 0.0
            return {"Datapoints": [{"Timestamp": start + timedelta(days=i), stat: val} for i in range(2)]}
        return {"Datapoints": []}

    wrapper.get_metric_statistics.side_effect = _get_stats
    return wrapper


def run_demo() -> dict[str, Any]:
    """Execute full isolated multi-day simulation and save sample outputs."""
    base_cfg = copy.deepcopy(load_config(REPO_ROOT / "config.json"))
    output_dir = REPO_ROOT / "output"
    output_dir.mkdir(parents=True, exist_ok=True)
    base_cfg["output_dir"] = str(output_dir)

    timeline: list[dict[str, Any]] = []

    with isolated_aws_env(), block_outbound_network(), mock_aws():
        # Set clock +95 days ahead so S3 objects created at mock "now" appear stale (LastModified proxy)
        clock = FakeClock(datetime.now(timezone.utc) + timedelta(days=95))

        ec2 = boto3.client("ec2", region_name="us-east-1")
        s3 = boto3.client("s3", region_name="us-east-1")
        sns = boto3.client("sns", region_name="us-east-1")
        real_cw = boto3.client("cloudwatch", region_name="us-east-1")

        topic_arn = sns.create_topic(Name="cloud-hygiene-notifications")["TopicArn"]
        base_cfg["notifications"]["sns_topic_arn"] = topic_arn
        StateStore(config=base_cfg, client_factory=ClientFactory()).ensure_table_exists()

        # Seed EBS volumes
        vol_idle = ec2.create_volume(
            AvailabilityZone="us-east-1a", Size=100, VolumeType="gp3",
            TagSpecifications=[{"ResourceType": "volume", "Tags": [{"Key": "Team", "Value": "platform"}]}],
        )["VolumeId"]
        vol_reactivate = ec2.create_volume(
            AvailabilityZone="us-east-1a", Size=40, VolumeType="gp3",
            TagSpecifications=[{"ResourceType": "volume", "Tags": [{"Key": "Team", "Value": "payments-dev"}]}],
        )["VolumeId"]
        ec2.create_volume(
            AvailabilityZone="us-east-1a", Size=80, VolumeType="gp3",
            TagSpecifications=[{"ResourceType": "volume", "Tags": [{"Key": "DoNotDelete", "Value": "true"}]}],
        )
        ec2_inst = ec2.run_instances(ImageId="ami-12345678", MinCount=1, MaxCount=1, InstanceType="t3.micro")["Instances"][0]["InstanceId"]
        vol_attached = ec2.create_volume(AvailabilityZone="us-east-1a", Size=30, VolumeType="gp3")["VolumeId"]
        ec2.attach_volume(VolumeId=vol_attached, InstanceId=ec2_inst, Device="/dev/sdf")

        # Seed S3 buckets & objects
        s3.create_bucket(Bucket="dev-analytics-bucket")
        s3.create_bucket(Bucket="dev-hygiene-archive-bucket")
        s3.create_bucket(Bucket="versioned-logs-bucket")
        s3.put_bucket_versioning(Bucket="versioned-logs-bucket", VersioningConfiguration={"Status": "Enabled"})
        base_cfg["s3"]["archive_bucket"] = "dev-hygiene-archive-bucket"

        s3.put_object(Bucket="dev-analytics-bucket", Key="reports/old_q1.csv", Body=b"a" * (1024 * 1024 * 2))
        s3.put_object_tagging(
            Bucket="dev-analytics-bucket", Key="reports/old_q1.csv",
            Tagging={"TagSet": [{"Key": "Team", "Value": "analytics-sandbox"}]},
        )
        s3.put_object(Bucket="dev-analytics-bucket", Key="reports/keep_legal.csv", Body=b"b" * 1024)
        s3.put_object_tagging(
            Bucket="dev-analytics-bucket", Key="reports/keep_legal.csv",
            Tagging={"TagSet": [{"Key": "DoNotDelete", "Value": "true"}]},
        )
        s3.put_object(Bucket="dev-analytics-bucket", Key="hygiene-archive/already.csv", Body=b"c" * 512)

        sim_rds = SimulatedRDS()
        sim_cw = _make_simulated_cw(real_cw, clock)
        sns_spy = MagicMock(wraps=sns)

        def _cf(*, override_ec2: Any = None, override_sts: Any = None) -> ClientFactory:
            overrides: dict[tuple[str, str], Any] = {
                ("rds", "us-east-1"): sim_rds,
                ("cloudwatch", "us-east-1"): sim_cw,
                ("sns", "us-east-1"): sns_spy,
            }
            if override_ec2 is not None:
                overrides[("ec2", "us-east-1")] = override_ec2
            if override_sts is not None:
                overrides[("sts", "us-east-1")] = override_sts
            return ClientFactory(overrides=overrides)

        def _record(step_name: str, report: dict[str, Any]) -> None:
            m = report["metrics"]
            timeline.append(
                {
                    "step": step_name,
                    "timestamp": report["timestamp"],
                    "dry_run": report["dry_run"],
                    "status": report["status"],
                    "discovered": m["discovered_total"],
                    "notified_ok": m["notifications_succeeded"],
                    "in_grace": m["in_grace_period"],
                    "reset": m["grace_periods_reset"],
                    "snaps_pending": m["snapshots_pending"],
                    "snaps_completed": m["snapshots_completed"],
                    "cleaned_up": m["cleanup_succeeded"],
                    "protected": m["resources_protected"],
                    "indeterminate": m["resources_indeterminate"],
                    "est_gross_monthly_usd": m["estimated_gross_monthly_savings_usd"],
                    "est_backup_monthly_usd": m["estimated_backup_cost_monthly_usd"],
                    "est_net_monthly_usd": m["estimated_net_monthly_savings_usd"],
                    "actual_realized_usd": m["actual_realized_monthly_savings_usd"],
                }
            )
            print(
                f"[{step_name}] status={report['status']} dry_run={report['dry_run']} "
                f"discovered={m['discovered_total']} notified={m['notifications_succeeded']} "
                f"grace={m['in_grace_period']} reset={m['grace_periods_reset']} "
                f"pending={m['snapshots_pending']} cleaned={m['cleanup_succeeded']} "
                f"protected={m['resources_protected']} est_net=${m['estimated_net_monthly_savings_usd']:.2f}/mo"
            )

        # 1. Production account guard rejection
        prod_sts = MagicMock()
        prod_sts.get_caller_identity.return_value = {
            "Account": "999999999999",
            "Arn": "arn:aws:iam::999999999999:role/prod-bot",
            "UserId": "AROAPROD",
        }
        r_prod = CloudHygieneOrchestrator(
            config=copy.deepcopy(base_cfg), client_factory=_cf(override_sts=prod_sts),
            clock=clock, emit_stdout=False, write_reports=False,
        ).run()
        _record("1_Prod_Account_Blocked", r_prod)

        # 2. Day 0 Dry-Run (default config: dry_run=True)
        r_dry = CloudHygieneOrchestrator(
            config=copy.deepcopy(base_cfg), client_factory=_cf(),
            clock=clock, emit_stdout=False, write_reports=False,
        ).run()
        _record("2_Day0_DryRun_Default", r_dry)
        assert sns_spy.publish.call_count == 0
        assert StateStore(config=base_cfg, client_factory=ClientFactory()).list_records() == []

        # Switch to apply mode strictly inside isolated mock environment
        apply_cfg = copy.deepcopy(base_cfg)
        apply_cfg["dry_run"] = False

        # 3. Day 0 Apply (discover & notify)
        r_d0 = CloudHygieneOrchestrator(
            config=apply_cfg, client_factory=_cf(), clock=clock, emit_stdout=False, write_reports=False
        ).run()
        _record("3_Day0_Apply_Notify", r_d0)

        # 4. Day 0 Repeat (idempotent — zero duplicate SNS notifications)
        sns_before = sns_spy.publish.call_count
        r_d0_rep = CloudHygieneOrchestrator(
            config=apply_cfg, client_factory=_cf(), clock=clock, emit_stdout=False, write_reports=False
        ).run()
        assert sns_spy.publish.call_count == sns_before
        _record("4_Day0_Repeat_Idempotent", r_d0_rep)

        # 5. Day 3 (reactivate one EBS volume -> grace reset; others wait in grace)
        clock.advance(days=3)
        ec2.attach_volume(VolumeId=vol_reactivate, InstanceId=ec2_inst, Device="/dev/sdg")
        r_d3 = CloudHygieneOrchestrator(
            config=apply_cfg, client_factory=_cf(), clock=clock, emit_stdout=False, write_reports=False
        ).run()
        _record("5_Day3_Grace_And_Reset", r_d3)

        # 6. Day 7 (grace expired -> start async EBS/RDS snapshots + safely archive S3)
        clock.advance(days=4)
        sim_rds.next_snapshot_state = "creating"
        r_d7 = CloudHygieneOrchestrator(
            config=apply_cfg, client_factory=_cf(), clock=clock, emit_stdout=False, write_reports=False
        ).run()
        _record("6_Day7_Snapshot_And_Archive", r_d7)

        # 7. Day 7 Repeat (simulate snapshots still pending/creating -> wait safely)
        ebs_snaps = ec2.describe_snapshots(
            OwnerIds=["self"],
            Filters=[{"Name": "tag:CreatedBy", "Values": ["cloud-hygiene-bot"]}],
        )["Snapshots"]
        ec2_pending = MagicMock(wraps=ec2)
        ec2_pending.describe_snapshots.return_value = {
            "Snapshots": [
                {"SnapshotId": s["SnapshotId"], "State": "pending", "Progress": "55%"}
                for s in ebs_snaps
            ]
        }
        r_d7_wait = CloudHygieneOrchestrator(
            config=apply_cfg, client_factory=_cf(override_ec2=ec2_pending),
            clock=clock, emit_stdout=False, write_reports=False,
        ).run()
        _record("7_Day7_Snapshots_Pending", r_d7_wait)

        # 8. Day 8 (snapshots completed/available -> verify, final recheck, delete eligible)
        clock.advance(days=1)
        sim_rds.next_snapshot_state = "available"
        r_d8 = CloudHygieneOrchestrator(
            config=apply_cfg, client_factory=_cf(), clock=clock, emit_stdout=False, write_reports=True
        ).run()
        _record("8_Day8_Verified_Cleanup", r_d8)

        # 9. Day 9 Repeat (idempotent — zero duplicate cleanup)
        clock.advance(days=1)
        r_d9 = CloudHygieneOrchestrator(
            config=apply_cfg, client_factory=_cf(), clock=clock, emit_stdout=False, write_reports=False
        ).run()
        _record("9_Day9_Repeat_Idempotent", r_d9)

        # Verify expected end-state inside Moto
        assert ec2.describe_volumes(Filters=[{"Name": "volume-id", "Values": [vol_idle]}])["Volumes"] == []
        assert ec2.describe_volumes(VolumeIds=[vol_reactivate])["Volumes"][0]["State"] == "in-use"
        assert "dev-idle-db" not in sim_rds.instances
        assert "dev-active-db" in sim_rds.instances
        assert "dev-sparse-db" in sim_rds.instances
        assert "dev-protected-db" in sim_rds.instances
        archived_objs = s3.list_objects_v2(Bucket="dev-hygiene-archive-bucket").get("Contents", [])
        assert any("reports/old_q1.csv" in o["Key"] for o in archived_objs)

    timeline_path = output_dir / "demo_timeline.json"
    timeline_path.write_text(json.dumps(timeline, indent=2), encoding="utf-8")
    print(f"\nDemo complete! Saved outputs to: {output_dir}")
    print(f"  - Timeline JSON : {timeline_path}")
    print(f"  - Run Report    : {output_dir / 'run_report.json'}")
    print(f"  - Audit Logs    : {output_dir / 'audit_logs.jsonl'}")
    print(f"  - HTML Dashboard: {output_dir / 'dashboard.html'}")
    return {"timeline": timeline, "output_dir": str(output_dir)}


if __name__ == "__main__":
    run_demo()
