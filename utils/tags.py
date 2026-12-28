"""Tag normalization, exclusion matching, and owner resolution helpers."""

from __future__ import annotations

from typing import Any


def normalize_tags(raw_tags: list[dict[str, Any]] | dict[str, str] | None) -> dict[str, str]:
    """Convert AWS Tag list (`[{Key, Value}]`) or dict into a plain dict."""
    if not raw_tags:
        return {}
    if isinstance(raw_tags, dict):
        return {str(k).strip(): str(v).strip() for k, v in raw_tags.items()}
    result: dict[str, str] = {}
    for entry in raw_tags:
        if isinstance(entry, dict) and "Key" in entry:
            key = str(entry["Key"]).strip()
            value = str(entry.get("Value", "")).strip()
            result[key] = value
    return result


def merge_tags(
    parent_tags: dict[str, str] | None,
    resource_tags: dict[str, str] | None,
) -> dict[str, str]:
    """Merge parent (e.g., bucket) and child (e.g., object) tags; child wins."""
    merged: dict[str, str] = {}
    if parent_tags:
        merged.update(parent_tags)
    if resource_tags:
        merged.update(resource_tags)
    return merged


def find_exclusion_reason(
    tags: dict[str, str],
    exclusion_tags: dict[str, list[str]],
) -> str | None:
    """Return a human-readable protection reason if any tag matches exclusions.

    Matching is case-insensitive on both key and value. A configured value of
    ``"*"`` matches any value (including empty string) when the tag key exists.
    """
    lowered_tags = {k.lower(): (k, v.lower(), v) for k, v in tags.items()}
    for rule_key, rule_values in exclusion_tags.items():
        lk = rule_key.lower()
        if lk not in lowered_tags:
            continue
        orig_key, lower_val, orig_val = lowered_tags[lk]
        allowed_vals = [v.lower() for v in rule_values]
        if "*" in allowed_vals or lower_val in allowed_vals:
            return f"excluded_by_tag:{orig_key}={orig_val}"
    return None


def resolve_owner(
    tags: dict[str, str],
    owner_tags: list[str],
    owner_mappings: dict[str, str],
    resource_id: str = "",
) -> str | None:
    """Resolve an owner identifier/email from resource tags or explicit mappings.

    Returns ``None`` if no valid owner can be verified (fail-safe gating).
    """
    lowered_tags = {k.lower(): v for k, v in tags.items() if v}
    lowered_mappings = {k.lower(): v for k, v in owner_mappings.items() if v}

    # 1. Check direct owner tag keys in priority order
    for key in owner_tags:
        raw_val = lowered_tags.get(key.lower())
        if not raw_val:
            continue
        if "@" in raw_val:
            return raw_val
        mapped = lowered_mappings.get(raw_val.lower())
        if mapped:
            return mapped

    # 2. Fallback: explicit resource_id mapping
    if resource_id:
        direct = lowered_mappings.get(resource_id.lower())
        if direct:
            return direct

    return None
