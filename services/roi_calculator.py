"""Cost savings, backup/archival cost, and ROI calculator.

All pricing assumptions are configurable in ``config.json`` and explicitly
labelled as illustrative estimates — never verified AWS prices or realized
savings.
"""

from __future__ import annotations

from typing import Any


def calculate_roi_summary(
    *,
    resources: list[dict[str, Any]],
    config: dict[str, Any],
) -> dict[str, Any]:
    """Compute per-resource and aggregate monthly savings, costs, and ROI.

    Only eligible resources (i.e., not protected, active, unsupported, or
    indeterminate) contribute to estimated savings. ``actual_realized_monthly_savings_usd``
    is always reported as ``0.0`` because this tool performs local estimates and
    cannot verify realized AWS billing reductions.
    """
    per_resource: list[dict[str, Any]] = []
    gross_total = 0.0
    backup_total = 0.0

    for item in resources:
        eligible = bool(item.get("savings_eligible", False))
        gross = float(item.get("estimated_monthly_savings_usd", 0.0)) if eligible else 0.0
        backup = float(item.get("estimated_backup_monthly_cost_usd", 0.0)) if eligible else 0.0
        net = gross - backup

        if eligible:
            gross_total += gross
            backup_total += backup
            per_resource.append(
                {
                    "resource_type": item.get("resource_type", ""),
                    "resource_id": item.get("resource_id", ""),
                    "region": item.get("region", ""),
                    "state": item.get("new_state", item.get("state", "")),
                    "estimated_gross_monthly_savings_usd": round(gross, 4),
                    "estimated_backup_archival_cost_usd": round(backup, 4),
                    "estimated_net_monthly_savings_usd": round(net, 4),
                }
            )

    net_total = gross_total - backup_total
    roi_cfg = config["roi"]
    dev_hours = float(roi_cfg["estimated_dev_hours"])
    hourly_rate = float(roi_cfg["hourly_rate_usd"])
    dev_cost = dev_hours * hourly_rate

    payback_months: float | None = None
    if net_total > 0:
        payback_months = round(dev_cost / net_total, 2)

    annual_roi_pct: float | None = None
    if dev_cost > 0:
        annual_roi_pct = round((((net_total * 12.0) - dev_cost) / dev_cost) * 100.0, 2)

    return {
        "pricing_disclaimer": config["pricing"]["disclaimer"],
        "actual_realized_note": (
            "Actual realized savings are $0.00 in local simulation and can only be "
            "confirmed via live AWS Cost Explorer / Cost and Usage Report (CUR) after deployment."
        ),
        "estimated_gross_monthly_savings_usd": round(gross_total, 4),
        "estimated_backup_and_archival_cost_usd": round(backup_total, 4),
        "estimated_net_monthly_savings_usd": round(net_total, 4),
        "actual_realized_monthly_savings_usd": 0.0,
        "estimated_dev_hours": round(dev_hours, 2),
        "hourly_rate_usd": round(hourly_rate, 2),
        "estimated_development_cost_usd": round(dev_cost, 2),
        "payback_period_months": payback_months,
        "payback_period_display": f"{payback_months:.2f} months" if payback_months is not None else "N/A",
        "annual_roi_percent": annual_roi_pct,
        "annual_roi_display": f"{annual_roi_pct:.2f}%" if annual_roi_pct is not None else "N/A",
        "per_resource": per_resource,
    }
