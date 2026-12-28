# Cloud Hygiene and Cost-Optimization Bot — Architecture & Design Document

## 1. Design Principles

1. **Safety first (fail closed):** Never delete or mutate a resource unless account identity, configuration, ownership, notification, live eligibility recheck, and verified backup all succeed.
2. **Simple, modular MVP:** Clean separation of concerns across `scanners/`, `services/`, and `utils/` without heavy frameworks, Docker, or a JavaScript frontend.
3. **Config-driven & pluggable:** Detection thresholds, regions, accounts, enabled scanners, exclusion tags, grace period, dry-run mode, and pricing assumptions live in `config.json`.
4. **Deterministic & testable:** Inject a clock provider (`Clock`) and AWS client factory (`ClientFactory`) so every workflow runs offline against Moto, Boto3 Stubber, or mocks.
5. **AWS-ready:** Same orchestration logic runs via `lambda_function.lambda_handler(event, context)` in Lambda or via `scripts/run_local.py` locally.

---

## 2. High-Level Architecture

```mermaid
flowchart TD
    EB["EventBridge Daily Schedule (or Local Runner)"] --> LH["lambda_function.lambda_handler"]
    CFG["config.json + env vars"] --> CL["Config Loader & Validator"]
    LH --> CL
    CL --> ORCH["Orchestrator"]

    ORCH --> GUARD["Account Guard (sts:GetCallerIdentity)"]
    GUARD -->|Not Allowed / Error| ABORT["Abort Safely & Emit Audit Report"]

    ORCH --> REG["Scanner Registry (config-driven)"]
    REG --> EBS["EBS Scanner"]
    REG --> RDS["RDS Scanner"]
    REG --> S3["S3 Scanner"]

    ORCH --> STATE["State Store (DynamoDB)"]
    ORCH --> NOTIF["Notifier (SNS)"]
    ORCH --> BACKUP["Backup & Cleanup Service (EC2 / RDS / S3)"]
    ORCH --> OBS["Observability (JSON Logs + CloudWatch)"]
    ORCH --> ROI["Cost & ROI Calculator"]
    ROI --> REP["HTML Dashboard & JSON Report (output/)"]
    OBS --> REP

    EBS --> RETRY["Retry Wrapper (bounded backoff)"]
    RDS --> RETRY
    S3 --> RETRY
    STATE --> RETRY
    NOTIF --> RETRY
    BACKUP --> RETRY
    OBS --> RETRY
```

### Core Components

| Module | Responsibility |
| :--- | :--- |
| `lambda_function.py` | Thin AWS Lambda entry point; loads config, builds clients/clock, invokes `Orchestrator.run()`, returns structured summary response. |
| `utils/config.py` | Loads and validates `config.json` and safe env overrides (`DRY_RUN`, `CONFIG_PATH`). Fails fast on invalid config. |
| `utils/clock.py` | Injectable UTC clock (`SystemClock` for runtime, `FakeClock` for tests) — eliminates `time.sleep` in grace-period tests. |
| `utils/retry.py` | Bounded retry wrapper with exponential backoff + jitter for transient AWS `ClientError` / `EndpointConnectionError` codes only. |
| `utils/tags.py` | Tag normalization, exclusion-tag matching (`DoNotDelete`, `Environment=Production`, etc.), and owner resolution (tags + fallback mappings). |
| `utils/logger.py` | Structured JSON audit logger emitting one JSON object per event to stdout (CloudWatch Logs compatible) and collecting in-memory records for reports. |
| `utils/clients.py` | Boto3 client factory with consistent region/config timeouts and easy injection for tests/Stubber. |
| `scanners/base.py` | `BaseScanner` abstract base class + standardized `ResourceCandidate` dataclass. |
| `scanners/ebs_scanner.py` | Finds unattached EBS volumes (`State=available`, empty `Attachments`) using pagination; supports single-resource recheck. |
| `scanners/rds_scanner.py` | Finds idle standalone RDS instances via paginated `describe_db_instances` + CloudWatch `CPUUtilization` & `DatabaseConnections`; supports single-resource recheck. |
| `scanners/s3_scanner.py` | Finds stale S3 objects older than threshold using `list_objects_v2` paginator (excludes archive prefix/bucket); supports single-resource recheck. Documents `LastModified` proxy limitation. |
| `scanners/registry.py` | Maps config scanner names (`"ebs"`, `"rds"`, `"s3"`) to scanner classes so enabling/disabling is config-only. |
| `services/account_guard.py` | Validates `sts:GetCallerIdentity` against `allowed_accounts` allowlist before any scan or mutation. |
| `services/state_store.py` | DynamoDB persistence adapter for resource tracking records, grace period timestamps, snapshot IDs, and idempotent updates. |
| `services/notifier.py` | Resolves owner email and publishes structured simulated email notifications via SNS. |
| `services/backup_cleanup.py` | Implements async EBS/RDS snapshot creation + verification + delete, and S3 archive copy + verify + delete. |
| `services/observability.py` | Aggregates run metrics and publishes them to CloudWatch `PutMetricData`. |
| `services/roi_calculator.py` | Calculates per-resource monthly savings, gross/backup/net totals, dev cost, payback period, and annual ROI using configurable illustrative pricing. |
| `services/report_generator.py` | Writes `output/run_report.json` and a self-contained single-file `output/dashboard.html` (no external CDN dependencies). |
| `services/orchestrator.py` | Coordinates end-to-end run: validate account → scan resources → evaluate state transitions → notify/snapshot/verify/cleanup → metrics → ROI → report. |

---

## 3. End-to-End Execution Workflow

```mermaid
sequenceDiagram
    participant EB as EventBridge / Local Runner
    participant Orch as Orchestrator
    participant STS as STS (Account Guard)
    participant Scan as Enabled Scanners
    participant DDB as DynamoDB State Store
    participant SNS as SNS Notifier
    participant AWS as EC2 / RDS / S3
    participant CW as CloudWatch & Report

    EB->>Orch: Invoke run(event)
    Orch->>Orch: Load & validate config.json
    Orch->>STS: GetCallerIdentity()
    STS-->>Orch: Account ID
    alt Account not in allowed_accounts or STS fails
        Orch->>CW: Log ABORTED + publish failure metric + report
        Orch-->>EB: Return ABORTED summary
    end

    loop For each region & enabled scanner
        Orch->>Scan: scan(region) [paginated]
        Scan-->>Orch: ResourceCandidate[]
    end

    Orch->>DDB: Load existing tracked records for account/region
    loop For each discovered candidate OR tracked active/pending record
        Orch->>Orch: Check exclusion tags / DeletionProtection
        alt Protected resource
            Orch->>Orch: Increment protected metric (+ reset if previously tracked)
        else Dry-run mode
            Orch->>Orch: Plan simulated action (NO state/SNS/snapshot/delete writes)
        else Apply mode
            Orch->>Orch: Execute state machine transition (Notify / Grace / Snapshot / Verify / Cleanup / Reset)
            Orch->>SNS: Publish owner notification (only when NEW/RESET -> NOTIFIED)
            Orch->>AWS: Create or poll snapshot / S3 archive copy + verify / delete
            Orch->>DDB: Persist updated state & audit metadata
        end
    end

    Orch->>Orch: Calculate ROI & savings summary
    Orch->>CW: PutMetricData + write run_report.json + dashboard.html
    Orch-->>EB: Return execution summary
```

### Handling Resources That Disappear or Become Active Again

The orchestrator inspects **two** sets of resources on every run:
1. **Newly scanned idle candidates** returned by each enabled scanner.
2. **Previously tracked records** in DynamoDB (`NOTIFIED`, `SNAPSHOT_PENDING`, `SNAPSHOT_COMPLETED`) that did **not** appear in today's idle scan:
   - Call `scanner.recheck(resource_id, region)` to distinguish:
     - **Still exists and now active/attached/modified/protected** → transition to `RESET` (grace period cleared).
     - **Already deleted externally** → reconcile cleanly to `CLEANED_UP` (idempotent; no error).
     - **Cannot verify (API error / indeterminate metrics)** → keep current state, increment `skipped_indeterminate`, log warning, **do not delete**.

---

## 4. Resource Detection & Cleanup Rules

### 4.1 EBS Volumes (`ebs`)
- **Discovery API:** `ec2.get_paginator("describe_volumes")` with filter `status=available`.
- **Idle Condition:** `State == "available"` AND `len(Attachments) == 0`.
- **Protection Checks:** Exclusion tags (e.g., `DoNotDelete`, `Environment=Production`).
- **Owner Lookup:** Resource tags in `owner_tags` priority order → fallback `owner_mappings` by tag/prefix → else `missing_owner` (fail safe).
- **Backup Rule:** `ec2.create_snapshot(VolumeId=..., TagSpecifications=[CreatedBy=cloud-hygiene-bot, SourceResourceId=..., CycleId=...])`.
  - **Idempotency:** Before creating a new snapshot, check DynamoDB `snapshot_id` AND search existing snapshots tagged with `SourceResourceId=<vol_id>` and `CycleId=<cycle_id>`.
  - **Verification:** On subsequent run, `ec2.describe_snapshots(SnapshotIds=[snapshot_id])`:
    - `pending` → remain `SNAPSHOT_PENDING`.
    - `error` or not found → transition to `SNAPSHOT_FAILED` (blocks delete).
    - `completed` → recheck volume is still `available`, unattached, and unprotected → call `ec2.delete_volume(VolumeId=...)`.
- **Illustrative Pricing:** `size_gb * ebs_gb_month` savings; `size_gb * ebs_snapshot_gb_month` backup cost (conservative full-volume assumption; real snapshots are incremental/compressed).

### 4.2 RDS Instances (`rds`)
- **Discovery API:** `rds.get_paginator("describe_db_instances")`.
- **Pre-filter:** Must be standalone instance in `available` state (skip `creating`, `deleting`, `stopped`, `backing-up`).
- **Protection Checks:** Exclusion tags (`list_tags_for_resource`) AND `DeletionProtection == True`.
- **Idle Condition:** Query CloudWatch `get_metric_statistics` over `observation_period_days` (default `7`, period `3600` or `86400` seconds) for `AWS/RDS`:
  - `CPUUtilization` average < `max_avg_cpu_percent` (default `5.0%`)
  - `DatabaseConnections` maximum (or average, configurable; default `max <= 0` or `avg <= 1.0`)
  - **Fail-safe rule:** If CloudWatch returns zero datapoints for either metric, classify as `INDETERMINATE` (skip — do **not** treat missing metrics as idle).
- **Backup Rule:** `rds.create_db_snapshot(DBInstanceIdentifier=..., DBObject...)` using a deterministic `DBSnapshotIdentifier`: `hygiene-{db_id}-c{cycle_id}` (truncated/sanitized to RDS 255-char alphanumeric-hyphen rules).
  - **Idempotency:** If `DBSnapshotAlreadyExistsFault` occurs, describe and adopt the existing snapshot ID.
  - **Verification:** On subsequent run, `rds.describe_db_snapshots(DBSnapshotIdentifier=...)`:
    - `creating` → remain `SNAPSHOT_PENDING`.
    - `failed` / `incompatible-*` / missing → `SNAPSHOT_FAILED` (blocks delete).
    - `available` → recheck RDS instance is still idle, unprotected, and `DeletionProtection == False` → call `rds.delete_db_instance(DBInstanceIdentifier=..., SkipFinalSnapshot=False, FinalDBSnapshotIdentifier=...)` or `SkipFinalSnapshot=True` *only because our verified manual snapshot already exists* (document trade-off clearly: `SkipFinalSnapshot=True` with an already-verified manual snapshot avoids creating a redundant second snapshot and speeds cleanup).
- **Illustrative Pricing:** `(instance_hourly_usd * 730) + (allocated_gb * rds_storage_gb_month)` savings; `allocated_gb * rds_snapshot_gb_month` backup cost.

### 4.3 S3 Objects (`s3`)
- **Discovery API:** `s3.get_paginator("list_objects_v2")` across configured buckets (or all account buckets minus `excluded_buckets`).
- **Archive Loop Prevention:** Always skip objects whose key starts with `archive_prefix` (default `"hygiene-archive/"`) and skip the dedicated `archive_bucket` if configured.
- **Protection Checks:** Bucket tags (`get_bucket_tagging`) and object tags (`get_object_tagging`) matched against `exclusion_tags`. (Handle missing tag sets cleanly: `NoSuchTagSet` means no tags, not an error.)
- **Staleness Condition:** `(clock.now() - obj["LastModified"]) >= timedelta(days=stale_days)` (default `90` days) AND storage class not already archival (`GLACIER`, `DEEP_ARCHIVE`, `GLACIER_IR`).
- **Important Disclaimer:** `LastModified` is a **proxy for staleness**, not actual last-access time. An object read daily without modification will still have an old `LastModified` timestamp. Production systems should combine S3 Storage Lens, CloudTrail data events, or server access logs.
- **Safe Archival Rule (Copy → Verify → Delete):**
  1. `s3.copy_object` from `(source_bucket, key)` to `(archive_bucket, f"{archive_prefix}{source_bucket}/{key}")` with `StorageClass=archive_storage_class` (default `"GLACIER"`), `MetadataDirective="COPY"`, and `TaggingDirective="COPY"`.
  2. `s3.head_object` on the archive destination and verify `ContentLength == source_size` and `ETag` matches (or non-empty if server-side encryption alters ETag — compare `ContentLength` strictly and `ETag` when unencrypted/single-part).
  3. Only after verification succeeds, recheck source object `LastModified` hasn't changed and is still unprotected, then `s3.delete_object(Bucket=source_bucket, Key=key)`.
  4. If copy or verify fails, keep source untouched and mark `BACKUP_FAILED`.
- **Illustrative Pricing:** `size_gb * s3_standard_gb_month` gross savings; `size_gb * s3_archive_gb_month` archival cost; net = `gross - archival_cost`.

---

## 5. Seven-Day Grace Period & Resource State Machine

### 5.1 DynamoDB Schema

Table: `cloud-hygiene-resource-state` (configurable)

- **Partition Key:** `resource_key` (String) — format: `{account_id}#{region}#{resource_type}#{resource_id}`
  - Example EBS: `123456789012#us-east-1#ebs#vol-0123456789abcdef0`
  - Example RDS: `123456789012#us-east-1#rds#dev-orders-db`
  - Example S3: `123456789012#us-east-1#s3#my-dev-bucket/logs/old.log`
- **Attributes:**
  - `account_id`, `region`, `resource_type`, `resource_id`
  - `state` (enum below)
  - `cycle_id` (int, increments when a `RESET` or `CLEANED_UP` resource starts a new detection cycle)
  - `owner_email` (string)
  - `first_discovered_at` (ISO-8601 UTC)
  - `notified_at` (ISO-8601 UTC or null)
  - `grace_expires_at` (ISO-8601 UTC or null)
  - `last_checked_at` (ISO-8601 UTC)
  - `snapshot_id` (string or null)
  - `archive_location` (string or null)
  - `last_error` (string or null)
  - `estimated_monthly_savings_usd` (Decimal/float as string)

### 5.2 State Transitions

```mermaid
stateDiagram-v2
    [*] --> DISCOVERED: Idle resource detected
    DISCOVERED --> NOTIFICATION_FAILED: Missing owner or SNS error
    NOTIFICATION_FAILED --> NOTIFIED: Retry succeeds on later run
    DISCOVERED --> NOTIFIED: SNS succeeds (start 7-day clock)
    NOTIFIED --> NOTIFIED: Grace period active (no-op)
    NOTIFIED --> RESET: Becomes active/modified/protected
    NOTIFIED --> SNAPSHOT_PENDING: Grace expired + recheck ok (EBS/RDS snapshot started)
    NOTIFIED --> ARCHIVE_FAILED: Grace expired + S3 copy/verify fails
    NOTIFIED --> CLEANED_UP: Grace expired + S3 copy verified + source deleted
    ARCHIVE_FAILED --> CLEANED_UP: Later run copy/verify/delete succeeds
    ARCHIVE_FAILED --> RESET: Becomes modified/protected
    SNAPSHOT_PENDING --> SNAPSHOT_PENDING: Snapshot still pending/creating
    SNAPSHOT_PENDING --> RESET: Resource becomes active/protected
    SNAPSHOT_PENDING --> SNAPSHOT_FAILED: Snapshot error/missing (blocks delete)
    SNAPSHOT_PENDING --> SNAPSHOT_COMPLETED: Snapshot completed/available
    SNAPSHOT_FAILED --> SNAPSHOT_PENDING: Manual/config retry on next cycle
    SNAPSHOT_FAILED --> RESET: Becomes active/protected
    SNAPSHOT_COMPLETED --> RESET: Final recheck shows active/protected
    SNAPSHOT_COMPLETED --> CLEANED_UP: Final recheck ok + resource deleted
    RESET --> DISCOVERED: Idle again (new cycle_id)
    CLEANED_UP --> [*]
```

### 5.3 Transition Summary Table

| Current State | Condition | Action | Next State |
| :--- | :--- | :--- | :--- |
| *(none)* / `RESET` | Idle & unprotected | Validate owner, send SNS | `NOTIFIED` (if ok) / `NOTIFICATION_FAILED` (if fail) |
| `NOTIFICATION_FAILED` | Still idle & unprotected | Retry owner lookup & SNS | `NOTIFIED` / `NOTIFICATION_FAILED` |
| `NOTIFIED` | `now < grace_expires_at`, still idle | Wait (idempotent no-op) | `NOTIFIED` |
| `NOTIFIED` | `now >= grace_expires_at`, recheck = active/protected | Reset timestamps | `RESET` |
| `NOTIFIED` | `now >= grace_expires_at`, recheck = idle (EBS/RDS) | Start async snapshot | `SNAPSHOT_PENDING` (or `SNAPSHOT_FAILED` if start fails) |
| `NOTIFIED` | `now >= grace_expires_at`, recheck = stale (S3) | Copy → verify → delete | `CLEANED_UP` (or `ARCHIVE_FAILED`) |
| `SNAPSHOT_PENDING` | Describe returns `pending`/`creating` | Wait for next scheduled run | `SNAPSHOT_PENDING` |
| `SNAPSHOT_PENDING` | Describe returns `error`/`failed`/missing | Log alert, block delete | `SNAPSHOT_FAILED` |
| `SNAPSHOT_PENDING` | Describe returns `completed`/`available` | Proceed to final recheck & delete | `CLEANED_UP` (or `RESET` if active/protected) |
| `SNAPSHOT_COMPLETED` | Final recheck ok (e.g., delete failed previously) | Retry delete (reconcile if gone) | `CLEANED_UP` |
| *any active state* | Resource already deleted externally | Reconcile cleanly | `CLEANED_UP` |

*(Note: Setting `SNAPSHOT_COMPLETED` as an intermediate state before calling delete ensures that if `delete_volume`/`delete_db_instance` fails transiently after the snapshot finished, the next run goes straight to final recheck + delete without creating another snapshot.)*

---

## 6. Proposed Project Structure

```text
cloud-hygiene-bot/
├── lambda_function.py          # AWS Lambda handler entry point
├── config.json                 # Config-driven rules, allowlist, thresholds, pricing
├── requirements.txt            # Minimal deps: boto3, moto, pytest
├── .gitignore
├── README.md                   # Local setup, run instructions, disclaimers
├── docs/
│   ├── Requirements.md         # Requirement analysis & acceptance criteria
│   ├── Design_Document.md      # This architecture & design document
│   ├── Implementation_Plan.md  # Phase-wise 4-6 hr plan
│   └── Final_Report.md         # (Created after implementation & testing)
├── scanners/
│   ├── __init__.py
│   ├── base.py                 # BaseScanner & ResourceCandidate
│   ├── ebs_scanner.py
│   ├── rds_scanner.py
│   ├── s3_scanner.py
│   └── registry.py             # Config-driven scanner registration
├── services/
│   ├── __init__.py
│   ├── account_guard.py        # STS identity + allowlist guard
│   ├── state_store.py          # DynamoDB state tracking
│   ├── notifier.py             # Owner resolution + SNS notification
│   ├── backup_cleanup.py       # Async EBS/RDS snapshots + S3 archive
│   ├── observability.py        # Metrics + CloudWatch PutMetricData
│   ├── roi_calculator.py       # Savings, backup costs, ROI & payback
│   ├── report_generator.py     # JSON report + self-contained HTML dashboard
│   └── orchestrator.py         # Core execution workflow
├── utils/
│   ├── __init__.py
│   ├── config.py               # JSON config loader & strict validator
│   ├── clock.py                # SystemClock & FakeClock
│   ├── retry.py                # Bounded exponential backoff + jitter
│   ├── tags.py                 # Exclusion tag & owner helpers
│   ├── logger.py               # Structured JSON audit logger
│   └── clients.py              # Boto3 client factory
├── scripts/
│   └── run_local.py            # Local demo runner creating mocked AWS resources & 8-day simulation
├── deployment/
│   ├── eventbridge_rule.json   # Daily scheduled rule (cron/rate)
│   ├── iam_policy_readonly.json# Least-privilege dry-run IAM policy
│   ├── iam_policy_apply.json   # Least-privilege active remediation IAM policy
│   ├── env_vars.example        # Documented environment variables
│   └── DEPLOYMENT.md           # Future AWS deployment steps (not executed)
├── tests/
│   ├── conftest.py             # Offline guard, dummy creds, Moto fixtures, FakeClock
│   ├── test_config.py
│   ├── test_account_guard.py
│   ├── test_retry.py
│   ├── test_scanners.py        # EBS, RDS, S3, pagination, exclusions, active/idle
│   ├── test_lifecycle.py       # 7-day grace, async snapshots, reset, idempotency, dry-run
│   ├── test_roi_and_report.py  # Cost math, ROI, HTML dashboard, CloudWatch metrics
│   └── test_lambda_handler.py  # End-to-end Lambda handler invocation
└── output/                     # Generated sample run_report.json, audit.jsonl, dashboard.html
```

---

## 7. Local Simulation Approach & Moto Limitations

### 7.1 Network & Credential Safety Guardrails
Every test and local simulation script enforces:
- Dummy credentials: `AWS_ACCESS_KEY_ID=testing`, `AWS_SECRET_ACCESS_KEY=testing`, `AWS_SECURITY_TOKEN=testing`, `AWS_SESSION_TOKEN=testing`, `AWS_DEFAULT_REGION=us-east-1`.
- Metadata disabled: `AWS_EC2_METADATA_DISABLED=true`.
- Moto `@mock_aws` context wrapping all AWS client calls.
- Optional socket-block/Botocore hook in `tests/conftest.py` ensuring zero outbound TCP connections can happen during pytest.

### 7.2 Moto Support & Known Limitations Matrix

| AWS Service / Operation | Moto Support | Local Strategy & Mitigation |
| :--- | :--- | :--- |
| **STS `GetCallerIdentity`** | Good (returns default `123456789012` unless assumed role/account changed) | Use Moto for allowlisted account `123456789012`; mock/stub `sts.get_caller_identity` to return e.g. `999999999999` (production) or raise `ClientError` for guard tests. |
| **EC2 EBS (`describe_volumes`, `create_snapshot`, `describe_snapshots`, `delete_volume`)** | Good | Moto marks snapshots `completed` immediately instead of transitioning asynchronously through `pending` → `completed` or `error`. **Strategy:** Patch/stub `describe_snapshots` in dedicated async tests to simulate `pending`, `error`, and `completed` across runs. |
| **RDS (`describe_db_instances`, `list_tags_for_resource`, `create_db_snapshot`, `describe_db_snapshots`, `delete_db_instance`)** | Partial / evolving | Test core instance/snapshot CRUD in Moto where supported; use **Boto3 Stubber / Python mocks** for snapshot state transitions (`creating` → `available`/`failed`), `DeletionProtection` enforcement, and `DBSnapshotAlreadyExistsFault` if Moto differs. |
| **CloudWatch (`get_metric_statistics`, `put_metric_data`)** | Partial (`put_metric_data` works; `get_metric_statistics` lacks realistic AWS/RDS series & stats nuance) | Use Moto for `put_metric_data` verification; inject mocked/stubbed `get_metric_statistics` responses for deterministic RDS CPU/connection idle, active, and missing-datapoint tests. |
| **S3 (`list_objects_v2`, `get_object_tagging`, `copy_object`, `head_object`, `delete_object`)** | Good | Moto stamps `LastModified` with current real time on `put_object`, ignoring custom past timestamps. **Strategy:** Inject `FakeClock` set **+91 days forward** (or mock `LastModified`) so staleness and grace-period checks work cleanly without touching Moto internals! |
| **SNS (`create_topic`, `publish`)** | Good (does not send real emails) | Use Moto to verify topic publishing & message attributes; mock `sns.publish` to raise `ClientError` for failed-notification gating tests. |
| **DynamoDB (`create_table`, `get_item`, `put_item`, `scan`)** | Good | Use Moto directly for persistent state across simulated multi-day runs. |
| **Transient errors & throttling** | Moto does not inject random throttling | Use **Boto3 Stubber** or `unittest.mock` side effects to inject `Throttling` / `RequestLimitExceeded` / 500 errors and verify bounded retry + exponential backoff (with sleep mocked so tests stay instant). |

---

## 8. Observability, Impact & ROI Formulas

### 8.1 Structured Log Schema (JSON line)
```json
{
  "timestamp": "2026-12-26T16:30:00Z",
  "run_id": "run-20261226T163000Z-a1b2c3",
  "account_id": "123456789012",
  "region": "us-east-1",
  "dry_run": true,
  "resource_type": "ebs",
  "resource_id": "vol-0123456789abcdef0",
  "action": "PLAN_NOTIFY",
  "previous_state": "NONE",
  "new_state": "DISCOVERED",
  "reason": "unattached_volume",
  "estimated_monthly_savings_usd": 8.0,
  "error": null
}
```

### 8.2 CloudWatch Metrics (Namespace: `CloudHygieneBot`)
- `ResourcesDiscovered` (by `ResourceType`)
- `NotificationsSucceeded`, `NotificationsFailed`
- `ResourcesInGracePeriod`, `GracePeriodsReset`
- `SnapshotsPending`, `SnapshotsCompleted`, `SnapshotsFailed`
- `CleanupSucceeded`, `CleanupFailed`
- `ResourcesSkipped`, `ResourcesProtected`
- `EstimatedGrossMonthlySavingsUSD`, `EstimatedBackupCostUSD`, `EstimatedNetMonthlySavingsUSD`
- `RunAborted`, `RunSucceeded`

### 8.3 ROI Formulas (Illustrative Configurable Pricing)
- `gross_monthly_savings = sum(resource.estimated_monthly_savings_usd)`
- `backup_archival_cost = sum(resource.estimated_backup_monthly_cost_usd)`
- `net_monthly_savings = gross_monthly_savings - backup_archival_cost`
- `development_cost = estimated_dev_hours * hourly_rate_usd`
- `payback_period_months = development_cost / net_monthly_savings` *(or `"N/A"` if `net_monthly_savings <= 0`)*
- `annual_roi_percent = ((net_monthly_savings * 12 - development_cost) / development_cost) * 100` *(or `"N/A"` if `development_cost <= 0`)*

All outputs display: *"Illustrative pricing assumptions configured in `config.json` — not verified current AWS prices or actual realized savings."*

---

## 9. Testing Strategy

- **Unit tests:** Config validation, retry/backoff logic (with zero real sleep), tag/owner matching, ROI math, `FakeClock`.
- **Scanner tests:** EBS attached/unattached + pagination; RDS idle/active/no-metrics + `DeletionProtection` + pagination; S3 recent/stale/archive-prefix exclusion + pagination; exclusion tags across all 3 scanners.
- **Lifecycle & resilience tests:**
  - Production account rejected (`999999999999` not in allowlist).
  - STS error aborts run safely.
  - Dry-run performs zero mutations across EC2/RDS/S3/SNS/DynamoDB.
  - Day 0 → `NOTIFIED`; Day 3 → `IN_GRACE_PERIOD`; Day 7+ → `SNAPSHOT_PENDING` (EBS/RDS) or verified archive + delete (S3).
  - Snapshot `pending` stays pending across runs; `error` transitions to `SNAPSHOT_FAILED` and blocks delete; `completed`/`available` triggers final recheck and delete.
  - Active-again resource resets grace period to `RESET`.
  - Notification failure blocks grace start and cleanup.
  - Repeated execution at same timestamp is idempotent.
  - Missing/invalid config fails safely.
- **End-to-end Lambda test:** Invokes `lambda_function.lambda_handler({}, None)` against Moto + `FakeClock` across multi-day steps and asserts report HTML/JSON and CloudWatch metrics exist and contain accurate counts.
- **Local demo runner (`scripts/run_local.py`):** Sets up realistic mock AWS resources, advances a simulated clock across Day 0, Day 3, Day 7, and Day 8, and outputs sample logs, `output/run_report.json`, and `output/dashboard.html`.
