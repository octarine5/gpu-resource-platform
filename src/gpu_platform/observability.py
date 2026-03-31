"""Observability: metrics collection for GPU utilization, latency, throughput, and cost."""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Optional

from gpu_platform.fleet import FleetManager
from gpu_platform.tenants import TenantRegistry


@dataclass
class RequestRecord:
    """A single completed inference request for metrics tracking."""

    tenant_id: str
    model_name: str
    prefill_tokens: int
    decode_tokens: int
    latency_ms: float
    cost_usd: float
    server_id: str
    timestamp: float = field(default_factory=time.time)


class MetricsCollector:
    """Collect and aggregate platform-wide observability metrics.

    Tracks:
      - GPU utilization (per server and fleet-wide)
      - Request latency (p50, p95, p99)
      - Throughput (requests/sec, tokens/sec)
      - Cost per tenant
    """

    def __init__(
        self,
        fleet: FleetManager,
        registry: TenantRegistry,
        window_seconds: float = 300.0,
    ) -> None:
        self._fleet = fleet
        self._registry = registry
        self._window = window_seconds
        self._records: list[RequestRecord] = []

    # ------------------------------------------------------------------
    # Recording
    # ------------------------------------------------------------------

    def record_request(
        self,
        tenant_id: str,
        model_name: str,
        prefill_tokens: int,
        decode_tokens: int,
        latency_ms: float,
        cost_usd: float,
        server_id: str,
    ) -> RequestRecord:
        """Record a completed inference request."""
        rec = RequestRecord(
            tenant_id=tenant_id,
            model_name=model_name,
            prefill_tokens=prefill_tokens,
            decode_tokens=decode_tokens,
            latency_ms=latency_ms,
            cost_usd=cost_usd,
            server_id=server_id,
        )
        self._records.append(rec)
        return rec

    # ------------------------------------------------------------------
    # Windowed helpers
    # ------------------------------------------------------------------

    def _recent(self, seconds: Optional[float] = None) -> list[RequestRecord]:
        cutoff = time.time() - (seconds or self._window)
        return [r for r in self._records if r.timestamp >= cutoff]

    # ------------------------------------------------------------------
    # GPU utilization
    # ------------------------------------------------------------------

    def gpu_utilization(self) -> dict:
        """Return per-server and average GPU utilization."""
        servers = self._fleet.list_all()
        per_server = {
            s.server_id: round(s.utilization, 3) for s in servers
        }
        avg = (
            round(sum(s.utilization for s in servers) / len(servers), 3)
            if servers
            else 0.0
        )
        return {"per_server": per_server, "average": avg}

    # ------------------------------------------------------------------
    # Latency
    # ------------------------------------------------------------------

    def latency_stats(self, seconds: Optional[float] = None) -> dict:
        """Compute p50, p95, p99 latency over the recent window."""
        records = self._recent(seconds)
        if not records:
            return {"p50_ms": 0.0, "p95_ms": 0.0, "p99_ms": 0.0, "count": 0}

        latencies = sorted(r.latency_ms for r in records)
        n = len(latencies)
        return {
            "p50_ms": round(latencies[int(n * 0.50)], 2),
            "p95_ms": round(latencies[min(int(n * 0.95), n - 1)], 2),
            "p99_ms": round(latencies[min(int(n * 0.99), n - 1)], 2),
            "count": n,
        }

    # ------------------------------------------------------------------
    # Throughput
    # ------------------------------------------------------------------

    def throughput(self, seconds: Optional[float] = None) -> dict:
        """Requests/sec and tokens/sec over the recent window."""
        window = seconds or self._window
        records = self._recent(window)
        n = len(records)
        total_tokens = sum(r.prefill_tokens + r.decode_tokens for r in records)
        rps = round(n / window, 3) if window > 0 else 0.0
        tps = round(total_tokens / window, 1) if window > 0 else 0.0
        return {
            "requests_per_sec": rps,
            "tokens_per_sec": tps,
            "total_requests": n,
            "total_tokens": total_tokens,
        }

    # ------------------------------------------------------------------
    # Cost per tenant
    # ------------------------------------------------------------------

    def cost_per_tenant(self, seconds: Optional[float] = None) -> dict[str, float]:
        """Aggregate cost by tenant over the recent window."""
        records = self._recent(seconds)
        costs: dict[str, float] = {}
        for r in records:
            costs[r.tenant_id] = round(costs.get(r.tenant_id, 0.0) + r.cost_usd, 8)
        return costs

    # ------------------------------------------------------------------
    # Combined dashboard
    # ------------------------------------------------------------------

    def dashboard(self) -> dict:
        """Return a combined metrics snapshot for the observability dashboard."""
        return {
            "gpu_utilization": self.gpu_utilization(),
            "latency": self.latency_stats(),
            "throughput": self.throughput(),
            "cost_per_tenant": self.cost_per_tenant(),
        }
