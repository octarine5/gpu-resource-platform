"""Fleet management and container orchestration for GPU servers."""

from __future__ import annotations

import time
import uuid
from dataclasses import dataclass, field
from enum import Enum
from typing import Optional


class ServerStatus(str, Enum):
    HEALTHY = "healthy"
    DEGRADED = "degraded"
    OFFLINE = "offline"
    DRAINING = "draining"


class GPUType(str, Enum):
    A100_40GB = "A100-40GB"
    A100_80GB = "A100-80GB"
    H100_80GB = "H100-80GB"
    L40S = "L40S"


GPU_MEMORY_GB: dict[GPUType, int] = {
    GPUType.A100_40GB: 40,
    GPUType.A100_80GB: 80,
    GPUType.H100_80GB: 80,
    GPUType.L40S: 48,
}


@dataclass
class GPUServer:
    """Represents a single GPU server in the fleet."""

    server_id: str
    gpu_type: GPUType
    gpu_count: int
    memory_gb: int
    models_loaded: list[str] = field(default_factory=list)
    utilization: float = 0.0  # 0.0 - 1.0
    status: ServerStatus = ServerStatus.HEALTHY
    last_heartbeat: float = field(default_factory=time.time)
    region: str = "us-east-1"

    @classmethod
    def create(
        cls,
        gpu_type: GPUType,
        gpu_count: int = 1,
        region: str = "us-east-1",
    ) -> GPUServer:
        return cls(
            server_id=str(uuid.uuid4()),
            gpu_type=gpu_type,
            gpu_count=gpu_count,
            memory_gb=GPU_MEMORY_GB[gpu_type] * gpu_count,
            region=region,
        )

    @property
    def available_memory_gb(self) -> float:
        return self.memory_gb * (1.0 - self.utilization)


class FleetManager:
    """Register/deregister servers and track health via heartbeat."""

    HEARTBEAT_TIMEOUT_S = 60.0

    def __init__(self) -> None:
        self._servers: dict[str, GPUServer] = {}

    def register(self, server: GPUServer) -> GPUServer:
        self._servers[server.server_id] = server
        return server

    def deregister(self, server_id: str) -> None:
        if server_id not in self._servers:
            raise KeyError(f"Server {server_id} not found")
        del self._servers[server_id]

    def get(self, server_id: str) -> GPUServer:
        if server_id not in self._servers:
            raise KeyError(f"Server {server_id} not found")
        return self._servers[server_id]

    def heartbeat(self, server_id: str, utilization: Optional[float] = None) -> None:
        server = self.get(server_id)
        server.last_heartbeat = time.time()
        if utilization is not None:
            server.utilization = max(0.0, min(1.0, utilization))
        if server.status == ServerStatus.OFFLINE:
            server.status = ServerStatus.HEALTHY

    def check_health(self) -> list[GPUServer]:
        """Mark servers with stale heartbeats as offline. Return unhealthy list."""
        now = time.time()
        unhealthy = []
        for server in self._servers.values():
            if server.status == ServerStatus.DRAINING:
                continue
            elapsed = now - server.last_heartbeat
            if elapsed > self.HEARTBEAT_TIMEOUT_S:
                server.status = ServerStatus.OFFLINE
                unhealthy.append(server)
            elif elapsed > self.HEARTBEAT_TIMEOUT_S * 0.5:
                server.status = ServerStatus.DEGRADED
                unhealthy.append(server)
        return unhealthy

    def healthy_servers(self) -> list[GPUServer]:
        return [
            s for s in self._servers.values()
            if s.status in (ServerStatus.HEALTHY, ServerStatus.DEGRADED)
        ]

    def list_all(self) -> list[GPUServer]:
        return list(self._servers.values())

    def fleet_summary(self) -> dict:
        servers = self.list_all()
        total_memory = sum(s.memory_gb for s in servers)
        used_memory = sum(s.memory_gb * s.utilization for s in servers)
        return {
            "total_servers": len(servers),
            "healthy": sum(1 for s in servers if s.status == ServerStatus.HEALTHY),
            "degraded": sum(1 for s in servers if s.status == ServerStatus.DEGRADED),
            "offline": sum(1 for s in servers if s.status == ServerStatus.OFFLINE),
            "draining": sum(1 for s in servers if s.status == ServerStatus.DRAINING),
            "total_memory_gb": total_memory,
            "used_memory_gb": round(used_memory, 1),
            "avg_utilization": round(
                sum(s.utilization for s in servers) / max(len(servers), 1), 3
            ),
        }


@dataclass
class VirtualContainer:
    """A virtual container carved from a GPU for multi-model serving."""

    container_id: str
    server_id: str
    model_name: str
    memory_allocated_gb: float
    max_batch_size: int = 32
    current_batch_size: int = 0

    @property
    def is_full(self) -> bool:
        return self.current_batch_size >= self.max_batch_size

    @property
    def load_fraction(self) -> float:
        return self.current_batch_size / self.max_batch_size if self.max_batch_size > 0 else 0.0


class ContainerManager:
    """Divide GPUs into virtual containers for multi-model serving."""

    # Fraction of GPU memory reserved for system overhead
    OVERHEAD_FRACTION = 0.05

    def __init__(self, fleet: FleetManager) -> None:
        self._fleet = fleet
        self._containers: dict[str, VirtualContainer] = {}
        # server_id -> list of container_ids
        self._server_containers: dict[str, list[str]] = {}

    def allocate(
        self,
        server_id: str,
        model_name: str,
        memory_gb: float,
        max_batch_size: int = 32,
    ) -> VirtualContainer:
        server = self._fleet.get(server_id)
        usable = server.memory_gb * (1.0 - self.OVERHEAD_FRACTION)

        allocated = sum(
            c.memory_allocated_gb
            for cid in self._server_containers.get(server_id, [])
            if (c := self._containers.get(cid)) is not None
        )

        if allocated + memory_gb > usable:
            raise RuntimeError(
                f"Not enough memory on {server_id}: "
                f"{usable - allocated:.1f} GB free, {memory_gb:.1f} GB requested"
            )

        container = VirtualContainer(
            container_id=str(uuid.uuid4()),
            server_id=server_id,
            model_name=model_name,
            memory_allocated_gb=memory_gb,
            max_batch_size=max_batch_size,
        )
        self._containers[container.container_id] = container
        self._server_containers.setdefault(server_id, []).append(container.container_id)

        if model_name not in server.models_loaded:
            server.models_loaded.append(model_name)

        return container

    def release(self, container_id: str) -> None:
        container = self._containers.pop(container_id, None)
        if container is None:
            raise KeyError(f"Container {container_id} not found")
        cids = self._server_containers.get(container.server_id, [])
        if container_id in cids:
            cids.remove(container_id)

    def get(self, container_id: str) -> VirtualContainer:
        if container_id not in self._containers:
            raise KeyError(f"Container {container_id} not found")
        return self._containers[container_id]

    def containers_for_model(self, model_name: str) -> list[VirtualContainer]:
        return [c for c in self._containers.values() if c.model_name == model_name]

    def containers_on_server(self, server_id: str) -> list[VirtualContainer]:
        cids = self._server_containers.get(server_id, [])
        return [self._containers[cid] for cid in cids if cid in self._containers]
