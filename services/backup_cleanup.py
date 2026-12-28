"""Safe backup, asynchronous snapshot polling, archival verification, and cleanup.

Guarantees:
- Never deletes an EBS volume or RDS instance without a verified completed snapshot.
- Handles asynchronous snapshot creation across scheduled runs (no indefinite waiting).
- Uses deterministic RDS snapshot identifiers and tagged EBS snapshot lookups to
  prevent duplicate snapshots across retries.
- Never overwrites an existing S3 archive object.
- Does not assume S3 ETags are always MD5 content hashes (especially multipart or
  SSE-KMS encrypted objects).
- Revalidates source S3 object identity, size, ETag, and LastModified before delete.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

from botocore.exceptions import ClientError

from scanners.s3_scanner import split_s3_resource_id
from utils.clients import ClientFactory
from utils.clock import to_iso_utc
from utils.retry import call_with_retry


def make_rds_snapshot_id(db_id: str, cycle_id: int) -> str:
    """Build a deterministic, RDS-compliant manual snapshot identifier."""
    sanitized = re.sub(r"[^a-z0-9-]+", "-", db_id.lower()).strip("-")
    sanitized = re.sub(r"-{2,}", "-", sanitized) or "db"
    suffix = f"-c{cycle_id}"
    prefix = "hygiene-"
    max_body = 255 - len(prefix) - len(suffix)
    body = sanitized[:max_body].rstrip("-") or "db"
    return f"{prefix}{body}{suffix}"


def _is_non_md5_etag(etag: str, sse: str | None) -> bool:
    """Return True if an S3 ETag should not be assumed to be a plain MD5 hash."""
    if not etag or "-" in etag:
        return True  # Multipart upload ETags have "<hash>-<partcount>"
    if sse and sse.lower() in {"aws:kms", "aws:kms:dsse"}:
        return True  # SSE-KMS encrypted ETags are not plain MD5 hashes
    return False


@dataclass
class BackupActionResult:
    """Standardized outcome for snapshot/archive/delete operations."""

    status: str
    reason: str
    snapshot_id: str | None = None
    archive_location: str | None = None
    error: str | None = None
    details: dict[str, Any] = field(default_factory=dict)


class BackupCleanupService:
    """Executes safe backup-first remediation for EBS, RDS, and S3."""

    def __init__(self, *, config: dict[str, Any], client_factory: ClientFactory) -> None:
        self.config = config
        self.client_factory = client_factory

    def _retry_kwargs(self) -> dict[str, Any]:
        policy = self.config["retry_policy"]
        return {
            "max_attempts": policy["max_attempts"],
            "base_delay_seconds": policy["base_delay_seconds"],
            "max_delay_seconds": policy["max_delay_seconds"],
            "jitter_ratio": policy["jitter_ratio"],
        }

    # ------------------------------------------------------------------
    # EBS: create (idempotent) -> check status -> delete
    # ------------------------------------------------------------------
    def _find_existing_ebs_snapshot(
        self, ec2: Any, volume_id: str, cycle_id: int
    ) -> str | None:
        resp = call_with_retry(
            lambda: ec2.describe_snapshots(
                OwnerIds=["self"],
                Filters=[
                    {"Name": "tag:CreatedBy", "Values": ["cloud-hygiene-bot"]},
                    {"Name": "tag:SourceResourceId", "Values": [volume_id]},
                    {"Name": "tag:CycleId", "Values": [str(cycle_id)]},
                ],
            ),
            **self._retry_kwargs(),
        )
        snaps = resp.get("Snapshots", [])
        for snap in snaps:
            if snap.get("State") in {"pending", "completed"}:
                return str(snap["SnapshotId"])
        return None

    def start_ebs_snapshot(self, *, region: str, volume_id: str, cycle_id: int) -> BackupActionResult:
        """Start an EBS snapshot or adopt an existing snapshot for this cycle."""
        ec2 = self.client_factory.get("ec2", region)
        try:
            existing_id = self._find_existing_ebs_snapshot(ec2, volume_id, cycle_id)
            if existing_id:
                return BackupActionResult(
                    status="SNAPSHOT_PENDING",
                    reason="adopted_existing_ebs_snapshot",
                    snapshot_id=existing_id,
                    details={"reused_existing": True},
                )

            resp = call_with_retry(
                lambda: ec2.create_snapshot(
                    VolumeId=volume_id,
                    Description=f"Cloud Hygiene pre-deletion backup for {volume_id} (cycle {cycle_id})",
                    TagSpecifications=[
                        {
                            "ResourceType": "snapshot",
                            "Tags": [
                                {"Key": "CreatedBy", "Value": "cloud-hygiene-bot"},
                                {"Key": "SourceResourceId", "Value": volume_id},
                                {"Key": "CycleId", "Value": str(cycle_id)},
                            ],
                        }
                    ],
                ),
                **self._retry_kwargs(),
            )
            snap_id = str(resp["SnapshotId"])
            return BackupActionResult(
                status="SNAPSHOT_PENDING",
                reason="ebs_snapshot_initiated",
                snapshot_id=snap_id,
                details={"initial_state": resp.get("State", "pending")},
            )
        except Exception as exc:
            return BackupActionResult(
                status="SNAPSHOT_FAILED",
                reason="ebs_snapshot_creation_failed",
                error=f"{type(exc).__name__}: {exc}",
            )

    def check_ebs_snapshot(self, *, region: str, snapshot_id: str) -> BackupActionResult:
        """Check whether an EBS snapshot is pending, completed, or failed."""
        ec2 = self.client_factory.get("ec2", region)
        try:
            resp = call_with_retry(
                lambda: ec2.describe_snapshots(SnapshotIds=[snapshot_id]),
                **self._retry_kwargs(),
            )
        except ClientError as exc:
            code = exc.response.get("Error", {}).get("Code", "")
            if code == "InvalidSnapshot.NotFound":
                return BackupActionResult(
                    status="SNAPSHOT_FAILED",
                    reason="ebs_snapshot_not_found",
                    snapshot_id=snapshot_id,
                    error=code,
                )
            return BackupActionResult(
                status="SNAPSHOT_PENDING",
                reason=f"ebs_snapshot_describe_error:{code or type(exc).__name__}",
                snapshot_id=snapshot_id,
                error=str(exc),
            )

        snaps = resp.get("Snapshots", [])
        if not snaps:
            return BackupActionResult(
                status="SNAPSHOT_FAILED",
                reason="ebs_snapshot_missing",
                snapshot_id=snapshot_id,
            )

        state = str(snaps[0].get("State", "unknown")).lower()
        if state == "completed":
            return BackupActionResult(
                status="SNAPSHOT_COMPLETED",
                reason="ebs_snapshot_completed",
                snapshot_id=snapshot_id,
                details={"progress": snaps[0].get("Progress", "100%")},
            )
        if state == "error":
            return BackupActionResult(
                status="SNAPSHOT_FAILED",
                reason="ebs_snapshot_error_state",
                snapshot_id=snapshot_id,
                error=snaps[0].get("StateMessage", "snapshot error"),
            )
        return BackupActionResult(
            status="SNAPSHOT_PENDING",
            reason=f"ebs_snapshot_state_{state}",
            snapshot_id=snapshot_id,
            details={"progress": snaps[0].get("Progress", "")},
        )

    def delete_ebs_volume(self, *, region: str, volume_id: str) -> BackupActionResult:
        """Delete an EBS volume; reconcile idempotently if already gone."""
        ec2 = self.client_factory.get("ec2", region)
        try:
            call_with_retry(
                lambda: ec2.delete_volume(VolumeId=volume_id),
                **self._retry_kwargs(),
            )
            return BackupActionResult(status="CLEANED_UP", reason="ebs_volume_deleted")
        except ClientError as exc:
            code = exc.response.get("Error", {}).get("Code", "")
            if code == "InvalidVolume.NotFound":
                return BackupActionResult(
                    status="CLEANED_UP",
                    reason="ebs_volume_already_deleted",
                    details={"reconciled": True},
                )
            return BackupActionResult(
                status="CLEANUP_FAILED",
                reason="ebs_volume_delete_failed",
                error=f"{code}: {exc}",
            )

    # ------------------------------------------------------------------
    # RDS: deterministic snapshot -> check status -> delete
    # ------------------------------------------------------------------
    def start_rds_snapshot(self, *, region: str, db_id: str, cycle_id: int) -> BackupActionResult:
        """Start a manual RDS snapshot using a deterministic cycle identifier."""
        rds = self.client_factory.get("rds", region)
        snapshot_id = make_rds_snapshot_id(db_id, cycle_id)
        try:
            resp = call_with_retry(
                lambda: rds.create_db_snapshot(
                    DBSnapshotIdentifier=snapshot_id,
                    DBInstanceIdentifier=db_id,
                    Tags=[
                        {"Key": "CreatedBy", "Value": "cloud-hygiene-bot"},
                        {"Key": "SourceResourceId", "Value": db_id},
                        {"Key": "CycleId", "Value": str(cycle_id)},
                    ],
                ),
                **self._retry_kwargs(),
            )
            snap = resp.get("DBSnapshot", {})
            return BackupActionResult(
                status="SNAPSHOT_PENDING",
                reason="rds_snapshot_initiated",
                snapshot_id=snapshot_id,
                details={"initial_state": snap.get("Status", "creating")},
            )
        except ClientError as exc:
            code = exc.response.get("Error", {}).get("Code", "")
            if code in {"DBSnapshotAlreadyExists", "DBSnapshotAlreadyExistsFault"}:
                return BackupActionResult(
                    status="SNAPSHOT_PENDING",
                    reason="adopted_existing_rds_snapshot",
                    snapshot_id=snapshot_id,
                    details={"reused_existing": True},
                )
            return BackupActionResult(
                status="SNAPSHOT_FAILED",
                reason="rds_snapshot_creation_failed",
                snapshot_id=snapshot_id,
                error=f"{code}: {exc}",
            )

    def check_rds_snapshot(self, *, region: str, snapshot_id: str) -> BackupActionResult:
        """Check whether a manual RDS snapshot is creating, available, or failed."""
        rds = self.client_factory.get("rds", region)
        try:
            resp = call_with_retry(
                lambda: rds.describe_db_snapshots(DBSnapshotIdentifier=snapshot_id),
                **self._retry_kwargs(),
            )
        except ClientError as exc:
            code = exc.response.get("Error", {}).get("Code", "")
            if code in {"DBSnapshotNotFound", "DBSnapshotNotFoundFault"}:
                return BackupActionResult(
                    status="SNAPSHOT_FAILED",
                    reason="rds_snapshot_not_found",
                    snapshot_id=snapshot_id,
                    error=code,
                )
            return BackupActionResult(
                status="SNAPSHOT_PENDING",
                reason=f"rds_snapshot_describe_error:{code or type(exc).__name__}",
                snapshot_id=snapshot_id,
                error=str(exc),
            )

        snaps = resp.get("DBSnapshots", [])
        if not snaps:
            return BackupActionResult(
                status="SNAPSHOT_FAILED",
                reason="rds_snapshot_missing",
                snapshot_id=snapshot_id,
            )

        state = str(snaps[0].get("Status", "unknown")).lower()
        if state == "available":
            return BackupActionResult(
                status="SNAPSHOT_COMPLETED",
                reason="rds_snapshot_available",
                snapshot_id=snapshot_id,
                details={"percent_progress": snaps[0].get("PercentProgress", 100)},
            )
        if state in {"failed", "incompatible-restore", "incompatible-network", "incompatible-parameters"}:
            return BackupActionResult(
                status="SNAPSHOT_FAILED",
                reason=f"rds_snapshot_failed_state_{state}",
                snapshot_id=snapshot_id,
                error=f"Snapshot entered state '{state}'",
            )
        return BackupActionResult(
            status="SNAPSHOT_PENDING",
            reason=f"rds_snapshot_state_{state}",
            snapshot_id=snapshot_id,
            details={"percent_progress": snaps[0].get("PercentProgress", 0)},
        )

    def delete_rds_instance(self, *, region: str, db_id: str) -> BackupActionResult:
        """Delete an RDS instance after its manual snapshot has been verified.

        Uses ``SkipFinalSnapshot=True`` solely because the orchestrator already
        verified a dedicated manual snapshot in ``available`` state.
        """
        rds = self.client_factory.get("rds", region)
        try:
            call_with_retry(
                lambda: rds.delete_db_instance(
                    DBInstanceIdentifier=db_id,
                    SkipFinalSnapshot=True,
                ),
                **self._retry_kwargs(),
            )
            return BackupActionResult(status="CLEANED_UP", reason="rds_instance_deleted")
        except ClientError as exc:
            code = exc.response.get("Error", {}).get("Code", "")
            if code in {"DBInstanceNotFound", "DBInstanceNotFoundFault"}:
                return BackupActionResult(
                    status="CLEANED_UP",
                    reason="rds_instance_already_deleted",
                    details={"reconciled": True},
                )
            return BackupActionResult(
                status="CLEANUP_FAILED",
                reason="rds_instance_delete_failed",
                error=f"{code}: {exc}",
            )

    # ------------------------------------------------------------------
    # S3: no-overwrite copy -> verify -> source revalidate -> delete
    # ------------------------------------------------------------------
    def archive_s3_object(
        self,
        *,
        region: str,
        resource_id: str,
        expected_size_bytes: int,
        expected_last_modified: str,
        expected_etag: str,
        expected_checksum_sha256: str | None = None,
        expected_checksum_crc32: str | None = None,
        expected_sse: str | None = None,
    ) -> BackupActionResult:
        """Safely archive a stale S3 object without overwriting existing archives."""
        src_bucket, src_key = split_s3_resource_id(resource_id)
        s3_cfg = self.config["s3"]
        dst_bucket = s3_cfg.get("archive_bucket") or src_bucket
        archive_prefix = str(s3_cfg["archive_prefix"])
        if not archive_prefix.endswith("/"):
            archive_prefix += "/"
        dst_key = f"{archive_prefix}{src_bucket}/{src_key}"
        storage_class = str(s3_cfg["archive_storage_class"])
        archive_loc = f"s3://{dst_bucket}/{dst_key}"

        s3 = self.client_factory.get("s3", region)

        # 1. Prevent accidental overwrite of an existing archive object
        try:
            call_with_retry(
                lambda: s3.head_object(Bucket=dst_bucket, Key=dst_key),
                **self._retry_kwargs(),
            )
            return BackupActionResult(
                status="ARCHIVE_FAILED",
                reason="archive_target_already_exists_no_overwrite",
                archive_location=archive_loc,
                error="Destination archive object already exists; refusing to overwrite.",
            )
        except ClientError as exc:
            code = exc.response.get("Error", {}).get("Code", "")
            if code not in {"404", "NoSuchKey", "NotFound"}:
                return BackupActionResult(
                    status="ARCHIVE_FAILED",
                    reason="archive_destination_check_failed",
                    archive_location=archive_loc,
                    error=f"{code}: {exc}",
                )

        # 2. Copy to archive destination
        try:
            call_with_retry(
                lambda: s3.copy_object(
                    Bucket=dst_bucket,
                    Key=dst_key,
                    CopySource={"Bucket": src_bucket, "Key": src_key},
                    StorageClass=storage_class,
                    MetadataDirective="COPY",
                    TaggingDirective="COPY",
                ),
                **self._retry_kwargs(),
            )
        except Exception as exc:
            return BackupActionResult(
                status="ARCHIVE_FAILED",
                reason="s3_archive_copy_failed",
                archive_location=archive_loc,
                error=f"{type(exc).__name__}: {exc}",
            )

        # 3. Verify archive object existence, size, and appropriate integrity evidence
        try:
            dst_head = call_with_retry(
                lambda: s3.head_object(Bucket=dst_bucket, Key=dst_key),
                **self._retry_kwargs(),
            )
        except Exception as exc:
            return BackupActionResult(
                status="ARCHIVE_FAILED",
                reason="s3_archive_verification_failed",
                archive_location=archive_loc,
                error=f"{type(exc).__name__}: {exc}",
            )

        dst_size = int(dst_head.get("ContentLength", -1))
        if dst_size != expected_size_bytes:
            return BackupActionResult(
                status="ARCHIVE_FAILED",
                reason="s3_archive_size_mismatch",
                archive_location=archive_loc,
                error=f"Expected {expected_size_bytes} bytes, archive has {dst_size} bytes.",
            )

        dst_etag = str(dst_head.get("ETag", "")).strip('"')
        dst_sse = dst_head.get("ServerSideEncryption")
        dst_sha256 = dst_head.get("ChecksumSHA256")
        dst_crc32 = dst_head.get("ChecksumCRC32")

        integrity_method: str
        if expected_checksum_sha256 and dst_sha256:
            if expected_checksum_sha256 != dst_sha256:
                return BackupActionResult(
                    status="ARCHIVE_FAILED",
                    reason="s3_archive_checksum_sha256_mismatch",
                    archive_location=archive_loc,
                    error="SHA-256 checksum mismatch between source and archive copy.",
                )
            integrity_method = "content_length+checksum_sha256"
        elif expected_checksum_crc32 and dst_crc32:
            if expected_checksum_crc32 != dst_crc32:
                return BackupActionResult(
                    status="ARCHIVE_FAILED",
                    reason="s3_archive_checksum_crc32_mismatch",
                    archive_location=archive_loc,
                    error="CRC32 checksum mismatch between source and archive copy.",
                )
            integrity_method = "content_length+checksum_crc32"
        elif not _is_non_md5_etag(expected_etag, expected_sse) and not _is_non_md5_etag(
            dst_etag, dst_sse
        ):
            if expected_etag != dst_etag:
                return BackupActionResult(
                    status="ARCHIVE_FAILED",
                    reason="s3_archive_etag_mismatch",
                    archive_location=archive_loc,
                    error="Single-part unencrypted ETag mismatch between source and archive copy.",
                )
            integrity_method = "content_length+single_part_etag"
        else:
            # Never treat multipart or KMS-encrypted ETags as MD5 content hashes
            if not dst_etag:
                return BackupActionResult(
                    status="ARCHIVE_FAILED",
                    reason="s3_archive_missing_etag_evidence",
                    archive_location=archive_loc,
                    error="Archive copy returned no ETag metadata for verification.",
                )
            integrity_method = "content_length_only_non_md5_etag"

        # 4. Revalidate source object identity, size, ETag, and LastModified before delete
        try:
            src_head = call_with_retry(
                lambda: s3.head_object(Bucket=src_bucket, Key=src_key),
                **self._retry_kwargs(),
            )
        except ClientError as exc:
            code = exc.response.get("Error", {}).get("Code", "")
            if code in {"404", "NoSuchKey", "NotFound"}:
                return BackupActionResult(
                    status="CLEANED_UP",
                    reason="s3_source_already_deleted_after_archive",
                    archive_location=archive_loc,
                    details={"integrity_method": integrity_method, "reconciled": True},
                )
            return BackupActionResult(
                status="ARCHIVE_FAILED",
                reason="s3_source_revalidation_failed",
                archive_location=archive_loc,
                error=f"{code}: {exc}",
            )

        live_size = int(src_head.get("ContentLength", -1))
        live_last_mod = to_iso_utc(src_head["LastModified"])
        live_etag = str(src_head.get("ETag", "")).strip('"')
        if (
            live_size != expected_size_bytes
            or live_last_mod != expected_last_modified
            or live_etag != expected_etag
        ):
            return BackupActionResult(
                status="SOURCE_MODIFIED",
                reason="s3_source_modified_before_delete",
                archive_location=archive_loc,
                details={
                    "integrity_method": integrity_method,
                    "expected_last_modified": expected_last_modified,
                    "live_last_modified": live_last_mod,
                    "expected_size_bytes": expected_size_bytes,
                    "live_size_bytes": live_size,
                },
            )

        # 5. Delete source object only after verification and revalidation succeeded
        try:
            call_with_retry(
                lambda: s3.delete_object(Bucket=src_bucket, Key=src_key),
                **self._retry_kwargs(),
            )
            return BackupActionResult(
                status="CLEANED_UP",
                reason="s3_archived_verified_and_source_deleted",
                archive_location=archive_loc,
                details={
                    "storage_class": storage_class,
                    "size_bytes": dst_size,
                    "integrity_method": integrity_method,
                },
            )
        except Exception as exc:
            return BackupActionResult(
                status="ARCHIVE_FAILED",
                reason="s3_source_delete_failed_after_archive",
                archive_location=archive_loc,
                error=f"{type(exc).__name__}: {exc}",
            )
