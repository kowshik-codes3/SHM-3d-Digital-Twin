"""Asynchronous Multi-Structure WebSocket Pub/Sub Connection Manager.

Manages active WebGL digital twin client connections partitioned by structure_id,
heartbeat ping/pongs, and thread-safe async JSON telemetry broadcasting.
"""

import asyncio
import json
import logging
import time
import uuid
from typing import Any, Dict, List, Optional

from fastapi import WebSocket, WebSocketDisconnect

from app.auth.policy import filter_telemetry_for_role
from app.core.config import settings

logger = logging.getLogger("SHM.ConnectionManager")


class ConnectionManager:
    """Manages active WebSocket client connections partitioned by structure_id with role/org enforcement."""

    def __init__(self) -> None:
        # structure_id -> {client_id: {"ws": WebSocket, "org_id": str, "role": str, "user_id": str, "session_id": Optional[str], "expires_at": Optional[float]}}
        self._connections: Dict[str, Dict[str, Dict[str, Any]]] = {}
        self._lock = asyncio.Lock()

    async def connect(
        self,
        websocket: WebSocket,
        structure_id: str = "bridge_demo_01",
        *,
        org_id: str = "default_org",
        role: str = "viewer",
        user_id: str = "anonymous",
        session_id: Optional[str] = None,
        expires_at: Optional[float] = None,
    ) -> Optional[str]:
        """Enforce per-user WS connection cap, accept connection, and register metadata."""
        async with self._lock:
            user_count = sum(
                1
                for clients in self._connections.values()
                for meta in clients.values()
                if meta.get("user_id") == user_id
            )
            if user_count >= int(settings.WS_MAX_CONNECTIONS_PER_USER):
                await websocket.close(code=4429, reason="WebSocket connection limit per user exceeded")
                return None

            await websocket.accept()
            client_id = str(uuid.uuid4())
            if structure_id not in self._connections:
                self._connections[structure_id] = {}
            self._connections[structure_id][client_id] = {
                "ws": websocket,
                "org_id": org_id,
                "role": role,
                "user_id": user_id,
                "session_id": session_id,
                "expires_at": expires_at,
            }
        logger.info(
            "WebSocket client %s (user=%s role=%s org=%s) connected to '%s' (Total on structure: %d)",
            client_id,
            user_id,
            role,
            org_id,
            structure_id,
            len(self._connections[structure_id]),
        )
        return client_id

    async def disconnect(self, client_id: str, structure_id: str = "bridge_demo_01") -> None:
        """Unregister a disconnected client safely."""
        async with self._lock:
            if structure_id in self._connections and client_id in self._connections[structure_id]:
                del self._connections[structure_id][client_id]
                logger.info(f"WebSocket client {client_id} disconnected from structure '{structure_id}'.")
                if not self._connections[structure_id]:
                    del self._connections[structure_id]

    async def broadcast(self, message: Dict[str, Any], structure_id: Optional[str] = None) -> None:
        """Broadcast org-isolated & role-filtered JSON telemetry to subscribers of structure_id."""
        target_sid = structure_id or message.get("structure_id", "bridge_demo_01")
        msg_org_id = message.get("org_id")
        async with self._lock:
            client_dict = self._connections.get(target_sid, {})
            if not client_dict:
                return
            clients_snapshot = list(client_dict.items())

        now = time.time()
        stale_clients: List[str] = []
        payload_cache_by_role: Dict[str, str] = {}

        for cid, meta in clients_snapshot:
            ws = meta["ws"]
            if msg_org_id and meta.get("org_id") != msg_org_id:
                continue
            exp_ts = meta.get("expires_at")
            if exp_ts is not None and now >= float(exp_ts):
                try:
                    await ws.close(code=4401, reason="Token expired")
                except Exception:
                    pass
                stale_clients.append(cid)
                continue

            role = str(meta.get("role") or "viewer")
            if role not in payload_cache_by_role:
                filtered = filter_telemetry_for_role(message, role)
                payload_cache_by_role[role] = json.dumps(filtered)
            try:
                await ws.send_text(payload_cache_by_role[role])
            except (WebSocketDisconnect, RuntimeError, Exception) as err:
                logger.warning(f"Failed to send telemetry to client {cid} on structure {target_sid}: {err}")
                stale_clients.append(cid)

        if stale_clients:
            async with self._lock:
                if target_sid in self._connections:
                    for cid in stale_clients:
                        self._connections[target_sid].pop(cid, None)

    def active_count(self, structure_id: Optional[str] = None) -> int:
        """Return count of active connections for structure_id or across all structures."""
        if structure_id is not None:
            return len(self._connections.get(structure_id, {}))
        return sum(len(clients) for clients in self._connections.values())
