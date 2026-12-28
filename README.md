# Cloud Hygiene and Cost-Optimization Bot

A scheduled, config-driven Python/Boto3 automation bot designed for **AWS Lambda + EventBridge** that identifies orphaned or idle AWS resources in **non-production accounts**, notifies resource owners via simulated email (Amazon SNS), enforces a **7-day grace period**, and safely backs up/archives or deletes eligible resources.

> **100% Local Simulation Disclaimer:** This project was developed, tested, and demonstrated **entirely offline** using Python 3.12, Moto (`mock_aws`), Boto3 mocks/Stubber, and Pytest. No real AWS account, credentials, API calls, resource creation, or cloud deployment occurred.

---

## Key Features & Safety Guarantees

- **Pluggable, Paginated Resource Scanners (`scanners/`):**
  - **EBS:** Unattached `available` volumes (`describe_volumes` paginator).
  - **RDS:** Idle standalone DB instances (`describe_db_instances` paginator) using CloudWatch `CPUUtilization` and `DatabaseConnections` with **strict metric coverage enforcement** (missing or insufficient datapoints → `INDETERMINATE`, skipped safely).
  - **S3:** Stale objects (`list_objects_v2` paginator) using `LastModified` age threshold. **Important:** `LastModified` is a **proxy for staleness**, not actual last-access time. Versioned buckets are safely skipped (`UNSUPPORTED`).
- **Notifications & 7-Day Grace Period:**
  - Owner lookup via configurable tag priority (`Owner`, `owner_email`, `ContactEmail`, `Team`) or `owner_mappings`.
  - Simulated Amazon SNS notifications. **Important:** SNS `publish` success confirms topic acceptance only — it does **not** guarantee owners received or read the email.
  - Persistent state tracking in mocked DynamoDB (`cloud-hygiene-resource-state`).
  - Grace period starts **only after successful notification**; failed notifications or missing owners never start the clock or delete resources.
  - Grace period resets to `RESET` if a resource becomes attached, active, modified, or protected again.
- **Reliability & Safety Controls:**
  - **Dry-run mode enabled by default** (`dry_run: true`): zero DynamoDB writes, SNS publishes, snapshots, S3 archives, or deletions.
  - **Production account guard:** Explicit `allowed_accounts` allowlist validated via `sts:GetCallerIdentity` at run start **and again** immediately before every destructive operation.
  - **Exclusion tags & protections:** `DoNotDelete`, `Environment=Production`, RDS `DeletionProtection=true`, archive buckets, and archive prefixes.
  - **Bounded retries with exponential backoff + jitter** for transient AWS errors only.
  - **Verified backup-first cleanup:**
    - Asynchronous EBS & RDS snapshots tracked via `SNAPSHOT_PENDING` → `SNAPSHOT_COMPLETED` → `CLEANED_UP` (never busy-waits in Lambda; failed snapshots transition to `SNAPSHOT_FAILED` and block deletion).
    - Deterministic RDS snapshot IDs (`hygiene-{db_id}-c{cycle_id}`) and tagged EBS snapshot lookups for idempotency.
    - **Safe S3 archival:** Excludes archive bucket/prefix, refuses to overwrite existing archive targets, verifies `ContentLength` plus appropriate integrity evidence (**never assumes multipart or SSE-KMS ETags are MD5 content hashes**), revalidates source object identity/size/ETag/`LastModified` before deleting, and skips versioned buckets.
- **Observability & ROI:**
  - Structured JSON audit logs (`output/audit_logs.jsonl`).
  - Mock CloudWatch `PutMetricData` (`CloudHygieneBot` namespace).
  - Self-contained offline HTML dashboard (`output/dashboard.html`) and JSON report (`output/run_report.json`).
  - Explicit separation of **estimated gross savings**, **estimated backup/archival cost**, **estimated net monthly savings**, and **actual realized savings (`\$0.00` in local simulation)**. All pricing assumptions are configurable and labelled illustrative.
- **Local Isolation Guard (`utils/isolation.py`):**
  - Dummy AWS credentials, `AWS_EC2_METADATA_DISABLED=true`, ignores existing AWS profile/config files, and blocks outbound TCP/UDP sockets during tests and local demos.

---

## Project Structure

```text
cloud-hygiene-bot/
├── lambda_function.py          # AWS Lambda-compatible handler
├── config.json                 # Config-driven rules, allowlist, thresholds, pricing
├── requirements.txt            # Minimal deps: boto3, moto, pytest
├── .gitignore
├── README.md
├── scanners/                   # Pluggable paginated EBS, RDS, S3 scanners + registry
├── services/                   # Account guard, DynamoDB state, SNS, backup/cleanup,
│                               # observability, ROI, report generator, orchestrator
├── utils/                      # Config validator, Clock, retry, tags, JSON logger,
│                               # client factory, offline isolation guard
├── scripts/
│   └── run_local.py            # Multi-day isolated local demonstration script
├── deployment/                 # EventBridge rule, least-privilege IAM policies,
│                               # env vars template, future deployment guide
├── tests/                      # Isolated offline Pytest suite
├── docs/                       # Requirements, Design Document, Implementation Plan,
│                               # Final Report
└── output/                     # Generated reports, audit logs, demo timeline, HTML dashboard
```

---

## Quick Start (Windows PowerShell, Offline After Install)

### 1. Create Virtual Environment & Install Dependencies
*(Internet access is used **only** for installing Python packages via `pip`.)*

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
```

### 2. Run the Offline Automated Test Suite

```powershell
.\.venv\Scripts\python.exe -m pytest -v
```

Every test automatically runs inside `isolated_aws_env()` + `block_outbound_network()` + Moto `mock_aws()` — zero AWS credentials or network access required.

### 3. Run the Local Multi-Day Demonstration

```powershell
.\.venv\Scripts\python.exe scripts\run_local.py
```

This simulates:
1. Production account guard rejection (`999999999999`)
2. Day 0 default dry-run (read-only)
3. Day 0 apply mode (mock environment only) + SNS notifications
4. Day 0 repeat run (idempotency check)
5. Day 3 grace-period wait + EBS volume reactivation (`RESET`)
6. Day 7 grace expiration + async snapshot start + safe S3 archival
7. Day 7 repeat with snapshots still `pending`/`creating`
8. Day 8 snapshot verification + final recheck + safe deletion
9. Day 9 repeat run (zero duplicate cleanup)

Generated outputs:
- `output/dashboard.html` — Open directly in any browser (zero external CDN/assets).
- `output/run_report.json` — Latest cycle report with metrics and ROI breakdown.
- `output/audit_logs.jsonl` — Structured JSON audit log lines.
- `output/demo_timeline.json` — Step-by-step summary of all 9 simulated executions.

---

## Configuration Guide (`config.json`)

Key settings:
- `allowed_accounts`: Explicit 12-digit non-production account allowlist (default `["123456789012"]`).
- `enabled_scanners`: Subset of `["ebs", "rds", "s3"]`. Disabling a scanner requires no code changes.
- `dry_run`: Default `true`. Can be overridden via `DRY_RUN` env var (`true`/`false`).
- `grace_period_days`: Default `7`.
- `rds`: `observation_period_days`, `metric_period_seconds`, `min_datapoint_coverage_ratio`, `max_avg_cpu_percent`, `max_connections`, `skip_if_deletion_protection`.
- `s3`: `stale_days`, `included_buckets`, `excluded_buckets`, `archive_bucket`, `archive_prefix`, `archive_storage_class`, `skip_versioned_buckets`.
- `pricing` & `roi`: Illustrative configurable assumptions (**not** verified current AWS pricing or realized savings).

---

## Known Limitations & Documentation

- **S3 `LastModified` Proxy:** Does not reflect actual read/GET access patterns.
- **SNS Delivery Semantics:** Publish success confirms topic acceptance only; dynamic per-owner email in real AWS typically requires Amazon SES.
- **Exactly-Once Execution:** DynamoDB optimistic locking, deterministic snapshot IDs, and tagged lookups prevent duplicate operations in normal operation, though distributed cloud API calls cannot guarantee absolute exactly-once semantics without Step Functions / transactional outbox patterns.
- **Detailed Docs:**
  - [Requirements Analysis](docs/Requirements.md)
  - [Architecture & Design Document](docs/Design_Document.md)
  - [Implementation Plan](docs/Implementation_Plan.md)
  - [Final Report](docs/Final_Report.md)
  - [Future AWS Deployment Guide](deployment/DEPLOYMENT.md)
