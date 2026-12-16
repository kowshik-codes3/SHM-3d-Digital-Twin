/**
 * useTelemetryStream.js
 * Custom React hook managing real-time WebSocket telemetry from FastAPI.
 * Dynamically discovers channels from incoming payloads, handles auto-reconnect
 * with exponential backoff, circular MSE buffer (100 frames), and structure switching.
 */

import { useCallback, useEffect, useRef, useState } from 'react';
import { WS_BASE_URL } from '../config';
import { apiFetch, createWsTicket } from '../api/client';

const HISTORY_SIZE = 100;

export function useTelemetryStream(urlOrStructureId = 'kw51', { enabled = true, role = 'viewer' } = {}) {
  const structureId = (typeof urlOrStructureId === 'string' && !urlOrStructureId.startsWith('ws'))
    ? (urlOrStructureId || 'kw51')
    : 'kw51';
  const baseWsUrl = (typeof urlOrStructureId === 'string' && (urlOrStructureId.startsWith('ws://') || urlOrStructureId.startsWith('wss://')))
    ? urlOrStructureId
    : `${WS_BASE_URL}/ws/${structureId}/telemetry`;

  const [isConnected, setIsConnected] = useState(false);
  const [payload, setPayload] = useState(null);
  const [nodeHistory, setNodeHistory] = useState({});

  const wsRef = useRef(null);
  const reconnectDelay = useRef(1000);
  const reconnectTimer = useRef(null);
  const mounted = useRef(true);
  const pingTimer = useRef(null);

  const clearTimers = useCallback(() => {
    if (reconnectTimer.current) clearTimeout(reconnectTimer.current);
    if (pingTimer.current) clearInterval(pingTimer.current);
  }, []);

  // Reset telemetry history when switching structure/URL or auth enablement
  useEffect(() => {
    setPayload(null);
    setNodeHistory({});
  }, [baseWsUrl, enabled]);

  const connect = useCallback(async () => {
    if (!mounted.current || !enabled) return;

    if (wsRef.current && wsRef.current.readyState === WebSocket.OPEN) {
      wsRef.current.close();
    }

    let wsUrl = baseWsUrl;
    if (!wsUrl.includes('ticket=')) {
      try {
        const ticketRes = await createWsTicket(structureId);
        const sep = wsUrl.includes('?') ? '&' : '?';
        wsUrl = `${wsUrl}${sep}ticket=${encodeURIComponent(ticketRes.ticket)}`;
      } catch {
        // Retry with backoff if ticket fetch temporarily fails (e.g., transient network)
        if (!mounted.current) return;
        reconnectDelay.current = Math.min(reconnectDelay.current * 2, 8000);
        reconnectTimer.current = setTimeout(connect, reconnectDelay.current);
        return;
      }
    }

    if (!mounted.current) return;
    const ws = new WebSocket(wsUrl);
    wsRef.current = ws;

    ws.onopen = () => {
      if (!mounted.current) return;
      setIsConnected(true);
      reconnectDelay.current = 1000;

      // Heartbeat ping every 15s
      pingTimer.current = setInterval(() => {
        if (ws.readyState === WebSocket.OPEN) ws.send('ping');
      }, 15000);
    };

    ws.onmessage = (evt) => {
      if (!mounted.current) return;
      if (evt.data === 'pong') return;
      try {
        const data = JSON.parse(evt.data);
        setPayload(data);

        // Dynamically discover all channels present in payload.nodes
        if (data.nodes && typeof data.nodes === 'object') {
          const channelNames = Object.keys(data.nodes);
          setNodeHistory(prev => {
            const next = { ...prev };
            channelNames.forEach(ch => {
              const mse = data.nodes[ch]?.mse ?? 0;
              const tau = data.nodes[ch]?.threshold ?? 0;
              const entry = { t: data.window_index ?? Date.now(), mse, tau };
              const prevArr = prev[ch] || [];
              const arr = [...prevArr, entry];
              next[ch] = arr.length > HISTORY_SIZE ? arr.slice(-HISTORY_SIZE) : arr;
            });
            return next;
          });
        }
      } catch {
        // ignore parse errors
      }
    };

    ws.onclose = () => {
      if (!mounted.current) return;
      setIsConnected(false);
      clearTimers();
      // Exponential backoff: 1s → 2s → 4s → 8s (max)
      reconnectDelay.current = Math.min(reconnectDelay.current * 2, 8000);
      reconnectTimer.current = setTimeout(connect, reconnectDelay.current);
    };

    ws.onerror = () => {
      ws.close();
    };
  }, [baseWsUrl, clearTimers, enabled]);

  useEffect(() => {
    mounted.current = true;
    if (!enabled) {
      setIsConnected(false);
      clearTimers();
      wsRef.current?.close();
      return () => {
        mounted.current = false;
      };
    }

    async function hydrateAndConnect() {
      if (role !== 'maintenance') {
        try {
          const toDt = new Date();
          const fromDt = new Date(toDt.getTime() - 10 * 60 * 1000);
          const res = await apiFetch(
            `/api/v1/structures/${structureId}/residuals?from=${encodeURIComponent(fromDt.toISOString())}&to=${encodeURIComponent(toDt.toISOString())}&agg=raw&limit=100`
          );
          if (res.ok && mounted.current) {
            const data = await res.json();
            const items = data.items || [];
            if (items.length > 0) {
              const hydrated = {};
              items.forEach((it) => {
                const ch = it.detector_id || 'default';
                if (!hydrated[ch]) hydrated[ch] = [];
                hydrated[ch].push({ t: new Date(it.time).getTime(), mse: it.score ?? 0, tau: 0 });
              });
              setNodeHistory((prev) => ({ ...hydrated, ...prev }));
            }
          }
        } catch {
          // Proceed to live WebSocket even if history hydration is empty/unavailable
        }
      }
      if (mounted.current) {
        connect();
      }
    }

    hydrateAndConnect();
    return () => {
      mounted.current = false;
      clearTimers();
      wsRef.current?.close();
    };
  }, [connect, clearTimers, structureId, enabled, role]);

  const disconnect = useCallback(() => {
    mounted.current = false;
    clearTimers();
    wsRef.current?.close();
  }, [clearTimers]);

  return { isConnected, payload, nodeHistory, disconnect };
}

