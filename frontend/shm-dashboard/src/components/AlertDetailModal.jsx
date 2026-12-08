/**
 * AlertDetailModal.jsx
 * Stage 7 Alert Detail, Evidence Chart, Coverage Flags, Audit History & Actions.
 * Displays strictly API-verified numbers and honest uncertainty banners (zero hardcoded mock strings).
 */

import React, { useState, useEffect, useCallback } from 'react';
import { API_BASE_URL } from '../config';

const FALSE_ALARM_REASONS = [
  'TRAIN_PASSAGE',
  'SENSOR_ISSUE',
  'WEATHER',
  'MAINTENANCE',
  'UNKNOWN',
];

export default function AlertDetailModal({
  alert,
  onClose,
  onAcknowledge,
  onUpdated,
}) {
  const [detail, setDetail] = useState(null);
  const [loading, setLoading] = useState(false);
  const [actionMsg, setActionMsg] = useState(null);
  const [resolveNote, setResolveNote] = useState('');
  const [falseAlarmOpen, setFalseAlarmOpen] = useState(false);
  const [falseAlarmCode, setFalseAlarmCode] = useState('TRAIN_PASSAGE');
  const [falseAlarmNote, setFalseAlarmNote] = useState('');

  const loadDetail = useCallback(async () => {
    if (!alert?.id) return;
    setLoading(true);
    try {
      const res = await fetch(`${API_BASE_URL}/api/v1/alerts/${alert.id}`);
      if (res.ok) {
        const data = await res.json();
        setDetail(data);
      }
    } catch (err) {
      console.warn('Failed to load alert detail:', err.message);
    } finally {
      setLoading(false);
    }
  }, [alert?.id]);

  useEffect(() => {
    setActionMsg(null);
    setFalseAlarmOpen(false);
    loadDetail();
  }, [loadDetail]);

  if (!alert) return null;

  const data = detail || alert;
  const sev = data.severity || data.system_status || 'WARNING';
  const isCritical = sev === 'CRITICAL';
  const cov = data.coverage_flags || {};
  const nodes = data.nodes || {};
  const history = data.history || [];
  const jobs = data.notification_jobs || [];
  const evSeries = data.evidence_series || { frequencies: [], detector_scores: [] };
  const detSeries = evSeries.detector_scores || [];
  const freqSeries = evSeries.frequencies || [];
  const lifecycle = data.lifecycle_status || (data.acknowledged ? 'ACKNOWLEDGED' : 'OPEN');
  const availPct = cov.availability_24h_pct;
  const tMin = cov.temperature_min_c;
  const tMax = cov.temperature_max_c;
  const curTemp = cov.current_temperature_c;
  const inRange = cov.in_calibrated_range;

  const postAction = async (endpoint, body) => {
    setActionMsg(null);
    try {
      const res = await fetch(`${API_BASE_URL}/api/v1/alerts/${data.id}/${endpoint}`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(body),
      });
      const json = await res.json();
      if (!res.ok) {
        setActionMsg({ type: 'error', text: json.detail || `Failed: ${endpoint}` });
        return;
      }
      setActionMsg({ type: 'ok', text: `Action '${endpoint}' recorded.` });
      await loadDetail();
      onUpdated?.();
    } catch (err) {
      setActionMsg({ type: 'error', text: err.message });
    }
  };

  const nodeRows = Object.entries(nodes).filter(
    ([k, v]) => v && typeof v === 'object' && !Array.isArray(v) && k !== 'affected_items'
  );

  return (
    <div className="fixed inset-0 z-50 flex items-center justify-center p-4 bg-black/80 backdrop-blur-sm">
      <div className="w-full max-w-4xl max-h-[92vh] bg-surface-container-low rounded-2xl border border-outline-variant/40 shadow-2xl overflow-hidden flex flex-col">
        {/* ── Header Banner ── */}
        <div className={`p-5 border-b ${isCritical ? 'bg-error-container/20 border-error/30' : 'bg-warning/10 border-warning/30'}`}>
          <div className="flex items-center justify-between gap-4 mb-2">
            <div className="flex flex-wrap items-center gap-2">
              <span className={`px-2.5 py-0.5 rounded font-label-caps text-label-caps uppercase font-bold ${isCritical ? 'badge-critical' : 'badge-warning'}`}>
                {data.alert_class || 'STRUCTURAL'} · {sev}
              </span>
              <span className="px-2 py-0.5 rounded text-[11px] font-mono bg-surface-container-high text-primary">
                #{data.id}
              </span>
              <span className="px-2 py-0.5 rounded text-[11px] font-mono bg-surface-container text-on-surface border border-outline-variant/30">
                {lifecycle}
              </span>
              {data.source_mode && (
                <span className="px-2 py-0.5 rounded text-[10px] font-mono bg-surface-container-highest text-on-surface-variant">
                  mode={data.source_mode}
                </span>
              )}
            </div>
            <button onClick={onClose} className="p-1 rounded hover:bg-surface-container text-on-surface-variant cursor-pointer">
              <span className="material-symbols-outlined text-[20px]">close</span>
            </button>
          </div>

          <h2 className="font-headline-lg text-lg font-bold text-on-surface">
            {data.structure_name || data.structure_id} — {data.detector_id || 'detector'} ({data.localized_defect_node || 'system-wide'})
          </h2>
          <div className="flex flex-wrap gap-x-5 gap-y-1 mt-2 text-xs text-on-surface-variant font-mono">
            <span>structure={data.structure_id}</span>
            <span>occurrences={data.occurrence_count ?? 1}</span>
            <span>first_seen={data.first_seen || data.created_at || '—'}</span>
            <span>last_seen={data.last_seen || '—'}</span>
            {cov.score !== undefined && cov.tau !== undefined && (
              <span>score={Number(cov.score).toFixed(4)} / tau={Number(cov.tau).toFixed(4)}</span>
            )}
          </div>
        </div>

        {/* ── Scrollable Body ── */}
        <div className="flex-1 overflow-y-auto p-5 space-y-5">
          {loading && <div className="text-xs text-primary font-mono">Loading alert audit detail...</div>}
          {actionMsg && (
            <div className={`px-3 py-2 rounded-lg text-xs border ${
              actionMsg.type === 'error' ? 'bg-error/10 border-error/40 text-error' : 'bg-tertiary/10 border-tertiary/40 text-tertiary'
            }`}>
              {actionMsg.text}
            </div>
          )}

          {/* Coverage & Environmental Limits Banner */}
          <div className="grid grid-cols-1 md:grid-cols-3 gap-3">
            <div className="p-3 rounded-xl bg-surface-container border border-outline-variant/30 text-xs">
              <div className="text-[10px] uppercase text-on-surface-variant font-label-caps">Calibrated Temperature Range</div>
              <div className="font-mono text-on-surface mt-1">
                {tMin !== null && tMin !== undefined && tMax !== null && tMax !== undefined
                  ? `${tMin} °C to ${tMax} °C`
                  : 'Not recorded'}
              </div>
              {curTemp !== null && curTemp !== undefined && (
                <div className={`text-[11px] font-mono mt-1 ${inRange === false ? 'text-error' : 'text-on-surface-variant'}`}>
                  Current: {curTemp} °C {inRange === false ? '(OUT OF CALIBRATED RANGE)' : ''}
                </div>
              )}
            </div>

            <div className="p-3 rounded-xl bg-surface-container border border-outline-variant/30 text-xs">
              <div className="text-[10px] uppercase text-on-surface-variant font-label-caps">24h Signal Availability</div>
              <div className="font-mono text-on-surface mt-1">
                {availPct !== null && availPct !== undefined ? `${availPct}%` : 'Not recorded'}
              </div>
              {availPct !== null && availPct !== undefined && Number(availPct) < 80 && (
                <div className="text-[11px] text-warning font-semibold mt-1">
                  Low telemetry coverage (&lt; 80%): interpret anomaly conservatively.
                </div>
              )}
            </div>

            <div className="p-3 rounded-xl bg-surface-container border border-outline-variant/30 text-xs">
              <div className="text-[10px] uppercase text-on-surface-variant font-label-caps">Suppression / Condition State</div>
              <div className="font-mono text-on-surface mt-1">
                condition_cleared={String(Boolean(data.condition_cleared))}
              </div>
              {data.suppressed_reason && (
                <div className="text-[11px] text-warning font-mono mt-1">suppressed: {data.suppressed_reason}</div>
              )}
            </div>
          </div>

          {/* Per-Sensor / Feature Snapshot */}
          <div className="p-4 rounded-xl bg-surface-container border border-outline-variant/30">
            <h3 className="font-headline-sm text-sm font-semibold text-on-surface mb-2">Recorded Node & Residual Evidence</h3>
            {nodeRows.length > 0 ? (
              <div className="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-3 gap-2">
                {nodeRows.map(([name, info]) => (
                  <div key={name} className="p-2.5 rounded-lg bg-surface-container-low border border-outline-variant/20 text-xs font-mono">
                    <div className="font-semibold text-on-surface truncate">{name}</div>
                    <div className="text-on-surface-variant text-[11px] mt-0.5">
                      {info.mse !== undefined || info.ratio !== undefined
                        ? `mse=${info.mse !== undefined ? Number(info.mse).toFixed(6) : '—'} | ratio=${info.ratio !== undefined ? Number(info.ratio).toFixed(2) : '—'}`
                        : info.hz !== undefined || info.residual_hz !== undefined
                          ? `hz=${info.hz !== undefined ? Number(info.hz).toFixed(4) : '—'} | res=${info.residual_hz !== undefined ? Number(info.residual_hz).toFixed(5) : '—'}`
                          : Object.entries(info).map(([ik, iv]) => `${ik}=${iv}`).join(' | ')}
                    </div>
                  </div>
                ))}
              </div>
            ) : (
              <pre className="text-[11px] font-mono text-on-surface-variant overflow-x-auto bg-surface-container-lowest p-3 rounded-lg">
                {JSON.stringify(nodes, null, 2)}
              </pre>
            )}
          </div>

          {/* Evidence Window Time-Series (evidence_series) */}
          <div className="p-4 rounded-xl bg-surface-container border border-outline-variant/30">
            <h3 className="font-headline-sm text-sm font-semibold text-on-surface mb-2">
              Evidence Window Time-Series ({detSeries.length} detector pts · {freqSeries.length} modal pts)
            </h3>
            {detSeries.length > 0 || freqSeries.length > 0 ? (
              <div className="space-y-3">
                {detSeries.length > 0 && (() => {
                  const vals = detSeries.map(d => Number(d.score || 0));
                  const taus = detSeries.map(d => d.tau).filter(v => v !== null && v !== undefined).map(Number);
                  const maxVal = Math.max(...vals, ...(taus.length ? taus : [0]), 1e-6);
                  const w = 520;
                  const h = 72;
                  const pts = detSeries.map((d, i) => {
                    const x = detSeries.length === 1 ? w / 2 : (i / (detSeries.length - 1)) * (w - 16) + 8;
                    const y = h - 8 - (Number(d.score || 0) / maxVal) * (h - 16);
                    return `${x.toFixed(1)},${y.toFixed(1)}`;
                  }).join(' ');
                  const tauRef = taus.length ? taus[taus.length - 1] : null;
                  const tauY = tauRef !== null ? h - 8 - (tauRef / maxVal) * (h - 16) : null;
                  return (
                    <div className="p-2.5 rounded-lg bg-surface-container-lowest border border-outline-variant/20">
                      <div className="flex justify-between text-[11px] font-mono text-on-surface-variant mb-1">
                        <span>Detector Score Trajectory ({detSeries[0]?.detector_id || 'spectral_tracking'})</span>
                        <span>peak={Math.max(...vals).toFixed(3)}{tauRef !== null ? ` · tau=${tauRef.toFixed(3)}` : ''}</span>
                      </div>
                      <svg viewBox={`0 0 ${w} ${h}`} className="w-full h-20">
                        {tauY !== null && (
                          <line x1="8" y1={tauY.toFixed(1)} x2={w - 8} y2={tauY.toFixed(1)} stroke="#f59e0b" strokeDasharray="4 3" strokeWidth="1.5" />
                        )}
                        <polyline fill="none" stroke="#ef4444" strokeWidth="2" points={pts} />
                        {detSeries.map((d, i) => {
                          const x = detSeries.length === 1 ? w / 2 : (i / (detSeries.length - 1)) * (w - 16) + 8;
                          const y = h - 8 - (Number(d.score || 0) / maxVal) * (h - 16);
                          return <circle key={i} cx={x.toFixed(1)} cy={y.toFixed(1)} r="3" fill={d.state === 'CRITICAL' ? '#ef4444' : '#38bdf8'} />;
                        })}
                      </svg>
                    </div>
                  );
                })()}
                <div className="grid grid-cols-1 sm:grid-cols-2 gap-2 text-[11px] font-mono max-h-36 overflow-y-auto">
                  {detSeries.slice(-6).map((d, idx) => (
                    <div key={idx} className="p-2 rounded bg-surface-container-low border border-outline-variant/20 flex justify-between">
                      <span>{d.detector_id} [{d.state}]</span>
                      <span>score={Number(d.score).toFixed(4)}</span>
                    </div>
                  ))}
                  {freqSeries.slice(-6).map((f, idx) => (
                    <div key={`f-${idx}`} className="p-2 rounded bg-surface-container-low border border-outline-variant/20 flex justify-between">
                      <span>{f.mode} @ {f.temp_c !== null && f.temp_c !== undefined ? `${Number(f.temp_c).toFixed(1)}°C` : '—'}</span>
                      <span>{Number(f.hz).toFixed(4)} Hz</span>
                    </div>
                  ))}
                </div>
              </div>
            ) : (
              <div className="text-xs text-on-surface-variant">No time-series points recorded inside evidence window.</div>
            )}
          </div>

          {/* Audit History Timeline */}
          <div className="p-4 rounded-xl bg-surface-container border border-outline-variant/30">
            <h3 className="font-headline-sm text-sm font-semibold text-on-surface mb-2">
              Immutable Audit History ({history.length})
            </h3>
            {history.length > 0 ? (
              <div className="space-y-2 max-h-48 overflow-y-auto">
                {history.map(h => {
                  const hid = h.id ?? h.history_id;
                  const hTs = h.created_at || h.changed_at;
                  return (
                    <div key={hid} className="p-2.5 rounded-lg bg-surface-container-low border border-outline-variant/20 text-xs flex flex-wrap justify-between gap-2">
                      <div>
                        <span className="font-mono font-semibold text-primary">
                          {h.from_status || 'NEW'} → {h.to_status}
                        </span>
                        {h.reason && <span className="text-on-surface ml-2">({h.reason})</span>}
                        <div className="text-[11px] text-on-surface-variant font-mono">actor={h.actor}</div>
                      </div>
                      <span className="text-[11px] font-mono text-on-surface-variant">
                        {hTs ? new Date(hTs).toLocaleString() : '—'}
                      </span>
                    </div>
                  );
                })}
              </div>
            ) : (
              <div className="text-xs text-on-surface-variant">No Stage 7 history entries for this record (legacy migrated row or initial creation).</div>
            )}
          </div>

          {/* Notification Delivery Jobs */}
          <div className="p-4 rounded-xl bg-surface-container border border-outline-variant/30">
            <h3 className="font-headline-sm text-sm font-semibold text-on-surface mb-2">
              Outbound Notification Jobs ({jobs.length})
            </h3>
            {jobs.length > 0 ? (
              <div className="space-y-1.5 max-h-40 overflow-y-auto text-xs font-mono">
                {jobs.map(j => {
                  const jid = j.id ?? j.job_id;
                  const rec = j.recipient_address || j.recipient || '—';
                  const kind = j.reason_tag || j.notification_kind || 'alert';
                  return (
                    <div key={jid} className="p-2 rounded bg-surface-container-low flex flex-wrap justify-between gap-2">
                      <span>
                        [{j.channel_type}] {rec} · {kind}
                      </span>
                      <span className={j.status === 'SENT' ? 'text-tertiary' : j.status === 'DEAD' || j.status === 'FAILED' ? 'text-error' : 'text-warning'}>
                        {j.status} (attempts={j.attempt_count}) {j.last_error ? `· ${j.last_error}` : ''}
                      </span>
                    </div>
                  );
                })}
              </div>
            ) : (
              <div className="text-xs text-on-surface-variant">No outbound notification jobs recorded.</div>
            )}
          </div>

          {/* False-Alarm Feedback Form */}
          {falseAlarmOpen && (
            <div className="p-4 rounded-xl bg-surface-container border border-warning/40 space-y-3">
              <div className="text-xs font-semibold text-warning">
                Mark as False Alarm (stored for human review only; does not alter detector calibration or thresholds)
              </div>
              <div className="grid grid-cols-1 sm:grid-cols-2 gap-3">
                <select
                  value={falseAlarmCode}
                  onChange={(e) => setFalseAlarmCode(e.target.value)}
                  className="px-3 py-2 rounded-lg bg-surface-container-low border border-outline-variant/40 text-xs text-on-surface"
                >
                  {FALSE_ALARM_REASONS.map(r => (
                    <option key={r} value={r}>{r}</option>
                  ))}
                </select>
                <input
                  type="text"
                  value={falseAlarmNote}
                  onChange={(e) => setFalseAlarmNote(e.target.value)}
                  placeholder="Optional operator observation..."
                  className="px-3 py-2 rounded-lg bg-surface-container-low border border-outline-variant/40 text-xs text-on-surface"
                />
              </div>
              <div className="flex justify-end gap-2">
                <button onClick={() => setFalseAlarmOpen(false)} className="px-3 py-1.5 rounded bg-surface-container-low text-xs cursor-pointer">
                  Cancel
                </button>
                <button
                  onClick={() => postAction('false-alarm', { reason_code: falseAlarmCode, note: falseAlarmNote || falseAlarmCode, actor: 'operator' })}
                  className="px-3 py-1.5 rounded bg-warning/20 text-warning border border-warning/40 text-xs font-semibold cursor-pointer"
                >
                  Confirm False Alarm
                </button>
              </div>
            </div>
          )}
        </div>

        {/* ── Footer Actions ── */}
        <div className="p-4 border-t border-outline-variant/30 bg-surface-container-low flex flex-wrap items-center justify-between gap-3">
          <div className="flex items-center gap-2">
            <input
              type="text"
              value={resolveNote}
              onChange={(e) => setResolveNote(e.target.value)}
              placeholder="Optional action/resolution note..."
              className="px-3 py-1.5 rounded bg-surface-container border border-outline-variant/40 text-xs text-on-surface w-56"
            />
          </div>

          <div className="flex flex-wrap items-center gap-2">
            <button onClick={onClose} className="px-3 py-1.5 rounded bg-surface-container text-xs font-semibold cursor-pointer">
              Close
            </button>
            {!data.acknowledged && lifecycle === 'OPEN' && (
              <button
                onClick={async () => {
                  await onAcknowledge?.(data.id);
                  await loadDetail();
                }}
                className="btn-primary text-xs"
              >
                Acknowledge
              </button>
            )}
            {(lifecycle === 'OPEN' || lifecycle === 'ACKNOWLEDGED' || lifecycle === 'REOPENED') && (
              <>
                <button
                  onClick={() => postAction('resolve', { note: resolveNote || 'Resolved by operator', actor: 'operator' })}
                  className="px-3 py-1.5 rounded bg-tertiary/15 hover:bg-tertiary/25 text-tertiary border border-tertiary/40 text-xs font-semibold cursor-pointer"
                >
                  Resolve
                </button>
                <button
                  onClick={() => setFalseAlarmOpen(!falseAlarmOpen)}
                  className="px-3 py-1.5 rounded bg-warning/15 hover:bg-warning/25 text-warning border border-warning/40 text-xs font-semibold cursor-pointer"
                >
                  False Alarm
                </button>
              </>
            )}
            {(lifecycle === 'RESOLVED' || lifecycle === 'FALSE_ALARM') && (
              <button
                onClick={() => postAction('reopen', { reason: resolveNote || 'Operator reopened', actor: 'operator' })}
                className="px-3 py-1.5 rounded bg-primary/15 hover:bg-primary/25 text-primary border border-primary/40 text-xs font-semibold cursor-pointer"
              >
                Reopen
              </button>
            )}
          </div>
        </div>
      </div>
    </div>
  );
}
