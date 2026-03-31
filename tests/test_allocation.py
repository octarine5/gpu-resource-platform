"""Tests for allocation engine, demand forecasting, and API routes."""

from __future__ import annotations

import pytest

from gpu_platform.allocation import (
    AllocationEngine,
    DemandForecaster,
    PriorityScheduler,
    SupplyDemandMatcher,
)
from gpu_platform.fleet import FleetManager, GPUServer, GPUType
from gpu_platform.tenants import (
    PricingEngine,
    QuotaManager,
    Tenant,
    TenantRegistry,
    Tier,
)


class TestDemandForecaster:
    def test_forecast_returns_12_hours(
        self, quota: QuotaManager, sample_tenant: Tenant
    ):
        forecaster = DemandForecaster(quota)
        fc = forecaster.forecast(sample_tenant, horizon_hours=12)
        assert len(fc.hour_offsets) == 12
        assert len(fc.predicted_tokens) == 12
        assert fc.total_tokens >= 0

    def test_forecast_custom_horizon(
        self, quota: QuotaManager, sample_tenant: Tenant
    ):
        forecaster = DemandForecaster(quota)
        fc = forecaster.forecast(sample_tenant, horizon_hours=6)
        assert len(fc.predicted_tokens) == 6

    def test_peak_tokens(self, quota: QuotaManager, sample_tenant: Tenant):
        forecaster = DemandForecaster(quota)
        fc = forecaster.forecast(sample_tenant)
        assert fc.peak_tokens_per_hour >= 0
        assert fc.peak_tokens_per_hour <= fc.total_tokens


class TestAllocationEngine:
    def test_optimize_with_servers_and_tenants(
        self,
        fleet: FleetManager,
        registry: TenantRegistry,
        quota: QuotaManager,
        sample_server: GPUServer,
        sample_tenant: Tenant,
    ):
        allocator = AllocationEngine(fleet)
        forecaster = DemandForecaster(quota)
        fc = forecaster.forecast(sample_tenant)
        plan = allocator.optimize([sample_tenant], {sample_tenant.tenant_id: fc})
        assert plan.solver_status == "optimal"
        assert sample_tenant.tenant_id in plan.assignments

    def test_optimize_no_servers(self, registry: TenantRegistry, sample_tenant: Tenant):
        empty_fleet = FleetManager()
        allocator = AllocationEngine(empty_fleet)
        plan = allocator.optimize([sample_tenant], {})
        assert plan.solver_status == "no_capacity"
        assert sample_tenant.tenant_id in plan.unserved_tenants

    def test_optimize_no_tenants(self, fleet: FleetManager, sample_server: GPUServer):
        allocator = AllocationEngine(fleet)
        plan = allocator.optimize([], {})
        assert plan.solver_status == "no_demand"


class TestSupplyDemandMatcher:
    def test_match_success(
        self,
        fleet: FleetManager,
        registry: TenantRegistry,
        quota: QuotaManager,
        sample_server: GPUServer,
        sample_tenant: Tenant,
    ):
        sample_server.models_loaded.append("llama-7b")
        matcher = SupplyDemandMatcher(fleet, registry, quota)
        server = matcher.match(sample_tenant.tenant_id, "llama-7b", 1000)
        assert server is not None
        assert server.server_id == sample_server.server_id

    def test_match_model_not_allowed(
        self,
        fleet: FleetManager,
        registry: TenantRegistry,
        quota: QuotaManager,
        sample_server: GPUServer,
        sample_tenant: Tenant,
    ):
        matcher = SupplyDemandMatcher(fleet, registry, quota)
        with pytest.raises(PermissionError, match="not allowed"):
            matcher.match(sample_tenant.tenant_id, "gpt-4", 1000)

    def test_match_quota_exceeded(
        self,
        fleet: FleetManager,
        registry: TenantRegistry,
        quota: QuotaManager,
        sample_server: GPUServer,
        sample_tenant: Tenant,
    ):
        quota.record_usage(
            sample_tenant.tenant_id, sample_tenant.quota_tokens_per_day
        )
        matcher = SupplyDemandMatcher(fleet, registry, quota)
        with pytest.raises(RuntimeError, match="exceeded daily quota"):
            matcher.match(sample_tenant.tenant_id, "llama-7b", 1000)


class TestPriorityScheduler:
    def test_enqueue_and_dequeue(self, pricing: PricingEngine, sample_tenant: Tenant):
        scheduler = PriorityScheduler(pricing)
        scheduler.enqueue(sample_tenant, "llama-7b", 256, 128)
        assert scheduler.queue_depth() == 1
        entry = scheduler.dequeue()
        assert entry is not None
        assert entry["tenant_id"] == sample_tenant.tenant_id
        assert scheduler.queue_depth() == 0

    def test_priority_ordering(self, pricing: PricingEngine):
        scheduler = PriorityScheduler(pricing)
        free_tenant = Tenant.create(name="free-user", tier=Tier.FREE)
        ent_tenant = Tenant.create(name="enterprise-user", tier=Tier.ENTERPRISE)

        scheduler.enqueue(free_tenant, "llama-7b", 100, 50)
        scheduler.enqueue(ent_tenant, "llama-7b", 100, 50)

        first = scheduler.dequeue()
        assert first["tenant_id"] == ent_tenant.tenant_id

    def test_queue_summary(self, pricing: PricingEngine, sample_tenant: Tenant):
        scheduler = PriorityScheduler(pricing)
        scheduler.enqueue(sample_tenant, "llama-7b", 100, 50)
        summary = scheduler.queue_summary()
        assert summary["depth"] == 1


class TestAPIRoutes:
    def test_health(self, client):
        resp = client.get("/health")
        assert resp.status_code == 200

    def test_create_tenant(self, client):
        resp = client.post(
            "/tenants",
            json={"name": "new-co", "tier": "starter"},
        )
        assert resp.status_code == 201
        assert resp.json()["name"] == "new-co"

    def test_create_tenant_invalid_tier(self, client):
        resp = client.post(
            "/tenants",
            json={"name": "bad", "tier": "invalid"},
        )
        assert resp.status_code == 400

    def test_tenant_usage(self, client, sample_tenant: Tenant):
        resp = client.get(f"/tenants/{sample_tenant.tenant_id}/usage")
        assert resp.status_code == 200
        assert resp.json()["tenant_id"] == sample_tenant.tenant_id

    def test_tenant_usage_not_found(self, client):
        resp = client.get("/tenants/nonexistent/usage")
        assert resp.status_code == 404

    def test_fleet_status(self, client):
        resp = client.get("/fleet/status")
        assert resp.status_code == 200
        assert "total_servers" in resp.json()

    def test_allocation_plan(self, client):
        resp = client.get("/allocation/plan")
        assert resp.status_code == 200
        assert "solver_status" in resp.json()

    def test_inference_accepted(self, client, sample_tenant: Tenant):
        resp = client.post(
            "/inference",
            json={
                "tenant_id": sample_tenant.tenant_id,
                "model_name": "llama-7b",
                "prefill_tokens": 256,
                "decode_tokens": 128,
            },
        )
        assert resp.status_code == 200
        data = resp.json()
        assert data["status"] == "accepted"
        assert data["server_id"] is not None

    def test_inference_tenant_not_found(self, client):
        resp = client.post(
            "/inference",
            json={"tenant_id": "nonexistent", "model_name": "llama-7b"},
        )
        assert resp.status_code == 404
