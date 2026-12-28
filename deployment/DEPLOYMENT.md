# Future AWS Deployment Guide (Reference Only — Not Executed)

> **Warning:** This project was developed and verified **100% locally**. Nothing has been deployed to AWS. Do not deploy without explicit account-owner approval, security review, and live integration testing in a dedicated sandbox account.

## 1. Pre-Deployment Checklist

1. Replace placeholder account ID (`123456789012`) and bucket names in:
   - `config.json` (`allowed_accounts`, `regions`, `notifications.sns_topic_arn`, `s3.archive_bucket`)
   - `deployment/iam_policy_readonly.json`
   - `deployment/iam_policy_apply.json`
   - `deployment/eventbridge_rule.json`
2. Keep `dry_run: true` and `DRY_RUN=true` for at least **2–4 weeks** during initial rollout.
3. Attach **only** `iam_policy_readonly.json` during the dry-run observation window.
4. Configure **Reserved Concurrency = 1** on the Lambda function to prevent overlapping scheduled executions from racing.
5. Configure AWS **Service Control Policies (SCPs)** / IAM Deny guardrails on production accounts as defense-in-depth alongside `allowed_accounts`.

## 2. AWS Prerequisites to Provision Manually

1. **DynamoDB Table:** `cloud-hygiene-resource-state`
   - Partition key: `resource_key` (`String`)
   - Billing mode: `PAY_PER_REQUEST`
   - Enable Point-in-Time Recovery (PITR).
2. **Amazon SNS Topic:** `cloud-hygiene-notifications`
   - **Important SNS Limitation:** SNS can only email confirmed subscribers on a topic. For dynamic per-owner emails derived from tags, deploy **Amazon SES** (or an SNS → Lambda → SES fan-out) and note that publish success does **not** guarantee email delivery or reading.
3. **S3 Archive Bucket:** Create a dedicated private, encrypted archive bucket with Object Lock / Lifecycle rules and keep its name in `s3.archive_bucket` so it is never scanned.
4. **S3 Versioned Buckets:** This MVP safely skips versioned buckets (`skip_versioned_buckets: true`). Use S3 Lifecycle policies or extend the code to manage explicit `VersionId` archiving before enabling on versioned buckets.

## 3. Lambda Packaging & Configuration

- Runtime: `Python 3.12`
- Handler: `lambda_function.lambda_handler`
- Recommended Timeout: `300s` (5 minutes) — snapshots are asynchronous so no polling loops wait inside Lambda.
- Recommended Memory: `256 MB` – `512 MB`
- Environment variables: see `deployment/env_vars.example` (`OUTPUT_DIR=/tmp/cloud-hygiene-output` because Lambda's root filesystem is read-only).
- Note: For production report persistence, extend `report_generator.py` to upload `run_report.json` and `dashboard.html` to a private S3 reports bucket.

## 4. EventBridge Scheduling

Apply `deployment/eventbridge_rule.json` in `DISABLED` state first, test manually with a dry-run invocation, verify CloudWatch Logs & metrics (`CloudHygieneBot` namespace), and only then enable the daily cron rule (`cron(0 2 * * ? *)`).

## 5. Moving from Dry-Run to Active Remediation

1. Review dry-run `dashboard.html` and audit logs with resource owners.
2. Validate tagging coverage (`DoNotDelete`, `Environment=Production`, `Owner`/`Team`).
3. Switch execution role to `iam_policy_apply.json` (further scoped to specific non-prod buckets/tags).
4. Set `DRY_RUN=false` in a single sandbox account first.
5. Configure CloudWatch Alarms on `RunAborted`, `SnapshotsFailed`, `NotificationsFailed`, and `CleanupFailed`.
6. Define a snapshot retention policy so hygiene backups do not accumulate storage charges indefinitely.

## 6. Live AWS Integration Gaps Requiring Testing

- Real EBS/RDS snapshot creation latency and KMS key encryption behavior.
- Real CloudWatch RDS metric granularity and delayed datapoints.
- Large S3 bucket pagination speed and memory (recommend S3 Storage Lens / Inventory + Batch Operations at millions-of-objects scale).
- Exactly-once semantics across retries/timeouts (DynamoDB optimistic locking reduces races; Lambda `ReservedConcurrency=1` and deterministic IDs reduce duplicates, but distributed calls cannot guarantee absolute exactly-once delivery without Step Functions / transactional outbox patterns).
- Actual realized cost savings verified via AWS Cost Explorer / Cost and Usage Report (CUR).
