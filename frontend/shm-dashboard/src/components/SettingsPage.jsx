/**
 * SettingsPage.jsx
 * Stage 7 Notification Settings, Contacts, Write-Only Masked Channels,
 * Per-Structure Rules, Maintenance Windows (with Structural Suppression Warning),
 * and Outbox Delivery / Circuit Breaker Diagnostics.
 */

import React, { useState, useEffect, useCallback } from 'react';
import { apiFetch, canUser } from '../api/client';

export default function SettingsPage({ structures = [], activeStructureId = '', user = null }) {
  const isAdmin = canUser(user, 'admin');
  const canOperate = canUser(user, 'operate');
  const [selectedStructureId, setSelectedStructureId] = useState(
    activeStructureId || structures[0]?.structure_id || 'bridge_demo_01'
  );
  useEffect(() => {
    if (structures.length > 0 && !structures.some(s => s.structure_id === selectedStructureId)) {
      const valid = structures.find(s => s.structure_id === activeStructureId) || structures[0];
      if (valid) setSelectedStructureId(valid.structure_id);
    } else if (activeStructureId && structures.some(s => s.structure_id === activeStructureId)) {
      setSelectedStructureId(activeStructureId);
    }
  }, [activeStructureId, structures, selectedStructureId]);

  const [contacts, setContacts] = useState([]);
  const [channels, setChannels] = useState([]);
  const [rules, setRules] = useState([]);
  const [windows, setWindows] = useState([]);
  const [jobs, setJobs] = useState([]);
  const [toast, setToast] = useState(null);

  // New Contact Form
  const [contactName, setContactName] = useState('');
  const [contactRole, setContactRole] = useState('OPERATOR');
  const [contactEmail, setContactEmail] = useState('');
  const [contactSlack, setContactSlack] = useState('');

  // New Write-Only Masked Channel Form
  const [channelName, setChannelName] = useState('');
  const [channelType, setChannelType] = useState('EMAIL');
  const [channelHost, setChannelHost] = useState('');
  const [channelEnvVar, setChannelEnvVar] = useState('');
  const [channelSecretPlain, setChannelSecretPlain] = useState('');
  const [channelTestSink, setChannelTestSink] = useState(false);

  // Rule Form
  const [ruleClass, setRuleClass] = useState('STRUCTURAL');
  const [ruleMinSev, setRuleMinSev] = useState('WARNING');
  const [quietStart, setQuietStart] = useState('');
  const [quietEnd, setQuietEnd] = useState('');
  const [cooldownSec, setCooldownSec] = useState(1800);
  const [reminderSec, setReminderSec] = useState(1800);
  const [escalationSec, setEscalationSec] = useState(3600);
  const [selectedChannelId, setSelectedChannelId] = useState('');
  const [selectedContactId, setSelectedContactId] = useState('');

  // Maintenance Window Form
  const [mwTitle, setMwTitle] = useState('');
  const [mwReason, setMwReason] = useState('');
  const [mwStart, setMwStart] = useState('');
  const [mwEnd, setMwEnd] = useState('');
  const [mwSuppressStructural, setMwSuppressStructural] = useState(false);

  const loadAll = useCallback(async () => {
    try {
      const [cRes, chRes, jRes] = await Promise.all([
        apiFetch('/api/v1/contacts'),
        isAdmin ? apiFetch('/api/v1/channels') : Promise.resolve({ ok: false }),
        apiFetch('/api/v1/notifications?limit=25'),
      ]);
      if (cRes.ok) {
        const d = await cRes.json();
        setContacts(Array.isArray(d) ? d : (d.contacts || []));
      }
      if (chRes.ok) {
        const d = await chRes.json();
        setChannels(Array.isArray(d) ? d : (d.channels || []));
      }
      if (jRes.ok) {
        const jData = await jRes.json();
        setJobs(jData.items || jData.jobs || []);
      }
      if (selectedStructureId) {
        const [rRes, wRes] = await Promise.all([
          apiFetch(`/api/v1/structures/${selectedStructureId}/notification-rules`),
          apiFetch(`/api/v1/structures/${selectedStructureId}/maintenance-windows`),
        ]);
        if (rRes.ok) {
          const d = await rRes.json();
          setRules(Array.isArray(d) ? d : (d.rules || []));
        }
        if (wRes.ok) {
          const d = await wRes.json();
          setWindows(Array.isArray(d) ? d : (d.windows || []));
        }
      }
    } catch (err) {
      console.warn('Settings load warning:', err.message);
    }
  }, [selectedStructureId, isAdmin]);

  useEffect(() => {
    loadAll();
  }, [loadAll]);

  const showToast = (type, text) => {
    setToast({ type, text });
    setTimeout(() => setToast(null), 5000);
  };

  const handleCreateContact = async (e) => {
    e.preventDefault();
    if (!contactName.trim()) return;
    const res = await apiFetch('/api/v1/contacts', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        name: contactName.trim(),
        role: contactRole,
        email: contactEmail.trim() || null,
        slack_handle: contactSlack.trim() || null,
      }),
    });
    const data = await res.json();
    if (!res.ok) return showToast('error', data.detail || 'Failed creating contact');
    setContactName('');
    setContactEmail('');
    setContactSlack('');
    showToast('ok', `Contact '${data.name}' saved.`);
    loadAll();
  };

  const handleCreateChannel = async (e) => {
    e.preventDefault();
    if (!channelName.trim()) return;
    const res = await apiFetch('/api/v1/channels', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        name: channelName.trim(),
        channel_type: channelType,
        endpoint_or_host: channelHost.trim() || null,
        secret_env_var: channelEnvVar.trim() || null,
        secret_plaintext: channelSecretPlain.trim() || null,
        is_test_sink: channelTestSink,
      }),
    });
    const data = await res.json();
    if (!res.ok) return showToast('error', data.detail || 'Channel validation failed');
    setChannelName('');
    setChannelHost('');
    setChannelEnvVar('');
    setChannelSecretPlain('');
    showToast('ok', `Channel registered (masked: ${data.secret_ref || data.secret_masked || 'env/in-app'}).`);
    loadAll();
  };

  const handleTestSend = async (channelConfigId) => {
    const res = await apiFetch('/api/v1/contacts/test-send', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        channel_config_id: channelConfigId,
        recipient_email: contactEmail.trim() || undefined,
      }),
    });
    const data = await res.json();
    if (!res.ok) return showToast('error', data.detail || 'Test send rejected');
    showToast('ok', `Labelled [TEST] notification dispatched (status=${data.status}).`);
    loadAll();
  };

  const handleSaveRule = async (e) => {
    e.preventDefault();
    if (!selectedStructureId) return;
    const res = await apiFetch(`/api/v1/structures/${selectedStructureId}/notification-rules`, {
      method: 'PUT',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        alert_class: ruleClass,
        min_severity: ruleMinSev,
        recipient_contact_ids: selectedContactId ? [Number(selectedContactId)] : [],
        channel_config_ids: selectedChannelId ? [Number(selectedChannelId)] : [],
        quiet_hours_start: quietStart || null,
        quiet_hours_end: quietEnd || null,
        critical_overrides_quiet: true,
        cooldown_seconds: Number(cooldownSec),
        reminder_interval_seconds: Number(reminderSec),
        escalation_delay_seconds: Number(escalationSec),
        digest_only: ruleClass === 'ADVISORY',
      }),
    });
    const data = await res.json();
    if (!res.ok) return showToast('error', data.detail || 'Failed saving rule');
    showToast('ok', `Saved rule #${data.id ?? data.rule_id} for ${selectedStructureId} (${ruleClass}).`);
    loadAll();
  };

  const handleCreateWindow = async (e) => {
    e.preventDefault();
    if (!selectedStructureId || !mwTitle.trim() || !mwReason.trim() || !mwStart || !mwEnd) return;
    const res = await apiFetch(`/api/v1/structures/${selectedStructureId}/maintenance-windows`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        title: mwTitle.trim(),
        reason: mwReason.trim(),
        start_time: new Date(mwStart).toISOString(),
        end_time: new Date(mwEnd).toISOString(),
        suppress_structural: mwSuppressStructural,
        alert_classes: mwSuppressStructural
          ? ['STRUCTURAL', 'ADVISORY', 'MAINTENANCE']
          : ['ADVISORY', 'MAINTENANCE'],
      }),
    });
    const data = await res.json();
    if (!res.ok) return showToast('error', data.detail || 'Failed creating maintenance window');
    setMwTitle('');
    setMwReason('');
    setMwSuppressStructural(false);
    showToast('ok', `Maintenance window #${data.id ?? data.window_id} scheduled.`);
    loadAll();
  };

  const handleDeleteWindow = async (windowId) => {
    const res = await apiFetch(`/api/v1/structures/${selectedStructureId}/maintenance-windows/${windowId}`, {
      method: 'DELETE',
    });
    if (res.ok) {
      showToast('ok', `Cancelled maintenance window #${windowId}.`);
      loadAll();
    }
  };

  return (
    <div className="h-full overflow-y-auto p-6 flex flex-col gap-6 max-w-[1620px] mx-auto w-full">
      <div className="flex flex-wrap items-center justify-between gap-4">
        <div>
          <h1 className="font-headline-lg text-2xl font-bold text-on-surface tracking-tight flex items-center gap-2">
            <span className="material-symbols-outlined text-primary text-[24px]">tune</span>
            Notification Policy, Channels & Maintenance Windows
          </h1>
          <p className="font-body-sm text-xs text-on-surface-variant mt-0.5">
            Write-only secret channels, per-structure notification routing, maintenance suppression, and outbox health.
          </p>
        </div>

        <div className="flex items-center gap-2">
          <select
            aria-label="Target structure"
            value={selectedStructureId}
            onChange={(e) => setSelectedStructureId(e.target.value)}
            className="px-3 py-1.5 rounded-lg bg-surface-container border border-outline-variant/40 text-xs text-on-surface"
          >
            {structures.map(s => (
              <option key={s.structure_id} value={s.structure_id}>
                {s.name} ({s.structure_id})
              </option>
            ))}
          </select>
          <button onClick={loadAll} className="btn-ghost-cyan text-xs">
            <span className="material-symbols-outlined text-[16px]">refresh</span>
            <span>Reload</span>
          </button>
        </div>
      </div>

      {toast && (
        <div className={`px-4 py-2.5 rounded-lg border text-xs font-medium ${
          toast.type === 'error' ? 'bg-error/10 border-error/40 text-error' : 'bg-tertiary/10 border-tertiary/40 text-tertiary'
        }`}>
          {toast.text}
        </div>
      )}

      <div className="grid grid-cols-1 lg:grid-cols-2 gap-6">
        {/* ── Panel 1: Contacts & Write-Only Masked Channels ── */}
        <div className="p-5 rounded-xl bg-surface-container-low border border-outline-variant/30 space-y-5">
          <h2 className="font-headline-sm text-sm font-semibold text-on-surface border-b border-outline-variant/20 pb-2">
            Contacts & Write-Only Delivery Channels
          </h2>

          <form onSubmit={handleCreateContact} className="grid grid-cols-1 sm:grid-cols-2 gap-2.5">
            <input
              type="text"
              value={contactName}
              onChange={(e) => setContactName(e.target.value)}
              placeholder="Contact Name"
              className="px-3 py-1.5 rounded bg-surface-container border border-outline-variant/40 text-xs text-on-surface"
            />
            <select
              value={contactRole}
              onChange={(e) => setContactRole(e.target.value)}
              className="px-3 py-1.5 rounded bg-surface-container border border-outline-variant/40 text-xs text-on-surface"
            >
              <option value="OPERATOR">OPERATOR</option>
              <option value="STRUCTURAL_ENGINEER">STRUCTURAL_ENGINEER</option>
              <option value="OPS_TECH">OPS_TECH</option>
              <option value="ON_CALL_LEAD">ON_CALL_LEAD</option>
            </select>
            <input
              type="email"
              value={contactEmail}
              onChange={(e) => setContactEmail(e.target.value)}
              placeholder="Email address (optional)"
              className="px-3 py-1.5 rounded bg-surface-container border border-outline-variant/40 text-xs text-on-surface"
            />
            <div className="flex gap-2">
              <input
                type="text"
                value={contactSlack}
                onChange={(e) => setContactSlack(e.target.value)}
                placeholder="Slack handle (optional)"
                className="flex-1 px-3 py-1.5 rounded bg-surface-container border border-outline-variant/40 text-xs text-on-surface"
              />
              <button type="submit" className="btn-primary text-xs px-3">Add Contact</button>
            </div>
          </form>

          <div className="space-y-1.5 max-h-36 overflow-y-auto text-xs">
            {contacts.map(c => {
              const cid = c.id ?? c.contact_id;
              return (
                <div key={cid} className="p-2 rounded bg-surface-container flex justify-between items-center">
                  <span className="font-medium text-on-surface">
                    #{cid} {c.name} <span className="text-on-surface-variant font-mono">[{c.role}]</span>
                  </span>
                  <span className="font-mono text-[11px] text-on-surface-variant">{c.email || c.slack_handle || '—'}</span>
                </div>
              );
            })}
          </div>

          <form onSubmit={handleCreateChannel} className="space-y-2.5 pt-3 border-t border-outline-variant/20">
            <div className="text-xs font-semibold text-on-surface">Register Delivery Channel (Secrets Encrypted / Masked)</div>
            <div className="grid grid-cols-1 sm:grid-cols-2 gap-2">
              <input
                type="text"
                value={channelName}
                onChange={(e) => setChannelName(e.target.value)}
                placeholder="Channel Name (e.g. Ops Webhook)"
                className="px-3 py-1.5 rounded bg-surface-container border border-outline-variant/40 text-xs text-on-surface"
              />
              <select
                value={channelType}
                onChange={(e) => setChannelType(e.target.value)}
                className="px-3 py-1.5 rounded bg-surface-container border border-outline-variant/40 text-xs text-on-surface"
              >
                <option value="EMAIL">EMAIL</option>
                <option value="MAILPIT">MAILPIT (Test SMTP)</option>
                <option value="SLACK">SLACK</option>
                <option value="WEBHOOK">WEBHOOK (HTTPS + HMAC)</option>
                <option value="IN_APP">IN_APP</option>
              </select>
              <input
                type="text"
                value={channelHost}
                onChange={(e) => setChannelHost(e.target.value)}
                placeholder="Endpoint URL or SMTP Host"
                className="px-3 py-1.5 rounded bg-surface-container border border-outline-variant/40 text-xs text-on-surface"
              />
              <input
                type="text"
                value={channelEnvVar}
                onChange={(e) => setChannelEnvVar(e.target.value)}
                placeholder="Env var name (e.g. SLACK_WEBHOOK_URL)"
                className="px-3 py-1.5 rounded bg-surface-container border border-outline-variant/40 text-xs text-on-surface"
              />
              <input
                type="password"
                value={channelSecretPlain}
                onChange={(e) => setChannelSecretPlain(e.target.value)}
                placeholder="Or paste write-only secret / URL"
                className="px-3 py-1.5 rounded bg-surface-container border border-outline-variant/40 text-xs text-on-surface"
              />
              <div className="flex items-center justify-between gap-2">
                <label className="flex items-center gap-1.5 text-xs text-on-surface cursor-pointer">
                  <input type="checkbox" checked={channelTestSink} onChange={(e) => setChannelTestSink(e.target.checked)} />
                  <span>Test sink</span>
                </label>
                <button type="submit" className="btn-primary text-xs px-3">Add Channel</button>
              </div>
            </div>
          </form>

          <div className="space-y-1.5 max-h-40 overflow-y-auto text-xs">
            {channels.map(ch => {
              const chid = ch.id ?? ch.channel_config_id;
              const secMask = ch.secret_ref || ch.secret_masked || 'none';
              return (
                <div key={chid} className="p-2 rounded bg-surface-container flex justify-between items-center gap-2">
                  <div className="min-w-0">
                    <span className="font-semibold text-on-surface">[{ch.channel_type}] {ch.name}</span>
                    <div className="font-mono text-[10px] text-on-surface-variant truncate">
                      secret={secMask} {ch.circuit_state !== 'CLOSED' ? `· CIRCUIT=${ch.circuit_state}` : ''}
                    </div>
                  </div>
                  <button
                    type="button"
                    onClick={() => handleTestSend(chid)}
                    className="px-2.5 py-1 rounded bg-primary/15 text-primary border border-primary/30 text-[11px] font-semibold cursor-pointer"
                  >
                    Test
                  </button>
                </div>
              );
            })}
          </div>
        </div>

        {/* ── Panel 2: Rules & Maintenance Windows ── */}
        <div className="space-y-6">
          <div className="p-5 rounded-xl bg-surface-container-low border border-outline-variant/30 space-y-4">
            <h2 className="font-headline-sm text-sm font-semibold text-on-surface border-b border-outline-variant/20 pb-2">
              Per-Structure Notification Rules ({selectedStructureId})
            </h2>

            <form onSubmit={handleSaveRule} className="grid grid-cols-2 sm:grid-cols-3 gap-2.5 text-xs">
              <select value={ruleClass} onChange={(e) => setRuleClass(e.target.value)} className="px-2.5 py-1.5 rounded bg-surface-container border border-outline-variant/40 text-on-surface">
                <option value="STRUCTURAL">STRUCTURAL</option>
                <option value="ADVISORY">ADVISORY</option>
                <option value="MAINTENANCE">MAINTENANCE</option>
              </select>
              <select value={ruleMinSev} onChange={(e) => setRuleMinSev(e.target.value)} className="px-2.5 py-1.5 rounded bg-surface-container border border-outline-variant/40 text-on-surface">
                <option value="INFO">INFO+</option>
                <option value="WARNING">WARNING+</option>
                <option value="CRITICAL">CRITICAL</option>
              </select>
              <select value={selectedContactId} onChange={(e) => setSelectedContactId(e.target.value)} className="px-2.5 py-1.5 rounded bg-surface-container border border-outline-variant/40 text-on-surface">
                <option value="">All contacts</option>
                {contacts.map(c => <option key={c.id ?? c.contact_id} value={c.id ?? c.contact_id}>{c.name}</option>)}
              </select>
              <select value={selectedChannelId} onChange={(e) => setSelectedChannelId(e.target.value)} className="px-2.5 py-1.5 rounded bg-surface-container border border-outline-variant/40 text-on-surface">
                <option value="">Default channels</option>
                {channels.map(ch => <option key={ch.id ?? ch.channel_config_id} value={ch.id ?? ch.channel_config_id}>{ch.name}</option>)}
              </select>
              <input type="text" value={quietStart} onChange={(e) => setQuietStart(e.target.value)} placeholder="Quiet Start (22:00)" className="px-2.5 py-1.5 rounded bg-surface-container border border-outline-variant/40 text-on-surface" />
              <input type="text" value={quietEnd} onChange={(e) => setQuietEnd(e.target.value)} placeholder="Quiet End (06:00)" className="px-2.5 py-1.5 rounded bg-surface-container border border-outline-variant/40 text-on-surface" />
              <input type="number" value={cooldownSec} onChange={(e) => setCooldownSec(e.target.value)} title="Cooldown seconds" className="px-2.5 py-1.5 rounded bg-surface-container border border-outline-variant/40 text-on-surface font-mono" />
              <input type="number" value={reminderSec} onChange={(e) => setReminderSec(e.target.value)} title="Reminder seconds" className="px-2.5 py-1.5 rounded bg-surface-container border border-outline-variant/40 text-on-surface font-mono" />
              <button type="submit" className="btn-primary text-xs">Save Rule</button>
            </form>

            <div className="space-y-1.5 max-h-32 overflow-y-auto text-xs font-mono">
              {rules.length === 0 ? (
                <div className="text-on-surface-variant">Using unvalidated policy defaults (no field data).</div>
              ) : rules.map(r => (
                <div key={r.id ?? r.rule_id} className="p-2 rounded bg-surface-container flex justify-between">
                  <span>{r.alert_class} (&ge;{r.min_severity}) {r.digest_only ? '[DIGEST]' : ''}</span>
                  <span className="text-on-surface-variant">cooldown={r.cooldown_seconds}s quiet={r.quiet_hours_start || 'none'}-{r.quiet_hours_end || 'none'}</span>
                </div>
              ))}
            </div>
          </div>

          <div className="p-5 rounded-xl bg-surface-container-low border border-outline-variant/30 space-y-4">
            <h2 className="font-headline-sm text-sm font-semibold text-on-surface border-b border-outline-variant/20 pb-2">
              Maintenance Windows ({selectedStructureId})
            </h2>

            {mwSuppressStructural && (
              <div className="p-3 rounded-lg bg-error/15 border border-error/40 text-error text-xs font-semibold">
                WARNING: Suppressing STRUCTURAL alerts will silence structural anomaly notifications during this window. Unsuppressed alerts are re-evaluated automatically at end_time.
              </div>
            )}

            <form onSubmit={handleCreateWindow} className="grid grid-cols-1 sm:grid-cols-2 gap-2.5 text-xs">
              <input type="text" value={mwTitle} onChange={(e) => setMwTitle(e.target.value)} placeholder="Window title (e.g. Sensor swap)" className="px-2.5 py-1.5 rounded bg-surface-container border border-outline-variant/40 text-on-surface" />
              <input type="text" value={mwReason} onChange={(e) => setMwReason(e.target.value)} placeholder="Reason (required)" className="px-2.5 py-1.5 rounded bg-surface-container border border-outline-variant/40 text-on-surface" />
              <input type="datetime-local" value={mwStart} onChange={(e) => setMwStart(e.target.value)} className="px-2.5 py-1.5 rounded bg-surface-container border border-outline-variant/40 text-on-surface" />
              <input type="datetime-local" value={mwEnd} onChange={(e) => setMwEnd(e.target.value)} className="px-2.5 py-1.5 rounded bg-surface-container border border-outline-variant/40 text-on-surface" />
              <label className="flex items-center gap-2 text-xs text-warning cursor-pointer">
                <input type="checkbox" checked={mwSuppressStructural} onChange={(e) => setMwSuppressStructural(e.target.checked)} />
                <span>Also suppress STRUCTURAL alerts (requires acknowledgement)</span>
              </label>
              <button type="submit" className="btn-primary text-xs">Schedule Window</button>
            </form>

            <div className="space-y-1.5 max-h-32 overflow-y-auto text-xs">
              {windows.map(w => {
                const wid = w.id ?? w.window_id;
                return (
                  <div key={wid} className="p-2 rounded bg-surface-container flex justify-between items-center gap-2">
                    <div>
                      <div className="font-semibold text-on-surface">
                        {w.title} {w.suppress_structural && <span className="text-error">[STRUCTURAL SUPPRESSED]</span>}
                      </div>
                      <div className="font-mono text-[10px] text-on-surface-variant">
                        [{w.start_time} .. {w.end_time}) · {w.reason}
                      </div>
                    </div>
                    <button onClick={() => handleDeleteWindow(wid)} className="p-1 text-outline hover:text-error cursor-pointer">
                      <span className="material-symbols-outlined text-[16px]">delete</span>
                    </button>
                  </div>
                );
              })}
            </div>
          </div>
        </div>
      </div>

      {/* ── Panel 3: Notification Outbox & Circuit Breakers ── */}
      <div className="p-5 rounded-xl bg-surface-container-low border border-outline-variant/30 space-y-3">
        <h2 className="font-headline-sm text-sm font-semibold text-on-surface">
          Recent Outbound Notification Jobs ({jobs.length})
        </h2>
        <div className="overflow-x-auto max-h-56 overflow-y-auto">
          <table className="data-table text-xs">
            <thead>
              <tr>
                <th>Job</th>
                <th>Kind</th>
                <th>Class</th>
                <th>Channel</th>
                <th>Recipient</th>
                <th>Status</th>
                <th>Attempts</th>
                <th>Error</th>
              </tr>
            </thead>
            <tbody>
              {jobs.map(j => {
                const jid = j.id ?? j.job_id;
                const kind = j.reason_tag || j.notification_kind || 'alert';
                const rec = j.recipient_address || j.recipient || '—';
                const lastErr = j.last_error || (Array.isArray(j.attempts) && j.attempts.length > 0 ? j.attempts[j.attempts.length - 1].error_message : null);
                return (
                  <tr key={jid}>
                    <td className="font-mono">#{jid}</td>
                    <td className="font-mono">{kind}</td>
                    <td className="font-mono">{j.alert_class || '—'}</td>
                    <td className="font-mono">{j.channel_type}</td>
                    <td className="font-mono">{rec}</td>
                    <td className={j.status === 'SENT' ? 'text-tertiary font-semibold' : (j.status === 'FAILED' || j.status === 'DEAD') ? 'text-error font-semibold' : 'text-warning'}>
                      {j.status}
                    </td>
                    <td className="font-mono">{j.attempt_count}</td>
                    <td className="font-mono text-error">{lastErr || '—'}</td>
                  </tr>
                );
              })}
              {jobs.length === 0 && (
                <tr><td colSpan={8} className="text-center text-on-surface-variant py-4">No notification delivery jobs logged yet.</td></tr>
              )}
            </tbody>
          </table>
        </div>
      </div>
    </div>
  );
}
