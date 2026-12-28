"""Config-driven registry of pluggable resource scanners."""

from __future__ import annotations

from typing import Any, Type

from scanners.base import BaseScanner
from scanners.ebs_scanner import EBSScanner
from scanners.rds_scanner import RDSScanner
from scanners.s3_scanner import S3Scanner
from utils.clients import ClientFactory
from utils.clock import Clock

SCANNER_REGISTRY: dict[str, Type[BaseScanner]] = {
    "ebs": EBSScanner,
    "rds": RDSScanner,
    "s3": S3Scanner,
}


def build_enabled_scanners(
    *,
    config: dict[str, Any],
    client_factory: ClientFactory,
    clock: Clock,
) -> list[BaseScanner]:
    """Instantiate scanners listed in ``config['enabled_scanners']``."""
    scanners: list[BaseScanner] = []
    for name in config["enabled_scanners"]:
        cls = SCANNER_REGISTRY.get(name)
        if cls is None:
            raise ValueError(f"Unregistered scanner: '{name}'")
        scanners.append(cls(config=config, client_factory=client_factory, clock=clock))
    return scanners
