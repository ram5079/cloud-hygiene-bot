"""Core orchestration workflow for Cloud Hygiene and Cost-Optimization Bot."""

from __future__ import annotations

import uuid
from datetime import timedelta
from typing import Any

from scanners.base import BaseScanner, ResourceCandidate, make_resource_key
from scanners.registry import build_enabled_scanners
from services.account_guard import AccountGuard, AccountGuardError
from services.backup_cleanup import BackupCleanupService
from services.notifier import SNSNotifier
from services.observability import CloudWatchPublisher, RunMetrics
from services.report_generator import generate_reports
from services.roi_calculator import calculate_roi_summary
from services.state_store import StateStore
from utils.clients import ClientFactory
from utils.clock import Clock, SystemClock, parse_iso_utc, to_iso_utc
from utils.logger import AuditLogger
from utils.tags import resolve_owner

ACTIVE_TRACKED_STATES = frozenset(
    {
        "DISCOVERED",
        "NOTIFICATION_FAILED",
        "NOTIFIED",
        "SNAPSHOT_PENDING",
        "SNAPSHOT_COMPLETED",
        "SNAPSHOT_FAILED",
        "ARCHIVE_FAILED",
    }
)


class CloudHygieneOrchestrator:
    """Coordinates account validation, scanning, state transitions, and reporting."""

    def __init__(
        self,
        *,
        config: dict[str, Any],
        client_factory: ClientFactory | None = None,
        clock: Clock | None = None,
        emit_stdout: bool = True,
        write_reports: bool = True,
    ) -> None:
        self.config = config
        self.client_factory = client_factory or ClientFactory()
        self.clock = clock or SystemClock()
        self.emit_stdout = emit_stdout
        self.write_reports = write_reports

        self.account_guard = AccountGuard(config=config, client_factory=self.client_factory)
        self.state_store = StateStore(config=config, client_factory=self.client_factory)
        self.notifier = SNSNotifier(config=config, client_factory=self.client_factory)
        self.backup_cleanup = BackupCleanupService(config=config, client_factory=self.client_factory)
        self.cw_publisher = CloudWatchPublisher(config=config, client_factory=self.client_factory)

    def _new_run_id(self) -> str:
        stamp = self.clock.now().strftime("%Y%m%dT%H%M%SZ")
        return f"run-{stamp}-{uuid.uuid4().hex[:6]}"

    def _safe_verify_account_before_mutation(
        self,
        *,
        region: str,
        logger: AuditLogger,
        dry_run: bool,
        resource_type: str,
        resource_id: str,
    ) -> bool:
        try:
            self.account_guard.verify(region=region)
            return True
        except AccountGuardError as exc:
            logger.log(
                level="ERROR",
                region=region,
                dry_run=dry_run,
                resource_type=resource_type,
                resource_id=resource_id,
                action="ACCOUNT_RECHECK_FAILED",
                reason="account_safety_verification_failed",
                error=str(exc),
            )
            return False

    def _reset_record(
        self,
        *,
        record: dict[str, Any],
        reason: str,
        now_iso: str,
        dry_run: bool,
    ) -> dict[str, Any]:
        prev_version = record.get("version")
        updated = dict(record)
        updated["state"] = "RESET"
        updated["notified_at"] = None
        updated["grace_expires_at"] = None
        updated["snapshot_id"] = None
        updated["archive_location"] = None
        updated["last_checked_at"] = now_iso
        updated["last_error"] = None
        updated["last_reason"] = reason
        if not dry_run:
            return self.state_store.save_record(
                updated,
                expected_version=prev_version,
                dry_run=False,
            )
        return updated

    def run(self, event: dict[str, Any] | None = None) -> dict[str, Any]:
        """Execute a complete hygiene scan/remediation cycle."""
        dry_run = bool(self.config["dry_run"])
        run_id = self._new_run_id()
        now = self.clock.now()
        now_iso = to_iso_utc(now)
        logger = AuditLogger(run_id=run_id, clock=self.clock, emit_stdout=self.emit_stdout)
        metrics = RunMetrics()
        report_resources: list[dict[str, Any]] = []
        primary_region = self.config["regions"][0]

        # Step 1: Mandatory account identity and allowlist guard
        try:
            identity = self.account_guard.verify(region=primary_region)
        except AccountGuardError as exc:
            metrics.run_aborted = 1
            logger.log(
                level="ERROR",
                account_id="REJECTED",
                region=primary_region,
                dry_run=dry_run,
                action="ABORT_ACCOUNT_GUARD",
                new_state="ABORTED",
                reason="account_not_allowlisted_or_sts_failed",
                error=str(exc),
            )
            roi = calculate_roi_summary(resources=[], config=self.config)
            report = {
                "run_id": run_id,
                "status": "ABORTED",
                "timestamp": now_iso,
                "dry_run": dry_run,
                "account_id": "REJECTED",
                "error": str(exc),
                "metrics": metrics.to_dict(),
                "roi": roi,
                "resources": [],
            }
            if self.write_reports:
                report["output_files"] = generate_reports(
                    report=report,
                    audit_entries=logger.entries,
                    output_dir=self.config["output_dir"],
                )
            return report

        account_id = identity.account_id
        logger.log(
            account_id=account_id,
            region=primary_region,
            dry_run=dry_run,
            action="RUN_STARTED",
            reason="account_verified_allowlisted",
            details={"arn": identity.arn, "enabled_scanners": self.config["enabled_scanners"]},
        )

        # Ensure DynamoDB table exists only during non-dry-run mode if needed
        scanners = build_enabled_scanners(
            config=self.config,
            client_factory=self.client_factory,
            clock=self.clock,
        )
        scanner_map: dict[str, BaseScanner] = {s.resource_type: s for s in scanners}

        # Step 2: Load existing DynamoDB tracking state (read-only lookup)
        existing_records_list = self.state_store.list_records(account_id=account_id)
        existing_by_key: dict[str, dict[str, Any]] = {
            str(rec["resource_key"]): rec for rec in existing_records_list
        }

        # Step 3: Run enabled scanners across configured regions
        scanned_idle: dict[str, ResourceCandidate] = {}
        for region in self.config["regions"]:
            for scanner in scanners:
                candidates = scanner.scan(region)
                for cand in candidates:
                    key = make_resource_key(account_id, region, cand.resource_type, cand.resource_id)
                    if cand.status == "IDLE":
                        scanned_idle[key] = cand
                        metrics.record_discovery(cand.resource_type)
                    elif cand.status == "PROTECTED":
                        metrics.resources_protected += 1
                        report_resources.append(
                            {
                                "resource_type": cand.resource_type,
                                "resource_id": cand.resource_id,
                                "region": region,
                                "previous_state": existing_by_key.get(key, {}).get("state", "NONE"),
                                "new_state": "PROTECTED",
                                "action": "SKIP_PROTECTED",
                                "reason": cand.reason,
                                "owner_email": resolve_owner(
                                    cand.tags,
                                    self.config["owner_tags"],
                                    self.config["owner_mappings"],
                                    cand.resource_id,
                                ),
                                "savings_eligible": False,
                                "estimated_monthly_savings_usd": cand.estimated_monthly_savings_usd,
                                "estimated_backup_monthly_cost_usd": cand.estimated_backup_monthly_cost_usd,
                            }
                        )
                        logger.log(
                            account_id=account_id,
                            region=region,
                            dry_run=dry_run,
                            resource_type=cand.resource_type,
                            resource_id=cand.resource_id,
                            action="SKIP_PROTECTED",
                            new_state="PROTECTED",
                            reason=cand.reason,
                        )
                    elif cand.status == "UNSUPPORTED":
                        metrics.resources_unsupported += 1
                        metrics.resources_skipped += 1
                        report_resources.append(
                            {
                                "resource_type": cand.resource_type,
                                "resource_id": cand.resource_id,
                                "region": region,
                                "previous_state": "NONE",
                                "new_state": "UNSUPPORTED",
                                "action": "SKIP_UNSUPPORTED",
                                "reason": cand.reason,
                                "owner_email": None,
                                "savings_eligible": False,
                                "estimated_monthly_savings_usd": 0.0,
                                "estimated_backup_monthly_cost_usd": 0.0,
                            }
                        )
                        logger.log(
                            account_id=account_id,
                            region=region,
                            dry_run=dry_run,
                            resource_type=cand.resource_type,
                            resource_id=cand.resource_id,
                            action="SKIP_UNSUPPORTED",
                            new_state="UNSUPPORTED",
                            reason=cand.reason,
                        )
                    elif cand.status == "INDETERMINATE":
                        metrics.resources_indeterminate += 1
                        metrics.resources_skipped += 1
                        report_resources.append(
                            {
                                "resource_type": cand.resource_type,
                                "resource_id": cand.resource_id,
                                "region": region,
                                "previous_state": "NONE",
                                "new_state": "INDETERMINATE",
                                "action": "SKIP_INDETERMINATE",
                                "reason": cand.reason,
                                "owner_email": None,
                                "savings_eligible": False,
                                "estimated_monthly_savings_usd": 0.0,
                                "estimated_backup_monthly_cost_usd": 0.0,
                            }
                        )
                        logger.log(
                            level="WARNING",
                            account_id=account_id,
                            region=region,
                            dry_run=dry_run,
                            resource_type=cand.resource_type,
                            resource_id=cand.resource_id,
                            action="SKIP_INDETERMINATE",
                            new_state="INDETERMINATE",
                            reason=cand.reason,
                            details=cand.metadata,
                        )

        # Step 4: Evaluate union of idle discoveries and previously active tracked records
        tracked_active_keys = {
            key
            for key, rec in existing_by_key.items()
            if rec.get("state") in ACTIVE_TRACKED_STATES and rec.get("resource_type") in scanner_map
        }
        all_keys = sorted(set(scanned_idle.keys()) | tracked_active_keys)

        for key in all_keys:
            record = existing_by_key.get(key)
            cand = scanned_idle.get(key)

            # Previously tracked resource not present in today's idle scan -> recheck live state
            if cand is None and record is not None:
                rtype = str(record["resource_type"])
                rid = str(record["resource_id"])
                region = str(record["region"])
                scanner = scanner_map[rtype]
                live = scanner.recheck(rid, region)
                prev_state = str(record.get("state", "NONE"))

                if live.status == "NOT_FOUND":
                    if not dry_run:
                        updated = dict(record)
                        updated["state"] = "CLEANED_UP"
                        updated["last_checked_at"] = now_iso
                        updated["last_reason"] = "reconciled_already_deleted"
                        self.state_store.save_record(
                            updated,
                            expected_version=record.get("version"),
                            dry_run=False,
                        )
                    report_resources.append(
                        {
                            "resource_type": rtype,
                            "resource_id": rid,
                            "region": region,
                            "previous_state": prev_state,
                            "new_state": "CLEANED_UP",
                            "action": "PLAN_RECONCILE_GONE" if dry_run else "RECONCILE_GONE",
                            "reason": "resource_no_longer_exists",
                            "owner_email": record.get("owner_email"),
                            "savings_eligible": False,
                            "estimated_monthly_savings_usd": 0.0,
                            "estimated_backup_monthly_cost_usd": 0.0,
                        }
                    )
                    logger.log(
                        account_id=account_id,
                        region=region,
                        dry_run=dry_run,
                        resource_type=rtype,
                        resource_id=rid,
                        action="PLAN_RECONCILE_GONE" if dry_run else "RECONCILE_GONE",
                        previous_state=prev_state,
                        new_state="CLEANED_UP",
                        reason="resource_no_longer_exists",
                    )
                    continue

                if live.status in {"ACTIVE", "PROTECTED", "UNSUPPORTED"}:
                    metrics.grace_periods_reset += 1
                    if not dry_run:
                        self._reset_record(
                            record=record,
                            reason=f"became_{live.status.lower()}:{live.reason}",
                            now_iso=now_iso,
                            dry_run=False,
                        )
                    action = "PLAN_RESET" if dry_run else "RESET_GRACE_PERIOD"
                    report_resources.append(
                        {
                            "resource_type": rtype,
                            "resource_id": rid,
                            "region": region,
                            "previous_state": prev_state,
                            "new_state": "RESET",
                            "action": action,
                            "reason": live.reason,
                            "owner_email": record.get("owner_email"),
                            "savings_eligible": False,
                            "estimated_monthly_savings_usd": 0.0,
                            "estimated_backup_monthly_cost_usd": 0.0,
                        }
                    )
                    logger.log(
                        account_id=account_id,
                        region=region,
                        dry_run=dry_run,
                        resource_type=rtype,
                        resource_id=rid,
                        action=action,
                        previous_state=prev_state,
                        new_state="RESET",
                        reason=f"became_{live.status.lower()}:{live.reason}",
                    )
                    continue

                if live.status == "INDETERMINATE":
                    metrics.resources_indeterminate += 1
                    metrics.resources_skipped += 1
                    report_resources.append(
                        {
                            "resource_type": rtype,
                            "resource_id": rid,
                            "region": region,
                            "previous_state": prev_state,
                            "new_state": prev_state,
                            "action": "SKIP_INDETERMINATE",
                            "reason": live.reason,
                            "owner_email": record.get("owner_email"),
                            "savings_eligible": False,
                            "estimated_monthly_savings_usd": 0.0,
                            "estimated_backup_monthly_cost_usd": 0.0,
                        }
                    )
                    continue

                # Still IDLE according to live recheck (e.g., pending snapshot check)
                cand = live

            assert cand is not None
            self._process_idle_resource(
                key=key,
                account_id=account_id,
                cand=cand,
                record=record,
                scanner=scanner_map[cand.resource_type],
                dry_run=dry_run,
                now=now,
                now_iso=now_iso,
                logger=logger,
                metrics=metrics,
                report_resources=report_resources,
            )

        # Step 5: Compute ROI & savings summary
        roi = calculate_roi_summary(resources=report_resources, config=self.config)
        metrics.estimated_gross_monthly_savings_usd = roi["estimated_gross_monthly_savings_usd"]
        metrics.estimated_backup_cost_monthly_usd = roi["estimated_backup_and_archival_cost_usd"]
        metrics.estimated_net_monthly_savings_usd = roi["estimated_net_monthly_savings_usd"]
        metrics.actual_realized_monthly_savings_usd = 0.0
        metrics.run_succeeded = 1

        # Step 6: Publish metrics to CloudWatch (mocked locally)
        cw_metrics_published = 0
        try:
            cw_metrics_published = self.cw_publisher.publish(
                metrics=metrics,
                account_id=account_id,
                region=primary_region,
                dry_run=dry_run,
            )
        except Exception as exc:
            logger.log(
                level="WARNING",
                account_id=account_id,
                region=primary_region,
                dry_run=dry_run,
                action="CLOUDWATCH_PUBLISH_FAILED",
                reason="metric_publish_error",
                error=f"{type(exc).__name__}: {exc}",
            )

        logger.log(
            account_id=account_id,
            region=primary_region,
            dry_run=dry_run,
            action="RUN_COMPLETED",
            new_state="SUCCESS",
            reason="cycle_finished",
            estimated_monthly_savings_usd=metrics.estimated_net_monthly_savings_usd,
            details={"cloudwatch_metrics_published": cw_metrics_published},
        )

        report: dict[str, Any] = {
            "run_id": run_id,
            "status": "SUCCESS",
            "timestamp": now_iso,
            "dry_run": dry_run,
            "account_id": account_id,
            "regions": self.config["regions"],
            "enabled_scanners": self.config["enabled_scanners"],
            "cloudwatch_metrics_published": cw_metrics_published,
            "metrics": metrics.to_dict(),
            "roi": roi,
            "resources": report_resources,
        }
        if self.write_reports:
            report["output_files"] = generate_reports(
                report=report,
                audit_entries=logger.entries,
                output_dir=self.config["output_dir"],
            )
        return report

    def _process_idle_resource(
        self,
        *,
        key: str,
        account_id: str,
        cand: ResourceCandidate,
        record: dict[str, Any] | None,
        scanner: BaseScanner,
        dry_run: bool,
        now: Any,
        now_iso: str,
        logger: AuditLogger,
        metrics: RunMetrics,
        report_resources: list[dict[str, Any]],
    ) -> None:
        prev_state = str(record.get("state", "NONE")) if record else "NONE"
        prev_version = record.get("version") if record else None
        grace_days = int(self.config["grace_period_days"])
        owner_email = resolve_owner(
            cand.tags,
            self.config["owner_tags"],
            self.config["owner_mappings"],
            cand.resource_id,
        )

        # Helper to append report entry + log
        def _record_outcome(
            *,
            action: str,
            new_state: str,
            reason: str,
            level: str = "INFO",
            savings_eligible: bool = True,
            error: str | None = None,
            details: dict[str, Any] | None = None,
        ) -> None:
            report_resources.append(
                {
                    "resource_type": cand.resource_type,
                    "resource_id": cand.resource_id,
                    "region": cand.region,
                    "previous_state": prev_state,
                    "new_state": new_state,
                    "action": action,
                    "reason": reason,
                    "owner_email": owner_email or (record.get("owner_email") if record else None),
                    "savings_eligible": savings_eligible,
                    "estimated_monthly_savings_usd": cand.estimated_monthly_savings_usd,
                    "estimated_backup_monthly_cost_usd": cand.estimated_backup_monthly_cost_usd,
                }
            )
            logger.log(
                level=level,
                account_id=account_id,
                region=cand.region,
                dry_run=dry_run,
                resource_type=cand.resource_type,
                resource_id=cand.resource_id,
                action=action,
                previous_state=prev_state,
                new_state=new_state,
                reason=reason,
                estimated_monthly_savings_usd=cand.estimated_monthly_savings_usd,
                details=details,
                error=error,
            )

        # Case A: New resource, RESET, or previous NOTIFICATION_FAILED -> notify owner
        if record is None or prev_state in {"NONE", "RESET", "DISCOVERED", "NOTIFICATION_FAILED"}:
            next_cycle = int(record.get("cycle_id", 0)) + (1 if prev_state == "RESET" else 0) if record else 1
            if next_cycle < 1:
                next_cycle = 1

            if not owner_email:
                metrics.notifications_failed += 1
                metrics.resources_skipped += 1
                if not dry_run:
                    new_rec = {
                        "resource_key": key,
                        "account_id": account_id,
                        "region": cand.region,
                        "resource_type": cand.resource_type,
                        "resource_id": cand.resource_id,
                        "state": "NOTIFICATION_FAILED",
                        "cycle_id": next_cycle,
                        "owner_email": None,
                        "first_discovered_at": (record or {}).get("first_discovered_at", now_iso),
                        "notified_at": None,
                        "grace_expires_at": None,
                        "last_checked_at": now_iso,
                        "last_error": "missing_owner",
                        "estimated_monthly_savings_usd": cand.estimated_monthly_savings_usd,
                    }
                    self.state_store.save_record(
                        new_rec,
                        expected_version=prev_version,
                        dry_run=False,
                    )
                _record_outcome(
                    action="PLAN_SKIP_MISSING_OWNER" if dry_run else "NOTIFICATION_FAILED",
                    new_state="NOTIFICATION_FAILED",
                    reason="missing_owner_fail_safe",
                    level="WARNING",
                    savings_eligible=True,
                )
                return

            if dry_run:
                _record_outcome(
                    action="PLAN_NOTIFY",
                    new_state="PLAN_NOTIFY",
                    reason=cand.reason,
                    details={"grace_period_days": grace_days},
                )
                return

            grace_expires_iso = to_iso_utc(now + timedelta(days=grace_days))
            notif = self.notifier.notify(
                account_id=account_id,
                candidate=cand,
                owner_email=owner_email,
                grace_expires_at=grace_expires_iso,
                cycle_id=next_cycle,
            )
            if not notif.success:
                metrics.notifications_failed += 1
                new_rec = {
                    "resource_key": key,
                    "account_id": account_id,
                    "region": cand.region,
                    "resource_type": cand.resource_type,
                    "resource_id": cand.resource_id,
                    "state": "NOTIFICATION_FAILED",
                    "cycle_id": next_cycle,
                    "owner_email": owner_email,
                    "first_discovered_at": (record or {}).get("first_discovered_at", now_iso),
                    "notified_at": None,
                    "grace_expires_at": None,
                    "last_checked_at": now_iso,
                    "last_error": notif.error,
                    "estimated_monthly_savings_usd": cand.estimated_monthly_savings_usd,
                }
                self.state_store.save_record(new_rec, expected_version=prev_version, dry_run=False)
                _record_outcome(
                    action="NOTIFICATION_FAILED",
                    new_state="NOTIFICATION_FAILED",
                    reason="sns_publish_failed_grace_not_started",
                    level="ERROR",
                    error=notif.error,
                )
                return

            metrics.notifications_succeeded += 1
            new_rec = {
                "resource_key": key,
                "account_id": account_id,
                "region": cand.region,
                "resource_type": cand.resource_type,
                "resource_id": cand.resource_id,
                "state": "NOTIFIED",
                "cycle_id": next_cycle,
                "owner_email": owner_email,
                "first_discovered_at": (record or {}).get("first_discovered_at", now_iso),
                "notified_at": now_iso,
                "grace_expires_at": grace_expires_iso,
                "last_checked_at": now_iso,
                "last_error": None,
                "sns_message_id": notif.message_id,
                "estimated_monthly_savings_usd": cand.estimated_monthly_savings_usd,
            }
            self.state_store.save_record(new_rec, expected_version=prev_version, dry_run=False)
            _record_outcome(
                action="NOTIFY_OWNER",
                new_state="NOTIFIED",
                reason="sns_published_grace_started",
                details={
                    "sns_message_id": notif.message_id,
                    "grace_expires_at": grace_expires_iso,
                    "delivery_note": notif.delivery_note,
                },
            )
            return

        # Case B: Previously FAILED snapshot blocks deletion until manual review/reset
        if prev_state == "SNAPSHOT_FAILED":
            metrics.snapshots_failed += 1
            metrics.resources_skipped += 1
            _record_outcome(
                action="BLOCKED_SNAPSHOT_FAILED",
                new_state="SNAPSHOT_FAILED",
                reason="backup_failed_deletion_blocked",
                level="WARNING",
                error=record.get("last_error"),
            )
            return

        # Case C: NOTIFIED or ARCHIVE_FAILED -> check grace period expiry
        if prev_state in {"NOTIFIED", "ARCHIVE_FAILED"}:
            expires_raw = record.get("grace_expires_at")
            if not expires_raw:
                metrics.resources_skipped += 1
                _record_outcome(
                    action="SKIP_MISSING_GRACE_EXPIRY",
                    new_state=prev_state,
                    reason="missing_grace_expiry_fail_safe",
                    level="WARNING",
                )
                return

            grace_expires_at = parse_iso_utc(str(expires_raw))
            if now < grace_expires_at:
                metrics.in_grace_period += 1
                _record_outcome(
                    action="PLAN_WAIT_GRACE" if dry_run else "WAIT_GRACE_PERIOD",
                    new_state="NOTIFIED",
                    reason=f"grace_active_until_{expires_raw}",
                )
                return

            # Grace expired!
            if dry_run:
                planned = "PLAN_ARCHIVE" if cand.resource_type == "s3" else "PLAN_SNAPSHOT"
                _record_outcome(
                    action=planned,
                    new_state=planned,
                    reason="grace_expired_would_recheck_and_backup",
                )
                return

            # Mandatory recheck of account identity + live resource eligibility
            if not self._safe_verify_account_before_mutation(
                region=cand.region,
                logger=logger,
                dry_run=False,
                resource_type=cand.resource_type,
                resource_id=cand.resource_id,
            ):
                metrics.cleanup_failed += 1
                return

            live = scanner.recheck(cand.resource_id, cand.region)
            if live.status in {"ACTIVE", "PROTECTED", "UNSUPPORTED"}:
                metrics.grace_periods_reset += 1
                self._reset_record(record=record, reason=f"pre_backup_recheck_{live.reason}", now_iso=now_iso, dry_run=False)
                _record_outcome(
                    action="RESET_GRACE_PERIOD",
                    new_state="RESET",
                    reason=f"pre_backup_recheck_{live.reason}",
                    savings_eligible=False,
                )
                return
            if live.status == "NOT_FOUND":
                updated = dict(record)
                updated["state"] = "CLEANED_UP"
                updated["last_checked_at"] = now_iso
                self.state_store.save_record(updated, expected_version=prev_version, dry_run=False)
                _record_outcome(
                    action="RECONCILE_GONE",
                    new_state="CLEANED_UP",
                    reason="resource_already_deleted",
                    savings_eligible=False,
                )
                return
            if live.status != "IDLE":
                metrics.resources_indeterminate += 1
                metrics.resources_skipped += 1
                _record_outcome(
                    action="SKIP_INDETERMINATE",
                    new_state=prev_state,
                    reason=f"pre_backup_recheck_{live.reason}",
                    level="WARNING",
                )
                return

            cycle_id = int(record.get("cycle_id", 1))
            if cand.resource_type == "s3":
                res = self.backup_cleanup.archive_s3_object(
                    region=cand.region,
                    resource_id=cand.resource_id,
                    expected_size_bytes=int(live.metadata["size_bytes"]),
                    expected_last_modified=str(live.metadata["last_modified"]),
                    expected_etag=str(live.metadata["etag"]),
                    expected_checksum_sha256=live.metadata.get("checksum_sha256"),
                    expected_checksum_crc32=live.metadata.get("checksum_crc32"),
                    expected_sse=live.metadata.get("server_side_encryption"),
                )
                if res.status == "SOURCE_MODIFIED":
                    metrics.grace_periods_reset += 1
                    self._reset_record(record=record, reason=res.reason, now_iso=now_iso, dry_run=False)
                    _record_outcome(
                        action="RESET_SOURCE_MODIFIED",
                        new_state="RESET",
                        reason=res.reason,
                        savings_eligible=False,
                        details=res.details,
                    )
                    return

                updated = dict(record)
                updated["state"] = res.status
                updated["archive_location"] = res.archive_location
                updated["last_checked_at"] = now_iso
                updated["last_error"] = res.error
                self.state_store.save_record(updated, expected_version=prev_version, dry_run=False)
                if res.status == "CLEANED_UP":
                    metrics.cleanup_succeeded += 1
                    _record_outcome(
                        action="ARCHIVE_AND_DELETE_S3",
                        new_state="CLEANED_UP",
                        reason=res.reason,
                        details=res.details,
                    )
                else:
                    metrics.cleanup_failed += 1
                    _record_outcome(
                        action="ARCHIVE_FAILED",
                        new_state="ARCHIVE_FAILED",
                        reason=res.reason,
                        level="ERROR",
                        error=res.error,
                    )
                return

            # EBS or RDS: initiate async snapshot
            if cand.resource_type == "ebs":
                snap_res = self.backup_cleanup.start_ebs_snapshot(
                    region=cand.region, volume_id=cand.resource_id, cycle_id=cycle_id
                )
            else:
                snap_res = self.backup_cleanup.start_rds_snapshot(
                    region=cand.region, db_id=cand.resource_id, cycle_id=cycle_id
                )

            updated = dict(record)
            updated["state"] = snap_res.status
            updated["snapshot_id"] = snap_res.snapshot_id
            updated["last_checked_at"] = now_iso
            updated["last_error"] = snap_res.error
            self.state_store.save_record(updated, expected_version=prev_version, dry_run=False)
            if snap_res.status == "SNAPSHOT_PENDING":
                metrics.snapshots_pending += 1
                _record_outcome(
                    action="START_SNAPSHOT",
                    new_state="SNAPSHOT_PENDING",
                    reason=snap_res.reason,
                    details={"snapshot_id": snap_res.snapshot_id, **snap_res.details},
                )
            else:
                metrics.snapshots_failed += 1
                _record_outcome(
                    action="SNAPSHOT_START_FAILED",
                    new_state="SNAPSHOT_FAILED",
                    reason=snap_res.reason,
                    level="ERROR",
                    error=snap_res.error,
                )
            return

        # Case D: SNAPSHOT_PENDING or SNAPSHOT_COMPLETED -> verify snapshot, recheck, delete
        if prev_state in {"SNAPSHOT_PENDING", "SNAPSHOT_COMPLETED"}:
            snapshot_id = record.get("snapshot_id")
            if not snapshot_id:
                metrics.snapshots_failed += 1
                _record_outcome(
                    action="BLOCKED_MISSING_SNAPSHOT_ID",
                    new_state="SNAPSHOT_FAILED",
                    reason="missing_snapshot_id_blocks_delete",
                    level="ERROR",
                )
                return

            if dry_run:
                _record_outcome(
                    action="PLAN_DELETE_AFTER_SNAPSHOT",
                    new_state=prev_state,
                    reason="would_verify_snapshot_and_delete",
                    details={"snapshot_id": snapshot_id},
                )
                return

            if prev_state == "SNAPSHOT_PENDING":
                if cand.resource_type == "ebs":
                    chk = self.backup_cleanup.check_ebs_snapshot(
                        region=cand.region, snapshot_id=str(snapshot_id)
                    )
                else:
                    chk = self.backup_cleanup.check_rds_snapshot(
                        region=cand.region, snapshot_id=str(snapshot_id)
                    )

                if chk.status == "SNAPSHOT_PENDING":
                    metrics.snapshots_pending += 1
                    _record_outcome(
                        action="WAIT_SNAPSHOT",
                        new_state="SNAPSHOT_PENDING",
                        reason=chk.reason,
                        details={"snapshot_id": snapshot_id, **chk.details},
                    )
                    return

                if chk.status == "SNAPSHOT_FAILED":
                    metrics.snapshots_failed += 1
                    updated = dict(record)
                    updated["state"] = "SNAPSHOT_FAILED"
                    updated["last_checked_at"] = now_iso
                    updated["last_error"] = chk.error
                    self.state_store.save_record(updated, expected_version=prev_version, dry_run=False)
                    _record_outcome(
                        action="SNAPSHOT_FAILED_DELETE_BLOCKED",
                        new_state="SNAPSHOT_FAILED",
                        reason=chk.reason,
                        level="ERROR",
                        error=chk.error,
                    )
                    return

                # Snapshot verified complete! Persist SNAPSHOT_COMPLETED before attempting delete.
                metrics.snapshots_completed += 1
                updated = dict(record)
                updated["state"] = "SNAPSHOT_COMPLETED"
                updated["last_checked_at"] = now_iso
                updated["last_error"] = None
                record = self.state_store.save_record(
                    updated, expected_version=prev_version, dry_run=False
                )
                prev_version = record.get("version")

            # Final safety checks right before deletion
            if not self._safe_verify_account_before_mutation(
                region=cand.region,
                logger=logger,
                dry_run=False,
                resource_type=cand.resource_type,
                resource_id=cand.resource_id,
            ):
                metrics.cleanup_failed += 1
                return

            final_live = scanner.recheck(cand.resource_id, cand.region)
            if final_live.status in {"ACTIVE", "PROTECTED", "UNSUPPORTED"}:
                metrics.grace_periods_reset += 1
                self._reset_record(record=record, reason=f"final_recheck_{final_live.reason}", now_iso=now_iso, dry_run=False)
                _record_outcome(
                    action="RESET_FINAL_RECHECK",
                    new_state="RESET",
                    reason=f"final_recheck_{final_live.reason}",
                    savings_eligible=False,
                )
                return
            if final_live.status == "NOT_FOUND":
                updated = dict(record)
                updated["state"] = "CLEANED_UP"
                updated["last_checked_at"] = now_iso
                self.state_store.save_record(updated, expected_version=prev_version, dry_run=False)
                _record_outcome(
                    action="RECONCILE_GONE",
                    new_state="CLEANED_UP",
                    reason="resource_already_deleted",
                    savings_eligible=False,
                )
                return
            if final_live.status != "IDLE":
                metrics.resources_indeterminate += 1
                metrics.resources_skipped += 1
                _record_outcome(
                    action="SKIP_FINAL_RECHECK_INDETERMINATE",
                    new_state="SNAPSHOT_COMPLETED",
                    reason=final_live.reason,
                    level="WARNING",
                )
                return

            if cand.resource_type == "ebs":
                del_res = self.backup_cleanup.delete_ebs_volume(
                    region=cand.region, volume_id=cand.resource_id
                )
            else:
                del_res = self.backup_cleanup.delete_rds_instance(
                    region=cand.region, db_id=cand.resource_id
                )

            if del_res.status == "CLEANED_UP":
                metrics.cleanup_succeeded += 1
                updated = dict(record)
                updated["state"] = "CLEANED_UP"
                updated["last_checked_at"] = now_iso
                updated["last_error"] = None
                self.state_store.save_record(updated, expected_version=prev_version, dry_run=False)
                _record_outcome(
                    action="DELETE_VERIFIED_RESOURCE",
                    new_state="CLEANED_UP",
                    reason=del_res.reason,
                    details={"snapshot_id": snapshot_id, **del_res.details},
                )
            else:
                metrics.cleanup_failed += 1
                updated = dict(record)
                updated["last_checked_at"] = now_iso
                updated["last_error"] = del_res.error
                self.state_store.save_record(updated, expected_version=prev_version, dry_run=False)
                _record_outcome(
                    action="DELETE_FAILED",
                    new_state="SNAPSHOT_COMPLETED",
                    reason=del_res.reason,
                    level="ERROR",
                    error=del_res.error,
                )
