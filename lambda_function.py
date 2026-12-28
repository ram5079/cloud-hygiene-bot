"""AWS Lambda-compatible entry point for Cloud Hygiene and Cost-Optimization Bot."""

from __future__ import annotations

import json
from typing import Any

from services.orchestrator import CloudHygieneOrchestrator
from utils.clients import ClientFactory
from utils.clock import Clock, SystemClock
from utils.config import ConfigError, load_config


def lambda_handler(
    event: dict[str, Any] | None = None,
    context: Any = None,
    *,
    config: dict[str, Any] | None = None,
    client_factory: ClientFactory | None = None,
    clock: Clock | None = None,
    emit_stdout: bool = True,
    write_reports: bool = True,
) -> dict[str, Any]:
    """Execute one scheduled cloud hygiene cycle.

    Extra keyword arguments allow deterministic local testing with Moto,
    Boto3 Stubber, and ``FakeClock`` without changing production invocation
    semantics (``lambda_handler(event, context)``).
    """
    try:
        resolved_config = config if config is not None else load_config()
    except ConfigError as exc:
        error_payload = {
            "status": "ABORTED",
            "reason": "invalid_or_missing_configuration",
            "error": str(exc),
        }
        if emit_stdout:
            print(json.dumps(error_payload))
        return {
            "statusCode": 500,
            "body": error_payload,
        }

    orchestrator = CloudHygieneOrchestrator(
        config=resolved_config,
        client_factory=client_factory,
        clock=clock or SystemClock(),
        emit_stdout=emit_stdout,
        write_reports=write_reports,
    )
    summary = orchestrator.run(event=event or {})
    status_code = 200 if summary.get("status") == "SUCCESS" else 403
    return {
        "statusCode": status_code,
        "body": summary,
    }
