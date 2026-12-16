import React, { useState, useEffect, useCallback, useMemo } from 'react';
import { apiFetch, canUser } from '../api/client';

const RANGE_OPTIONS = [
  { key: '1h', label: '1 Hour', hours: 1, agg: 'raw' },
  { key: '6h', label: '6 Hours', hours: 6, agg: '5m' },
  { key: '24h', label: '24 Hours', hours: 24, agg: '5m' },
  { key: '7d', label: '7 Days', hours: 24 * 7, agg: '1h' },
  { key: '30d', label: '30 Days', hours: 24 * 30, agg: '1d' },
  {
    key: 'kw51_jan19',
    label: 'KW51 Jan 2019',
    fromIso: '2019-01-01T00:00:00Z',
    toIso: '2019-02-01T00:00:00Z',
    agg: '1h',
  },
];

export default function HistoryView({ structureId, user = null }) {
  const canStructural = canUser(user, 'structural_history');
  const [rangeKey, setRangeKey] = useState('24h');
  const [loading, setLoading] = useState(false);
  const [frequencies, setFrequencies] = useState([]);
  const [residuals, setResiduals] = useState([]);
  const [events, setEvents] = useState([]);
  const [aggUsed, setAggUsed] = useState('5m');
  const [selectedMode, setSelectedMode] = useState('');

  const rangeCfg = useMemo(
    () => RANGE_OPTIONS.find((r) => r.key === rangeKey) || RANGE_OPTIONS[2],
    [rangeKey]
  );

  const fetchHistory = useCallback(async () => {
    if (!structureId) return;
    setLoading(true);
    const toDt = rangeCfg.toIso ? new Date(rangeCfg.toIso) : new Date();
    const fromDt = rangeCfg.fromIso
      ? new Date(rangeCfg.fromIso)
      : new Date(toDt.getTime() - rangeCfg.hours * 3600 * 1000);
    const qs = `from=${encodeURIComponent(fromDt.toISOString())}&to=${encodeURIComponent(toDt.toISOString())}`;

    try {
      const [freqRes, resRes, evRes] = await Promise.all([
        canStructural ? apiFetch(`/api/v1/structures/${structureId}/frequencies?${qs}&agg=${rangeCfg.agg}`) : Promise.resolve({ ok: false }),
        canStructural ? apiFetch(`/api/v1/structures/${structureId}/residuals?${qs}&agg=${rangeCfg.agg}`) : Promise.resolve({ ok: false }),
        apiFetch(`/api/v1/structures/${structureId}/events?${qs}`),
      ]);

      if (freqRes.ok) {
        const fd = await freqRes.json();
        setFrequencies(fd.items || []);
        setAggUsed(fd.agg || rangeCfg.agg);
      }
      if (resRes.ok) {
        const rd = await resRes.json();
        setResiduals(rd.items || []);
      }
      if (evRes.ok) {
        const ed = await evRes.json();
        setEvents(ed.items || []);
      }
    } catch (err) {
      console.warn('History fetch notice:', err.message);
    } finally {
      setLoading(false);
    }
  }, [structureId, rangeCfg, canStructural]);

  useEffect(() => {
    fetchHistory();
  }, [fetchHistory]);

  const modes = useMemo(() => {
    const set = new Set(frequencies.map((f) => f.mode_name).filter(Boolean));
    return Array.from(set);
  }, [frequencies]);

  useEffect(() => {
    if (modes.length > 0 && (!selectedMode || !modes.includes(selectedMode))) {
      setSelectedMode(modes[0]);
    }
  }, [modes, selectedMode]);

  const modePoints = useMemo(
    () => frequencies.filter((f) => !selectedMode || f.mode_name === selectedMode),
    [frequencies, selectedMode]
  );

  // Build Frequency vs Time SVG Path + Expected Band + Events Ribbon
  const freqChart = useMemo(() => {
    const pts = modePoints.filter((p) => p.frequency_hz != null);
    if (pts.length === 0) return null;
    const W = 720;
    const H = 180;
    const vals = pts.map((p) => p.frequency_hz);
    const minV = Math.min(...vals) - 0.03;
    const maxV = Math.max(...vals) + 0.03;
    const span = Math.max(1e-4, maxV - minV);

    const coords = [];
    const upperCoords = [];
    const lowerCoords = [];
    pts.forEach((p, i) => {
      const x = (i / Math.max(1, pts.length - 1)) * W;
      const y = H - ((p.frequency_hz - minV) / span) * (H - 30) - 18;
      const lo = p.freq_min ?? p.frequency_hz - 0.015;
      const hi = p.freq_max ?? p.frequency_hz + 0.015;
      const yHi = H - ((hi - minV) / span) * (H - 30) - 18;
      const yLo = H - ((lo - minV) / span) * (H - 30) - 18;
      coords.push(`${x.toFixed(1)},${y.toFixed(1)}`);
      upperCoords.push(`${x.toFixed(1)},${yHi.toFixed(1)}`);
      lowerCoords.unshift(`${x.toFixed(1)},${yLo.toFixed(1)}`);
    });

    const tStart = new Date(pts[0].time).getTime();
    const tEnd = new Date(pts[pts.length - 1].time).getTime();
    const tSpan = Math.max(1, tEnd - tStart);
    const eventMarkers = events.map((ev) => {
      const tEv = new Date(ev.started_at).getTime();
      const x = Math.max(2, Math.min(W - 4, ((tEv - tStart) / tSpan) * W));
      return { x, severity: ev.severity, type: ev.type, summary: ev.summary };
    });

    return {
      W,
      H,
      minV,
      maxV,
      path: `M ${coords.join(' L ')}`,
      bandPath: `M ${upperCoords.join(' L ')} L ${lowerCoords.join(' L ')} Z`,
      eventMarkers,
      count: pts.length,
    };
  }, [modePoints, events]);

  // Build Residual Score vs Time SVG Path
  const resChart = useMemo(() => {
    const pts = residuals.filter((p) => p.score != null);
    if (pts.length === 0) return null;
    const W = 720;
    const H = 140;
    const vals = pts.map((p) => p.score);
    const maxV = Math.max(1.0, ...vals) * 1.1;

    const coords = pts.map((p, i) => {
      const x = (i / Math.max(1, pts.length - 1)) * W;
      const y = H - (p.score / maxV) * (H - 20) - 10;
      return `${x.toFixed(1)},${y.toFixed(1)}`;
    });
    return { W, H, maxV, path: `M ${coords.join(' L ')}`, count: pts.length };
  }, [residuals]);

  // Build Frequency vs Temperature Scatter points (colored by period: early=cyan, late=amber)
  const scatterPoints = useMemo(() => {
    const pts = modePoints.filter((p) => p.frequency_hz != null && p.temperature_c != null);
    if (pts.length === 0) return [];
    const W = 360;
    const H = 200;
    const temps = pts.map((p) => p.temperature_c);
    const freqs = pts.map((p) => p.frequency_hz);
    const minT = Math.min(...temps) - 1;
    const maxT = Math.max(...temps) + 1;
    const minF = Math.min(...freqs) - 0.02;
    const maxF = Math.max(...freqs) + 0.02;

    return pts.map((p, idx) => {
      const x = ((p.temperature_c - minT) / Math.max(0.1, maxT - minT)) * (W - 30) + 15;
      const y = H - ((p.frequency_hz - minF) / Math.max(1e-4, maxF - minF)) * (H - 30) - 15;
      const late = idx >= pts.length / 2;
      return { x, y, late, f: p.frequency_hz, t: p.temperature_c };
    });
  }, [modePoints]);

  return (
    <div className="p-6 space-y-6 max-w-7xl mx-auto">
      {/* Header Controls */}
      <div className="flex flex-wrap items-center justify-between gap-4 bg-surface-container p-4 rounded-xl border border-outline-variant/20">
        <div>
          <h2 className="font-headline-sm text-lg font-bold text-on-surface">
            Historical Telemetry &amp; Thermal Compensation ({structureId})
          </h2>
          <p className="text-xs text-on-surface-variant">
            TimescaleDB Continuous Aggregates (<span className="font-mono text-primary">{aggUsed}</span> bucket resolution)
          </p>
        </div>

        <div className="flex items-center gap-2">
          {modes.length > 0 && (
            <select
              value={selectedMode}
              onChange={(e) => setSelectedMode(e.target.value)}
              className="bg-surface-container-high text-on-surface text-xs px-3 py-1.5 rounded border border-outline-variant/30"
            >
              {modes.map((m) => (
                <option key={m} value={m}>{m}</option>
              ))}
            </select>
          )}
          <div className="flex bg-surface-container-high rounded p-0.5 border border-outline-variant/20">
            {RANGE_OPTIONS.map((opt) => (
              <button
                key={opt.key}
                onClick={() => setRangeKey(opt.key)}
                className={`px-3 py-1 rounded text-xs font-medium transition-colors cursor-pointer ${
                  rangeKey === opt.key
                    ? 'bg-primary text-on-primary shadow-sm'
                    : 'text-on-surface-variant hover:text-on-surface'
                }`}
              >
                {opt.label}
              </button>
            ))}
          </div>
          <button
            onClick={fetchHistory}
            disabled={loading}
            className="px-3 py-1.5 rounded bg-surface-container-highest text-xs text-on-surface hover:bg-primary/20 cursor-pointer"
          >
            {loading ? 'Loading...' : 'Refresh'}
          </button>
        </div>
      </div>

      {/* Charts Grid */}
      <div className="grid grid-cols-1 lg:grid-cols-3 gap-6">
        {/* Left 2 Columns: Frequency + Residual Time Series */}
        <div className="lg:col-span-2 space-y-6">
          <div className="bg-surface-container p-4 rounded-xl border border-outline-variant/20">
            <div className="flex items-center justify-between mb-2">
              <span className="text-xs font-semibold uppercase tracking-wider text-on-surface-variant">
                Natural Frequency vs. Time ({selectedMode || 'All Modes'})
              </span>
              {freqChart && (
                <span className="text-[11px] font-mono text-on-surface-variant">
                  {freqChart.minV.toFixed(3)} – {freqChart.maxV.toFixed(3)} Hz ({freqChart.count} pts)
                </span>
              )}
            </div>
            {freqChart ? (
              <svg viewBox={`0 0 ${freqChart.W} ${freqChart.H}`} className="w-full h-44 bg-surface-container-lowest rounded">
                <path d={freqChart.bandPath} fill="#38bdf8" fillOpacity="0.14" stroke="none" />
                <path d={freqChart.path} fill="none" stroke="#38bdf8" strokeWidth="2" />
                {/* State / Events Ribbon */}
                <rect x="0" y={freqChart.H - 10} width={freqChart.W} height="10" fill="#0f172a" fillOpacity="0.6" />
                {freqChart.eventMarkers.map((m, idx) => (
                  <rect
                    key={idx}
                    x={m.x}
                    y={freqChart.H - 10}
                    width="4"
                    height="10"
                    fill={m.severity === 'CRITICAL' ? '#ef4444' : m.severity === 'WARNING' ? '#f59e0b' : '#38bdf8'}
                  >
                    <title>{`${m.type} (${m.severity}): ${m.summary}`}</title>
                  </rect>
                ))}
              </svg>
            ) : (
              <div className="h-44 flex items-center justify-center text-xs text-on-surface-variant bg-surface-container-lowest rounded">
                No frequency estimates stored in selected time window.
              </div>
            )}
          </div>

          <div className="bg-surface-container p-4 rounded-xl border border-outline-variant/20">
            <div className="flex items-center justify-between mb-2">
              <span className="text-xs font-semibold uppercase tracking-wider text-on-surface-variant">
                Temperature-Compensated Residual Score
              </span>
              {resChart && (
                <span className="text-[11px] font-mono text-on-surface-variant">
                  Peak: {resChart.maxV.toFixed(2)} ({resChart.count} pts)
                </span>
              )}
            </div>
            {resChart ? (
              <svg viewBox={`0 0 ${resChart.W} ${resChart.H}`} className="w-full h-36 bg-surface-container-lowest rounded">
                <path d={resChart.path} fill="none" stroke="#a78bfa" strokeWidth="2" />
              </svg>
            ) : (
              <div className="h-36 flex items-center justify-center text-xs text-on-surface-variant bg-surface-container-lowest rounded">
                No detector residuals stored in selected time window.
              </div>
            )}
          </div>
        </div>

        {/* Right Column: Frequency vs Temperature Scatter */}
        <div className="bg-surface-container p-4 rounded-xl border border-outline-variant/20 flex flex-col">
          <div className="mb-2">
            <span className="text-xs font-semibold uppercase tracking-wider text-on-surface-variant">
              Frequency vs. Temperature Scatter
            </span>
            <p className="text-[11px] text-on-surface-variant">
              Early window (<span className="text-cyan-400">Cyan</span>) vs. Late window (<span className="text-amber-400">Amber</span>)
            </p>
          </div>
          {scatterPoints.length > 0 ? (
            <svg viewBox="0 0 360 200" className="w-full flex-1 bg-surface-container-lowest rounded">
              {scatterPoints.map((pt, idx) => (
                <circle
                  key={idx}
                  cx={pt.x}
                  cy={pt.y}
                  r="3"
                  fill={pt.late ? '#fbbf24' : '#22d3ee'}
                  fillOpacity="0.75"
                >
                  <title>{`${pt.t.toFixed(1)} °C : ${pt.f.toFixed(4)} Hz`}</title>
                </circle>
              ))}
            </svg>
          ) : (
            <div className="flex-1 min-h-48 flex items-center justify-center text-xs text-on-surface-variant bg-surface-container-lowest rounded">
              No paired frequency &amp; temperature samples available.
            </div>
          )}
        </div>
      </div>

      {/* Database Events List (Non-alert operational log) */}
      <div className="bg-surface-container p-4 rounded-xl border border-outline-variant/20">
        <h3 className="text-xs font-semibold uppercase tracking-wider text-on-surface-variant mb-3">
          System &amp; Structural Events Log ({events.length})
        </h3>
        {events.length > 0 ? (
          <div className="overflow-x-auto max-h-64">
            <table className="w-full text-left text-xs">
              <thead className="text-on-surface-variant border-b border-outline-variant/20">
                <tr>
                  <th className="py-2 pr-4">Started (UTC)</th>
                  <th className="py-2 pr-4">Type</th>
                  <th className="py-2 pr-4">Severity</th>
                  <th className="py-2 pr-4">Detector / Sensor</th>
                  <th className="py-2">Summary</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-outline-variant/10">
                {events.map((ev) => (
                  <tr key={ev.event_id} className="hover:bg-surface-container-high/40">
                    <td className="py-2 pr-4 font-mono text-[11px]">{ev.started_at}</td>
                    <td className="py-2 pr-4 font-semibold">{ev.type}</td>
                    <td className="py-2 pr-4">
                      <span className={`px-2 py-0.5 rounded text-[10px] font-bold ${
                        ev.severity === 'CRITICAL' ? 'bg-error/20 text-error' :
                        ev.severity === 'WARNING' ? 'bg-amber-500/20 text-amber-400' :
                        'bg-primary/20 text-primary'
                      }`}>
                        {ev.severity}
                      </span>
                    </td>
                    <td className="py-2 pr-4 font-mono text-[11px]">{ev.detector_id || ev.sensor_id || '—'}</td>
                    <td className="py-2 text-on-surface-variant">{ev.summary}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        ) : (
          <p className="text-xs text-on-surface-variant">No events recorded in the selected time window.</p>
        )}
      </div>
    </div>
  );
}
