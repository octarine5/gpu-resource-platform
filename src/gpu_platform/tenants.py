"""Tenant management, quota enforcement, and per-token pricing."""

from __future__ import annotations

import time
import uuid
from dataclasses import dataclass, field
from enum import Enum
from typing import Optional


class Tier(str, Enum):
    FREE = "free"
    STARTER = "starter"
    PRO = "pro"
    ENTERPRISE = "enterprise"


@dataclass
class Tenant:
    """Represents a platform tenant with quota and access controls."""

    tenant_id: str
    name: str
    tier: Tier
    quota_tokens_per_day: int
    rate_limit_rpm: int  # requests per minute
    models_allowed: list[str] = field(default_factory=list)
    created_at: float = field(default_factory=time.time)

    @classmethod
    def create(
        cls,
        name: str,
        tier: Tier = Tier.FREE,
        quota_tokens_per_day: int = 100_000,
        rate_limit_rpm: int = 60,
        models_allowed: Optional[list[str]] = None,
    ) -> Tenant:
        return cls(
            tenant_id=str(uuid.uuid4()),
            name=name,
            tier=tier,
            quota_tokens_per_day=quota_tokens_per_day,
            rate_limit_rpm=rate_limit_rpm,
            models_allowed=models_allowed or ["llama-7b"],
        )


class TenantRegistry:
    """CRUD operations for tenant management."""

    def __init__(self) -> None:
        self._tenants: dict[str, Tenant] = {}

    def register(self, tenant: Tenant) -> Tenant:
        if tenant.tenant_id in self._tenants:
            raise ValueError(f"Tenant {tenant.tenant_id} already registered")
        self._tenants[tenant.tenant_id] = tenant
        return tenant

    def get(self, tenant_id: str) -> Tenant:
        if tenant_id not in self._tenants:
            raise KeyError(f"Tenant {tenant_id} not found")
        return self._tenants[tenant_id]

    def update(self, tenant_id: str, **kwargs) -> Tenant:
        tenant = self.get(tenant_id)
        for key, value in kwargs.items():
            if not hasattr(tenant, key):
                raise AttributeError(f"Tenant has no attribute '{key}'")
            setattr(tenant, key, value)
        return tenant

    def delete(self, tenant_id: str) -> None:
        if tenant_id not in self._tenants:
            raise KeyError(f"Tenant {tenant_id} not found")
        del self._tenants[tenant_id]

    def list_all(self) -> list[Tenant]:
        return list(self._tenants.values())


class QuotaManager:
    """Track per-tenant token usage and enforce daily limits."""

    def __init__(self, registry: TenantRegistry) -> None:
        self._registry = registry
        # {tenant_id: {"date": "YYYY-MM-DD", "tokens_used": int}}
        self._usage: dict[str, dict] = {}
        # {tenant_id: [timestamp, ...]} for rate limiting
        self._request_timestamps: dict[str, list[float]] = {}

    def _current_date(self) -> str:
        return time.strftime("%Y-%m-%d", time.gmtime())

    def _get_usage_record(self, tenant_id: str) -> dict:
        today = self._current_date()
        record = self._usage.get(tenant_id)
        if record is None or record["date"] != today:
            record = {"date": today, "tokens_used": 0}
            self._usage[tenant_id] = record
        return record

    def get_usage(self, tenant_id: str) -> dict:
        """Return current usage stats for a tenant."""
        tenant = self._registry.get(tenant_id)
        record = self._get_usage_record(tenant_id)
        return {
            "tenant_id": tenant_id,
            "date": record["date"],
            "tokens_used": record["tokens_used"],
            "tokens_remaining": max(
                0, tenant.quota_tokens_per_day - record["tokens_used"]
            ),
            "quota_tokens_per_day": tenant.quota_tokens_per_day,
        }

    def check_quota(self, tenant_id: str, tokens_requested: int) -> bool:
        """Return True if the tenant has enough quota for the request."""
        tenant = self._registry.get(tenant_id)
        record = self._get_usage_record(tenant_id)
        return (record["tokens_used"] + tokens_requested) <= tenant.quota_tokens_per_day

    def check_rate_limit(self, tenant_id: str) -> bool:
        """Return True if the tenant is within their rate limit."""
        tenant = self._registry.get(tenant_id)
        now = time.time()
        window_start = now - 60.0

        timestamps = self._request_timestamps.get(tenant_id, [])
        # Prune old timestamps
        timestamps = [t for t in timestamps if t > window_start]
        self._request_timestamps[tenant_id] = timestamps

        return len(timestamps) < tenant.rate_limit_rpm

    def record_usage(self, tenant_id: str, tokens: int) -> None:
        """Record token usage and a request timestamp."""
        record = self._get_usage_record(tenant_id)
        record["tokens_used"] += tokens

        now = time.time()
        self._request_timestamps.setdefault(tenant_id, []).append(now)

    def reset_usage(self, tenant_id: str) -> None:
        """Reset usage for a tenant (e.g. for testing)."""
        self._usage.pop(tenant_id, None)
        self._request_timestamps.pop(tenant_id, None)


# Pricing rates in USD per 1M tokens
_BASE_RATES = {
    "prefill": 0.15,   # input tokens
    "decode": 0.60,    # output tokens
}

_TIER_DISCOUNTS: dict[Tier, float] = {
    Tier.FREE: 1.0,        # no discount
    Tier.STARTER: 0.90,    # 10% off
    Tier.PRO: 0.75,        # 25% off
    Tier.ENTERPRISE: 0.55, # 45% off
}

_OFF_PEAK_DISCOUNT = 0.80  # 20% off during off-peak


class PricingEngine:
    """Per-token pricing with tier discounts and off-peak rates."""

    def __init__(
        self,
        base_rates: Optional[dict[str, float]] = None,
        tier_discounts: Optional[dict[Tier, float]] = None,
    ) -> None:
        self._base_rates = base_rates or dict(_BASE_RATES)
        self._tier_discounts = tier_discounts or dict(_TIER_DISCOUNTS)

    @staticmethod
    def is_off_peak() -> bool:
        """Off-peak: 22:00-06:00 UTC."""
        hour = int(time.strftime("%H", time.gmtime()))
        return hour >= 22 or hour < 6

    def price_per_million(
        self, phase: str, tier: Tier, off_peak: Optional[bool] = None
    ) -> float:
        """Return price per 1M tokens for a given phase and tier."""
        if phase not in self._base_rates:
            raise ValueError(f"Unknown phase '{phase}', expected 'prefill' or 'decode'")
        base = self._base_rates[phase]
        discount = self._tier_discounts.get(tier, 1.0)
        price = base * discount
        if off_peak is None:
            off_peak = self.is_off_peak()
        if off_peak:
            price *= _OFF_PEAK_DISCOUNT
        return round(price, 6)

    def calculate_cost(
        self,
        prefill_tokens: int,
        decode_tokens: int,
        tier: Tier,
        off_peak: Optional[bool] = None,
    ) -> dict:
        """Calculate the total cost for an inference request."""
        prefill_rate = self.price_per_million("prefill", tier, off_peak)
        decode_rate = self.price_per_million("decode", tier, off_peak)
        prefill_cost = (prefill_tokens / 1_000_000) * prefill_rate
        decode_cost = (decode_tokens / 1_000_000) * decode_rate
        return {
            "prefill_tokens": prefill_tokens,
            "decode_tokens": decode_tokens,
            "prefill_rate_per_million": prefill_rate,
            "decode_rate_per_million": decode_rate,
            "prefill_cost": round(prefill_cost, 8),
            "decode_cost": round(decode_cost, 8),
            "total_cost": round(prefill_cost + decode_cost, 8),
        }
