"""Tests for ROI math, CloudWatch publishing, and offline HTML dashboard."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import boto3

from services.observability import CloudWatchPublisher, RunMetrics
from services.report_generator import generate_reports
from services.roi_calculator import calculate_roi_summary
from utils.clients import ClientFactory


def test_roi_calculation_gross_backup_net_payback_and_realized(base_config: dict[str, Any]) -> None:
    base_config["roi"] = {"estimated_dev_hours": 5.0, "hourly_rate_usd": 40.0}  # $200 dev cost
    resources = [
        {
            "resource_type": "ebs",
            "resource_id": "vol-1",
            "region": "us-east-1",
            "new_state": "NOTIFIED",
            "savings_eligible": True,
            "estimated_monthly_savings_usd": 80.0,
            "estimated_backup_monthly_cost_usd": 30.0,
        },
        {
            "resource_type": "ebs",
            "resource_id": "vol-protected",
            "region": "us-east-1",
            "new_state": "PROTECTED",
            "savings_eligible": False,
            "estimated_monthly_savings_usd": 500.0,
            "estimated_backup_monthly_cost_usd": 100.0,
        },
    ]
    roi = calculate_roi_summary(resources=resources, config=base_config)
    assert roi["estimated_gross_monthly_savings_usd"] == 80.0
    assert roi["estimated_backup_and_archival_cost_usd"] == 30.0
    assert roi["estimated_net_monthly_savings_usd"] == 50.0
    assert roi["actual_realized_monthly_savings_usd"] == 0.0
    assert roi["estimated_development_cost_usd"] == 200.0
    assert roi["payback_period_months"] == 4.0
    assert roi["annual_roi_percent"] == 200.0  # ((50*12)-200)/200*100
    assert "illustrative" in roi["pricing_disclaimer"].lower()


def test_roi_handles_zero_net_savings(base_config: dict[str, Any]) -> None:
    roi = calculate_roi_summary(resources=[], config=base_config)
    assert roi["payback_period_months"] is None
    assert roi["payback_period_display"] == "N/A"


def test_cloudwatch_publisher_and_html_dashboard(
    base_config: dict[str, Any], tmp_path: Path, moto_env: None
) -> None:
    metrics = RunMetrics(discovered_total=2, notifications_succeeded=1, resources_protected=1)
    metrics.record_discovery("ebs")
    pub = CloudWatchPublisher(config=base_config, client_factory=ClientFactory())
    count = pub.publish(metrics=metrics, account_id="123456789012", region="us-east-1", dry_run=True)
    assert count > 0

    cw = boto3.client("cloudwatch", region_name="us-east-1")
    listed = cw.list_metrics(Namespace=base_config["cloudwatch_namespace"])["Metrics"]
    assert any(m["MetricName"] == "ResourcesDiscovered" for m in listed)

    roi = calculate_roi_summary(resources=[], config=base_config)
    files = generate_reports(
        report={
            "run_id": "run-test",
            "status": "SUCCESS",
            "timestamp": "2026-06-01T09:00:00Z",
            "dry_run": True,
            "account_id": "123456789012",
            "metrics": metrics.to_dict(),
            "roi": roi,
            "resources": [],
        },
        audit_entries=[
            {"timestamp": "2026-06-01T09:00:00Z", "level": "INFO", "resource_type": "system", "resource_id": "", "action": "RUN_COMPLETED", "reason": "ok"}
        ],
        output_dir=tmp_path,
    )
    html_text = Path(files["dashboard_html"]).read_text(encoding="utf-8")
    assert "Cloud Hygiene" in html_text
    assert "LastModified" in html_text
    assert "SNS publish success" in html_text
    assert "<script src=" not in html_text
    assert json.loads(Path(files["run_report_json"]).read_text(encoding="utf-8"))["status"] == "SUCCESS"
