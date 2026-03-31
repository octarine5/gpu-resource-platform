"""Model deployment planning and management."""

from __future__ import annotations

import time
import uuid
from dataclasses import dataclass, field
from enum import Enum
from typing import Optional

from gpu_platform.fleet import ContainerManager, FleetManager, ServerStatus, VirtualContainer


class DeploymentStatus(str, Enum):
    PENDING = "pending"
    LOADING = "loading"
    READY = "ready"
    FAILED = "failed"
    DRAINING = "draining"


# Approximate model memory requirements in GB
MODEL_MEMORY_REQUIREMENTS: dict[str, float] = {
    "llama-7b": 14.0,
    "llama-13b": 26.0,
    "llama-70b": 70.0,
    "mixtral-8x7b": 48.0,
    "mistral-7b": 14.0,
    "codellama-34b": 34.0,
}


@dataclass
class ModelDeployment:
    """Tracks a model deployment on a specific server/container."""

    deployment_id: str
    model_name: str
    server_id: str
    container_id: str
    status: DeploymentStatus = DeploymentStatus.PENDING
    created_at: float = field(default_factory=time.time)
    ready_at: Optional[float] = None

    @property
    def cold_start_duration(self) -> Optional[float]:
        if self.ready_at and self.created_at:
            return self.ready_at - self.created_at
        return None


class DeploymentPlanner:
    """Plan model placement to minimize cold starts and balance load."""

    def __init__(
        self,
        fleet: FleetManager,
        containers: ContainerManager,
    ) -> None:
        self._fleet = fleet
        self._containers = containers
        self._deployments: dict[str, ModelDeployment] = {}
        # model_name -> list of deployment_ids
        self._model_deployments: dict[str, list[str]] = {}

    def deploy_model(
        self,
        model_name: str,
        server_id: Optional[str] = None,
        max_batch_size: int = 32,
    ) -> ModelDeployment:
        """Deploy a model, choosing the best server if none specified."""
        memory_needed = MODEL_MEMORY_REQUIREMENTS.get(model_name, 16.0)

        if server_id is None:
            server_id = self._pick_best_server(model_name, memory_needed)

        if server_id is None:
            raise RuntimeError(
                f"No server with enough capacity for {model_name} "
                f"({memory_needed:.0f} GB required)"
            )

        container = self._containers.allocate(
            server_id=server_id,
            model_name=model_name,
            memory_gb=memory_needed,
            max_batch_size=max_batch_size,
        )

        deployment = ModelDeployment(
            deployment_id=str(uuid.uuid4()),
            model_name=model_name,
            server_id=server_id,
            container_id=container.container_id,
            status=DeploymentStatus.LOADING,
        )

        self._deployments[deployment.deployment_id] = deployment
        self._model_deployments.setdefault(model_name, []).append(
            deployment.deployment_id
        )

        # Simulate immediate readiness (in production this would be async)
        deployment.status = DeploymentStatus.READY
        deployment.ready_at = time.time()

        return deployment

    def _pick_best_server(
        self, model_name: str, memory_needed: float
    ) -> Optional[str]:
        """Pick the server that already has the model loaded (avoid cold start),
        or the one with the most free memory."""
        candidates = []
        for server in self._fleet.healthy_servers():
            if server.status == ServerStatus.DRAINING:
                continue
            available = server.available_memory_gb
            if available < memory_needed:
                continue
            # Prefer servers that already have this model
            priority = 0 if model_name in server.models_loaded else 1
            candidates.append((priority, -available, server.server_id))

        if not candidates:
            return None
        candidates.sort()
        return candidates[0][2]

    def undeploy(self, deployment_id: str) -> None:
        dep = self._deployments.pop(deployment_id, None)
        if dep is None:
            raise KeyError(f"Deployment {deployment_id} not found")
        self._containers.release(dep.container_id)
        model_deps = self._model_deployments.get(dep.model_name, [])
        if deployment_id in model_deps:
            model_deps.remove(deployment_id)

    def get_deployments(self, model_name: Optional[str] = None) -> list[ModelDeployment]:
        if model_name:
            dep_ids = self._model_deployments.get(model_name, [])
            return [self._deployments[d] for d in dep_ids if d in self._deployments]
        return list(self._deployments.values())

    def ready_containers_for_model(self, model_name: str) -> list[VirtualContainer]:
        """Return containers that are ready to serve a given model."""
        deps = self.get_deployments(model_name)
        result = []
        for dep in deps:
            if dep.status == DeploymentStatus.READY:
                try:
                    result.append(self._containers.get(dep.container_id))
                except KeyError:
                    pass
        return result

    def placement_summary(self) -> list[dict]:
        """Summary of all deployments for the /allocation/plan endpoint."""
        summaries = []
        for dep in self._deployments.values():
            summaries.append({
                "deployment_id": dep.deployment_id,
                "model_name": dep.model_name,
                "server_id": dep.server_id,
                "status": dep.status.value,
                "cold_start_s": dep.cold_start_duration,
            })
        return summaries
