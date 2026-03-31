"""Shared fixtures for GPU platform tests."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from gpu_platform.allocation import (
    AllocationEngine,
    DemandForecaster,
    PriorityScheduler,
    SupplyDemandMatcher,
)
from gpu_platform.app import app
from gpu_platform.fleet import ContainerManager, FleetManager, GPUServer, GPUType
from gpu_platform.routes import router, set_platform_state
from gpu_platform.tenants import (
    PricingEngine,
    QuotaManager,
    Tenant,
    TenantRegistry,
    Tier,
)


@pytest.fixture()
def registry() -> TenantRegistry:
    return TenantRegistry()


@pytest.fixture()
def sample_tenant(registry: TenantRegistry) -> Tenant:
    tenant = Tenant.create(
        name="acme-corp",
        tier=Tier.PRO,
        quota_tokens_per_day=1_000_000,
        rate_limit_rpm=120,
        models_allowed=["llama-7b", "mistral-7b"],
    )
    registry.register(tenant)
    return tenant


@pytest.fixture()
def quota(registry: TenantRegistry) -> QuotaManager:
    return QuotaManager(registry)


@pytest.fixture()
def pricing() -> PricingEngine:
    return PricingEngine()


@pytest.fixture()
def fleet() -> FleetManager:
    return FleetManager()


@pytest.fixture()
def sample_server(fleet: FleetManager) -> GPUServer:
    server = GPUServer.create(GPUType.A100_80GB, gpu_count=2, region="us-east-1")
    fleet.register(server)
    return server


@pytest.fixture()
def containers(fleet: FleetManager) -> ContainerManager:
    return ContainerManager(fleet)


@pytest.fixture()
def client(
    registry: TenantRegistry,
    quota: QuotaManager,
    fleet: FleetManager,
    containers: ContainerManager,
    pricing: PricingEngine,
    sample_tenant: Tenant,
    sample_server: GPUServer,
) -> TestClient:
    """TestClient with all platform components wired up."""
    # Make sure the router is included
    if router not in app.router.routes:
        app.include_router(router)

    matcher = SupplyDemandMatcher(fleet, registry, quota)
    scheduler = PriorityScheduler(pricing)
    forecaster = DemandForecaster(quota)
    allocator = AllocationEngine(fleet)

    set_platform_state(
        registry=registry,
        quota=quota,
        fleet=fleet,
        containers=containers,
        pricing=pricing,
        matcher=matcher,
        scheduler=scheduler,
        forecaster=forecaster,
        allocator=allocator,
    )

    # Load a model onto the sample server so inference can be matched
    sample_server.models_loaded.append("llama-7b")

    return TestClient(app)
