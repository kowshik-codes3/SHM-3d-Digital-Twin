"""Versioned Honest Notification Message Templates & Forbidden-Phrase Guardrails."""

from __future__ import annotations

import html
import re
from typing import Any, Dict, List, Optional, Tuple

TEMPLATE_VERSION = "1.0"

BANNED_PHRASES: Tuple[str, ...] = (
    "instant detection",
    "guaranteed damage",
    "ai confidence",
    "neural network confident",
    "defcon",
    "100% certain",
    "structural collapse imminent",
)

_CRLF_RE = re.compile(r"[\r\n\x00]")


def reject_crlf(value: str, field_name: str = "header") -> str:
    """Reject CRLF or NUL characters to prevent SMTP header injection."""
    if _CRLF_RE.search(value):
        raise ValueError(f"Unsafe CR/LF/NUL control characters detected in {field_name}")
    return value


def _esc(value: Any) -> str:
    return html.escape(str(value if value is not None else ""), quote=True)


def assert_honest_text(text: str) -> None:
    """Verify no banned overclaiming phrases appear in rendered notification copy."""
    low = text.lower()
    for phrase in BANNED_PHRASES:
        if phrase in low:
            raise ValueError(f"Template rendered forbidden phrase '{phrase}'")


def _format_confirmation(
    cadence_seconds: float,
    count: int,
    units: str,
    *,
    severity: str = "WARNING",
    confirmed: Optional[bool] = None,
    consecutive_alerts: Optional[int] = None,
    acquisition_mode: Optional[str] = None,
    typical_interval_hours: Optional[float] = None,
) -> str:
    is_confirmed = bool(confirmed) if confirmed is not None else (str(severity).upper() == "CRITICAL")
    is_scheduled = "scheduled" in str(acquisition_mode or "").lower() or str(units).lower() == "recordings"

    if not is_confirmed:
        obs = int(consecutive_alerts) if consecutive_alerts is not None else 1
        if is_scheduled:
            if typical_interval_hours is not None:
                return (
                    f"transient exceedance ({obs} of {count} {units}; "
                    f"observed typical interval ~{float(typical_interval_hours):g} h between recordings — awaiting persistence)"
                )
            return f"transient exceedance ({obs} of {count} {units}; {cadence_seconds:g}s window — awaiting persistence)"
        return f"transient exceedance ({obs} of {count} consecutive checks at {cadence_seconds:g}s cadence — awaiting persistence)"

    if is_scheduled:
        if typical_interval_hours is not None:
            span_h = round(float(typical_interval_hours) * max(count - 1, 1), 1)
            return (
                f"confirmed across {count} {units} (~{span_h:g} h elapsed; "
                f"observed typical interval ~{float(typical_interval_hours):g} h between recordings, {cadence_seconds:g}s per recording)"
            )
        return f"confirmed across {count} {units} (scheduled mode; {cadence_seconds:g}s per recording)"

    if cadence_seconds >= 60.0:
        mins = round((cadence_seconds * max(count, 1)) / 60.0, 1)
        return f"confirmed after about {mins:g} minutes ({count} consecutive checks at {cadence_seconds:g}s cadence)"
    secs = round(cadence_seconds * max(count, 1), 1)
    return f"confirmed after about {secs:g} seconds ({count} consecutive checks at {cadence_seconds:g}s cadence)"


def render_alert_notification(
    alert_ctx: Dict[str, Any],
    *,
    public_base_url: str,
    unsubscribe_token: Optional[str] = None,
    low_availability_threshold: float = 80.0,
    is_test: bool = False,
) -> Dict[str, str]:
    """Render honest subject, plain-text, and escaped HTML notification bodies for an alert."""
    base = public_base_url.rstrip("/")
    alert_id = alert_ctx["id"]
    structure_id = str(alert_ctx["structure_id"])
    structure_name = str(alert_ctx.get("structure_name") or structure_id)
    alert_class = str(alert_ctx.get("alert_class", "STRUCTURAL")).upper()
    alert_subtype = alert_ctx.get("alert_subtype")
    severity = str(alert_ctx.get("severity", "WARNING")).upper()
    detector_id = str(alert_ctx.get("detector_id") or "system")
    detector_version = str(alert_ctx.get("detector_version") or "unversioned")
    cadence_s = float(alert_ctx.get("cadence_seconds") or 300.0)
    confirm_n = int(alert_ctx.get("confirmation_count") or 2)
    confirm_units = str(alert_ctx.get("confirmation_units") or "recordings")
    cov = dict(alert_ctx.get("coverage_flags") or {})
    avail_24h = cov.get("availability_24h_pct")
    ev_from = str(alert_ctx.get("evidence_from") or alert_ctx.get("first_seen") or cov.get("since") or "N/A")
    ev_to = str(alert_ctx.get("evidence_to") or alert_ctx.get("last_seen") or ev_from)
    affected = alert_ctx.get("affected_items") or []
    summary = str(alert_ctx.get("summary") or "Operational event recorded.")

    alert_link = f"{base}/alerts/{alert_id}"
    history_link = f"{base}/history?structure={structure_id}"
    unsub_link = (
        f"{base}/api/v1/contacts/unsubscribe?token={unsubscribe_token}&alert_class={alert_class}"
        if unsubscribe_token and alert_class != "STRUCTURAL"
        else f"{base}/settings/notifications"
    )

    test_prefix = "[TEST] " if is_test else ""

    cov_banner = ""
    if avail_24h is not None and float(avail_24h) < low_availability_threshold:
        cov_banner = f"This detector was informative for {float(avail_24h):.1f}% of the last 24 h (low coverage warning)."

    if alert_class == "STRUCTURAL":
        t_min = cov.get("temperature_min_c")
        t_max = cov.get("temperature_max_c")
        t_cur = cov.get("current_temperature_c")
        in_env = cov.get("in_calibrated_range")
        if t_min is not None and t_max is not None:
            env_state = "inside calibrated range" if in_env is True else ("outside calibrated range (reduced confidence)" if in_env is False else "calibration status unknown")
            temp_line = f"Calibrated temperature range: [{t_min}, {t_max}] C (current: {t_cur if t_cur is not None else 'N/A'} C — {env_state})."
        else:
            temp_line = "Calibrated temperature range: not recorded (verification pending)."

        confirm_line = _format_confirmation(
            cadence_s,
            confirm_n,
            confirm_units,
            severity=severity,
            confirmed=cov.get("confirmed"),
            consecutive_alerts=cov.get("consecutive_alerts"),
            acquisition_mode=cov.get("acquisition_mode"),
            typical_interval_hours=cov.get("typical_recording_interval_hours"),
        )
        sched_meta = ""
        if cov.get("typical_recording_interval_hours") is not None:
            sched_meta = f", observed typical gap {float(cov['typical_recording_interval_hours']):g} h between recordings"
        confirm_lbl = "Confirmation" if (cov.get("confirmed") if cov.get("confirmed") is not None else (severity == "CRITICAL")) else "Persistence status"
        raw_subject = f"{test_prefix}[STRUCTURAL {severity}] {structure_name} ({detector_id})"
        lines = [
            f"{test_prefix}Structural Alert #{alert_id} — {structure_name} ({structure_id})",
            f"Detector: {detector_id} (version {detector_version}, cadence {cadence_s:g}s{sched_meta})",
            f"{confirm_lbl}: {confirm_line}",
            temp_line,
            f"Evidence time range: {ev_from} to {ev_to}",
            f"Affected modes/nodes: {', '.join(map(str, affected)) if affected else 'unspecified'}",
            f"Summary: {summary}",
        ]
        if cov_banner:
            lines.append(f"Coverage notice: {cov_banner}")
        lines.append(f"Alert view: {alert_link}")
        lines.append(f"History view: {history_link}")
        lines.append(f"Notification preferences: {base}/settings/notifications")

    elif alert_class == "ADVISORY":
        subtype_note = (
            "Possible slow shift (EWMA drift_advisory; provisional pending Stage 6 Round 4)"
            if alert_subtype == "POSSIBLE_SLOW_SHIFT"
            else "Review calibration recommended (DriftMonitor REVIEW_RECOMMENDED; provisional pending Stage 6 Round 4)"
        )
        shift_val = cov.get("measured_shift", "not quantified")
        shift_unc = cov.get("shift_uncertainty", "not quantified")
        raw_subject = f"{test_prefix}[ADVISORY TREND] {structure_name} — {subtype_note}"
        lines = [
            f"{test_prefix}Advisory Digest Notice #{alert_id} — {structure_name} ({structure_id})",
            "Classification: This is a multi-day trend advisory, not an immediate alarm.",
            f"Subtype: {subtype_note}",
            f"Detector: {detector_id} (version {detector_version})",
            f"Measured shift & uncertainty: shift={shift_val}, uncertainty={shift_unc}",
            f"Observation window: {ev_from} to {ev_to}",
            f"Summary: {summary}",
        ]
        if cov_banner:
            lines.append(f"Coverage notice: {cov_banner}")
        lines.append(f"Alert view: {alert_link}")
        lines.append(f"History view: {history_link}")
        lines.append(f"Unsubscribe / preferences: {unsub_link}")

    else:  # MAINTENANCE
        raw_subject = f"{test_prefix}[MAINTENANCE {severity}] {structure_name} — Sensor / Source Issue"
        since_ts = cov.get("since") or ev_from
        target_items = ", ".join(map(str, affected)) if affected else detector_id
        lines = [
            f"{test_prefix}Maintenance Notice #{alert_id} — {structure_name} ({structure_id})",
            f"Affected sensor/source: {target_items} (since {since_ts})",
            f"Source detector/monitor: {detector_id}",
            f"Evidence time range: {ev_from} to {ev_to}",
            f"Summary: {summary}",
        ]
        if cov_banner:
            lines.append(f"Coverage notice: {cov_banner}")
        lines.append(f"Alert view: {alert_link}")
        lines.append(f"History view: {history_link}")
        lines.append(f"Unsubscribe / preferences: {unsub_link}")

    subject = reject_crlf(raw_subject, "subject")
    plain_text = "\n".join(lines)
    assert_honest_text(subject + "\n" + plain_text)

    escaped_paras = "".join(f"<p style='margin:6px 0'>{_esc(line)}</p>" for line in lines)
    html_body = (
        f"<!doctype html><html><body style='font-family:system-ui,sans-serif;color:#111827;background:#f9fafb;padding:16px'>"
        f"<div style='max-width:640px;background:#ffffff;border:1px solid #e5e7eb;border-radius:8px;padding:16px'>"
        f"<h2 style='margin-top:0'>{_esc(subject)}</h2>"
        f"{escaped_paras}"
        f"<p style='font-size:12px;color:#6b7280;margin-top:16px'>Template v{TEMPLATE_VERSION} · StructureIQ SHM</p>"
        f"</div></body></html>"
    )
    return {
        "template_version": TEMPLATE_VERSION,
        "subject": subject,
        "plain_text": plain_text,
        "html_body": html_body,
        "alert_link": alert_link,
        "history_link": history_link,
        "unsubscribe_link": unsub_link,
        "coverage_banner": cov_banner,
    }
