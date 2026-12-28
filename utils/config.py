"""Configuration loader and strict validator.

Fails fast and safely whenever configuration is missing, malformed, or violates
safety invariants (e.g., empty allowed_accounts, non-positive thresholds, or
invalid dry-run flag).
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

SUPPORTED_SCANNERS = frozenset({"ebs", "rds", "s3"})
ALLOWED_S3_STORAGE_CLASSES = frozenset(
    {"GLACIER", "GLACIER_IR", "DEEP_ARCHIVE", "STANDARD_IA"}
)


class ConfigError(ValueError):
    """Raised when bot configuration is missing or invalid."""


def _require_non_empty_str_list(data: dict[str, Any], key: str) -> list[str]:
    val = data.get(key)
    if not isinstance(val, list) or not val or not all(isinstance(x, str) and x.strip() for x in val):
        raise ConfigError(f"'{key}' must be a non-empty list of non-empty strings.")
    return [x.strip() for x in val]


def _require_str_list(data: dict[str, Any], key: str) -> list[str]:
    val = data.get(key, [])
    if not isinstance(val, list) or not all(isinstance(x, str) and x.strip() for x in val):
        raise ConfigError(f"'{key}' must be a list of strings.")
    return [x.strip() for x in val]


def _require_number(
    data: dict[str, Any],
    key: str,
    *,
    minimum: float | None = None,
    maximum: float | None = None,
) -> float:
    val = data.get(key)
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        raise ConfigError(f"'{key}' must be a number.")
    num = float(val)
    if minimum is not None and num < minimum:
        raise ConfigError(f"'{key}' must be >= {minimum}.")
    if maximum is not None and num > maximum:
        raise ConfigError(f"'{key}' must be <= {maximum}.")
    return num


def _require_int(
    data: dict[str, Any],
    key: str,
    *,
    minimum: int | None = None,
) -> int:
    val = data.get(key)
    if isinstance(val, bool) or not isinstance(val, int):
        raise ConfigError(f"'{key}' must be an integer.")
    if minimum is not None and val < minimum:
        raise ConfigError(f"'{key}' must be >= {minimum}.")
    return val


def validate_config(raw: Any) -> dict[str, Any]:
    """Validate and normalize raw configuration dictionary."""
    if not isinstance(raw, dict):
        raise ConfigError("Configuration root must be a JSON object.")

    allowed_accounts = _require_non_empty_str_list(raw, "allowed_accounts")
    for acct in allowed_accounts:
        if not (len(acct) == 12 and acct.isdigit()):
            raise ConfigError(
                f"Invalid AWS account ID '{acct}' in 'allowed_accounts': expected 12 digits."
            )

    regions = _require_non_empty_str_list(raw, "regions")
    enabled_scanners = _require_non_empty_str_list(raw, "enabled_scanners")
    unknown = [s for s in enabled_scanners if s not in SUPPORTED_SCANNERS]
    if unknown:
        raise ConfigError(
            f"Unknown scanner(s) in 'enabled_scanners': {unknown}. Supported: {sorted(SUPPORTED_SCANNERS)}."
        )

    # dry_run defaults to True only if omitted? Require boolean if present; default True safely.
    dry_run = raw.get("dry_run", True)
    if not isinstance(dry_run, bool):
        raise ConfigError("'dry_run' must be a boolean.")

    grace_period_days = _require_int(raw, "grace_period_days", minimum=1)

    table_name = raw.get("dynamodb_table_name")
    if not isinstance(table_name, str) or not table_name.strip():
        raise ConfigError("'dynamodb_table_name' must be a non-empty string.")

    cw_namespace = raw.get("cloudwatch_namespace")
    if not isinstance(cw_namespace, str) or not cw_namespace.strip():
        raise ConfigError("'cloudwatch_namespace' must be a non-empty string.")

    output_dir = raw.get("output_dir", "output")
    if not isinstance(output_dir, str) or not output_dir.strip():
        raise ConfigError("'output_dir' must be a non-empty string.")

    exclusion_tags = raw.get("exclusion_tags")
    if not isinstance(exclusion_tags, dict):
        raise ConfigError("'exclusion_tags' must be an object mapping tag keys to value lists.")
    for tag_key, values in exclusion_tags.items():
        if not isinstance(tag_key, str) or not tag_key.strip():
            raise ConfigError("All keys in 'exclusion_tags' must be non-empty strings.")
        if not isinstance(values, list) or not all(isinstance(v, str) for v in values):
            raise ConfigError(f"Exclusion tag '{tag_key}' must map to a list of strings.")

    _require_non_empty_str_list(raw, "owner_tags")

    owner_mappings = raw.get("owner_mappings", {})
    if not isinstance(owner_mappings, dict) or not all(
        isinstance(k, str) and isinstance(v, str) for k, v in owner_mappings.items()
    ):
        raise ConfigError("'owner_mappings' must be an object mapping strings to email strings.")

    notifications = raw.get("notifications")
    if not isinstance(notifications, dict):
        raise ConfigError("'notifications' must be an object.")
    topic_arn = notifications.get("sns_topic_arn")
    if not isinstance(topic_arn, str) or not topic_arn.strip():
        raise ConfigError("'notifications.sns_topic_arn' must be a non-empty string.")

    ebs = raw.get("ebs")
    if not isinstance(ebs, dict):
        raise ConfigError("'ebs' must be an object.")
    _require_int(ebs, "min_volume_age_days", minimum=0)

    rds = raw.get("rds")
    if not isinstance(rds, dict):
        raise ConfigError("'rds' must be an object.")
    _require_int(rds, "observation_period_days", minimum=1)
    _require_int(rds, "metric_period_seconds", minimum=60)
    _require_number(rds, "min_datapoint_coverage_ratio", minimum=0.1, maximum=1.0)
    _require_number(rds, "max_avg_cpu_percent", minimum=0.0, maximum=100.0)
    _require_number(rds, "max_connections", minimum=0.0)
    if not isinstance(rds.get("skip_if_deletion_protection", True), bool):
        raise ConfigError("'rds.skip_if_deletion_protection' must be a boolean.")

    s3 = raw.get("s3")
    if not isinstance(s3, dict):
        raise ConfigError("'s3' must be an object.")
    _require_int(s3, "stale_days", minimum=1)
    _require_str_list(s3, "included_buckets")
    _require_str_list(s3, "excluded_buckets")
    archive_bucket = s3.get("archive_bucket")
    if archive_bucket is not None and (not isinstance(archive_bucket, str) or not archive_bucket.strip()):
        raise ConfigError("'s3.archive_bucket' must be null or a non-empty string.")
    archive_prefix = s3.get("archive_prefix")
    if not isinstance(archive_prefix, str) or not archive_prefix.strip():
        raise ConfigError("'s3.archive_prefix' must be a non-empty string.")
    storage_class = s3.get("archive_storage_class")
    if storage_class not in ALLOWED_S3_STORAGE_CLASSES:
        raise ConfigError(
            f"'s3.archive_storage_class' must be one of {sorted(ALLOWED_S3_STORAGE_CLASSES)}."
        )
    if not isinstance(s3.get("skip_versioned_buckets", True), bool):
        raise ConfigError("'s3.skip_versioned_buckets' must be a boolean.")

    retry = raw.get("retry_policy")
    if not isinstance(retry, dict):
        raise ConfigError("'retry_policy' must be an object.")
    _require_int(retry, "max_attempts", minimum=1)
    _require_number(retry, "base_delay_seconds", minimum=0.0)
    _require_number(retry, "max_delay_seconds", minimum=0.0)
    _require_number(retry, "jitter_ratio", minimum=0.0, maximum=1.0)

    pricing = raw.get("pricing")
    if not isinstance(pricing, dict):
        raise ConfigError("'pricing' must be an object.")
    for price_key in (
        "ebs_gp3_gb_month_usd",
        "ebs_snapshot_gb_month_usd",
        "rds_storage_gb_month_usd",
        "rds_snapshot_gb_month_usd",
        "s3_standard_gb_month_usd",
    ):
        _require_number(pricing, price_key, minimum=0.0)
    for map_key in ("rds_instance_hourly_usd", "s3_archive_gb_month_usd"):
        price_map = pricing.get(map_key)
        if not isinstance(price_map, dict) or "default" not in price_map:
            raise ConfigError(f"'pricing.{map_key}' must be an object containing a 'default' rate.")
        for k, v in price_map.items():
            if isinstance(v, bool) or not isinstance(v, (int, float)) or v < 0:
                raise ConfigError(f"'pricing.{map_key}.{k}' must be a non-negative number.")

    roi = raw.get("roi")
    if not isinstance(roi, dict):
        raise ConfigError("'roi' must be an object.")
    _require_number(roi, "estimated_dev_hours", minimum=0.0)
    _require_number(roi, "hourly_rate_usd", minimum=0.0)

    # Return a clean shallow copy with normalized core fields
    config = dict(raw)
    config["allowed_accounts"] = allowed_accounts
    config["regions"] = regions
    config["enabled_scanners"] = enabled_scanners
    config["dry_run"] = dry_run
    config["grace_period_days"] = grace_period_days
    config["output_dir"] = output_dir.strip()
    return config


def load_config(config_path: str | Path | None = None) -> dict[str, Any]:
    """Load, validate, and apply safe environment variable overrides to config.

    Environment variable overrides:
    - ``CONFIG_PATH``: path to config JSON if ``config_path`` is not passed.
    - ``DRY_RUN``: optional explicit ``true``/``false`` override.
    - ``OUTPUT_DIR``: optional output directory override.
    """
    resolved = Path(config_path or os.environ.get("CONFIG_PATH", "config.json"))
    if not resolved.exists():
        raise ConfigError(f"Configuration file not found: {resolved}")

    try:
        raw = json.loads(resolved.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise ConfigError(f"Malformed JSON in {resolved}: {exc}") from exc
    except OSError as exc:
        raise ConfigError(f"Could not read configuration file {resolved}: {exc}") from exc

    config = validate_config(raw)

    env_dry_run = os.environ.get("DRY_RUN")
    if env_dry_run is not None:
        normalized = env_dry_run.strip().lower()
        if normalized in {"true", "1", "yes"}:
            config["dry_run"] = True
        elif normalized in {"false", "0", "no"}:
            config["dry_run"] = False
        else:
            raise ConfigError(f"Invalid DRY_RUN environment variable value: '{env_dry_run}'.")

    env_output = os.environ.get("OUTPUT_DIR")
    if env_output and env_output.strip():
        config["output_dir"] = env_output.strip()

    return config
