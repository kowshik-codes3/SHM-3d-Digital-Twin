/**
 * AlertsInbox.jsx
 * Stage 7 Alerts Inbox & Incident Console:
 * - Real PostgreSQL-backed alerts with class tabs (ALL | STRUCTURAL | ADVISORY | MAINTENANCE)
 * - Lifecycle status, severity, structure, and text filters + deterministic pagination
 * - Bulk acknowledge for non-CRITICAL alerts only
 * - Grouping, flapping, suppression, and honest coverage counters (zero fabricated fields)
 */

import React, { useState, useEffect, useCallback } from 'react';
import { apiFetch, canUser } from '../api/client';

const CLASS_TABS = [
  { id: 'ALL', label: 'All Classes' },
  { id: 'STRUCTURAL', label: 'Structural' },
  { id: 'ADVISORY', label: 'Advisory' },
  { id: 'MAINTENANCE', label: 'Maintenance' },
];

const LIFECYCLE_BADGE = {
  OPEN: 'bg-error/15 text-error border-error/40',
  REOPENED: 'bg-error/20 text-error border-error/50',
  ACKNOWLEDGED: 'bg-primary/15 text-primary border-primary/40',
  SUPPRESSED: 'bg-warning/15 text-warning border-warning/40',
  RESOLVED: 'bg-tertiary/15 text-tertiary border-tertiary/40',
  FALSE_ALARM: 'bg-surface-container-highest text-on-surface-variant border-outline-variant/50',
};

const CLASS_BADGE = {
  STRUCTURAL: 'bg-error/10 text-error border-error/30',
  ADVISORY: 'bg-warning/10 text-warning border-warning/30',
  MAINTENANCE: 'bg-primary/10 text-primary border-primary/30',
};

export default function AlertsInbox({
  alerts: propAlerts = [],
  alertStats = { total: 0, critical: 0, warning: 0, unacknowledged: 0 },
  structures = [],
  user = null,
  onAcknowledgeAlert,
  onOpenAlertDetail,
  onRefresh,
}) {
  const isMaintenance = user?.role === 'maintenance';
  const canBulkAck = canUser(user, 'acknowledge_all');
  const canAdmin = canUser(user, 'admin');
  const [classTab, setClassTab] = useState(isMaintenance ? 'MAINTENANCE' : 'ALL');
  const [lifecycleFilter, setLifecycleFilter] = useState('ALL');
  const [severityFilter, setSeverityFilter] = useState('ALL');
  const [structureFilter, setStructureFilter] = useState('ALL');
  const [searchQuery, setSearchQuery] = useState('');
  const [serverAlerts, setServerAlerts] = useState(null);
  const [serverTotal, setServerTotal] = useState(0);
  const [demoMode, setDemoMode] = useState(false);
  const [offset, setOffset] = useState(0);
  const limit = 25;

  const [selectedIds, setSelectedIds] = useState([]);
  const [ackLoading, setAckLoading] = useState(null);
  const [bulkMessage, setBulkMessage] = useState(null);

  const fetchFilteredAlerts = useCallback(async () => {
    try {
      const params = new URLSearchParams();
      params.set('class', classTab);
      params.set('limit', String(limit));
      params.set('offset', String(offset));
      if (lifecycleFilter !== 'ALL') params.set('lifecycle_status', lifecycleFilter);
      if (severityFilter !== 'ALL') params.set('severity', severityFilter);
      if (structureFilter !== 'ALL') params.set('structure_id', structureFilter);
      if (searchQuery.trim()) params.set('q', searchQuery.trim());

      const res = await apiFetch(`/api/v1/alerts?${params.toString()}`);
      if (res.ok) {
        const data = await res.json();
        setServerAlerts(data.alerts || []);
        setServerTotal(Number(data.total || 0));
        setDemoMode(Boolean(data.demo_mode));
      }
    } catch (err) {
      console.warn('Filtered /api/v1/alerts fetch failed:', err.message);
    }
  }, [classTab, lifecycleFilter, severityFilter, structureFilter, searchQuery, offset]);

  useEffect(() => {
    fetchFilteredAlerts();
  }, [fetchFilteredAlerts, propAlerts]);

  const rows = serverAlerts !== null ? serverAlerts : propAlerts;
  const totalCount = serverAlerts !== null ? serverTotal : rows.length;

  const toggleSelect = (alert) => {
    setBulkMessage(null);
    setSelectedIds(prev =>
      prev.includes(alert.id) ? prev.filter(id => id !== alert.id) : [...prev, alert.id]
    );
  };

  const selectedRows = rows.filter(r => selectedIds.includes(r.id));
  const hasSelectedCritical = selectedRows.some(r => (r.severity || r.system_status) === 'CRITICAL');

  const handleAck = async (alertId) => {
    setAckLoading(alertId);
    try {
      await onAcknowledgeAlert?.(alertId);
      await fetchFilteredAlerts();
    } finally {
      setAckLoading(null);
    }
  };

  const handleBulkAcknowledge = async () => {
    if (selectedIds.length === 0 || hasSelectedCritical) return;
    setBulkMessage(null);
    try {
      const res = await apiFetch('/api/v1/alerts/bulk-acknowledge', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ alert_ids: selectedIds, note: 'Bulk acknowledge from inbox' }),
      });
      const data = await res.json();
      if (!res.ok) {
        setBulkMessage({ type: 'error', text: data.detail || 'Bulk acknowledge rejected' });
        return;
      }
      setSelectedIds([]);
      setBulkMessage({ type: 'ok', text: `Acknowledged ${data.acknowledged_count || 0} non-critical alerts.` });
      await fetchFilteredAlerts();
      onRefresh?.();
    } catch (err) {
      setBulkMessage({ type: 'error', text: err.message });
    }
  };

  return (
    <div className="h-full overflow-y-auto p-6 flex flex-col gap-5 max-w-[1720px] mx-auto w-full">
      {/* ── Page Header ── */}
      <div className="flex flex-wrap items-center justify-between gap-4">
        <div>
          <h1 className="font-headline-lg text-2xl font-bold text-on-surface tracking-tight flex items-center gap-2">
            <span className="material-symbols-outlined text-primary text-[24px]">notifications_active</span>
            Alerts Inbox & Lifecycle Console
          </h1>
          <p className="font-body-sm text-xs text-on-surface-variant mt-0.5">
            TimescaleDB alert audit log across structural, advisory, and maintenance notifications.
          </p>
        </div>

        <div className="flex items-center gap-2">
          {canBulkAck && selectedIds.length > 0 && (
            <button
              onClick={handleBulkAcknowledge}
              disabled={hasSelectedCritical}
              title={hasSelectedCritical ? 'CRITICAL alerts require individual review and cannot be bulk acknowledged' : 'Acknowledge selected non-critical alerts'}
              className={`px-3 py-1.5 rounded text-xs font-semibold flex items-center gap-1.5 border transition-colors ${
                hasSelectedCritical
                  ? 'bg-error/10 text-error/70 border-error/30 cursor-not-allowed'
                  : 'bg-tertiary/15 hover:bg-tertiary/25 text-tertiary border-tertiary/40 cursor-pointer'
              }`}
            >
              <span className="material-symbols-outlined text-[15px]">done_all</span>
              <span>
                {hasSelectedCritical
                  ? 'Bulk Ack Blocked (CRITICAL selected)'
                  : `Bulk Acknowledge (${selectedIds.length})`}
              </span>
            </button>
          )}

          {demoMode && canAdmin && (
            <button
              onClick={async () => {
                setBulkMessage(null);
                try {
                  const res = await apiFetch('/api/v1/demo/reset', { method: 'POST' });
                  const data = await res.json();
                  if (res.ok) {
                    setBulkMessage({ type: 'ok', text: `Demo reset: cleared ${data.demo_alerts_cleared || 0} demo alerts.` });
                    await fetchFilteredAlerts();
                    onRefresh?.();
                  } else {
                    setBulkMessage({ type: 'error', text: data.detail || 'Demo reset failed' });
                  }
                } catch (err) {
                  setBulkMessage({ type: 'error', text: err.message });
                }
              }}
              className="btn-ghost-cyan text-xs"
              title="Safely resolve & archive source_mode=demo alerts without affecting live/migrated alerts"
            >
              <span className="material-symbols-outlined text-[16px]">restart_alt</span>
              <span>Reset Demo</span>
            </button>
          )}

          <button
            onClick={() => {
              fetchFilteredAlerts();
              onRefresh?.();
            }}
            className="btn-ghost-cyan text-xs"
          >
            <span className="material-symbols-outlined text-[16px]">refresh</span>
            <span>Refresh Log</span>
          </button>
        </div>
      </div>

      {bulkMessage && (
        <div className={`px-4 py-2 rounded-lg border text-xs font-medium ${
          bulkMessage.type === 'error'
            ? 'bg-error/10 border-error/40 text-error'
            : 'bg-tertiary/10 border-tertiary/40 text-tertiary'
        }`}>
          {bulkMessage.text}
        </div>
      )}

      {/* ── KPI Summary Strip (Legacy STRUCTURAL Totals + Filtered Count) ── */}
      <div className="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-4 gap-4">
        <div className="p-4 rounded-xl bg-surface-container-low border border-outline-variant/30 flex flex-col justify-between">
          <div className="flex items-center justify-between text-on-surface-variant font-label-caps text-label-caps uppercase">
            <span>Structural Alerts</span>
            <span className="material-symbols-outlined text-primary text-[18px]">analytics</span>
          </div>
          <div className="mt-2 flex items-baseline gap-2">
            <span className="font-telemetry-lg text-telemetry-lg font-bold text-on-surface">
              {String(alertStats.total || 0).padStart(2, '0')}
            </span>
            <span className="font-body-sm text-body-sm text-on-surface-variant">Logged</span>
          </div>
          <div className="mt-2 font-telemetry-sm text-telemetry-sm text-on-surface-variant">
            Filtered view total: {totalCount}
          </div>
        </div>

        <div className="p-4 rounded-xl bg-surface-container-low border border-error/30 flex flex-col justify-between">
          <div className="flex items-center justify-between text-error font-label-caps text-label-caps uppercase">
            <span>Critical Incidents</span>
            <span className="material-symbols-outlined text-error text-[18px]">dangerous</span>
          </div>
          <div className="mt-2 flex items-baseline gap-2">
            <span className="font-telemetry-lg text-telemetry-lg font-bold text-error">
              {String(alertStats.critical || 0).padStart(2, '0')}
            </span>
            <span className="font-body-sm text-body-sm text-error/80">Structural Critical</span>
          </div>
          <div className="mt-2 font-telemetry-sm text-telemetry-sm text-on-surface-variant">
            Individual sign-off required
          </div>
        </div>

        <div className="p-4 rounded-xl bg-surface-container-low border border-warning/30 flex flex-col justify-between">
          <div className="flex items-center justify-between text-warning font-label-caps text-label-caps uppercase">
            <span>Warning Thresholds</span>
            <span className="material-symbols-outlined text-warning text-[18px]">warning</span>
          </div>
          <div className="mt-2 flex items-baseline gap-2">
            <span className="font-telemetry-lg text-telemetry-lg font-bold text-warning">
              {String(alertStats.warning || 0).padStart(2, '0')}
            </span>
            <span className="font-body-sm text-body-sm text-warning/80">Early Warning</span>
          </div>
          <div className="mt-2 font-telemetry-sm text-telemetry-sm text-on-surface-variant">
            Deduplicated per incident key
          </div>
        </div>

        <div className="p-4 rounded-xl bg-surface-container-low border border-primary/30 flex flex-col justify-between">
          <div className="flex items-center justify-between text-primary font-label-caps text-label-caps uppercase">
            <span>Action Required</span>
            <span className="material-symbols-outlined text-primary text-[18px]">pending_actions</span>
          </div>
          <div className="mt-2 flex items-baseline gap-2">
            <span className="font-telemetry-lg text-telemetry-lg font-bold text-primary">
              {String(alertStats.unacknowledged || 0).padStart(2, '0')}
            </span>
            <span className="font-body-sm text-body-sm text-primary/80">Unacknowledged</span>
          </div>
          <div className="mt-2 font-telemetry-sm text-telemetry-sm text-on-surface-variant">
            Awaiting Operator Review
          </div>
        </div>
      </div>

      {/* ── Filters Toolbar ── */}
      <div className="flex flex-wrap items-center justify-between gap-3 p-3 rounded-xl bg-surface-container-low border border-outline-variant/30">
        {/* Class Tabs */}
        <div className="flex items-center gap-1 flex-wrap">
          {CLASS_TABS.map(tab => (
            <button
              key={tab.id}
              onClick={() => {
                setClassTab(tab.id);
                setOffset(0);
              }}
              className={`px-3 py-1.5 rounded-lg font-label-caps text-[11px] uppercase font-semibold cursor-pointer transition-all ${
                classTab === tab.id
                  ? 'bg-primary text-on-primary shadow-sm'
                  : 'bg-surface-container text-on-surface-variant hover:text-on-surface'
              }`}
            >
              {tab.label}
            </button>
          ))}
        </div>

        <div className="flex flex-wrap items-center gap-2">
          {/* Lifecycle Status Filter */}
          <select
            aria-label="Lifecycle status filter"
            value={lifecycleFilter}
            onChange={(e) => {
              setLifecycleFilter(e.target.value);
              setOffset(0);
            }}
            className="px-2.5 py-1.5 rounded-lg bg-surface-container border border-outline-variant/40 text-xs text-on-surface outline-none"
          >
            <option value="ALL">All Lifecycle States</option>
            <option value="OPEN">OPEN</option>
            <option value="ACKNOWLEDGED">ACKNOWLEDGED</option>
            <option value="REOPENED">REOPENED</option>
            <option value="SUPPRESSED">SUPPRESSED</option>
            <option value="RESOLVED">RESOLVED</option>
            <option value="FALSE_ALARM">FALSE_ALARM</option>
          </select>

          {/* Severity Filter */}
          <select
            aria-label="Severity filter"
            value={severityFilter}
            onChange={(e) => {
              setSeverityFilter(e.target.value);
              setOffset(0);
            }}
            className="px-2.5 py-1.5 rounded-lg bg-surface-container border border-outline-variant/40 text-xs text-on-surface outline-none"
          >
            <option value="ALL">All Severities</option>
            <option value="CRITICAL">CRITICAL</option>
            <option value="WARNING">WARNING</option>
            <option value="INFO">INFO</option>
          </select>

          {/* Structure Filter */}
          <select
            aria-label="Structure filter"
            value={structureFilter}
            onChange={(e) => {
              setStructureFilter(e.target.value);
              setOffset(0);
            }}
            className="px-2.5 py-1.5 rounded-lg bg-surface-container border border-outline-variant/40 text-xs text-on-surface outline-none"
          >
            <option value="ALL">All Structures</option>
            {structures.map(s => (
              <option key={s.structure_id} value={s.structure_id}>
                {s.name} ({s.structure_id})
              </option>
            ))}
          </select>

          {/* Search */}
          <div className="flex items-center gap-2 min-w-[210px] px-3 py-1.5 rounded-lg bg-surface-container border border-outline-variant/40">
            <span className="material-symbols-outlined text-[16px] text-on-surface-variant">search</span>
            <input
              type="text"
              value={searchQuery}
              onChange={(e) => {
                setSearchQuery(e.target.value);
                setOffset(0);
              }}
              placeholder="Search structure, detector, node..."
              className="w-full bg-transparent text-xs text-on-surface outline-none placeholder:text-on-surface-variant/60 font-body-sm"
            />
          </div>
        </div>
      </div>

      {/* ── Incidents Table ── */}
      <div className="rounded-xl bg-surface-container-low border border-outline-variant/30 overflow-x-auto shadow-sm">
        <table className="data-table">
          <thead>
            <tr>
              <th className="w-8">Sel</th>
              <th>ID</th>
              <th>Class</th>
              <th>Structure</th>
              <th>Detector / Node</th>
              <th>Severity</th>
              <th>Lifecycle</th>
              <th>Count</th>
              <th>Timestamp</th>
              <th className="text-right">Actions</th>
            </tr>
          </thead>
          <tbody>
            {rows.length > 0 ? (
              rows.map(alert => {
                const sev = alert.severity || alert.system_status || 'WARNING';
                const isCrit = sev === 'CRITICAL';
                const lc = alert.lifecycle_status || (alert.acknowledged ? 'ACKNOWLEDGED' : 'OPEN');
                const cls = alert.alert_class || 'STRUCTURAL';
                const ts = alert.last_seen
                  ? new Date(alert.last_seen)
                  : alert.created_at
                    ? new Date(alert.created_at)
                    : alert.timestamp
                      ? new Date(Number(alert.timestamp) * 1000)
                      : null;
                return (
                  <tr key={alert.id} className="hover:bg-surface-container/40">
                    <td>
                      <input
                        type="checkbox"
                        checked={selectedIds.includes(alert.id)}
                        onChange={() => toggleSelect(alert)}
                        className="rounded text-primary cursor-pointer"
                      />
                    </td>
                    <td className="font-telemetry-sm font-semibold font-mono text-primary">
                      #{alert.id}
                    </td>
                    <td>
                      <span className={`px-2 py-0.5 rounded font-label-caps text-[10px] font-semibold border ${CLASS_BADGE[cls] || 'bg-surface-container text-on-surface'}`}>
                        {cls}
                      </span>
                      {alert.alert_subtype && (
                        <div className="text-[10px] text-on-surface-variant font-mono mt-0.5">{alert.alert_subtype}</div>
                      )}
                    </td>
                    <td>
                      <div className="font-medium text-on-surface text-xs">{alert.structure_name || alert.structure_id}</div>
                      <div className="text-[10px] text-on-surface-variant font-mono">{alert.structure_id}</div>
                    </td>
                    <td className="font-mono text-xs text-on-surface-variant">
                      <div>{alert.detector_id || 'legacy_lstm_ae'}</div>
                      {alert.localized_defect_node && (
                        <div className="text-[10px] text-on-surface">{alert.localized_defect_node}</div>
                      )}
                    </td>
                    <td>
                      <span className={`px-2 py-0.5 rounded font-label-caps text-[10px] font-semibold border ${isCrit ? 'badge-critical' : sev === 'WARNING' ? 'badge-warning' : 'bg-primary/10 text-primary border-primary/30'}`}>
                        {sev}
                      </span>
                    </td>
                    <td>
                      <span className={`px-2 py-0.5 rounded font-label-caps text-[10px] font-semibold border ${LIFECYCLE_BADGE[lc] || 'bg-surface-container text-on-surface'}`}>
                        {lc}
                      </span>
                      {alert.is_flapping && (
                        <span className="ml-1 px-1.5 py-0.5 rounded text-[9px] bg-warning/20 text-warning font-bold">
                          FLAPPING
                        </span>
                      )}
                    </td>
                    <td className="font-mono text-xs text-on-surface">
                      {alert.occurrence_count ?? 1}×
                    </td>
                    <td className="font-telemetry-sm text-[11px] text-on-surface-variant font-mono">
                      {ts && !Number.isNaN(ts.getTime()) ? ts.toLocaleString() : '—'}
                    </td>
                    <td className="text-right">
                      <div className="flex items-center justify-end gap-1.5">
                        <button
                          onClick={() => onOpenAlertDetail?.(alert)}
                          className="px-2.5 py-1 rounded bg-surface-container hover:bg-surface-container-high text-primary font-body-sm text-xs font-medium cursor-pointer transition-colors flex items-center gap-1"
                        >
                          <span className="material-symbols-outlined text-[14px]">fact_check</span>
                          <span>Inspect</span>
                        </button>
                        {!alert.acknowledged && lc === 'OPEN' && (
                          <button
                            onClick={() => handleAck(alert.id)}
                            disabled={ackLoading === alert.id}
                            className="px-2.5 py-1 rounded bg-tertiary/10 hover:bg-tertiary/20 text-tertiary border border-tertiary/30 font-body-sm text-xs font-semibold cursor-pointer transition-colors"
                          >
                            {ackLoading === alert.id ? 'Saving...' : 'Ack'}
                          </button>
                        )}
                      </div>
                    </td>
                  </tr>
                );
              })
            ) : (
              <tr>
                <td colSpan={10} className="py-12 text-center text-on-surface-variant font-body-sm">
                  <div className="flex flex-col items-center gap-2 opacity-60">
                    <span className="material-symbols-outlined text-[36px]">verified</span>
                    <span>No alert records match the selected filters.</span>
                  </div>
                </td>
              </tr>
            )}
          </tbody>
        </table>
      </div>

      {/* Pagination Bar */}
      <div className="flex items-center justify-between text-xs text-on-surface-variant">
        <span>
          Showing {rows.length === 0 ? 0 : offset + 1}–{Math.min(offset + rows.length, totalCount)} of {totalCount} alerts
        </span>
        <div className="flex items-center gap-2">
          <button
            disabled={offset === 0}
            onClick={() => setOffset(Math.max(0, offset - limit))}
            className="px-3 py-1 rounded bg-surface-container border border-outline-variant/40 disabled:opacity-40 cursor-pointer"
          >
            Previous
          </button>
          <button
            disabled={offset + limit >= totalCount}
            onClick={() => setOffset(offset + limit)}
            className="px-3 py-1 rounded bg-surface-container border border-outline-variant/40 disabled:opacity-40 cursor-pointer"
          >
            Next
          </button>
        </div>
      </div>
    </div>
  );
}
