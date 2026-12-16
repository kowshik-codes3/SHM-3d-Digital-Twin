/**
 * client.js
 * Stage 8 Centralized Cookie/CSRF-Aware API Client & Role Helpers.
 * ZERO auth tokens stored in localStorage (uses HttpOnly cookies + double-submit CSRF header).
 */

import { API_BASE_URL } from '../config';

const SAFE_METHODS = new Set(['GET', 'HEAD', 'OPTIONS']);

let _activeOrgId = null;
let _onUnauthorized = null;
let _onForbidden = null;
let _refreshPromise = null;

export function setApiClientConfig({ orgId, onUnauthorized, onForbidden } = {}) {
  if (orgId !== undefined) _activeOrgId = orgId || null;
  if (onUnauthorized !== undefined) _onUnauthorized = onUnauthorized;
  if (onForbidden !== undefined) _onForbidden = onForbidden;
}

export function getCookie(name) {
  if (typeof document === 'undefined') return '';
  const prefix = `${name}=`;
  const parts = document.cookie ? document.cookie.split(';') : [];
  for (let i = 0; i < parts.length; i += 1) {
    const part = parts[i].trim();
    if (part.startsWith(prefix)) {
      return decodeURIComponent(part.slice(prefix.length));
    }
  }
  return '';
}

function buildUrl(pathOrUrl) {
  if (typeof pathOrUrl === 'string' && (pathOrUrl.startsWith('http://') || pathOrUrl.startsWith('https://'))) {
    return pathOrUrl;
  }
  const clean = pathOrUrl.startsWith('/') ? pathOrUrl : `/${pathOrUrl}`;
  return `${API_BASE_URL}${clean}`;
}

async function refreshSessionOnce() {
  if (!_refreshPromise) {
    _refreshPromise = (async () => {
      const csrf = getCookie('shm_csrf_token');
      const headers = { 'Content-Type': 'application/json' };
      if (csrf) headers['X-CSRF-Token'] = csrf;
      const res = await fetch(`${API_BASE_URL}/auth/refresh`, {
        method: 'POST',
        credentials: 'include',
        headers,
        body: JSON.stringify({}),
      });
      return res.ok;
    })().finally(() => {
      _refreshPromise = null;
    });
  }
  return _refreshPromise;
}

/**
 * Drop-in replacement for fetch() with HttpOnly cookies, X-CSRF-Token,
 * X-Org-Id, transparent 401 token refresh, and 403 UI surfacing.
 */
export async function apiFetch(pathOrUrl, options = {}, { skipAuthRefresh = false } = {}) {
  const method = String(options.method || 'GET').toUpperCase();
  const headers = new Headers(options.headers || {});

  if (_activeOrgId && !headers.has('X-Org-Id')) {
    headers.set('X-Org-Id', _activeOrgId);
  }
  if (!SAFE_METHODS.has(method)) {
    const csrf = getCookie('shm_csrf_token');
    if (csrf && !headers.has('X-CSRF-Token')) {
      headers.set('X-CSRF-Token', csrf);
    }
  }

  const targetUrl = buildUrl(pathOrUrl);
  let res = await fetch(targetUrl, {
    ...options,
    method,
    headers,
    credentials: 'include',
  });

  if (res.status === 401 && !skipAuthRefresh && !targetUrl.includes('/auth/login') && !targetUrl.includes('/auth/refresh')) {
    const refreshed = await refreshSessionOnce();
    if (refreshed) {
      const retryHeaders = new Headers(options.headers || {});
      if (_activeOrgId && !retryHeaders.has('X-Org-Id')) {
        retryHeaders.set('X-Org-Id', _activeOrgId);
      }
      if (!SAFE_METHODS.has(method)) {
        const nextCsrf = getCookie('shm_csrf_token');
        if (nextCsrf) retryHeaders.set('X-CSRF-Token', nextCsrf);
      }
      res = await fetch(targetUrl, {
        ...options,
        method,
        headers: retryHeaders,
        credentials: 'include',
      });
    } else if (_onUnauthorized) {
      _onUnauthorized();
    }
  }

  if (res.status === 403 && _onForbidden) {
    try {
      const cloned = res.clone();
      const body = await cloned.json();
      _onForbidden(body?.detail || 'Insufficient permissions for this action (HTTP 403).');
    } catch {
      _onForbidden('Insufficient permissions for this action (HTTP 403).');
    }
  }

  return res;
}

export async function createWsTicket(structureId) {
  const res = await apiFetch('/api/v1/ws-ticket', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ structure_id: structureId }),
  });
  if (!res.ok) {
    throw new Error(`ws-ticket failed (${res.status})`);
  }
  return res.json();
}

export function canUser(user, perm) {
  const role = user?.role || 'viewer';
  switch (perm) {
    case 'admin':
      return role === 'org_admin';
    case 'operate':
      return role === 'org_admin' || role === 'engineer';
    case 'acknowledge_maintenance':
      return role === 'org_admin' || role === 'engineer' || role === 'maintenance';
    case 'acknowledge_all':
      return role === 'org_admin' || role === 'engineer';
    case 'structural_history':
    case 'lifecycle_view':
    case 'feedback_view':
      return role === 'org_admin' || role === 'engineer' || role === 'viewer';
    default:
      return true;
  }
}
