"""Independent paginated S3 stale-object scanner.

Important Limitation:
    S3 ``LastModified`` is a **proxy for staleness**, NOT actual last-access
    time. Objects read regularly without modification may still have an old
    ``LastModified`` timestamp. Live AWS deployments should augment this with
    S3 Storage Lens, CloudTrail data events, or server access logs.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any

from botocore.exceptions import ClientError

from scanners.base import BaseScanner, ResourceCandidate
from utils.clock import to_iso_utc
from utils.retry import call_with_retry
from utils.tags import find_exclusion_reason, merge_tags, normalize_tags

ARCHIVAL_STORAGE_CLASSES = frozenset({"GLACIER", "DEEP_ARCHIVE", "GLACIER_IR"})
BYTES_PER_GIB = 1024.0 ** 3


def split_s3_resource_id(resource_id: str) -> tuple[str, str]:
    """Split canonical ``bucket/key`` resource ID into ``(bucket, key)``."""
    bucket, sep, key = resource_id.partition("/")
    if not sep or not bucket or not key:
        raise ValueError(f"Invalid S3 resource_id '{resource_id}': expected 'bucket/key'.")
    return bucket, key


class S3Scanner(BaseScanner):
    """Detects stale S3 objects using configurable ``LastModified`` age thresholds."""

    resource_type = "s3"

    def _pricing(self, size_bytes: int) -> tuple[float, float]:
        pricing = self.config["pricing"]
        size_gb = size_bytes / BYTES_PER_GIB
        storage_class = self.config["s3"]["archive_storage_class"]
        archive_map = pricing["s3_archive_gb_month_usd"]
        archive_rate = float(archive_map.get(storage_class, archive_map["default"]))
        gross = round(size_gb * float(pricing["s3_standard_gb_month_usd"]), 4)
        archival = round(size_gb * archive_rate, 4)
        return gross, archival

    def _get_bucket_tags(self, s3: Any, bucket: str) -> dict[str, str]:
        try:
            resp = call_with_retry(
                lambda: s3.get_bucket_tagging(Bucket=bucket),
                **self._retry_kwargs(),
            )
            return normalize_tags(resp.get("TagSet"))
        except ClientError as exc:
            code = exc.response.get("Error", {}).get("Code", "")
            if code in {"NoSuchTagSet", "NoSuchTagSetError"}:
                return {}
            raise

    def _get_object_tags(self, s3: Any, bucket: str, key: str) -> dict[str, str]:
        try:
            resp = call_with_retry(
                lambda: s3.get_object_tagging(Bucket=bucket, Key=key),
                **self._retry_kwargs(),
            )
            return normalize_tags(resp.get("TagSet"))
        except ClientError as exc:
            code = exc.response.get("Error", {}).get("Code", "")
            if code in {"NoSuchTagSet", "NoSuchTagSetError"}:
                return {}
            raise

    def _get_bucket_versioning_status(self, s3: Any, bucket: str) -> str:
        resp = call_with_retry(
            lambda: s3.get_bucket_versioning(Bucket=bucket),
            **self._retry_kwargs(),
        )
        return str(resp.get("Status") or "Disabled")

    def _is_bucket_excluded(self, bucket: str) -> bool:
        s3_cfg = self.config["s3"]
        archive_bucket = s3_cfg.get("archive_bucket")
        if archive_bucket and bucket == archive_bucket:
            return True
        if bucket in s3_cfg.get("excluded_buckets", []):
            return True
        included = s3_cfg.get("included_buckets", [])
        if included and bucket not in included:
            return True
        return False

    def _evaluate_object(
        self,
        *,
        s3: Any,
        bucket: str,
        key: str,
        size_bytes: int,
        last_modified: datetime,
        storage_class: str,
        etag: str,
        bucket_tags: dict[str, str],
        region: str,
        extra_metadata: dict[str, Any] | None = None,
    ) -> ResourceCandidate:
        resource_id = f"{bucket}/{key}"
        if last_modified.tzinfo is None:
            last_modified = last_modified.replace(tzinfo=timezone.utc)

        size_gb = size_bytes / BYTES_PER_GIB
        gross, archival_cost = self._pricing(size_bytes)
        meta: dict[str, Any] = {
            "bucket": bucket,
            "key": key,
            "size_bytes": size_bytes,
            "last_modified": to_iso_utc(last_modified),
            "storage_class": storage_class,
            "etag": etag,
            "staleness_basis": "LastModified_proxy_not_last_access",
        }
        if extra_metadata:
            meta.update(extra_metadata)

        if storage_class in ARCHIVAL_STORAGE_CLASSES:
            return ResourceCandidate(
                resource_type=self.resource_type,
                resource_id=resource_id,
                region=region,
                status="ACTIVE",
                reason=f"already_archived_{storage_class}",
                tags=dict(bucket_tags),
                size_gb=size_gb,
                metadata=meta,
            )

        try:
            obj_tags = self._get_object_tags(s3, bucket, key)
        except Exception as exc:
            return ResourceCandidate(
                resource_type=self.resource_type,
                resource_id=resource_id,
                region=region,
                status="INDETERMINATE",
                reason=f"object_tag_lookup_failed:{type(exc).__name__}",
                tags=dict(bucket_tags),
                size_gb=size_gb,
                metadata=meta,
            )

        tags = merge_tags(bucket_tags, obj_tags)
        exclusion = find_exclusion_reason(tags, self.config["exclusion_tags"])
        if exclusion:
            return ResourceCandidate(
                resource_type=self.resource_type,
                resource_id=resource_id,
                region=region,
                status="PROTECTED",
                reason=exclusion,
                protected_reason=exclusion,
                tags=tags,
                size_gb=size_gb,
                estimated_monthly_savings_usd=gross,
                estimated_backup_monthly_cost_usd=archival_cost,
                metadata=meta,
            )

        stale_days = int(self.config["s3"]["stale_days"])
        age = self.clock.now() - last_modified
        meta["age_days"] = round(age.total_seconds() / 86400.0, 2)

        if age >= timedelta(days=stale_days):
            return ResourceCandidate(
                resource_type=self.resource_type,
                resource_id=resource_id,
                region=region,
                status="IDLE",
                reason=f"stale_last_modified_ge_{stale_days}d_proxy",
                tags=tags,
                size_gb=size_gb,
                estimated_monthly_savings_usd=gross,
                estimated_backup_monthly_cost_usd=archival_cost,
                metadata=meta,
            )

        return ResourceCandidate(
            resource_type=self.resource_type,
            resource_id=resource_id,
            region=region,
            status="ACTIVE",
            reason=f"recent_last_modified_lt_{stale_days}d",
            tags=tags,
            size_gb=size_gb,
            metadata=meta,
        )

    def scan(self, region: str) -> list[ResourceCandidate]:
        s3 = self.client_factory.get("s3", region)
        s3_cfg = self.config["s3"]
        archive_prefix = str(s3_cfg["archive_prefix"])
        skip_versioned = bool(s3_cfg.get("skip_versioned_buckets", True))

        resp = call_with_retry(lambda: s3.list_buckets(), **self._retry_kwargs())
        buckets = [str(b["Name"]) for b in resp.get("Buckets", [])]
        candidates: list[ResourceCandidate] = []

        for bucket in buckets:
            if self._is_bucket_excluded(bucket):
                continue

            try:
                versioning_status = self._get_bucket_versioning_status(s3, bucket)
            except Exception as exc:
                candidates.append(
                    ResourceCandidate(
                        resource_type=self.resource_type,
                        resource_id=f"{bucket}/*",
                        region=region,
                        status="INDETERMINATE",
                        reason=f"versioning_check_failed:{type(exc).__name__}",
                        metadata={"bucket": bucket},
                    )
                )
                continue

            if skip_versioned and versioning_status in {"Enabled", "Suspended"}:
                candidates.append(
                    ResourceCandidate(
                        resource_type=self.resource_type,
                        resource_id=f"{bucket}/*",
                        region=region,
                        status="UNSUPPORTED",
                        reason=f"versioned_bucket_unsupported:{versioning_status}",
                        metadata={"bucket": bucket, "versioning_status": versioning_status},
                    )
                )
                continue

            try:
                bucket_tags = self._get_bucket_tags(s3, bucket)
            except Exception as exc:
                candidates.append(
                    ResourceCandidate(
                        resource_type=self.resource_type,
                        resource_id=f"{bucket}/*",
                        region=region,
                        status="INDETERMINATE",
                        reason=f"bucket_tag_lookup_failed:{type(exc).__name__}",
                        metadata={"bucket": bucket},
                    )
                )
                continue

            paginator = s3.get_paginator("list_objects_v2")

            def _list_objects(target_bucket: str = bucket) -> list[dict[str, Any]]:
                objs: list[dict[str, Any]] = []
                for page in paginator.paginate(Bucket=target_bucket):
                    objs.extend(page.get("Contents", []))
                return objs

            raw_objects = call_with_retry(_list_objects, **self._retry_kwargs())
            for obj in raw_objects:
                key = str(obj["Key"])
                # Never scan previously archived objects
                if key.startswith(archive_prefix):
                    continue
                candidates.append(
                    self._evaluate_object(
                        s3=s3,
                        bucket=bucket,
                        key=key,
                        size_bytes=int(obj.get("Size", 0)),
                        last_modified=obj["LastModified"],
                        storage_class=str(obj.get("StorageClass", "STANDARD")),
                        etag=str(obj.get("ETag", "")).strip('"'),
                        bucket_tags=bucket_tags,
                        region=region,
                    )
                )

        return candidates

    def recheck(self, resource_id: str, region: str) -> ResourceCandidate:
        bucket, key = split_s3_resource_id(resource_id)
        if self._is_bucket_excluded(bucket) or key.startswith(self.config["s3"]["archive_prefix"]):
            return ResourceCandidate(
                resource_type=self.resource_type,
                resource_id=resource_id,
                region=region,
                status="PROTECTED",
                reason="archive_location_excluded",
                protected_reason="archive_location_excluded",
            )

        s3 = self.client_factory.get("s3", region)
        try:
            versioning_status = self._get_bucket_versioning_status(s3, bucket)
            if self.config["s3"].get("skip_versioned_buckets", True) and versioning_status in {
                "Enabled",
                "Suspended",
            }:
                return ResourceCandidate(
                    resource_type=self.resource_type,
                    resource_id=resource_id,
                    region=region,
                    status="UNSUPPORTED",
                    reason=f"versioned_bucket_unsupported:{versioning_status}",
                    metadata={"bucket": bucket, "key": key, "versioning_status": versioning_status},
                )
            head = call_with_retry(
                lambda: s3.head_object(Bucket=bucket, Key=key),
                **self._retry_kwargs(),
            )
            bucket_tags = self._get_bucket_tags(s3, bucket)
        except ClientError as exc:
            code = exc.response.get("Error", {}).get("Code", "")
            if code in {"404", "NoSuchKey", "NotFound", "NoSuchBucket"}:
                return ResourceCandidate(
                    resource_type=self.resource_type,
                    resource_id=resource_id,
                    region=region,
                    status="NOT_FOUND",
                    reason="s3_object_not_found",
                )
            return ResourceCandidate(
                resource_type=self.resource_type,
                resource_id=resource_id,
                region=region,
                status="INDETERMINATE",
                reason=f"recheck_error:{code or type(exc).__name__}",
            )

        extra = {
            "version_id": head.get("VersionId"),
            "server_side_encryption": head.get("ServerSideEncryption"),
            "checksum_sha256": head.get("ChecksumSHA256"),
            "checksum_crc32": head.get("ChecksumCRC32"),
        }
        return self._evaluate_object(
            s3=s3,
            bucket=bucket,
            key=key,
            size_bytes=int(head.get("ContentLength", 0)),
            last_modified=head["LastModified"],
            storage_class=str(head.get("StorageClass", "STANDARD")),
            etag=str(head.get("ETag", "")).strip('"'),
            bucket_tags=bucket_tags,
            region=region,
            extra_metadata=extra,
        )
