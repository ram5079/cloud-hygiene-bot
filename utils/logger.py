"""Structured JSON audit logger with in-memory record collection."""

from __future__ import annotations

import json
import sys
from typing import Any

from utils.clock import Clock, SystemClock, to_iso_utc


class AuditLogger:
    """Emits structured JSON audit log events and retains them for reporting."""

    def __init__(
        self,
        *,
        run_id: str,
        clock: Clock | None = None,
        emit_stdout: bool = True,
    ) -> None:
        self.run_id = run_id
        self.clock = clock or SystemClock()
        self.emit_stdout = emit_stdout
        self.entries: list[dict[str, Any]] = []

    def log(
        self,
        *,
        level: str = "INFO",
        account_id: str = "UNKNOWN",
        region: str = "global",
        dry_run: bool = True,
        resource_type: str = "system",
        resource_id: str = "",
        action: str,
        previous_state: str = "NONE",
        new_state: str = "NONE",
        reason: str = "",
        estimated_monthly_savings_usd: float | None = None,
        details: dict[str, Any] | None = None,
        error: str | None = None,
    ) -> dict[str, Any]:
        """Record and optionally print a structured JSON audit entry."""
        entry: dict[str, Any] = {
            "timestamp": to_iso_utc(self.clock.now()),
            "level": level,
            "run_id": self.run_id,
            "account_id": account_id,
            "region": region,
            "dry_run": dry_run,
            "resource_type": resource_type,
            "resource_id": resource_id,
            "action": action,
            "previous_state": previous_state,
            "new_state": new_state,
            "reason": reason,
            "estimated_monthly_savings_usd": (
                round(estimated_monthly_savings_usd, 4)
                if estimated_monthly_savings_usd is not None
                else None
            ),
            "details": details or {},
            "error": error,
        }
        self.entries.append(entry)
        if self.emit_stdout:
            sys.stdout.write(json.dumps(entry, default=str) + "\n")
            sys.stdout.flush()
        return entry
