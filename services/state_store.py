"""DynamoDB persistence adapter for resource tracking and grace-period state."""

from __future__ import annotations

from typing import Any

from botocore.exceptions import ClientError

from utils.clients import ClientFactory
from utils.retry import call_with_retry


class DryRunWriteBlockedError(RuntimeError):
    """Raised if any code attempts to write DynamoDB state during dry-run mode."""


def _serialize_item(record: dict[str, Any]) -> dict[str, dict[str, str]]:
    """Serialize a flat Python dict into DynamoDB low-level AttributeValue format."""
    item: dict[str, dict[str, str]] = {}
    for key, val in record.items():
        if val is None:
            continue
        if isinstance(val, bool):
            item[key] = {"BOOL": val}  # type: ignore[dict-item]
        elif isinstance(val, (int, float)):
            item[key] = {"N": str(val)}
        else:
            item[key] = {"S": str(val)}
    return item


def _deserialize_item(item: dict[str, Any]) -> dict[str, Any]:
    """Deserialize a DynamoDB AttributeValue item into plain Python values."""
    out: dict[str, Any] = {}
    for key, attr in item.items():
        if "S" in attr:
            out[key] = attr["S"]
        elif "N" in attr:
            raw = attr["N"]
            out[key] = int(raw) if raw.isdigit() or (raw.startswith("-") and raw[1:].isdigit()) else float(raw)
        elif "BOOL" in attr:
            out[key] = bool(attr["BOOL"])
        elif "NULL" in attr:
            out[key] = None
    return out


class StateStore:
    """Persists resource hygiene lifecycle records in Amazon DynamoDB.

    Uses optimistic locking via ``version`` attribute where supported to reduce
    duplicate state transitions under overlapping executions.
    """

    def __init__(
        self,
        *,
        config: dict[str, Any],
        client_factory: ClientFactory,
        region: str | None = None,
    ) -> None:
        self.config = config
        self.client_factory = client_factory
        self.table_name = str(config["dynamodb_table_name"])
        self.region = region or config["regions"][0]

    def _ddb(self) -> Any:
        return self.client_factory.get("dynamodb", self.region)

    def _retry_kwargs(self) -> dict[str, Any]:
        policy = self.config["retry_policy"]
        return {
            "max_attempts": policy["max_attempts"],
            "base_delay_seconds": policy["base_delay_seconds"],
            "max_delay_seconds": policy["max_delay_seconds"],
            "jitter_ratio": policy["jitter_ratio"],
        }

    def ensure_table_exists(self) -> None:
        """Create the tracking table in local mock environments if missing."""
        ddb = self._ddb()
        try:
            ddb.describe_table(TableName=self.table_name)
            return
        except ClientError as exc:
            code = exc.response.get("Error", {}).get("Code", "")
            if code != "ResourceNotFoundException":
                raise

        ddb.create_table(
            TableName=self.table_name,
            KeySchema=[{"AttributeName": "resource_key", "KeyType": "HASH"}],
            AttributeDefinitions=[{"AttributeName": "resource_key", "AttributeType": "S"}],
            BillingMode="PAY_PER_REQUEST",
        )

    def get_record(self, resource_key: str) -> dict[str, Any] | None:
        """Fetch a single resource tracking record, or ``None`` if absent."""
        ddb = self._ddb()
        try:
            resp = call_with_retry(
                lambda: ddb.get_item(
                    TableName=self.table_name,
                    Key={"resource_key": {"S": resource_key}},
                ),
                **self._retry_kwargs(),
            )
        except ClientError as exc:
            code = exc.response.get("Error", {}).get("Code", "")
            if code == "ResourceNotFoundException":
                return None
            raise

        item = resp.get("Item")
        return _deserialize_item(item) if item else None

    def list_records(self, *, account_id: str | None = None, region: str | None = None) -> list[dict[str, Any]]:
        """Paginate through all tracked records, optionally filtered in-memory."""
        ddb = self._ddb()
        try:
            paginator = ddb.get_paginator("scan")

            def _scan_all() -> list[dict[str, Any]]:
                items: list[dict[str, Any]] = []
                for page in paginator.paginate(TableName=self.table_name):
                    items.extend(_deserialize_item(raw) for raw in page.get("Items", []))
                return items

            records = call_with_retry(_scan_all, **self._retry_kwargs())
        except ClientError as exc:
            code = exc.response.get("Error", {}).get("Code", "")
            if code == "ResourceNotFoundException":
                return []
            raise

        if account_id is not None:
            records = [r for r in records if r.get("account_id") == account_id]
        if region is not None:
            records = [r for r in records if r.get("region") == region]
        return records

    def save_record(
        self,
        record: dict[str, Any],
        *,
        expected_version: int | None = None,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        """Persist a resource tracking record with optional optimistic locking."""
        if dry_run:
            raise DryRunWriteBlockedError(
                "Refusing to write DynamoDB state while dry_run=True."
            )

        updated = dict(record)
        next_version = (expected_version or 0) + 1
        updated["version"] = next_version
        ddb = self._ddb()
        serialized = _serialize_item(updated)

        kwargs: dict[str, Any] = {
            "TableName": self.table_name,
            "Item": serialized,
        }
        if expected_version is None:
            kwargs["ConditionExpression"] = "attribute_not_exists(resource_key)"
        else:
            kwargs["ConditionExpression"] = "#v = :expected_v"
            kwargs["ExpressionAttributeNames"] = {"#v": "version"}
            kwargs["ExpressionAttributeValues"] = {":expected_v": {"N": str(expected_version)}}

        call_with_retry(lambda: ddb.put_item(**kwargs), **self._retry_kwargs())
        return updated
