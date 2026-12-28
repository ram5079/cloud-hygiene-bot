"""JSON audit report, JSONL log exporter, and self-contained HTML dashboard."""

from __future__ import annotations

import html
import json
from pathlib import Path
from typing import Any


def _badge_color(status: str) -> str:
    upper = status.upper()
    if upper in {"CLEANED_UP", "COMPLETED", "SNAPSHOT_COMPLETED", "NOTIFIED"}:
        return "#0f766e"
    if upper in {"SNAPSHOT_PENDING", "IN_GRACE_PERIOD", "PLAN_NOTIFY", "PLAN_WAIT_GRACE", "PLAN_SNAPSHOT", "PLAN_ARCHIVE", "PLAN_DELETE_AFTER_SNAPSHOT"}:
        return "#1d4ed8"
    if upper in {"PROTECTED", "RESET", "ACTIVE", "PLAN_RESET", "UNSUPPORTED"}:
        return "#6d28d9"
    if upper in {"INDETERMINATE", "SKIPPED"}:
        return "#b45309"
    if "FAIL" in upper or "ABORT" in upper or "ERROR" in upper:
        return "#b91c1c"
    return "#334155"


def generate_reports(
    *,
    report: dict[str, Any],
    audit_entries: list[dict[str, Any]],
    output_dir: str | Path,
) -> dict[str, str]:
    """Write ``run_report.json``, ``audit_logs.jsonl``, and ``dashboard.html``."""
    out = Path(output_dir)
    out.mkdir(parents=True, exist_ok=True)

    json_path = out / "run_report.json"
    jsonl_path = out / "audit_logs.jsonl"
    html_path = out / "dashboard.html"

    json_path.write_text(json.dumps(report, indent=2, default=str), encoding="utf-8")

    with jsonl_path.open("w", encoding="utf-8") as fh:
        for entry in audit_entries:
            fh.write(json.dumps(entry, default=str) + "\n")

    html_content = _render_html_dashboard(report, audit_entries)
    html_path.write_text(html_content, encoding="utf-8")

    return {
        "run_report_json": str(json_path),
        "audit_logs_jsonl": str(jsonl_path),
        "dashboard_html": str(html_path),
    }


def _render_html_dashboard(report: dict[str, Any], audit_entries: list[dict[str, Any]]) -> str:
    metrics = report.get("metrics", {})
    roi = report.get("roi", {})
    resources = report.get("resources", [])
    status = html.escape(str(report.get("status", "UNKNOWN")))
    mode_label = "DRY-RUN (Read-Only)" if report.get("dry_run", True) else "APPLY (Mock Environment)"
    run_id = html.escape(str(report.get("run_id", "")))
    timestamp = html.escape(str(report.get("timestamp", "")))
    account_id = html.escape(str(report.get("account_id", "UNKNOWN")))

    resource_rows = []
    for res in resources:
        action = str(res.get("action", ""))
        new_state = str(res.get("new_state", ""))
        color = _badge_color(new_state or action)
        gross = float(res.get("estimated_monthly_savings_usd", 0.0)) if res.get("savings_eligible") else 0.0
        backup = float(res.get("estimated_backup_monthly_cost_usd", 0.0)) if res.get("savings_eligible") else 0.0
        net = gross - backup
        resource_rows.append(
            "<tr>"
            f"<td>{html.escape(str(res.get('resource_type', '')).upper())}</td>"
            f"<td><code>{html.escape(str(res.get('resource_id', '')))}</code></td>"
            f"<td>{html.escape(str(res.get('region', '')))}</td>"
            f"<td><span class='badge' style='background:{color}'>{html.escape(new_state or action)}</span></td>"
            f"<td>{html.escape(action)}</td>"
            f"<td>{html.escape(str(res.get('reason', '')))}</td>"
            f"<td>{html.escape(str(res.get('owner_email') or '-'))}</td>"
            f"<td class='num'>${gross:.2f}</td>"
            f"<td class='num'>${backup:.2f}</td>"
            f"<td class='num'><strong>${net:.2f}</strong></td>"
            "</tr>"
        )
    if not resource_rows:
        resource_rows.append("<tr><td colspan='10' class='empty'>No resources evaluated in this run.</td></tr>")

    log_rows = []
    for entry in audit_entries[-40:]:
        log_rows.append(
            "<tr>"
            f"<td><code>{html.escape(str(entry.get('timestamp', '')))}</code></td>"
            f"<td>{html.escape(str(entry.get('level', '')))}</td>"
            f"<td>{html.escape(str(entry.get('resource_type', '')))}</td>"
            f"<td><code>{html.escape(str(entry.get('resource_id', '')))}</code></td>"
            f"<td>{html.escape(str(entry.get('action', '')))}</td>"
            f"<td>{html.escape(str(entry.get('reason', '')))}</td>"
            "</tr>"
        )

    pricing_disclaimer = html.escape(str(roi.get("pricing_disclaimer", "")))
    realized_note = html.escape(str(roi.get("actual_realized_note", "")))
    gross_total = float(roi.get("estimated_gross_monthly_savings_usd", 0.0))
    backup_total = float(roi.get("estimated_backup_and_archival_cost_usd", 0.0))
    net_total = float(roi.get("estimated_net_monthly_savings_usd", 0.0))
    realized_total = float(roi.get("actual_realized_monthly_savings_usd", 0.0))
    dev_cost = float(roi.get("estimated_development_cost_usd", 0.0))
    dev_hours = float(roi.get("estimated_dev_hours", 0.0))
    hourly_rate = float(roi.get("hourly_rate_usd", 0.0))
    payback = html.escape(str(roi.get("payback_period_display", "N/A")))
    annual_roi = html.escape(str(roi.get("annual_roi_display", "N/A")))

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>Cloud Hygiene Bot — Dashboard</title>
  <style>
    :root {{
      --bg: #f8fafc; --card: #ffffff; --text: #0f172a; --muted: #475569;
      --border: #e2e8f0; --accent: #1d4ed8; --warn-bg: #fffbeb; --warn-border: #f59e0b;
    }}
    * {{ box-sizing: border-box; }}
    body {{ margin: 0; font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif; background: var(--bg); color: var(--text); line-height: 1.45; }}
    .wrap {{ max-width: 1200px; margin: 0 auto; padding: 24px; }}
    header {{ display: flex; flex-wrap: wrap; justify-content: space-between; align-items: center; gap: 12px; margin-bottom: 20px; }}
    h1 {{ margin: 0; font-size: 1.6rem; }}
    h2 {{ margin: 0 0 12px; font-size: 1.1rem; }}
    .meta {{ color: var(--muted); font-size: 0.9rem; }}
    .pill {{ display: inline-block; padding: 4px 10px; border-radius: 999px; font-size: 0.8rem; font-weight: 600; color: #fff; background: {_badge_color(status)}; }}
    .notice {{ background: var(--warn-bg); border-left: 4px solid var(--warn-border); padding: 12px 16px; border-radius: 6px; margin-bottom: 18px; font-size: 0.9rem; }}
    .grid {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(170px, 1fr)); gap: 12px; margin-bottom: 20px; }}
    .card {{ background: var(--card); border: 1px solid var(--border); border-radius: 10px; padding: 14px 16px; }}
    .kpi-label {{ font-size: 0.78rem; color: var(--muted); text-transform: uppercase; letter-spacing: 0.04em; }}
    .kpi-val {{ font-size: 1.45rem; font-weight: 700; margin-top: 4px; }}
    .section {{ background: var(--card); border: 1px solid var(--border); border-radius: 10px; padding: 16px; margin-bottom: 18px; overflow-x: auto; }}
    table {{ width: 100%; border-collapse: collapse; font-size: 0.85rem; }}
    th, td {{ text-align: left; padding: 8px 10px; border-bottom: 1px solid var(--border); vertical-align: top; }}
    th {{ background: #f1f5f9; font-weight: 600; white-space: nowrap; }}
    td.num {{ text-align: right; font-variant-numeric: tabular-nums; white-space: nowrap; }}
    td.empty {{ text-align: center; color: var(--muted); padding: 20px; }}
    code {{ background: #f1f5f9; padding: 1px 4px; border-radius: 4px; font-size: 0.82rem; }}
    .badge {{ display: inline-block; padding: 2px 8px; border-radius: 999px; color: #fff; font-size: 0.75rem; font-weight: 600; white-space: nowrap; }}
    footer {{ color: var(--muted); font-size: 0.8rem; margin-top: 12px; }}
  </style>
</head>
<body>
  <div class="wrap">
    <header>
      <div>
        <h1>Cloud Hygiene &amp; Cost-Optimization Bot</h1>
        <div class="meta">Run ID: <code>{run_id}</code> &bull; Account: <code>{account_id}</code> &bull; Mode: <strong>{html.escape(mode_label)}</strong> &bull; {timestamp}</div>
      </div>
      <span class="pill">{status}</span>
    </header>

    <div class="notice">
      <strong>Disclaimers:</strong> {pricing_disclaimer} {realized_note}
      <br>S3 staleness uses <code>LastModified</code> as a <strong>proxy</strong> (not last-access time).
      SNS publish success confirms topic acceptance only — it does not guarantee owners received or read emails.
    </div>

    <div class="grid">
      <div class="card"><div class="kpi-label">Idle Discovered</div><div class="kpi-val">{metrics.get("discovered_total", 0)}</div></div>
      <div class="card"><div class="kpi-label">Notified (OK / Fail)</div><div class="kpi-val">{metrics.get("notifications_succeeded", 0)} / {metrics.get("notifications_failed", 0)}</div></div>
      <div class="card"><div class="kpi-label">In Grace / Reset</div><div class="kpi-val">{metrics.get("in_grace_period", 0)} / {metrics.get("grace_periods_reset", 0)}</div></div>
      <div class="card"><div class="kpi-label">Snapshots (Pend/OK/Fail)</div><div class="kpi-val">{metrics.get("snapshots_pending", 0)} / {metrics.get("snapshots_completed", 0)} / {metrics.get("snapshots_failed", 0)}</div></div>
      <div class="card"><div class="kpi-label">Cleaned Up (OK / Fail)</div><div class="kpi-val">{metrics.get("cleanup_succeeded", 0)} / {metrics.get("cleanup_failed", 0)}</div></div>
      <div class="card"><div class="kpi-label">Protected / Skipped</div><div class="kpi-val">{metrics.get("resources_protected", 0)} / {metrics.get("resources_skipped", 0)}</div></div>
    </div>

    <div class="grid">
      <div class="card"><div class="kpi-label">Est. Gross Monthly Savings</div><div class="kpi-val">${gross_total:.2f}</div></div>
      <div class="card"><div class="kpi-label">Est. Backup / Archive Cost</div><div class="kpi-val">${backup_total:.2f}</div></div>
      <div class="card"><div class="kpi-label">Est. Net Monthly Savings</div><div class="kpi-val">${net_total:.2f}</div></div>
      <div class="card"><div class="kpi-label">Actual Realized Savings</div><div class="kpi-val">${realized_total:.2f}</div></div>
      <div class="card"><div class="kpi-label">Est. Dev Cost ({dev_hours:.1f}h @ ${hourly_rate:.0f})</div><div class="kpi-val">${dev_cost:.2f}</div></div>
      <div class="card"><div class="kpi-label">Payback / Annual ROI</div><div class="kpi-val">{payback} / {annual_roi}</div></div>
    </div>

    <div class="section">
      <h2>Evaluated Resources</h2>
      <table>
        <thead>
          <tr>
            <th>Type</th><th>Resource ID</th><th>Region</th><th>State</th><th>Action</th><th>Reason</th><th>Owner</th>
            <th>Est. Gross/mo</th><th>Est. Backup/mo</th><th>Est. Net/mo</th>
          </tr>
        </thead>
        <tbody>
          {"".join(resource_rows)}
        </tbody>
      </table>
    </div>

    <div class="section">
      <h2>Recent Audit Log Events (last {min(40, len(audit_entries))} of {len(audit_entries)})</h2>
      <table>
        <thead>
          <tr><th>Timestamp</th><th>Level</th><th>Type</th><th>Resource ID</th><th>Action</th><th>Reason</th></tr>
        </thead>
        <tbody>
          {"".join(log_rows) or "<tr><td colspan='6' class='empty'>No audit events recorded.</td></tr>"}
        </tbody>
      </table>
    </div>

    <footer>Generated offline by Cloud Hygiene &amp; Cost-Optimization Bot (self-contained HTML, zero external assets).</footer>
  </div>
</body>
</html>
"""
