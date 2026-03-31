"""Supply-demand matching and allocation engine using linear programming."""

from __future__ import annotations

import math
import random
import time
from dataclasses import dataclass, field
from typing import Optional

from scipy.optimize import linprog

from gpu_platform.fleet import FleetManager, GPUServer, GPUType, ServerStatus
from gpu_platform.tenants import PricingEngine, QuotaManager, Tenant, TenantRegistry, Tier


# Hourly cost to operate each GPU type (USD)
GPU_HOURLY_COST: dict[GPUType, float] = {
    GPUType.A100_40GB: 1.10,
    GPUType.A100_80GB: 1.80,
    GPUType.H100_80GB: 3.50,
    GPUType.L40S: 0.80,
}


@dataclass
class DemandForecast:
    """Predicted demand for a tenant over a future time window."""

    tenant_id: str
    hour_offsets: list[int]              # e.g. [0, 1, 2, ..., 11]
    predicted_tokens: list[int]          # predicted tokens per hour
    confidence: float = 0.8             # 0-1

    @property
    def total_tokens(self) -> int:
        return sum(self.predicted_tokens)

    @property
    def peak_tokens_per_hour(self) -> int:
        return max(self.predicted_tokens) if self.predicted_tokens else 0


class DemandForecaster:
    """Predict per-tenant demand for the next 12 hours.

    Uses a simple model: recent average usage scaled by time-of-day factors.
    In production this would use a proper ML model.
    """

    # Relative demand by hour-of-day (UTC). Peak around 14-20 UTC.
    _HOUR_FACTORS = [
        0.3, 0.2, 0.15, 0.15, 0.2, 0.3,   # 00-05
        0.5, 0.7, 0.85, 0.95, 1.0, 1.0,    # 06-11
        0.95, 0.9, 1.0, 1.05, 1.1, 1.1,    # 12-17
        1.0, 0.9, 0.8, 0.6, 0.45, 0.35,    # 18-23
    ]

    def __init__(self, quota_manager: QuotaManager) -> None:
        self._quota_manager = quota_manager

    def forecast(
        self, tenant: Tenant, horizon_hours: int = 12
    ) -> DemandForecast:
        """Generate a demand forecast for the next `horizon_hours`."""
        usage = self._quota_manager.get_usage(tenant.tenant_id)
        current_hour = int(time.strftime("%H", time.gmtime()))
        hours_elapsed = max(current_hour, 1)
        hourly_avg = usage["tokens_used"] / hours_elapsed if hours_elapsed > 0 else (
            tenant.quota_tokens_per_day / 24
        )

        hour_offsets = list(range(horizon_hours))
        predicted = []
        for offset in hour_offsets:
            future_hour = (current_hour + offset) % 24
            factor = self._HOUR_FACTORS[future_hour]
            noise = random.uniform(0.9, 1.1)
            tokens = int(hourly_avg * factor * noise)
            predicted.append(max(0, tokens))

        return DemandForecast(
            tenant_id=tenant.tenant_id,
            hour_offsets=hour_offsets,
            predicted_tokens=predicted,
        )


@dataclass
class AllocationPlan:
    """Result of the allocation optimizer."""

    assignments: dict[str, str]   # tenant_id -> server_id
    total_cost: float
    unserved_tenants: list[str]
    solver_status: str


class AllocationEngine:
    """Use linear programming to minimize total cost while meeting SLAs.

    We model the problem as: assign each tenant to one server such that
    total GPU hourly cost is minimized, subject to capacity constraints.
    """

    def __init__(self, fleet: FleetManager) -> None:
        self._fleet = fleet

    def optimize(
        self,
        tenants: list[Tenant],
        forecasts: dict[str, DemandForecast],
    ) -> AllocationPlan:
        """Solve assignment of tenants to servers via LP relaxation."""
        servers = self._fleet.healthy_servers()

        if not servers or not tenants:
            return AllocationPlan(
                assignments={},
                total_cost=0.0,
                unserved_tenants=[t.tenant_id for t in tenants],
                solver_status="no_capacity" if not servers else "no_demand",
            )

        n_tenants = len(tenants)
        n_servers = len(servers)
        n_vars = n_tenants * n_servers  # x[i,j] = fraction of tenant i on server j

        # Cost coefficients: cost of assigning tenant i to server j
        # Proportional to demand * server hourly cost
        c = []
        for i, tenant in enumerate(tenants):
            fc = forecasts.get(tenant.tenant_id)
            demand = fc.peak_tokens_per_hour if fc else tenant.quota_tokens_per_day / 24
            for j, server in enumerate(servers):
                hourly_cost = GPU_HOURLY_COST.get(server.gpu_type, 2.0)
                # Normalize: lower cost for higher-memory servers (more efficient)
                efficiency = server.memory_gb / 80.0
                cost = hourly_cost * (demand / 1_000_000) / max(efficiency, 0.1)
                c.append(cost)

        # Constraint 1: each tenant is fully assigned (sum over servers = 1)
        A_eq = []
        b_eq = []
        for i in range(n_tenants):
            row = [0.0] * n_vars
            for j in range(n_servers):
                row[i * n_servers + j] = 1.0
            A_eq.append(row)
            b_eq.append(1.0)

        # Constraint 2: server capacity (sum of assigned demand <= available capacity)
        A_ub = []
        b_ub = []
        for j, server in enumerate(servers):
            row = [0.0] * n_vars
            for i, tenant in enumerate(tenants):
                fc = forecasts.get(tenant.tenant_id)
                demand = fc.peak_tokens_per_hour if fc else tenant.quota_tokens_per_day / 24
                # Normalize demand to a 0-1 capacity unit
                row[i * n_servers + j] = demand / 1_000_000
            A_ub.append(row)
            capacity = server.available_memory_gb / 10.0  # ~capacity units
            b_ub.append(capacity)

        bounds = [(0.0, 1.0)] * n_vars

        result = linprog(
            c, A_ub=A_ub, b_ub=b_ub, A_eq=A_eq, b_eq=b_eq,
            bounds=bounds, method="highs",
        )

        assignments = {}
        unserved = []
        if result.success:
            for i, tenant in enumerate(tenants):
                best_j = -1
                best_val = -1.0
                for j in range(n_servers):
                    val = result.x[i * n_servers + j]
                    if val > best_val:
                        best_val = val
                        best_j = j
                if best_val > 0.01:
                    assignments[tenant.tenant_id] = servers[best_j].server_id
                else:
                    unserved.append(tenant.tenant_id)

        return AllocationPlan(
            assignments=assignments,
            total_cost=round(result.fun, 4) if result.success else 0.0,
            unserved_tenants=unserved,
            solver_status="optimal" if result.success else result.message,
        )


class SupplyDemandMatcher:
    """Match tenant inference requests to available GPU capacity."""

    def __init__(
        self,
        fleet: FleetManager,
        registry: TenantRegistry,
        quota_manager: QuotaManager,
    ) -> None:
        self._fleet = fleet
        self._registry = registry
        self._quota_manager = quota_manager

    def match(
        self, tenant_id: str, model_name: str, tokens_needed: int
    ) -> Optional[GPUServer]:
        """Find the best available server for a request."""
        tenant = self._registry.get(tenant_id)

        if model_name not in tenant.models_allowed:
            raise PermissionError(
                f"Tenant {tenant_id} not allowed to use model '{model_name}'"
            )

        if not self._quota_manager.check_quota(tenant_id, tokens_needed):
            raise RuntimeError(f"Tenant {tenant_id} has exceeded daily quota")

        if not self._quota_manager.check_rate_limit(tenant_id):
            raise RuntimeError(f"Tenant {tenant_id} rate-limited")

        # Find servers that have the model loaded and have capacity
        candidates = []
        for server in self._fleet.healthy_servers():
            if model_name in server.models_loaded and server.utilization < 0.95:
                candidates.append(server)

        if not candidates:
            # Fall back to any healthy server with capacity
            candidates = [
                s for s in self._fleet.healthy_servers() if s.utilization < 0.9
            ]

        if not candidates:
            return None

        # Pick least-utilized server
        candidates.sort(key=lambda s: s.utilization)
        return candidates[0]


class PriorityScheduler:
    """Schedule requests with priority: higher-tier tenants first, off-peak discounts."""

    def __init__(self, pricing: PricingEngine) -> None:
        self._pricing = pricing
        self._queue: list[dict] = []

    _TIER_PRIORITY = {
        Tier.ENTERPRISE: 0,
        Tier.PRO: 1,
        Tier.STARTER: 2,
        Tier.FREE: 3,
    }

    def enqueue(
        self,
        tenant: Tenant,
        model_name: str,
        prefill_tokens: int,
        decode_tokens: int,
    ) -> dict:
        """Add a request to the priority queue."""
        off_peak = self._pricing.is_off_peak()
        cost = self._pricing.calculate_cost(
            prefill_tokens, decode_tokens, tenant.tier, off_peak
        )

        entry = {
            "tenant_id": tenant.tenant_id,
            "model_name": model_name,
            "prefill_tokens": prefill_tokens,
            "decode_tokens": decode_tokens,
            "priority": self._TIER_PRIORITY.get(tenant.tier, 3),
            "off_peak": off_peak,
            "cost": cost,
            "enqueued_at": time.time(),
        }
        self._queue.append(entry)
        # Keep sorted by priority then enqueue time
        self._queue.sort(key=lambda e: (e["priority"], e["enqueued_at"]))
        return entry

    def dequeue(self) -> Optional[dict]:
        if self._queue:
            return self._queue.pop(0)
        return None

    def queue_depth(self) -> int:
        return len(self._queue)

    def queue_summary(self) -> dict:
        return {
            "depth": len(self._queue),
            "by_priority": {
                p: sum(1 for e in self._queue if e["priority"] == p)
                for p in range(4)
            },
        }
