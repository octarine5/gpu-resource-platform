"""API routes for the GPU Resource Management Platform."""

from __future__ import annotations

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from gpu_platform.allocation import (
    AllocationEngine,
    DemandForecaster,
    PriorityScheduler,
    SupplyDemandMatcher,
)
from gpu_platform.fleet import ContainerManager, FleetManager, GPUServer, GPUType
from gpu_platform.tenants import (
    PricingEngine,
    QuotaManager,
    Tenant,
    TenantRegistry,
    Tier,
)

# ---------------------------------------------------------------------------
# Shared state -- wired up by create_platform_state()
# ---------------------------------------------------------------------------

_registry: TenantRegistry | None = None
_quota: QuotaManager | None = None
_fleet: FleetManager | None = None
_containers: ContainerManager | None = None
_pricing: PricingEngine | None = None
_matcher: SupplyDemandMatcher | None = None
_scheduler: PriorityScheduler | None = None
_forecaster: DemandForecaster | None = None
_allocator: AllocationEngine | None = None


def create_platform_state() -> dict:
    """Initialise all platform components and return them as a dict."""
    global _registry, _quota, _fleet, _containers, _pricing
    global _matcher, _scheduler, _forecaster, _allocator

    _registry = TenantRegistry()
    _quota = QuotaManager(_registry)
    _fleet = FleetManager()
    _containers = ContainerManager(_fleet)
    _pricing = PricingEngine()
    _matcher = SupplyDemandMatcher(_fleet, _registry, _quota)
    _scheduler = PriorityScheduler(_pricing)
    _forecaster = DemandForecaster(_quota)
    _allocator = AllocationEngine(_fleet)

    return {
        "registry": _registry,
        "quota": _quota,
        "fleet": _fleet,
        "containers": _containers,
        "pricing": _pricing,
        "matcher": _matcher,
        "scheduler": _scheduler,
        "forecaster": _forecaster,
        "allocator": _allocator,
    }


def set_platform_state(
    registry: TenantRegistry,
    quota: QuotaManager,
    fleet: FleetManager,
    containers: ContainerManager,
    pricing: PricingEngine,
    matcher: SupplyDemandMatcher,
    scheduler: PriorityScheduler,
    forecaster: DemandForecaster,
    allocator: AllocationEngine,
) -> None:
    """Inject pre-built components (useful for testing)."""
    global _registry, _quota, _fleet, _containers, _pricing
    global _matcher, _scheduler, _forecaster, _allocator
    _registry = registry
    _quota = quota
    _fleet = fleet
    _containers = containers
    _pricing = pricing
    _matcher = matcher
    _scheduler = scheduler
    _forecaster = forecaster
    _allocator = allocator


router = APIRouter()

# ---------------------------------------------------------------------------
# Request / response schemas
# ---------------------------------------------------------------------------


class InferenceRequest(BaseModel):
    tenant_id: str
    model_name: str = "llama-7b"
    prefill_tokens: int = Field(gt=0, default=256)
    decode_tokens: int = Field(gt=0, default=128)


class InferenceResponse(BaseModel):
    status: str
    server_id: str | None = None
    cost: dict | None = None
    queue_depth: int = 0


class TenantCreateRequest(BaseModel):
    name: str
    tier: str = "free"
    quota_tokens_per_day: int = 100_000
    rate_limit_rpm: int = 60
    models_allowed: list[str] = Field(default_factory=lambda: ["llama-7b"])


class TenantResponse(BaseModel):
    tenant_id: str
    name: str
    tier: str
    quota_tokens_per_day: int
    rate_limit_rpm: int
    models_allowed: list[str]


# ---------------------------------------------------------------------------
# POST /inference
# ---------------------------------------------------------------------------


@router.post("/inference", response_model=InferenceResponse)
async def inference(req: InferenceRequest):
    """Submit an inference request, matching it to available GPU capacity."""
    assert _matcher is not None and _scheduler is not None
    assert _registry is not None and _quota is not None

    try:
        tenant = _registry.get(req.tenant_id)
    except KeyError:
        raise HTTPException(status_code=404, detail="Tenant not found")

    total_tokens = req.prefill_tokens + req.decode_tokens

    try:
        server = _matcher.match(req.tenant_id, req.model_name, total_tokens)
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc))
    except RuntimeError as exc:
        raise HTTPException(status_code=429, detail=str(exc))

    entry = _scheduler.enqueue(
        tenant, req.model_name, req.prefill_tokens, req.decode_tokens
    )

    if server is not None:
        _quota.record_usage(req.tenant_id, total_tokens)
        _scheduler.dequeue()  # consume immediately
        return InferenceResponse(
            status="accepted",
            server_id=server.server_id,
            cost=entry["cost"],
            queue_depth=_scheduler.queue_depth(),
        )

    return InferenceResponse(
        status="queued",
        queue_depth=_scheduler.queue_depth(),
    )


# ---------------------------------------------------------------------------
# GET /tenants/{id}/usage
# ---------------------------------------------------------------------------


@router.get("/tenants/{tenant_id}/usage")
async def tenant_usage(tenant_id: str):
    """Return current usage stats for a tenant."""
    assert _quota is not None
    try:
        return _quota.get_usage(tenant_id)
    except KeyError:
        raise HTTPException(status_code=404, detail="Tenant not found")


# ---------------------------------------------------------------------------
# POST /tenants
# ---------------------------------------------------------------------------


@router.post("/tenants", response_model=TenantResponse, status_code=201)
async def create_tenant(req: TenantCreateRequest):
    """Register a new tenant."""
    assert _registry is not None

    # Public product vocabulary uses bronze/silver/gold (see docs/PRODUCT.md).
    # The internal Tier enum predates that vocabulary, so we alias on the
    # API edge to avoid a wide refactor of the allocator + pricing engine.
    _TIER_ALIAS = {
        "bronze": "free",
        "silver": "pro",
        "gold": "enterprise",
    }
    tier_value = _TIER_ALIAS.get(req.tier.lower(), req.tier)

    try:
        tier = Tier(tier_value)
    except ValueError:
        accepted = [t.value for t in Tier] + list(_TIER_ALIAS.keys())
        raise HTTPException(
            status_code=400,
            detail=f"Invalid tier '{req.tier}'. Must be one of: {accepted}",
        )

    tenant = Tenant.create(
        name=req.name,
        tier=tier,
        quota_tokens_per_day=req.quota_tokens_per_day,
        rate_limit_rpm=req.rate_limit_rpm,
        models_allowed=req.models_allowed,
    )
    _registry.register(tenant)

    return TenantResponse(
        tenant_id=tenant.tenant_id,
        name=tenant.name,
        tier=tenant.tier.value,
        quota_tokens_per_day=tenant.quota_tokens_per_day,
        rate_limit_rpm=tenant.rate_limit_rpm,
        models_allowed=tenant.models_allowed,
    )


# ---------------------------------------------------------------------------
# GET /fleet/status
# ---------------------------------------------------------------------------


@router.get("/fleet/status")
async def fleet_status():
    """Return a summary of the GPU fleet."""
    assert _fleet is not None
    return _fleet.fleet_summary()


# ---------------------------------------------------------------------------
# GET /allocation/plan
# ---------------------------------------------------------------------------


@router.get("/allocation/plan")
async def allocation_plan():
    """Run the allocation optimizer and return the current plan."""
    assert _allocator is not None and _forecaster is not None
    assert _registry is not None

    tenants = _registry.list_all()
    forecasts = {}
    for tenant in tenants:
        forecasts[tenant.tenant_id] = _forecaster.forecast(tenant)

    plan = _allocator.optimize(tenants, forecasts)
    return {
        "assignments": plan.assignments,
        "total_cost": plan.total_cost,
        "unserved_tenants": plan.unserved_tenants,
        "solver_status": plan.solver_status,
    }
