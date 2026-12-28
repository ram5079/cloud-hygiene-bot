# Cloud Hygiene and Cost-Optimization Bot — Implementation Plan

## 1. Plan Overview

- **Target Scope:** Lean, high-quality MVP meeting **100% of mandatory assignment requirements** without overengineering.
- **Total Estimated Effort:** **4.5 – 5.5 hours** (within the 4–6 hour assignment target).
- **Execution Mode:** Local-only Python 3.12 with `.venv`, Boto3, Moto, Boto3 Stubber/mocks, and Pytest. **Zero real AWS calls or deployments.**

> **Status:** Planning phase complete. **Awaiting user review and approval** before creating virtual environment or writing implementation code.

---

## 2. Phase-Wise Implementation Plan

### Phase 1 — Project Setup, Config & Core Utilities *(~45 min)*
- Create `.venv` (Python 3.12), `requirements.txt` (`boto3`, `moto[ec2,rds,s3,sns,dynamodb,cloudwatch,sts]`, `pytest`), and `.gitignore`.
- Create `config.json` with `dry_run: true`, illustrative pricing, `allowed_accounts`, regions, scanner thresholds, `grace_period_days: 7`, exclusion tags, owner tags/mappings, retry policy, and ROI inputs.
- Implement utilities:
  - `utils/clock.py` (`SystemClock`, `FakeClock`)
  - `utils/config.py` (strict loader & validator, fail-safe errors)
  - `utils/retry.py` (bounded exponential backoff + jitter for transient errors only)
  - `utils/tags.py` (exclusion tags & owner resolution)
  - `utils/logger.py` (structured JSON audit logger + in-memory log collector)
  - `utils/clients.py` (Boto3 client factory)
- **Exit Check:** Unit tests for config validation, retry/backoff, tags, and clock pass.

### Phase 2 — Pluggable Resource Scanners *(~60 min)*
- Implement `scanners/base.py` (`BaseScanner`, `ResourceCandidate`) and `scanners/registry.py`.
- Implement independent paginated scanners:
  - `scanners/ebs_scanner.py` (unattached `available` volumes + single-resource `recheck`)
  - `scanners/rds_scanner.py` (standalone RDS instances + CloudWatch CPU/connection checks, fail-safe `INDETERMINATE` on missing datapoints + `DeletionProtection` check + `recheck`)
  - `scanners/s3_scanner.py` (stale objects via `LastModified` proxy, `archive_prefix` & `archive_bucket` exclusion, bucket/object exclusion tags + `recheck`)
- **Exit Check:** Scanner unit/Moto tests cover attached/unattached EBS, active/idle/metric-less RDS, recent/stale/archive S3, exclusions, and pagination.

### Phase 3 — Safety Guard, State Store, Notifications & Backup/Cleanup *(~75 min)*
- Implement `services/account_guard.py` (`sts:GetCallerIdentity` allowlist enforcement).
- Implement `services/state_store.py` (DynamoDB table bootstrap helper for local runs + CRUD, state transitions, cycle tracking).
- Implement `services/notifier.py` (owner lookup + SNS publish with simulated email payload and failure handling).
- Implement `services/backup_cleanup.py`:
  - EBS: idempotent snapshot creation (tag check + `snapshot_id`), async status check (`pending`/`error`/`completed`), delete only after verified completion + recheck.
  - RDS: deterministic snapshot ID (`hygiene-{db_id}-c{cycle_id}`), `DBSnapshotAlreadyExistsFault` reconciliation, async status check (`creating`/`failed`/`available`), delete only after verified completion + recheck.
  - S3: copy to archive bucket/prefix with archival storage class, `head_object` verification (`ContentLength`/`ETag`), recheck source unmodified & unprotected, then delete source.
- **Exit Check:** Focused tests for account guard, notification failure gating, async snapshot state transitions, backup failure blocking, and S3 archive verification pass.

### Phase 4 — Orchestrator, Observability, ROI & HTML Dashboard *(~60 min)*
- Implement `services/observability.py` (run metrics accumulator + CloudWatch `PutMetricData`).
- Implement `services/roi_calculator.py` (per-resource savings, gross/backup/net monthly savings, dev cost, payback period, annual ROI + illustrative-pricing disclaimer).
- Implement `services/report_generator.py` (writes `output/run_report.json`, `output/audit_logs.jsonl`, and self-contained offline `output/dashboard.html`).
- Implement `services/orchestrator.py` and thin `lambda_function.py`.
- **Exit Check:** End-to-end orchestration runs cleanly in both dry-run and apply modes with accurate metrics, ROI math, and generated HTML report.

### Phase 5 — Comprehensive Test Suite & Local Multi-Day Simulation *(~60 min)*
- Build `tests/conftest.py` with offline safety guardrails (dummy creds, `AWS_EC2_METADATA_DISABLED=true`, Moto mocks, optional network block fixture).
- Ensure all **14 mandatory test scenarios** have explicit, passing tests using `FakeClock`:
  1. Attached & unattached EBS volumes
  2. Active & idle RDS instances
  3. Recent & stale S3 objects
  4. Protected resources (`DoNotDelete`, `Environment=Production`, RDS `DeletionProtection`)
  5. Production accounts (aborted immediately)
  6. Resources within 7-day grace period
  7. Resources with expired grace period
  8. Resources becoming active again (grace reset)
  9. Failed notifications (no grace start / no cleanup)
  10. Failed & incomplete snapshots (pending stays pending; failed blocks delete)
  11. Transient API failures (bounded retry + backoff)
  12. Repeated executions (idempotent)
  13. Missing or invalid configuration
  14. Dry-run execution (zero mutations)
- Build `scripts/run_local.py` to seed simulated non-prod resources and run a full Day 0 → Day 3 → Day 7 → Day 8 demo, saving sample logs, `output/run_report.json`, and `output/dashboard.html`.
- **Exit Check:** `pytest -v` passes 100% offline with zero warnings/network calls.

### Phase 6 — AWS Deployment Artifacts & Final Documentation *(~30 min)*
- Create `deployment/`:
  - `eventbridge_rule.json` (daily schedule targeting Lambda)
  - `iam_policy_readonly.json` (least-privilege dry-run policy)
  - `iam_policy_apply.json` (least-privilege remediation policy)
  - `env_vars.example`
  - `DEPLOYMENT.md` (future AWS deployment guide, SNS vs SES notes, reserved concurrency = 1 recommendation, S3 versioning caveat)
- Write `README.md` (Windows PowerShell setup, test commands, local demo command, config guide, `LastModified` proxy & illustrative pricing disclaimers).
- Write `docs/Final_Report.md` summarizing implemented functionality, simulated vs. live-AWS boundaries, test results, and sample ROI output.
- **Exit Check:** All 12 expected deliverables accounted for and verified.

---

## 3. Time Summary

| Phase | Deliverable Focus | Estimate |
| :--- | :--- | :---: |
| Phase 1 | Setup, config validation & core utilities | 45 min |
| Phase 2 | EBS, RDS & S3 pluggable paginated scanners | 60 min |
| Phase 3 | Account guard, DynamoDB state, SNS, backup & cleanup | 75 min |
| Phase 4 | Orchestrator, CloudWatch, ROI & HTML dashboard + Lambda handler | 60 min |
| Phase 5 | Full 14-scenario pytest suite & local multi-day demo script | 60 min |
| Phase 6 | Deployment configs, README & final report | 30 min |
| **Total** | **Complete MVP + Tests + Docs** | **5 hr 30 min** *(~4.5–5.5 hr range)* |

---

## 4. Open Questions / Approval Checklist

Before starting Phase 1, please confirm (or let me know if you want changes to):

1. **Defaults in `config.json`:**
   - `allowed_accounts`: `["123456789012"]` (Moto's default mock account ID)
   - `regions`: `["us-east-1"]`
   - `dry_run`: `true`
   - `grace_period_days`: `7`
   - `rds`: `observation_period_days: 7`, `max_avg_cpu_percent: 5.0`, `max_connections: 0`
   - `s3`: `stale_days: 90`, `archive_prefix: "hygiene-archive/"`, `archive_storage_class: "GLACIER"`
   - `roi`: `estimated_dev_hours: 5.5`, `hourly_rate_usd: 35.0` (configurable illustrative rate)
2. **S3 archival mode:** Same-bucket `hygiene-archive/` prefix by default (optional `archive_bucket` override), with copy → `head_object` verification → delete source.
3. **Dry-run persistence:** Strictly read-only (no DynamoDB state writes, no SNS, no snapshots, no deletions).
4. **Test isolation:** Include a network-blocking pytest fixture in `conftest.py` so accidental outbound connections fail immediately.
