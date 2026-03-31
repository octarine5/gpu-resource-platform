"""Tests for tenant management, quota enforcement, and pricing."""

from __future__ import annotations

import pytest

from gpu_platform.tenants import (
    PricingEngine,
    QuotaManager,
    Tenant,
    TenantRegistry,
    Tier,
)


class TestTenantRegistry:
    def test_register_and_get(self, registry: TenantRegistry):
        tenant = Tenant.create(name="test-co", tier=Tier.STARTER)
        registry.register(tenant)
        assert registry.get(tenant.tenant_id).name == "test-co"

    def test_duplicate_register_raises(self, registry: TenantRegistry):
        tenant = Tenant.create(name="dup")
        registry.register(tenant)
        with pytest.raises(ValueError, match="already registered"):
            registry.register(tenant)

    def test_get_missing_raises(self, registry: TenantRegistry):
        with pytest.raises(KeyError):
            registry.get("nonexistent")

    def test_update(self, registry: TenantRegistry, sample_tenant: Tenant):
        registry.update(sample_tenant.tenant_id, name="renamed")
        assert registry.get(sample_tenant.tenant_id).name == "renamed"

    def test_delete(self, registry: TenantRegistry, sample_tenant: Tenant):
        registry.delete(sample_tenant.tenant_id)
        with pytest.raises(KeyError):
            registry.get(sample_tenant.tenant_id)

    def test_list_all(self, registry: TenantRegistry, sample_tenant: Tenant):
        assert len(registry.list_all()) == 1


class TestQuotaManager:
    def test_check_quota_within_limit(
        self, quota: QuotaManager, sample_tenant: Tenant
    ):
        assert quota.check_quota(sample_tenant.tenant_id, 1000) is True

    def test_check_quota_exceeds_limit(
        self, quota: QuotaManager, sample_tenant: Tenant
    ):
        quota.record_usage(sample_tenant.tenant_id, sample_tenant.quota_tokens_per_day)
        assert quota.check_quota(sample_tenant.tenant_id, 1) is False

    def test_record_usage(self, quota: QuotaManager, sample_tenant: Tenant):
        quota.record_usage(sample_tenant.tenant_id, 5000)
        usage = quota.get_usage(sample_tenant.tenant_id)
        assert usage["tokens_used"] == 5000
        assert usage["tokens_remaining"] == sample_tenant.quota_tokens_per_day - 5000

    def test_rate_limit(self, quota: QuotaManager, sample_tenant: Tenant):
        for _ in range(sample_tenant.rate_limit_rpm):
            assert quota.check_rate_limit(sample_tenant.tenant_id) is True
            quota.record_usage(sample_tenant.tenant_id, 1)
        assert quota.check_rate_limit(sample_tenant.tenant_id) is False

    def test_reset_usage(self, quota: QuotaManager, sample_tenant: Tenant):
        quota.record_usage(sample_tenant.tenant_id, 9999)
        quota.reset_usage(sample_tenant.tenant_id)
        usage = quota.get_usage(sample_tenant.tenant_id)
        assert usage["tokens_used"] == 0


class TestPricingEngine:
    def test_price_per_million_base(self, pricing: PricingEngine):
        rate = pricing.price_per_million("prefill", Tier.FREE, off_peak=False)
        assert rate == 0.15

    def test_price_per_million_pro_discount(self, pricing: PricingEngine):
        rate = pricing.price_per_million("prefill", Tier.PRO, off_peak=False)
        assert rate == round(0.15 * 0.75, 6)

    def test_off_peak_discount(self, pricing: PricingEngine):
        on_peak = pricing.price_per_million("decode", Tier.FREE, off_peak=False)
        off_peak = pricing.price_per_million("decode", Tier.FREE, off_peak=True)
        assert off_peak < on_peak
        assert off_peak == round(on_peak * 0.80, 6)

    def test_calculate_cost(self, pricing: PricingEngine):
        result = pricing.calculate_cost(1_000_000, 500_000, Tier.FREE, off_peak=False)
        assert result["prefill_cost"] == 0.15
        assert abs(result["total_cost"] - (result["prefill_cost"] + result["decode_cost"])) < 1e-7

    def test_invalid_phase_raises(self, pricing: PricingEngine):
        with pytest.raises(ValueError, match="Unknown phase"):
            pricing.price_per_million("invalid", Tier.FREE)
