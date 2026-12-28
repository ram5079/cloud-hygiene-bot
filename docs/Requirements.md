# Cloud Hygiene and Cost-Optimization Bot — Requirements Analysis

## 1. Document Purpose

This document analyzes all mandatory assignment requirements for the **Cloud Hygiene and Cost-Optimization Bot**, captures ambiguities, technical limitations, and safety risks, and defines measurable acceptance criteria for every requirement.

> **Scope Notice:** This project is developed and verified **100% locally** using Python 3.12, Boto3, Moto, Boto3 Stubber/mocks, and Pytest. No AWS account, credentials, real AWS API calls, resource creation, or cloud charges are used during development or testing.

---

## 2. Project Objective & Target Context

- **Goal:** Build a scheduled, Lambda-compatible automation bot that identifies orphaned or idle AWS resources in **non-production** accounts, notifies resource owners via simulated email (Amazon SNS), enforces a **seven-day grace period** after successful notification, and safely backs up/archives or deletes eligible resources.
- **Target Scope:** Functional MVP achievable in **4–6 hours** of focused development, prioritizing correctness, safety, readability, and assignment compliance over extra features or complex UI.
- **Target Environment:** Windows-compatible local development with Python 3.12 and a virtual environment (`venv`), no Docker required, no paid services, no complex frontend.

---

## 3. Functional Requirements

### 3.1 Resource Detection (`REQ-DET`)

| ID | Requirement | Key Details |
| :--- | :--- | :--- |
| `REQ-DET-01` | Independent EBS scanner | Identify unattached EBS volumes (`State == "available"` and no active attachments). |
| `REQ-DET-02` | Independent RDS scanner | Identify idle standalone RDS DB instances using configurable CloudWatch `CPUUtilization` and `DatabaseConnections` thresholds over a configurable observation period (e.g., 7 days). |
| `REQ-DET-03` | Independent S3 scanner | Identify stale S3 objects using a configurable `LastModified` age threshold (e.g., 90 days). **Explicitly document** that `LastModified` is a **proxy for staleness**, not actual last-access time. |
| `REQ-DET-04` | Pagination | Use Boto3 paginators (or explicit `NextToken`/`Marker`/`ContinuationToken` pagination loops) wherever listing APIs support pagination (`describe_volumes`, `describe_db_instances`, `list_buckets`, `list_objects_v2`, `describe_snapshots`, `describe_db_snapshots`, DynamoDB `scan`/`query`). |
| `REQ-DET-05` | Pluggable scanner interface | Each scanner implements a common abstract interface and can be enabled/disabled from `config.json` with minimal changes to orchestration logic. |

### 3.2 Notifications & Seven-Day Grace Period (`REQ-NOT`)

| ID | Requirement | Key Details |
| :--- | :--- | :--- |
| `REQ-NOT-01` | Owner resolution | Resolve resource owner from configurable resource tags (e.g., `Owner`, `owner_email`, `Team`) or an explicit tag/resource-to-owner mapping in `config.json`. |
| `REQ-NOT-02` | Simulated email notification | Publish owner notifications via mocked Amazon SNS with clear resource details, estimated monthly cost, grace period end timestamp, and opt-out instructions (`DoNotDelete` tag). |
| `REQ-NOT-03` | Persistent state tracking | Persist discovery time, notification status/timestamp, grace period expiry, snapshot state/ID, cycle count, and cleanup status in mocked Amazon DynamoDB. |
| `REQ-NOT-04` | Seven-day grace period | Enforce a configurable grace period (default: `7` days) starting from **successful** notification (`notified_at`), not initial discovery. |
| `REQ-NOT-05` | Fail-closed notification gating | Never start the grace period or clean up a resource if owner resolution or SNS notification fails. |
| `REQ-NOT-06` | Pre-cleanup eligibility recheck | Immediately before creating a snapshot or deleting/archiving a resource, re-fetch the resource's live state and tags to confirm it is still unattached/idle/stale and unprotected. |
| `REQ-NOT-07` | Active-again grace reset | If a previously notified (or pending-snapshot) resource becomes attached/active/modified/protected again, reset its grace period state and record the reset in audit logs and DynamoDB. |

### 3.3 Reliability, Safety & Resilience (`REQ-SAF`)

| ID | Requirement | Key Details |
| :--- | :--- | :--- |
| `REQ-SAF-01` | Dry-run default | Dry-run mode is enabled by default (`"dry_run": true`). In dry-run mode, no SNS notifications, snapshots, S3 copies/deletes, resource deletions, or DynamoDB state mutations occur. |
| `REQ-SAF-02` | Idempotency | Repeated executions on the same day or across retries must not send duplicate notifications, create duplicate snapshots, or fail/corrupt state on already-deleted resources. |
| `REQ-SAF-03` | Bounded retries + exponential backoff | Wrap AWS API calls with bounded retries, exponential backoff, and jitter for transient/throttling errors (`Throttling`, `RequestLimitExceeded`, `ServiceUnavailable`, HTTP 5xx, timeouts). Do not retry permanent client errors (`AccessDenied`, `InvalidVolume.NotFound`, etc.). |
| `REQ-SAF-04` | Production account guard | Require an explicit `allowed_accounts` allowlist of non-production AWS account IDs in `config.json`. Abort immediately if the active account is not in the allowlist. |
| `REQ-SAF-05` | Account identity validation | Call `sts:GetCallerIdentity` before any scanner or mutation runs; fail safely if identity cannot be verified. |
| `REQ-SAF-06` | Exclusion tags | Support configurable exclusion tags (e.g., `DoNotDelete=true`, `DoNotDelete=*`, `Environment=Production`). Also skip RDS instances with `DeletionProtection=true` and S3 archive prefixes. |
| `REQ-SAF-07` | Fail-safe on uncertainty | Abort or skip safely (zero deletions) when configuration is missing/invalid, STS identity fails, resource state/metrics cannot be verified, or ownership is unknown. |
| `REQ-SAF-08` | Verified EBS snapshot before delete | Create an EBS snapshot, verify it reaches `completed` state, and only then delete the volume. |
| `REQ-SAF-09` | Verified RDS snapshot before delete | Create a manual RDS DB snapshot (never `SkipFinalSnapshot=True` without a verified snapshot), verify it reaches `available` state, and only then delete the instance. |
| `REQ-SAF-10` | Safe S3 archival | Copy stale objects to a configurable archive bucket/prefix with archival storage class (`GLACIER` or `STANDARD_IA` configurable), verify the destination object exists and matches source `ContentLength`/`ETag`, and only then delete the source object. |
| `REQ-SAF-11` | Backup failure gate | Never delete an EBS volume, RDS instance, or S3 source object if its backup/snapshot/copy failed, timed out, or is incomplete. |
| `REQ-SAF-12` | Async snapshot handling | Do **not** busy-wait inside Lambda for EBS/RDS snapshots to finish. Store `SNAPSHOT_PENDING` + `snapshot_id` in DynamoDB and check completion on subsequent scheduled executions. |

### 3.4 Observability (`REQ-OBS`)

| ID | Requirement | Key Details |
| :--- | :--- | :--- |
| `REQ-OBS-01` | Structured audit logs | Emit JSON-formatted log lines containing timestamp, `run_id`, `account_id`, `region`, `dry_run`, `resource_type`, `resource_id`, `action`, `previous_state`, `new_state`, `reason`, and `error` (when applicable). |
| `REQ-OBS-02` | Execution metrics | Track counts for discovered, notified (success/failed), in-grace-period, reset, snapshot pending/completed/failed, cleaned up (success/failed), skipped, and protected resources. |
| `REQ-OBS-03` | Estimated cost savings metrics | Track gross monthly savings, backup/archival monthly cost, and net monthly savings per resource and total. |
| `REQ-OBS-04` | Mock CloudWatch publishing | Publish aggregated execution metrics to mocked CloudWatch (`PutMetricData`) under a configurable namespace (e.g., `CloudHygieneBot`). |
| `REQ-OBS-05` | Lightweight HTML dashboard | Generate a self-contained single-file HTML report (`output/dashboard.html`) with no external CDN/JS build dependencies, plus a JSON audit report (`output/run_report.json`). |

### 3.5 Impact & ROI Analysis (`REQ-ROI`)

| ID | Requirement | Key Details |
| :--- | :--- | :--- |
| `REQ-ROI-01` | Per-resource monthly savings | Compute estimated gross monthly savings per discovered/eligible resource using configurable pricing assumptions. |
| `REQ-ROI-02` | Total & net monthly savings | Compute total gross savings, estimated backup/archival cost, and net estimated monthly savings (`gross - backup_and_archival_cost`). |
| `REQ-ROI-03` | Development cost & ROI | Compute estimated development cost (`estimated_dev_hours * hourly_rate_usd`), payback period in months, and annualized ROI percentage. Handle zero/negative net savings safely (`"N/A"`). |
| `REQ-ROI-04` | Pricing disclaimer | Clearly label all prices and savings in config, docs, logs, and HTML report as **configurable illustrative assumptions**, not verified AWS prices or realized savings. |

### 3.6 Config-Driven & Pluggable Architecture (`REQ-CFG`)

`config.json` must externalize:
- Allowed non-production account IDs (`allowed_accounts`)
- AWS regions (`regions`)
- Enabled resource scanners (`enabled_scanners`)
- EBS detection rules (`ebs`)
- RDS utilization thresholds, connection threshold, and observation period (`rds`)
- S3 object age threshold, bucket filters/exclusions, archive destination & storage class (`s3`)
- Grace period days (`grace_period_days`, default `7`)
- Dry-run setting (`dry_run`, default `true`)
- Exclusion tags (`exclusion_tags`)
- Notification & ownership settings (`notifications`, `owner_tags`, `owner_mappings`)
- State store / observability settings (`dynamodb_table_name`, `cloudwatch_namespace`, `retry_policy`, `output_dir`)
- Pricing & ROI assumptions (`pricing`, `roi`)

### 3.7 AWS Deployment Readiness (`REQ-DEP`)

- Lambda-compatible entry point: `lambda_function.lambda_handler(event, context)`.
- Daily EventBridge schedule configuration (cron/rate rule JSON/CloudFormation or Terraform-free AWS JSON template).
- Least-privilege IAM policy examples (separate read/scan, state/notify, and optional mutation/cleanup statements, plus condition notes).
- Documented required environment variables.
- Step-by-step future AWS deployment guide (strictly **no actual deployment** performed).

---

## 4. Non-Functional & Local Testing Requirements

- **Runtime:** Python 3.12 (Windows-compatible paths using `pathlib.Path`).
- **Environment:** Virtual environment (`.venv`), minimal dependencies (`boto3`, `moto[...]` / `moto`, `pytest`).
- **Offline safety:** Automated tests must inject fake credentials, disable EC2 metadata lookups (`AWS_EC2_METADATA_DISABLED=true`), mock AWS via Moto/Stubber/mocks, and ensure no real AWS network calls are possible.
- **Controlled clock:** Inject a clock abstraction (`now_fn`) so the 7-day grace period, observation windows, and S3 object staleness are tested deterministically with zero `time.sleep`.
- **Mandatory test scenarios (14 total):**
  1. Attached and unattached EBS volumes.
  2. Active and idle RDS instances.
  3. Recent and stale S3 objects.
  4. Protected resources (exclusion tags & RDS deletion protection).
  5. Production accounts (not in allowlist -> immediate abort).
  6. Resources within the 7-day grace period (no snapshot/delete, no duplicate notify).
  7. Resources with an expired grace period (triggers snapshot/archive, then cleanup on completion).
  8. Resources that become active again (grace period resets).
  9. Failed notifications (no grace start, no cleanup).
  10. Failed and incomplete snapshots (pending stays pending; failed blocks deletion).
  11. Transient API failures (bounded retry with exponential backoff succeeds or fails cleanly).
  12. Repeated executions (idempotent — no duplicate notifications/snapshots/deletions).
  13. Missing or invalid configuration (fail safely, zero AWS calls/mutations).
  14. Dry-run execution (read-only reporting, zero mutations).

---

## 5. Ambiguities, Decisions & Assumptions

| # | Ambiguity / Question | MVP Decision / Assumption |
| :--- | :--- | :--- |
| 1 | **Dynamic email via SNS:** Real AWS SNS cannot email arbitrary addresses from resource tags without pre-confirmed topic subscriptions. | Locally simulate publishing JSON + attributes (`owner_email`) to a mocked SNS topic. Document live AWS options (per-team SNS topics vs. Amazon SES vs. SNS→Lambda→SES). |
| 2 | **S3 staleness vs. access:** S3 `ListObjectsV2` only exposes `LastModified`, not last-access time. | Use `LastModified` as a documented **proxy** for staleness. Note S3 Storage Lens / CloudTrail data events / Access Logs for true access tracking in production. |
| 3 | **S3 archival location:** Should objects be copied to a separate bucket or an `archive/` prefix in the same bucket? | Configurable via `archive_bucket` (optional; defaults to source bucket) + `archive_prefix` (`"hygiene-archive/"`) + `archive_storage_class` (`"GLACIER"`). Always exclude `archive_prefix` from scanning to avoid infinite re-archival loops. |
| 4 | **S3 versioned buckets:** Deleting an unversioned key differs from deleting a versioned object (delete marker). | MVP handles unversioned object deletion after copy verification and explicitly documents versioned-bucket handling as a live-AWS consideration. |
| 5 | **Single vs. multi-account:** Should Lambda assume roles across accounts or run once per account? | MVP runs in the current execution account and validates against `allowed_accounts`. Cross-account `sts:AssumeRole` is documented as a future enhancement. |
| 6 | **Missing owner tag:** What if a resource has no owner tag and no mapping entry? | **Fail safely:** Do not notify, do not start grace period, do not clean up. Mark metric `skipped_missing_owner` and log audit reason `missing_owner`. |
| 7 | **RDS missing CloudWatch datapoints:** If CloudWatch returns zero datapoints for an RDS instance (e.g., new instance or metrics delay), is it idle? | **Fail safely:** Treat missing metrics as `INDETERMINATE` (not idle) to avoid deleting active databases experiencing metric lag. |
| 8 | **Dry-run state persistence:** Should dry-run write to DynamoDB? | **No.** Dry-run is strictly read-only for AWS resources, SNS, and DynamoDB state so it never prematurely starts a 7-day clock or records fake snapshots. |
| 9 | **Grace period reset record:** Delete DynamoDB row or update state to `RESET`? | Update state to `RESET` (clearing `notified_at`, `grace_expires_at`, `snapshot_id`, incrementing `cycle_count` on next detection) to preserve audit history. |
| 10 | **EBS/RDS backup lifecycle:** Do hygiene snapshots get deleted eventually? | Out of MVP scope; documented in future enhancements so backup storage costs do not grow unbounded in production. |
| 11 | **RDS scope:** Standalone instances vs. Aurora DB clusters. | MVP scans standalone DB instances (`describe_db_instances`). Aurora clusters documented as future extension. |
| 12 | **ROI gross vs. net savings for S3:** Avoid double-counting archival cost. | Report `gross_monthly_savings` = full current S3 Standard storage cost of stale objects, `backup_archival_cost` = archive storage cost (e.g., Glacier), and `net_monthly_savings = gross - backup_archival_cost`. |

---

## 6. Key Safety Risks & Mitigations

| Risk | Impact | Mitigation |
| :--- | :--- | :--- |
| Running against a **production account** | Catastrophic data/service loss | Mandatory `sts:GetCallerIdentity` check against explicit `allowed_accounts` allowlist before any scan or mutation. Fail closed on error. |
| Deleting **unbacked-up** data | Permanent data loss | Hard state-machine gate: delete API is unreachable unless snapshot/copy verification succeeded (`SNAPSHOT_COMPLETED` / S3 verified copy). |
| Deleting a resource that **became active** during the 7-day window | Outage | Live eligibility & tag recheck right before snapshot/archive **and** again right before deletion. Reset grace period if active. |
| **Duplicate notifications / snapshots** on retries or overlapping runs | Alert fatigue, extra cost | DynamoDB state tracking, deterministic RDS snapshot identifiers, EBS snapshot tag lookup reconciliation, and Lambda `ReservedConcurrentExecutions = 1` recommendation. |
| **Infinite S3 re-archival loop** | Duplicate archives, cost spike | Scanner explicitly skips `archive_prefix` and optional dedicated `archive_bucket`. |
| **Lambda timeout** waiting for large RDS/EBS snapshot | Partial state, duplicate snapshot | Asynchronous `SNAPSHOT_PENDING` state polled on subsequent daily invocations — zero blocking waits. |
| **Unintended live AWS calls** in local tests | Charges, errors, security risk | Dummy credentials, `AWS_EC2_METADATA_DISABLED=true`, Moto `@mock_aws`, optional socket/botocore guard in `conftest.py`. |
| **Over-broad exclusion matching** or case mismatch | Missed protection | Normalize tag key/value comparison carefully (`DoNotDelete` true/yes/1 or presence; exact configured key/value pairs documented clearly). |

---

## 7. Measurable Acceptance Criteria

| Req Group | Acceptance Criterion | Verification Method |
| :--- | :--- | :--- |
| `REQ-DET-01` | EBS scanner returns only `available` unattached volumes and uses pagination when >1 page exists. | Unit + integration pytest with Moto (including paginated mock). |
| `REQ-DET-02` | RDS scanner flags instances only when avg CPU < threshold AND max/avg connections <= threshold over observation period, and skips active or metric-less instances; paginated. | Pytest with Moto RDS + mocked/stubbed CloudWatch metrics. |
| `REQ-DET-03` | S3 scanner flags objects strictly older than `stale_days`, ignores recent objects and `archive_prefix`, uses `list_objects_v2` paginator, and documents `LastModified` proxy caveat. | Pytest with Moto S3 (controlled object timestamps) + doc review. |
| `REQ-NOT-01/02` | Valid owners are resolved from tags or mappings; SNS `publish` receives JSON payload with resource ID, reason, cost, and expiry; failed SNS publish prevents grace start and cleanup. | Pytest asserting SNS payloads and mocking SNS failure. |
| `REQ-NOT-03..07` | Controlled clock tests prove: day 0 = `NOTIFIED`, day 3 = skipped (`IN_GRACE_PERIOD`), day 7+ = snapshot/archive initiated, active-again = `RESET`, recheck runs before cleanup. | Pytest lifecycle tests with `FakeClock`. |
| `REQ-SAF-01` | Running with `dry_run=true` executes scans and produces metrics/HTML report with zero mutations to EBS, RDS, S3, SNS, or DynamoDB. | Pytest comparing pre/post AWS mock state. |
| `REQ-SAF-02` | Running twice at the same timestamp sends 1 notification, creates 1 snapshot, and cleanly reconciles already-deleted resources on repeat. | Pytest repeated-execution test. |
| `REQ-SAF-03` | Transient errors (e.g., `Throttling`) are retried up to `max_attempts` with exponential backoff; permanent errors are not retried. | Pytest with Boto3 Stubber / mock injecting transient then success & persistent failures. |
| `REQ-SAF-04/05` | Account ID absent from `allowed_accounts` or failing STS call aborts immediately with `status="ABORTED"` and 0 scanner/mutation calls. | Pytest with mocked STS returning production account ID & error. |
| `REQ-SAF-06` | Resources tagged `DoNotDelete=true`, `Environment=Production`, or RDS `DeletionProtection=true` are never notified, snapshotted, or deleted, and increment `protected_count`. | Pytest with protected EBS, RDS, and S3 resources. |
| `REQ-SAF-07` | Missing/invalid `config.json` fails safely with clear error output and 0 AWS calls. | Pytest with missing file, invalid JSON, empty `allowed_accounts`, negative grace period. |
| `REQ-SAF-08..12` | EBS/RDS volumes/instances are deleted **only** after async snapshot reaches `completed`/`available`; `pending` waits for next run; `error`/`failed` blocks deletion; S3 deletes source **only** after verified copy. | Pytest simulating multi-day async snapshot transitions and failure states. |
| `REQ-OBS-01..05` | Valid JSON audit log lines emitted; CloudWatch `PutMetricData` called with discovery/notification/cleanup/skip/protected/savings metrics; `output/dashboard.html` and `output/run_report.json` generated offline. | Pytest inspecting captured logs, mocked CloudWatch metrics, and generated HTML/JSON files. |
| `REQ-ROI-01..04` | ROI report computes per-resource savings, gross savings, backup/archival cost, net savings, dev cost, payback period, and annual ROI accurately, handles zero savings, and prints illustrative-pricing disclaimer. | Pytest unit tests verifying exact arithmetic + HTML content check. |
| `REQ-CFG` | Disabling a scanner in `config.json` skips it without code changes; adding a scanner requires only implementing `BaseScanner` and registering it in the scanner registry. | Pytest with single scanner enabled + design review. |
| `REQ-DEP` | `lambda_function.lambda_handler(event, context)` works locally; `deployment/` contains EventBridge daily rule, least-privilege IAM policies, env var docs, and deployment guide; nothing deployed. | Pytest invoking `lambda_handler` + file inspection. |
| `TEST-ISOLATION` | Entire `pytest` suite passes offline with no AWS credentials/network access and no `time.sleep` for grace periods. | Run `pytest` with fake env vars and network blocker fixture. |

---

## 8. Implementation vs. Simulation vs. Live AWS Testing Matrix

| Capability | Implemented in Code | Locally Simulated | Requires Live AWS Validation |
| :--- | :---: | :---: | :---: |
| Account allowlist guard & STS identity check | Yes | Moto / mock STS | Multi-account IAM role & SCP behavior |
| EBS unattached detection, snapshot, verify, delete | Yes | Moto EC2 | Real snapshot creation latency, encryption KMS keys, delete race conditions |
| RDS idle detection (CPU + connections), snapshot, verify, delete | Yes | Moto RDS + mocked CloudWatch metrics | Real CloudWatch metric granularity, Aurora clusters, snapshot copy/KMS/VPC limits, deletion time |
| S3 stale detection (`LastModified`), archive copy, verify, delete | Yes | Moto S3 | Large-bucket performance, true access telemetry (Storage Lens/CloudTrail), S3 Lifecycle/Glacier retrieval, versioning |
| SNS owner notifications | Yes | Moto SNS (with injected failure tests) | Confirmed email subscriptions / Amazon SES delivery & bounce handling |
| DynamoDB state & grace period persistence | Yes | Moto DynamoDB | IAM condition keys, TTL, backups, concurrent run locking under real throttling |
| Retry with exponential backoff | Yes | Stubber / mock error injection | Real AWS throttling profiles & Lambda timeout tuning |
| CloudWatch `PutMetricData` & structured logs | Yes | Moto CloudWatch + Python JSON logging | CloudWatch Dashboards, Alarms, Log Insights queries |
| HTML report & ROI calculator | Yes | Local file output (`output/`) | Validating against actual AWS Cost Explorer / CUR billing data |
| Lambda + EventBridge + IAM deployment configs | Yes (templates/docs) | Local handler invocation | Actual deployment, IAM least-privilege verification, VPC/timeout/memory sizing |
