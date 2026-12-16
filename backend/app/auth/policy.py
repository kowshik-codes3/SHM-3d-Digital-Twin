"""Role Hierarchy, Authorization Matrix Policy Definitions, and Role Payload Filters."""

from __future__ import annotations

import copy
from dataclasses import dataclass
from typing import Any, Dict, FrozenSet, Optional

ROLE_ORG_ADMIN = "org_admin"
ROLE_ENGINEER = "engineer"
ROLE_MAINTENANCE = "maintenance"
ROLE_VIEWER = "viewer"

ALL_ROLES: FrozenSet[str] = frozenset({
    ROLE_ORG_ADMIN,
    ROLE_ENGINEER,
    ROLE_MAINTENANCE,
    ROLE_VIEWER,
})

# Non-structural event types visible to maintenance role per Q4
MAINTENANCE_SAFE_EVENT_TYPES: FrozenSet[str] = frozenset({
    "SENSOR_FAULT",
    "LOW_CONFIDENCE",
    "SOURCE_DOWN",
    "DB_DEGRADED",
    "GAP",
    "TRANSIENT_LOAD",
})


@dataclass(frozen=True)
class PolicyRule:
    """Declarative policy binding route permissions to docs/AUTHZ_MATRIX.md."""
    policy_id: str
    roles: FrozenSet[str] = frozenset()
    allow_api_scopes: FrozenSet[str] = frozenset()
    public: bool = False
    requires_csrf_on_cookie_write: bool = True
    mutating: bool = False


# Authoritative Route Policy Table matching docs/AUTHZ_MATRIX.md
POLICIES: Dict[str, PolicyRule] = {
    "docs.openapi": PolicyRule("docs.openapi", public=True, requires_csrf_on_cookie_write=False),
    "system.health": PolicyRule("system.health", public=True, requires_csrf_on_cookie_write=False),
    "contacts.unsubscribe": PolicyRule("contacts.unsubscribe", public=True, requires_csrf_on_cookie_write=False),
    "auth.session_public": PolicyRule("auth.session_public", public=True, requires_csrf_on_cookie_write=False),
    "auth.recovery_invite": PolicyRule("auth.recovery_invite", public=True, requires_csrf_on_cookie_write=False),
    "auth.logout": PolicyRule("auth.logout", roles=ALL_ROLES, requires_csrf_on_cookie_write=True, mutating=True),
    "auth.self_session": PolicyRule("auth.self_session", roles=ALL_ROLES, mutating=False),
    "auth.self_mfa": PolicyRule("auth.self_mfa", roles=ALL_ROLES, mutating=True),
    "org.admin_iam": PolicyRule("org.admin_iam", roles=frozenset({ROLE_ORG_ADMIN}), mutating=True),
    "org.api_keys": PolicyRule("org.api_keys", roles=frozenset({ROLE_ORG_ADMIN}), mutating=True),
    "org.security_audit": PolicyRule("org.security_audit", roles=frozenset({ROLE_ORG_ADMIN}), mutating=False),
    "ws.ticket": PolicyRule("ws.ticket", roles=ALL_ROLES, mutating=True),
    "ws.stream": PolicyRule("ws.stream", roles=ALL_ROLES),
    "structures.read": PolicyRule("structures.read", roles=ALL_ROLES, allow_api_scopes=frozenset({"read"})),
    "structures.admin_write": PolicyRule("structures.admin_write", roles=frozenset({ROLE_ORG_ADMIN}), mutating=True),
    "structures.operate": PolicyRule("structures.operate", roles=frozenset({ROLE_ORG_ADMIN, ROLE_ENGINEER}), mutating=True),
    "ingestion.push": PolicyRule(
        "ingestion.push",
        roles=frozenset({ROLE_ORG_ADMIN, ROLE_ENGINEER}),
        allow_api_scopes=frozenset({"ingest"}),
        requires_csrf_on_cookie_write=True,
        mutating=True,
    ),
    "demo.actions": PolicyRule("demo.actions", roles=frozenset({ROLE_ORG_ADMIN}), mutating=True),
    "alerts.read": PolicyRule("alerts.read", roles=ALL_ROLES, allow_api_scopes=frozenset({"read"})),
    "alerts.acknowledge": PolicyRule(
        "alerts.acknowledge",
        roles=frozenset({ROLE_ORG_ADMIN, ROLE_ENGINEER, ROLE_MAINTENANCE}),
        mutating=True,
    ),
    "alerts.lifecycle_write": PolicyRule(
        "alerts.lifecycle_write",
        roles=frozenset({ROLE_ORG_ADMIN, ROLE_ENGINEER}),
        mutating=True,
    ),
    "alerts.config_read": PolicyRule("alerts.config_read", roles=ALL_ROLES, allow_api_scopes=frozenset({"read"})),
    "alerts.feedback_read": PolicyRule(
        "alerts.feedback_read",
        roles=frozenset({ROLE_ORG_ADMIN, ROLE_ENGINEER, ROLE_VIEWER}),
        allow_api_scopes=frozenset({"read"}),
    ),
    "alerts.config_write": PolicyRule(
        "alerts.config_write",
        roles=frozenset({ROLE_ORG_ADMIN, ROLE_ENGINEER}),
        mutating=True,
    ),
    "channels.admin": PolicyRule("channels.admin", roles=frozenset({ROLE_ORG_ADMIN}), mutating=True),
    "history.ops_read": PolicyRule("history.ops_read", roles=ALL_ROLES, allow_api_scopes=frozenset({"read"})),
    "history.structural_read": PolicyRule(
        "history.structural_read",
        roles=frozenset({ROLE_ORG_ADMIN, ROLE_ENGINEER, ROLE_VIEWER}),
        allow_api_scopes=frozenset({"read"}),
    ),
    "lifecycle.read": PolicyRule(
        "lifecycle.read",
        roles=frozenset({ROLE_ORG_ADMIN, ROLE_ENGINEER, ROLE_VIEWER}),
        allow_api_scopes=frozenset({"read"}),
    ),
    "lifecycle.operate": PolicyRule(
        "lifecycle.operate",
        roles=frozenset({ROLE_ORG_ADMIN, ROLE_ENGINEER}),
        mutating=True,
    ),
}


def filter_telemetry_for_role(payload: Dict[str, Any], role: str) -> Dict[str, Any]:
    """Filter WebSocket telemetry payload per Q4 so maintenance never receives structural metrics/node colors."""
    if role != ROLE_MAINTENANCE:
        return payload

    out = copy.deepcopy(payload)
    # Strip structural scores, localized defect nodes, spectral frequencies/residuals, shadow models
    out["localized_defect_node"] = None
    out["contributing_detector"] = None
    out["detectors"] = {}
    out["shadow_detectors"] = {}
    out["spectral_summary"] = {}
    out["active_detector_versions"] = {}

    # Preserve SENSOR_FAULT / OFFLINE / LOW_CONFIDENCE, but mask WARNING/CRITICAL structural state as NORMAL (no leak!)
    cur_combined = str(out.get("combined_state", "NORMAL"))
    if cur_combined in ("WARNING", "CRITICAL"):
        out["combined_state"] = "NORMAL"
        out["system_status"] = "NORMAL"
        out["primary_reason"] = "Structural detector telemetry restricted for maintenance role"
    elif "CRITICAL" in str(out.get("primary_reason") or "") or "tau=" in str(out.get("primary_reason") or ""):
        out["primary_reason"] = None

    # Strip structural node ratios / anomaly status colors from 3D twin nodes & sensors
    nodes = out.get("nodes")
    if isinstance(nodes, dict):
        for n_name, n_val in list(nodes.items()):
            if isinstance(n_val, dict):
                n_st = str(n_val.get("status", "NORMAL"))
                nodes[n_name] = {
                    "mse": 0.0,
                    "threshold": 0.0,
                    "ratio": 0.0,
                    "status": n_st if n_st in ("SENSOR_FAULT", "OFFLINE", "DEGRADED") else "NORMAL",
                }

    sensors = out.get("sensors")
    if isinstance(sensors, list):
        for s_item in sensors:
            if isinstance(s_item, dict):
                st = str(s_item.get("status", "NORMAL"))
                if st in ("WARNING", "CRITICAL"):
                    s_item["status"] = "NORMAL"
                # Preserve temperature and quality metrics, avoid exposing raw vib structural MSE if any
    out["role_view"] = "maintenance_filtered"
    return out
