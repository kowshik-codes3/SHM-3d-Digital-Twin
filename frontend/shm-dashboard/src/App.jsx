/**
 * App.jsx
 * StructureIQ - Unified Digital Twin Platform (Stitch Design Implementation)
 * Connects all 8 Stitch screens with real-time FastAPI REST endpoints & WebSocket telemetry:
 * 1. Live 3D Digital Twin (BridgeSVG + Sensor Telemetry + Residuals Chart + Fault Controls)
 * 2. Structures Overview Fleet Grid (Fleet KPIs + Multi-Asset Cards + Lifecycle actions)
 * 3. Alerts Inbox & Incident Console (Defcon-2 KPIs + Real-time Incident Audit Log)
 * 4. Add Structure Wizard (3-step asset commissioning modal)
 * 5. Sensor Placement 3D Editor (Spatial canvas node configuration)
 * 6. Alert Detail & AI Diagnosis (Defcon-2 modal with physics-informed diagnosis)
 * 7. Settings & System Configuration (Brokers, LSTM hyperparameters, rule builder)
 * 8. Custom Alert Rule Modal (Trigger logic condition builder)
 */

import React, { useState, useEffect, useCallback } from 'react';
import AppShell from './components/AppShell';
import LiveTwin from './components/LiveTwin';
import FleetGrid from './components/FleetGrid';
import AlertsInbox from './components/AlertsInbox';
import AlertDetailModal from './components/AlertDetailModal';
import SettingsPage from './components/SettingsPage';
import HistoryView from './components/HistoryView';
import LifecycleView from './components/LifecycleView';
import SensorPlacementEditor from './components/SensorPlacementEditor';
import AddStructureModal from './components/AddStructureModal';
import AuthViews from './components/AuthViews';
import SecurityAccountView from './components/SecurityAccountView';
import { apiFetch, canUser, setApiClientConfig } from './api/client';
import { useTelemetryStream } from './hooks/useTelemetryStream';
import './index.css';

export default function App() {
  const [authStatus, setAuthStatus] = useState('loading'); // 'loading' | 'authenticated' | 'unauthenticated'
  const [currentUser, setCurrentUser] = useState(null);
  const [authzBanner, setAuthzBanner] = useState(null);

  const [activeView, setActiveView] = useState('twin'); // 'twin' | 'fleet' | 'alerts' | 'history' | 'lifecycle' | 'settings' | 'security'
  const [activeStructureId, setActiveStructureId] = useState('kw51_lifecycle');
  const [structures, setStructures] = useState([]);
  const [alerts, setAlerts] = useState([]);
  const [alertStats, setAlertStats] = useState({ total: 0, critical: 0, warning: 0, unacknowledged: 0 });
  const [notificationHealth, setNotificationHealth] = useState({ failed_or_dead_1h: 0, circuit_open_count: 0 });
  const [selectedAlertForDetail, setSelectedAlertForDetail] = useState(null);

  // Modals
  const [isAddModalOpen, setIsAddModalOpen] = useState(false);
  const [isSensorEditorOpen, setIsSensorEditorOpen] = useState(false);

  const loadSessionUser = useCallback(async () => {
    try {
      const res = await apiFetch('/auth/me');
      if (res.ok) {
        const data = await res.json();
        setCurrentUser(data);
        setAuthStatus('authenticated');
        return true;
      }
      setCurrentUser(null);
      setAuthStatus('unauthenticated');
      return false;
    } catch {
      setCurrentUser(null);
      setAuthStatus('unauthenticated');
      return false;
    }
  }, []);

  useEffect(() => {
    setApiClientConfig({
      orgId: currentUser?.org_id || null,
      onUnauthorized: () => {
        setCurrentUser(null);
        setAuthStatus('unauthenticated');
      },
      onForbidden: (msg) => {
        setAuthzBanner(msg);
        setTimeout(() => setAuthzBanner(null), 5000);
      },
    });
  }, [currentUser?.org_id]);

  useEffect(() => {
    loadSessionUser();
  }, [loadSessionUser]);

  const handleLogout = async () => {
    try {
      await apiFetch('/auth/logout', { method: 'POST' }, { skipAuthRefresh: true });
    } catch {}
    setCurrentUser(null);
    setStructures([]);
    setAlerts([]);
    setAuthStatus('unauthenticated');
  };

  const handleSwitchOrg = async (orgId) => {
    const res = await apiFetch('/auth/switch-org', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ org_id: orgId }),
    });
    if (res.ok) {
      await loadSessionUser();
    }
  };

  // Real-time WebSocket Telemetry Stream isolated by activeStructureId & single-use ws_ticket
  const { isConnected, payload, nodeHistory } = useTelemetryStream(activeStructureId, {
    enabled: authStatus === 'authenticated',
    role: currentUser?.role || 'viewer',
  });

  // ── Fetch Structures from Backend ──
  const fetchStructures = useCallback(async () => {
    if (authStatus !== 'authenticated') return;
    try {
      const res = await apiFetch('/api/v1/structures');
      if (res.ok) {
        const data = await res.json();
        const rawList = Array.isArray(data) ? data : (data.structures || []);
        const merged = rawList.map(s => {
          try {
            const stored = localStorage.getItem(`structureiq_sensors_${s.structure_id}`);
            if (stored) {
              const customSensors = JSON.parse(stored);
              if (Array.isArray(customSensors) && customSensors.length > 0) {
                return { ...s, sensors: customSensors };
              }
            }
          } catch (e) {}
          return s;
        });
        setStructures(merged);
        if (merged.length > 0 && !merged.some(s => s.structure_id === activeStructureId)) {
          setActiveStructureId(merged[0].structure_id);
        }
      }
    } catch (err) {
      console.warn('Backend /structures fetch notice:', err.message);
    }
  }, [authStatus, activeStructureId]);

  // ── Fetch Alerts Audit Log, Stats, and Notification Delivery Health ──
  const fetchAlerts = useCallback(async () => {
    if (authStatus !== 'authenticated') return;
    try {
      const classQuery = currentUser?.role === 'maintenance' ? 'MAINTENANCE' : 'ALL';
      const [aRes, stRes, hRes] = await Promise.all([
        apiFetch(`/api/v1/alerts?class=${classQuery}&limit=50`),
        apiFetch(`/api/v1/alerts/stats?class=${classQuery}`),
        apiFetch('/health'),
      ]);
      if (aRes.ok) {
        const data = await aRes.json();
        setAlerts(Array.isArray(data) ? data : (data.alerts || []));
      }
      if (stRes.ok) {
        const statsRows = await stRes.json();
        const agg = (Array.isArray(statsRows) ? statsRows : []).reduce(
          (acc, row) => ({
            total: acc.total + (row.total || 0),
            critical: acc.critical + (row.critical || 0),
            warning: acc.warning + (row.warning || 0),
            unacknowledged: acc.unacknowledged + (row.unacknowledged || 0),
          }),
          { total: 0, critical: 0, warning: 0, unacknowledged: 0 }
        );
        setAlertStats(agg);
      }
      if (hRes.ok) {
        const healthData = await hRes.json();
        if (healthData?.notifications) {
          setNotificationHealth(healthData.notifications);
        }
      }
    } catch (err) {
      console.warn('Backend /alerts fetch notice:', err.message);
    }
  }, [authStatus, currentUser?.role]);

  useEffect(() => {
    if (authStatus !== 'authenticated') return;
    fetchStructures();
    fetchAlerts();
    const sInt = setInterval(fetchStructures, 5000);
    const aInt = setInterval(fetchAlerts, 4000);
    return () => {
      clearInterval(sInt);
      clearInterval(aInt);
    };
  }, [authStatus, fetchStructures, fetchAlerts]);

  // Acknowledge alert handler
  const handleAcknowledgeAlert = async (alertId) => {
    try {
      const res = await apiFetch(`/api/v1/alerts/${alertId}/acknowledge`, {
        method: 'POST',
      });
      if (res.ok) {
        fetchAlerts();
      }
    } catch (err) {
      console.error('Failed to acknowledge alert:', err);
    }
  };

  if (authStatus === 'loading') {
    return (
      <div className="h-screen w-screen bg-background text-on-surface flex items-center justify-center text-xs font-mono">
        Verifying StructureIQ session...
      </div>
    );
  }

  if (authStatus !== 'authenticated') {
    return (
      <AuthViews
        onAuthenticated={async () => {
          const ok = await loadSessionUser();
          if (ok) {
            setActiveView('twin');
          }
        }}
      />
    );
  }

  const currentStructure = structures.find(s => s.structure_id === activeStructureId);
  const systemStatus = payload?.system_status ?? currentStructure?.system_status ?? 'NORMAL';
  const lifecycleState = payload?.lifecycle_state ?? currentStructure?.lifecycle_state ?? 'LIVE';
  const lowConfidenceReason = payload?.low_confidence_reason ?? currentStructure?.low_confidence_reason ?? null;
  const demoLabel = payload?.label || currentStructure?.label || null;
  const unackAlertCount = alertStats.unacknowledged || alerts.filter(a => !a.acknowledged).length;

  return (
    <AppShell
      currentView={activeView}
      onNavigate={setActiveView}
      structures={structures}
      activeStructureId={activeStructureId}
      onSelectStructure={setActiveStructureId}
      systemStatus={systemStatus}
      lifecycleState={lifecycleState}
      lowConfidenceReason={lowConfidenceReason}
      demoLabel={demoLabel}
      user={currentUser}
      onSwitchOrg={handleSwitchOrg}
      onLogout={handleLogout}
      authzBanner={authzBanner}
      isConnected={isConnected}
      alertCount={unackAlertCount}
      notificationHealth={notificationHealth}
      onOpenAddModal={() => setIsAddModalOpen(true)}
    >
      {/* ── View 1: Live 3D Digital Twin ── */}
      {activeView === 'twin' && (
        <LiveTwin
          payload={payload}
          nodeHistory={nodeHistory}
          isConnected={isConnected}
          structures={structures}
          activeStructureId={activeStructureId}
          lifecycleState={lifecycleState}
          lowConfidenceReason={lowConfidenceReason}
          user={currentUser}
          onOpenSensorEditor={() => setIsSensorEditorOpen(true)}
          onOpenAddModal={() => setIsAddModalOpen(true)}
        />
      )}

      {/* ── View 2: Structures Overview Fleet Grid ── */}
      {activeView === 'fleet' && (
        <FleetGrid
          structures={structures}
          user={currentUser}
          onSelectStructure={(id) => {
            setActiveStructureId(id);
            setActiveView('twin');
          }}
          onNavigate={setActiveView}
          onOpenAddModal={() => setIsAddModalOpen(true)}
          onRefresh={fetchStructures}
        />
      )}

      {/* ── View 3: Alerts Inbox & Incident Console ── */}
      {activeView === 'alerts' && (
        <AlertsInbox
          alerts={alerts}
          alertStats={alertStats}
          structures={structures}
          user={currentUser}
          onAcknowledgeAlert={handleAcknowledgeAlert}
          onOpenAlertDetail={setSelectedAlertForDetail}
          onRefresh={fetchAlerts}
        />
      )}

      {/* ── View 4: Settings & Notification Policy ── */}
      {activeView === 'settings' && (
        <SettingsPage structures={structures} activeStructureId={activeStructureId} user={currentUser} />
      )}

      {/* ── View 5: Historical Telemetry & Thermal Compensation ── */}
      {activeView === 'history' && (
        <HistoryView structureId={activeStructureId} user={currentUser} />
      )}

      {/* ── View 6: Structure Lifecycle & Calibration Console ── */}
      {activeView === 'lifecycle' && canUser(currentUser, 'lifecycle_view') && (
        <LifecycleView
          activeStructureId={activeStructureId}
          structures={structures}
          user={currentUser}
          onRefreshStructures={fetchStructures}
        />
      )}

      {/* ── View 7: Stage 8 Security, IAM, API Keys & Audit Console ── */}
      {activeView === 'security' && (
        <SecurityAccountView
          user={currentUser}
          structures={structures}
          onUserChanged={loadSessionUser}
          onLoggedOut={handleLogout}
          onStructuresChanged={fetchStructures}
        />
      )}

      {/* ── Modal: Add Structure Commissioning Wizard ── */}
      {canUser(currentUser, 'admin') && (
        <AddStructureModal
          isOpen={isAddModalOpen}
          onClose={() => setIsAddModalOpen(false)}
          onCreated={(newStructureId) => {
            setActiveStructureId(newStructureId);
            setActiveView('twin');
            fetchStructures();
          }}
        />
      )}

      {/* ── Modal / Drawer: Sensor Placement 3D Editor ── */}
      {isSensorEditorOpen && canUser(currentUser, 'operate') && (
        <SensorPlacementEditor
          structure={currentStructure}
          onClose={() => setIsSensorEditorOpen(false)}
          onSave={async (updatedSensors) => {
            try {
              localStorage.setItem(`structureiq_sensors_${activeStructureId}`, JSON.stringify(updatedSensors));
            } catch (e) {
              console.warn('localStorage save warning:', e);
            }

            setStructures(prev => {
              const found = prev.some(s => s.structure_id === activeStructureId);
              if (found) {
                return prev.map(s =>
                  s.structure_id === activeStructureId ? { ...s, sensors: updatedSensors } : s
                );
              }
              return [
                ...prev,
                {
                  structure_id: activeStructureId,
                  name: 'Suspension Bridge Prototype',
                  sensors: updatedSensors,
                },
              ];
            });

            try {
              await apiFetch(`/api/v1/structures/${activeStructureId}/sensors`, {
                method: 'PUT',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify(updatedSensors),
              });
              fetchStructures();
            } catch (err) {
              console.error('Save sensors backend error:', err);
            }
          }}
        />
      )}

      {/* ── Modal / Drawer: Alert Detail & Audit History ── */}
      {selectedAlertForDetail && (
        <AlertDetailModal
          alert={selectedAlertForDetail}
          user={currentUser}
          onClose={() => setSelectedAlertForDetail(null)}
          onAcknowledge={handleAcknowledgeAlert}
          onUpdated={fetchAlerts}
        />
      )}
    </AppShell>
  );
}
