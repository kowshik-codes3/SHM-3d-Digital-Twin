/**
 * SecurityAccountView.jsx
 * Stage 8 Account, MFA, Active Sessions, Org Members/Roles, API Keys (secret shown once),
 * Structure is_demo Audited Control, and Security Audit Log Console.
 */

import React, { useCallback, useEffect, useState } from 'react';
import { apiFetch, canUser } from '../api/client';

const ROLES = ['org_admin', 'engineer', 'maintenance', 'viewer'];

export default function SecurityAccountView({ user, structures = [], onUserChanged, onLoggedOut, onStructuresChanged }) {
  const isAdmin = canUser(user, 'admin');
  const userEmail = user?.user?.email || user?.email || 'n/a';
  const activeOrgId = user?.active_org_id || user?.org_id || 'default_org';
  const mfaEnabled = Boolean(user?.user?.mfa_enabled ?? user?.mfa_enabled);
  const [toast, setToast] = useState(null);

  // Self security state
  const [sessions, setSessions] = useState([]);
  const [mfaSetup, setMfaSetup] = useState(null);
  const [totpVerify, setTotpVerify] = useState('');
  const [disablePw, setDisablePw] = useState('');
  const [disableCode, setDisableCode] = useState('');
  const [recoveryCodesOnce, setRecoveryCodesOnce] = useState(null);

  // Admin IAM / API Keys / Audit state
  const [members, setMembers] = useState([]);
  const [invitations, setInvitations] = useState([]);
  const [apiKeys, setApiKeys] = useState([]);
  const [auditEvents, setAuditEvents] = useState([]);
  const [createdKeyOnce, setCreatedKeyOnce] = useState(null);

  // Invite form
  const [invEmail, setInvEmail] = useState('');
  const [invRole, setInvRole] = useState('viewer');
  const [invName, setInvName] = useState('');

  // API key form
  const [keyName, setKeyName] = useState('');
  const [keyStructure, setKeyStructure] = useState('');
  const [keyScopes, setKeyScopes] = useState('ingest');
  const [keyCidrs, setKeyCidrs] = useState('');
  const [keyTtlDays, setKeyTtlDays] = useState(90);

  const showNotice = (type, text) => {
    setToast({ type, text });
    setTimeout(() => setToast(null), 6000);
  };

  const loadData = useCallback(async () => {
    try {
      const sRes = await apiFetch('/auth/sessions');
      if (sRes.ok) {
        const d = await sRes.json();
        setSessions(d.sessions || []);
      }
      if (isAdmin) {
        const [mRes, iRes, kRes, aRes] = await Promise.all([
          apiFetch('/api/v1/orgs/members'),
          apiFetch('/api/v1/orgs/invitations'),
          apiFetch('/api/v1/api-keys'),
          apiFetch('/api/v1/security-audit?limit=40'),
        ]);
        if (mRes.ok) setMembers((await mRes.json()).members || []);
        if (iRes.ok) setInvitations((await iRes.json()).invitations || []);
        if (kRes.ok) setApiKeys((await kRes.json()).api_keys || []);
        if (aRes.ok) {
          const ad = await aRes.json();
          setAuditEvents(ad.items || ad.events || []);
        }
      }
    } catch (err) {
      console.warn('Security console load notice:', err.message);
    }
  }, [isAdmin]);

  useEffect(() => {
    loadData();
  }, [loadData]);

  const handleRevokeSession = async (sid) => {
    const res = await apiFetch(`/auth/sessions/${sid}`, { method: 'DELETE' });
    if (res.ok) {
      showNotice('ok', `Session ${sid.slice(0, 8)} revoked.`);
      loadData();
    }
  };

  const handleLogoutAll = async () => {
    const res = await apiFetch('/auth/logout-all', { method: 'POST' });
    if (res.ok) onLoggedOut?.();
  };

  const handleMfaSetup = async () => {
    const res = await apiFetch('/auth/mfa/setup', { method: 'POST' });
    const data = await res.json().catch(() => ({}));
    if (res.ok) setMfaSetup(data);
    else showNotice('error', data.detail || 'MFA setup failed');
  };

  const handleMfaEnable = async (e) => {
    e.preventDefault();
    const res = await apiFetch('/auth/mfa/enable', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ code: totpVerify.trim() }),
    });
    const data = await res.json().catch(() => ({}));
    if (!res.ok) return showNotice('error', data.detail || 'Invalid TOTP code');
    setMfaSetup(null);
    setTotpVerify('');
    setRecoveryCodesOnce(data.recovery_codes || data.recovery_codes_once || []);
    showNotice('ok', 'TOTP MFA enabled cleanly. Save your one-time recovery codes now!');
    onUserChanged?.();
  };

  const handleMfaDisable = async (e) => {
    e.preventDefault();
    const res = await apiFetch('/auth/mfa/disable', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ password: disablePw, code: disableCode.trim() }),
    });
    const data = await res.json().catch(() => ({}));
    if (!res.ok) return showNotice('error', data.detail || 'Failed disabling MFA');
    setDisablePw('');
    setDisableCode('');
    showNotice('ok', 'TOTP MFA disabled.');
    onUserChanged?.();
  };

  const handleCreateInvite = async (e) => {
    e.preventDefault();
    const res = await apiFetch('/api/v1/orgs/invitations', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ email: invEmail.trim(), role: invRole, full_name: invName.trim() || null }),
    });
    const data = await res.json().catch(() => ({}));
    if (!res.ok) return showNotice('error', data.detail || 'Invitation failed');
    setInvEmail('');
    setInvName('');
    showNotice('ok', `Invitation created and queued via Stage 7 outbox for ${data.email}.`);
    loadData();
  };

  const handleChangeRole = async (userId, role) => {
    const res = await apiFetch(`/api/v1/orgs/members/${userId}`, {
      method: 'PATCH',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ role }),
    });
    const data = await res.json().catch(() => ({}));
    if (!res.ok) return showNotice('error', data.detail || 'Role update failed');
    showNotice('ok', `Updated role to ${role}.`);
    loadData();
  };

  const handleRemoveMember = async (userId) => {
    const res = await apiFetch(`/api/v1/orgs/members/${userId}`, { method: 'DELETE' });
    const data = await res.json().catch(() => ({}));
    if (!res.ok) return showNotice('error', data.detail || 'Remove member failed');
    showNotice('ok', 'Member removed and org sessions revoked.');
    loadData();
  };

  const handleCreateApiKey = async (e) => {
    e.preventDefault();
    if (!keyName.trim()) return;
    const scopes = keyScopes === 'both' ? ['ingest', 'read'] : [keyScopes];
    const cidrs = keyCidrs.split(',').map(s => s.trim()).filter(Boolean);
    const res = await apiFetch('/api/v1/api-keys', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        name: keyName.trim(),
        structure_id: keyStructure || null,
        scopes,
        ip_allowlist: cidrs,
        expires_days: Number(keyTtlDays) || 90,
      }),
    });
    const data = await res.json().catch(() => ({}));
    if (!res.ok) return showNotice('error', data.detail || 'API key creation failed');
    setCreatedKeyOnce(data);
    setKeyName('');
    setKeyCidrs('');
    loadData();
  };

  const handleRotateKey = async (id) => {
    const res = await apiFetch(`/api/v1/api-keys/${id}/rotate`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ revoke_old_immediately: true }),
    });
    const data = await res.json().catch(() => ({}));
    if (!res.ok) return showNotice('error', data.detail || 'Rotate failed');
    setCreatedKeyOnce(data);
    loadData();
  };

  const handleRevokeKey = async (id) => {
    const res = await apiFetch(`/api/v1/api-keys/${id}`, { method: 'DELETE' });
    if (res.ok) {
      showNotice('ok', `Revoked API key ${id.slice(0, 8)}.`);
      loadData();
    }
  };

  const handleToggleDemo = async (sid, nextDemo) => {
    const reason = window.prompt('Audit justification for changing is_demo:', 'Admin demo configuration update');
    if (!reason) return;
    const res = await apiFetch(`/api/v1/structures/${sid}/demo`, {
      method: 'PATCH',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ is_demo: nextDemo, reason }),
    });
    const data = await res.json().catch(() => ({}));
    if (!res.ok) return showNotice('error', data.detail || 'is_demo toggle refused');
    showNotice('ok', `Updated ${sid} is_demo=${data.is_demo}.`);
    onStructuresChanged?.();
    loadData();
  };

  return (
    <div className="h-full overflow-y-auto p-6 flex flex-col gap-6 max-w-[1620px] mx-auto w-full">
      <div className="flex flex-wrap items-center justify-between gap-4">
        <div>
          <h1 className="font-headline-lg text-2xl font-bold text-on-surface tracking-tight flex items-center gap-2">
            <span className="material-symbols-outlined text-primary text-[24px]">shield_person</span>
            Account Security, Roles, API Keys & Audit Log
          </h1>
          <p className="font-body-sm text-xs text-on-surface-variant mt-0.5">
            Active User: <span className="font-mono text-primary">{userEmail}</span> • Org:{' '}
            <span className="font-mono text-on-surface">{activeOrgId}</span> • Role:{' '}
            <span className="font-mono uppercase text-tertiary">{user?.role}</span>
          </p>
        </div>
        <button onClick={handleLogoutAll} className="px-3 py-1.5 rounded bg-error/15 border border-error/40 text-error text-xs font-semibold cursor-pointer">
          Revoke All Sessions & Logout
        </button>
      </div>

      {toast && (
        <div className={`px-4 py-2 rounded-lg border text-xs font-medium ${
          toast.type === 'error' ? 'bg-error/15 border-error/40 text-error' : 'bg-tertiary/15 border-tertiary/40 text-tertiary'
        }`}>
          {toast.text}
        </div>
      )}

      {/* One-Time API Key Modal Banner */}
      {createdKeyOnce && (
        <div className="p-4 rounded-xl bg-amber-500/15 border border-amber-400/50 flex flex-col gap-2">
          <div className="flex items-center justify-between">
            <span className="text-xs font-bold text-amber-300 uppercase">
              API Key Secret (Shown ONCE — Copy Now, Stored Hashed in DB)
            </span>
            <button onClick={() => setCreatedKeyOnce(null)} className="text-xs text-on-surface-variant cursor-pointer">Dismiss</button>
          </div>
          <code className="p-2 rounded bg-surface-container-lowest font-mono text-xs text-amber-200 break-all">
            {createdKeyOnce.secret}
          </code>
        </div>
      )}

      {/* One-Time MFA Recovery Codes */}
      {recoveryCodesOnce && (
        <div className="p-4 rounded-xl bg-tertiary/15 border border-tertiary/40 flex flex-col gap-2">
          <div className="flex items-center justify-between">
            <span className="text-xs font-bold text-tertiary uppercase">Single-Use MFA Recovery Codes (Shown Once)</span>
            <button onClick={() => setRecoveryCodesOnce(null)} className="text-xs text-on-surface-variant cursor-pointer">Dismiss</button>
          </div>
          <div className="grid grid-cols-4 gap-2 font-mono text-xs text-on-surface">
            {recoveryCodesOnce.map(c => <code key={c} className="p-1.5 rounded bg-surface-container">{c}</code>)}
          </div>
        </div>
      )}

      {/* Row 1: MFA & Active Sessions */}
      <div className="grid grid-cols-1 lg:grid-cols-2 gap-6">
        <div className="p-5 rounded-xl bg-surface-container-low border border-outline-variant/30 flex flex-col gap-3">
          <h2 className="text-sm font-bold text-on-surface">Two-Factor Authentication (RFC 6238 TOTP)</h2>
          <p className="text-xs text-on-surface-variant">
            Status: <span className={mfaEnabled ? 'text-tertiary font-bold' : 'text-warning font-bold'}>
              {mfaEnabled ? 'ENABLED (MultiFernet encrypted secret)' : 'DISABLED'}
            </span>
          </p>

          {!mfaEnabled && !mfaSetup && (
            <button onClick={handleMfaSetup} className="btn-primary w-fit text-xs">
              Generate TOTP Setup Secret
            </button>
          )}

          {mfaSetup && (
            <form onSubmit={handleMfaEnable} className="flex flex-col gap-2 p-3 rounded bg-surface-container">
              <div className="text-[11px] font-mono break-all text-primary">{mfaSetup.provisioning_uri || mfaSetup.otpauth_uri}</div>
              <div className="text-[11px] text-on-surface-variant">Manual Secret: <code>{mfaSetup.secret || mfaSetup.secret_once}</code></div>
              <div className="flex gap-2">
                <input
                  type="text"
                  required
                  value={totpVerify}
                  onChange={e => setTotpVerify(e.target.value)}
                  placeholder="6-digit code"
                  className="px-3 py-1.5 rounded bg-surface-container-lowest border border-outline-variant/40 text-xs"
                />
                <button type="submit" className="btn-primary text-xs">Verify & Enable MFA</button>
              </div>
            </form>
          )}

          {mfaEnabled && (
            <form onSubmit={handleMfaDisable} className="flex flex-wrap gap-2 items-center">
              <input
                type="password"
                required
                placeholder="Password"
                value={disablePw}
                onChange={e => setDisablePw(e.target.value)}
                className="px-3 py-1.5 rounded bg-surface-container border border-outline-variant/40 text-xs"
              />
              <input
                type="text"
                required
                placeholder="TOTP code"
                value={disableCode}
                onChange={e => setDisableCode(e.target.value)}
                className="px-3 py-1.5 rounded bg-surface-container border border-outline-variant/40 text-xs w-28"
              />
              <button type="submit" className="px-3 py-1.5 rounded bg-error/15 text-error border border-error/40 text-xs cursor-pointer">
                Disable MFA
              </button>
            </form>
          )}
        </div>

        <div className="p-5 rounded-xl bg-surface-container-low border border-outline-variant/30 flex flex-col gap-3">
          <h2 className="text-sm font-bold text-on-surface">Active Sessions ({sessions.length})</h2>
          <div className="flex flex-col gap-2 max-h-56 overflow-y-auto">
            {sessions.map(s => (
              <div key={s.id} className="p-2.5 rounded bg-surface-container flex items-center justify-between text-xs">
                <div>
                  <div className="font-mono text-on-surface">
                    {s.id.slice(0, 12)}... {s.is_current && <span className="text-tertiary font-bold">(CURRENT)</span>}
                  </div>
                  <div className="text-[11px] text-on-surface-variant">
                    Org: {s.active_org_id} • IP: {s.ip_address || 'n/a'} • Expires: {new Date(s.expires_at).toLocaleString()}
                  </div>
                </div>
                <button
                  onClick={() => handleRevokeSession(s.id)}
                  className="px-2 py-1 rounded bg-error/10 text-error text-[11px] border border-error/30 cursor-pointer"
                >
                  Revoke
                </button>
              </div>
            ))}
          </div>
        </div>
      </div>

      {/* Admin Only Sections */}
      {isAdmin && (
        <>
          {/* Members & Invitations */}
          <div className="grid grid-cols-1 lg:grid-cols-2 gap-6">
            <div className="p-5 rounded-xl bg-surface-container-low border border-outline-variant/30 flex flex-col gap-3">
              <h2 className="text-sm font-bold text-on-surface">Organization Members ({members.length})</h2>
              <div className="flex flex-col gap-2 max-h-64 overflow-y-auto">
                {members.map(m => (
                  <div key={m.user_id} className="p-2.5 rounded bg-surface-container flex items-center justify-between text-xs gap-2">
                    <div>
                      <div className="font-medium text-on-surface">{m.full_name}</div>
                      <div className="text-[11px] text-on-surface-variant font-mono">{m.email}</div>
                    </div>
                    <div className="flex items-center gap-2">
                      <select
                        value={m.role}
                        onChange={e => handleChangeRole(m.user_id, e.target.value)}
                        className="px-2 py-1 rounded bg-surface-container-lowest border border-outline-variant/40 text-xs"
                      >
                        {ROLES.map(r => <option key={r} value={r}>{r}</option>)}
                      </select>
                      {m.user_id !== user?.user_id && (
                        <button
                          onClick={() => handleRemoveMember(m.user_id)}
                          className="px-2 py-1 rounded bg-error/10 text-error text-[11px] cursor-pointer"
                        >
                          Remove
                        </button>
                      )}
                    </div>
                  </div>
                ))}
              </div>

              <form onSubmit={handleCreateInvite} className="border-t border-outline-variant/30 pt-3 flex flex-wrap gap-2">
                <input
                  type="email"
                  required
                  placeholder="Invite email"
                  value={invEmail}
                  onChange={e => setInvEmail(e.target.value)}
                  className="flex-1 min-w-[160px] px-2.5 py-1.5 rounded bg-surface-container border border-outline-variant/40 text-xs"
                />
                <input
                  type="text"
                  placeholder="Name"
                  value={invName}
                  onChange={e => setInvName(e.target.value)}
                  className="w-28 px-2.5 py-1.5 rounded bg-surface-container border border-outline-variant/40 text-xs"
                />
                <select
                  value={invRole}
                  onChange={e => setInvRole(e.target.value)}
                  className="px-2 py-1.5 rounded bg-surface-container border border-outline-variant/40 text-xs"
                >
                  {ROLES.map(r => <option key={r} value={r}>{r}</option>)}
                </select>
                <button type="submit" className="btn-primary text-xs">Send Invite</button>
              </form>
              {invitations.length > 0 && (
                <div className="text-[11px] text-on-surface-variant">
                  Recent Invites: {invitations.slice(0, 3).map(i => `${i.email} (${i.invited_role}${i.used_at ? ', used' : ''})`).join(' • ')}
                </div>
              )}
            </div>

            {/* API Keys */}
            <div className="p-5 rounded-xl bg-surface-container-low border border-outline-variant/30 flex flex-col gap-3">
              <h2 className="text-sm font-bold text-on-surface">API Keys ({apiKeys.length})</h2>
              <form onSubmit={handleCreateApiKey} className="grid grid-cols-2 gap-2 text-xs">
                <input
                  type="text"
                  required
                  placeholder="Key label (e.g. kw51_gateway)"
                  value={keyName}
                  onChange={e => setKeyName(e.target.value)}
                  className="px-2.5 py-1.5 rounded bg-surface-container border border-outline-variant/40"
                />
                <select
                  value={keyStructure}
                  onChange={e => setKeyStructure(e.target.value)}
                  className="px-2.5 py-1.5 rounded bg-surface-container border border-outline-variant/40"
                >
                  <option value="">All org structures</option>
                  {structures.map(s => <option key={s.structure_id} value={s.structure_id}>{s.structure_id}</option>)}
                </select>
                <select
                  value={keyScopes}
                  onChange={e => setKeyScopes(e.target.value)}
                  className="px-2.5 py-1.5 rounded bg-surface-container border border-outline-variant/40"
                >
                  <option value="ingest">ingest only</option>
                  <option value="read">read only</option>
                  <option value="both">ingest + read</option>
                </select>
                <input
                  type="text"
                  placeholder="IP allowlist CIDRs (comma sep)"
                  value={keyCidrs}
                  onChange={e => setKeyCidrs(e.target.value)}
                  className="px-2.5 py-1.5 rounded bg-surface-container border border-outline-variant/40"
                />
                <input
                  type="number"
                  min={1}
                  max={365}
                  value={keyTtlDays}
                  onChange={e => setKeyTtlDays(e.target.value)}
                  className="px-2.5 py-1.5 rounded bg-surface-container border border-outline-variant/40"
                />
                <button type="submit" className="btn-primary text-xs justify-center">Create API Key</button>
              </form>

              <div className="flex flex-col gap-2 max-h-48 overflow-y-auto">
                {apiKeys.map(k => (
                  <div key={k.id} className="p-2.5 rounded bg-surface-container flex items-center justify-between text-xs gap-2">
                    <div>
                      <div className="font-medium text-on-surface">
                        {k.name} <span className="font-mono text-primary">({k.key_prefix}…)</span>
                      </div>
                      <div className="text-[11px] text-on-surface-variant">
                        Scopes: {(k.scopes || []).join(',')} • Struct: {k.structure_id || '*'} • {k.revoked_at ? 'REVOKED' : 'ACTIVE'}
                      </div>
                    </div>
                    {!k.revoked_at && (
                      <div className="flex gap-1.5">
                        <button onClick={() => handleRotateKey(k.id)} className="px-2 py-1 rounded bg-primary/15 text-primary text-[11px] cursor-pointer">Rotate</button>
                        <button onClick={() => handleRevokeKey(k.id)} className="px-2 py-1 rounded bg-error/15 text-error text-[11px] cursor-pointer">Revoke</button>
                      </div>
                    )}
                  </div>
                ))}
              </div>
            </div>
          </div>

          {/* Structure Demo Flags + Security Audit Log */}
          <div className="grid grid-cols-1 lg:grid-cols-2 gap-6">
            <div className="p-5 rounded-xl bg-surface-container-low border border-outline-variant/30 flex flex-col gap-3">
              <h2 className="text-sm font-bold text-on-surface">Structure Demo Mode Flags (Audited)</h2>
              <div className="flex flex-col gap-2">
                {structures.map(s => (
                  <div key={s.structure_id} className="p-2.5 rounded bg-surface-container flex items-center justify-between text-xs">
                    <div>
                      <span className="font-mono text-on-surface">{s.structure_id}</span>
                      {s.is_demo && <span className="ml-2 px-1.5 py-0.5 rounded bg-amber-500/20 text-amber-300 text-[10px]">is_demo</span>}
                    </div>
                    <button
                      onClick={() => handleToggleDemo(s.structure_id, !s.is_demo)}
                      className="px-2.5 py-1 rounded bg-surface-container-highest text-xs border border-outline-variant/40 cursor-pointer"
                    >
                      Set is_demo={String(!s.is_demo)}
                    </button>
                  </div>
                ))}
              </div>
            </div>

            <div className="p-5 rounded-xl bg-surface-container-low border border-outline-variant/30 flex flex-col gap-3">
              <h2 className="text-sm font-bold text-on-surface">Security Audit Trail (Append-Only)</h2>
              <div className="flex flex-col gap-1.5 max-h-60 overflow-y-auto font-mono text-[11px]">
                {auditEvents.map(ev => (
                  <div key={ev.id} className="p-2 rounded bg-surface-container flex justify-between gap-2">
                    <span className="text-primary">{ev.event_type}</span>
                    <span className="text-on-surface-variant">{ev.actor_user_id || ev.actor_api_key_id || 'anon'} → {ev.target_id || ev.outcome}</span>
                  </div>
                ))}
              </div>
            </div>
          </div>
        </>
      )}
    </div>
  );
}
