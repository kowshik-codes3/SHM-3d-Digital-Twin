/**
 * AuthViews.jsx
 * Stage 8 Login, Password Reset Request/Confirm, and Invitation Acceptance Views.
 * Never persists tokens in localStorage; uses HttpOnly cookies issued by FastAPI.
 */

import React, { useState } from 'react';
import { apiFetch } from '../api/client';

export default function AuthViews({ onAuthenticated }) {
  const initialParams = typeof window !== 'undefined' ? new URLSearchParams(window.location.search) : null;
  const initInvite = initialParams?.get('invite_token') || '';
  const initReset = initialParams?.get('reset_token') || '';

  const [mode, setMode] = useState(initInvite ? 'invite' : initReset ? 'reset_confirm' : 'login');
  const [email, setEmail] = useState('');
  const [password, setPassword] = useState('');
  const [orgId, setOrgId] = useState('');
  const [totpCode, setTotpCode] = useState('');
  const [showMfaInput, setShowMfaInput] = useState(false);

  const [tokenInput, setTokenInput] = useState(initInvite || initReset);
  const [fullName, setFullName] = useState('');
  const [newPassword, setNewPassword] = useState('');

  const [busy, setBusy] = useState(false);
  const [notice, setNotice] = useState(null);

  const handleLogin = async (e) => {
    e.preventDefault();
    setNotice(null);
    setBusy(true);
    try {
      const body = {
        email: email.trim(),
        password,
        org_id: orgId.trim() || null,
        totp_code: totpCode.trim() || null,
      };
      const res = await apiFetch('/auth/login', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(body),
      }, { skipAuthRefresh: true });
      const data = await res.json().catch(() => ({}));
      if (!res.ok) {
        const msg = String(data.detail || 'Authentication failed');
        if (msg.toLowerCase().includes('mfa')) setShowMfaInput(true);
        setNotice({ type: 'error', text: msg });
        return;
      }
      onAuthenticated?.(data.user);
    } catch (err) {
      setNotice({ type: 'error', text: err.message });
    } finally {
      setBusy(false);
    }
  };

  const handleResetRequest = async (e) => {
    e.preventDefault();
    setNotice(null);
    setBusy(true);
    try {
      const res = await apiFetch('/auth/password-reset/request', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ email: email.trim() }),
      }, { skipAuthRefresh: true });
      const data = await res.json().catch(() => ({}));
      setNotice({
        type: 'ok',
        text: data.message || 'If an account matches that email, a reset link has been queued.',
      });
    } catch (err) {
      setNotice({ type: 'error', text: err.message });
    } finally {
      setBusy(false);
    }
  };

  const handleResetConfirm = async (e) => {
    e.preventDefault();
    setNotice(null);
    setBusy(true);
    try {
      const res = await apiFetch('/auth/password-reset/confirm', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ token: tokenInput.trim(), new_password: newPassword }),
      }, { skipAuthRefresh: true });
      const data = await res.json().catch(() => ({}));
      if (!res.ok) {
        setNotice({ type: 'error', text: data.detail || 'Password reset failed' });
        return;
      }
      setNotice({ type: 'ok', text: 'Password updated cleanly. You may now sign in.' });
      setPassword('');
      setNewPassword('');
      setMode('login');
    } catch (err) {
      setNotice({ type: 'error', text: err.message });
    } finally {
      setBusy(false);
    }
  };

  const handleAcceptInvite = async (e) => {
    e.preventDefault();
    setNotice(null);
    setBusy(true);
    try {
      const res = await apiFetch('/auth/invitations/accept', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          token: tokenInput.trim(),
          full_name: fullName.trim(),
          password: newPassword,
        }),
      }, { skipAuthRefresh: true });
      const data = await res.json().catch(() => ({}));
      if (!res.ok) {
        setNotice({ type: 'error', text: data.detail || 'Invitation acceptance failed' });
        return;
      }
      setNotice({ type: 'ok', text: `Invitation accepted for ${data.email}. Sign in below.` });
      setEmail(data.email || '');
      setNewPassword('');
      setMode('login');
    } catch (err) {
      setNotice({ type: 'error', text: err.message });
    } finally {
      setBusy(false);
    }
  };

  return (
    <div className="min-h-screen w-screen bg-background text-on-surface flex items-center justify-center p-6">
      <div className="w-full max-w-md rounded-2xl bg-surface-container-low border border-outline-variant/40 shadow-2xl p-6 flex flex-col gap-5">
        <div className="flex items-center gap-3">
          <div className="w-9 h-9 rounded-lg bg-primary-container flex items-center justify-center text-on-primary">
            <span className="material-symbols-outlined text-[20px]">polyline</span>
          </div>
          <div>
            <h1 className="font-headline-sm text-lg font-bold text-on-surface">StructureIQ Digital Twin</h1>
            <p className="font-label-caps text-[10px] text-on-surface-variant uppercase tracking-wider">
              Authenticated Multi-Tenant Operations
            </p>
          </div>
        </div>

        <div className="flex gap-1 bg-surface-container p-1 rounded-lg text-xs">
          {[
            { id: 'login', label: 'Sign In' },
            { id: 'reset_request', label: 'Forgot Password' },
            { id: 'reset_confirm', label: 'Reset Token' },
            { id: 'invite', label: 'Accept Invite' },
          ].map(t => (
            <button
              key={t.id}
              type="button"
              onClick={() => { setNotice(null); setMode(t.id); }}
              className={`flex-1 py-1.5 rounded font-medium cursor-pointer transition-colors ${
                mode === t.id ? 'bg-surface-container-highest text-primary' : 'text-on-surface-variant hover:text-on-surface'
              }`}
            >
              {t.label}
            </button>
          ))}
        </div>

        {notice && (
          <div className={`px-3 py-2 rounded-lg border text-xs ${
            notice.type === 'error'
              ? 'bg-error/15 border-error/40 text-error'
              : 'bg-tertiary/15 border-tertiary/40 text-tertiary'
          }`}>
            {notice.text}
          </div>
        )}

        {mode === 'login' && (
          <form onSubmit={handleLogin} className="flex flex-col gap-3">
            <div>
              <label className="block font-label-caps text-[10px] text-on-surface-variant uppercase mb-1">Email</label>
              <input
                type="email"
                required
                autoComplete="email"
                value={email}
                onChange={e => setEmail(e.target.value)}
                placeholder="operator@org.example"
                className="w-full px-3 py-2 rounded-lg bg-surface-container border border-outline-variant/40 text-xs text-on-surface"
              />
            </div>
            <div>
              <label className="block font-label-caps text-[10px] text-on-surface-variant uppercase mb-1">Password</label>
              <input
                type="password"
                required
                autoComplete="current-password"
                value={password}
                onChange={e => setPassword(e.target.value)}
                className="w-full px-3 py-2 rounded-lg bg-surface-container border border-outline-variant/40 text-xs text-on-surface"
              />
            </div>
            <div className="grid grid-cols-2 gap-2">
              <div>
                <label className="block font-label-caps text-[10px] text-on-surface-variant uppercase mb-1">Org ID (optional)</label>
                <input
                  type="text"
                  value={orgId}
                  onChange={e => setOrgId(e.target.value)}
                  placeholder="default_org"
                  className="w-full px-3 py-2 rounded-lg bg-surface-container border border-outline-variant/40 text-xs text-on-surface"
                />
              </div>
              <div>
                <label className="block font-label-caps text-[10px] text-on-surface-variant uppercase mb-1">
                  TOTP / Recovery {showMfaInput ? '(required)' : '(optional)'}
                </label>
                <input
                  type="text"
                  value={totpCode}
                  onChange={e => setTotpCode(e.target.value)}
                  placeholder="123456"
                  className="w-full px-3 py-2 rounded-lg bg-surface-container border border-outline-variant/40 text-xs text-on-surface"
                />
              </div>
            </div>
            <button type="submit" disabled={busy} className="btn-primary justify-center py-2.5 mt-1">
              {busy ? 'Authenticating...' : 'Sign In (HttpOnly Session)'}
            </button>
          </form>
        )}

        {mode === 'reset_request' && (
          <form onSubmit={handleResetRequest} className="flex flex-col gap-3">
            <div>
              <label className="block font-label-caps text-[10px] text-on-surface-variant uppercase mb-1">Account Email</label>
              <input
                type="email"
                required
                value={email}
                onChange={e => setEmail(e.target.value)}
                className="w-full px-3 py-2 rounded-lg bg-surface-container border border-outline-variant/40 text-xs text-on-surface"
              />
            </div>
            <button type="submit" disabled={busy} className="btn-primary justify-center py-2.5">
              {busy ? 'Sending...' : 'Request Password Reset'}
            </button>
          </form>
        )}

        {mode === 'reset_confirm' && (
          <form onSubmit={handleResetConfirm} className="flex flex-col gap-3">
            <div>
              <label className="block font-label-caps text-[10px] text-on-surface-variant uppercase mb-1">Reset Token</label>
              <input
                type="text"
                required
                value={tokenInput}
                onChange={e => setTokenInput(e.target.value)}
                className="w-full px-3 py-2 rounded-lg bg-surface-container border border-outline-variant/40 text-xs text-on-surface font-mono"
              />
            </div>
            <div>
              <label className="block font-label-caps text-[10px] text-on-surface-variant uppercase mb-1">New Password (min 12 chars)</label>
              <input
                type="password"
                required
                minLength={12}
                value={newPassword}
                onChange={e => setNewPassword(e.target.value)}
                className="w-full px-3 py-2 rounded-lg bg-surface-container border border-outline-variant/40 text-xs text-on-surface"
              />
            </div>
            <button type="submit" disabled={busy} className="btn-primary justify-center py-2.5">
              {busy ? 'Resetting...' : 'Set New Password'}
            </button>
          </form>
        )}

        {mode === 'invite' && (
          <form onSubmit={handleAcceptInvite} className="flex flex-col gap-3">
            <div>
              <label className="block font-label-caps text-[10px] text-on-surface-variant uppercase mb-1">Invitation Token</label>
              <input
                type="text"
                required
                value={tokenInput}
                onChange={e => setTokenInput(e.target.value)}
                className="w-full px-3 py-2 rounded-lg bg-surface-container border border-outline-variant/40 text-xs text-on-surface font-mono"
              />
            </div>
            <div>
              <label className="block font-label-caps text-[10px] text-on-surface-variant uppercase mb-1">Full Name</label>
              <input
                type="text"
                required
                value={fullName}
                onChange={e => setFullName(e.target.value)}
                className="w-full px-3 py-2 rounded-lg bg-surface-container border border-outline-variant/40 text-xs text-on-surface"
              />
            </div>
            <div>
              <label className="block font-label-caps text-[10px] text-on-surface-variant uppercase mb-1">Password (NIST 12+ chars, 14+ admin)</label>
              <input
                type="password"
                required
                minLength={12}
                value={newPassword}
                onChange={e => setNewPassword(e.target.value)}
                className="w-full px-3 py-2 rounded-lg bg-surface-container border border-outline-variant/40 text-xs text-on-surface"
              />
            </div>
            <button type="submit" disabled={busy} className="btn-primary justify-center py-2.5">
              {busy ? 'Activating...' : 'Activate Account & Join Org'}
            </button>
          </form>
        )}

        <p className="text-[11px] text-on-surface-variant/80 leading-relaxed border-t border-outline-variant/20 pt-3">
          Sessions use short-lived JWT + rotating refresh tokens in HttpOnly cookies with CSRF protection. Zero credentials stored in localStorage.
        </p>
      </div>
    </div>
  );
}
