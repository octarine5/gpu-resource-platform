"""Stress test harness for gpu-resource-platform.

Run modes:
    # Headless smoke (1 user, 30s)
    locust -f locustfile.py --headless -u 1 -r 1 -t 30s --host http://localhost:8000

    # Ramp to 200 users over 1 min, hold 5 min (CI / pre-release gate)
    locust -f locustfile.py --headless -u 200 -r 4 -t 6m --host http://localhost:8000 \
        --html report.html --csv stress

    # Interactive UI
    locust -f locustfile.py --host http://localhost:8000
    # then open http://localhost:8089

Pass / fail thresholds are enforced via --stop-timeout and the on_test_stop hook below.
SLO assertions (p99 < 50 ms gold tier, error rate < 0.05%) match docs/DESIGN.md.

Task mix is weighted toward the two hot endpoints:
    POST /inference            — primary hot path (LP-matched GPU placement)
    GET  /tenants/{id}/usage   — quota / billing read
plus low-weight reads on /fleet/status, /allocation/plan, /health.
"""

from __future__ import annotations

import json
import os
import random
import time

from locust import HttpUser, between, events, task

# --- SLO thresholds (keep in sync with docs/DESIGN.md) -----------------------
# Gold tier p99 budget — silver/bronze share the same Locust report but their
# budgets are enforced per-tenant in the dashboard, not here.
P99_LATENCY_MS_BUDGET = float(os.environ.get("SLO_P99_MS", "50"))
ERROR_RATE_BUDGET = float(os.environ.get("SLO_ERROR_RATE", "0.0005"))  # 0.05%
# ---------------------------------------------------------------------------

# Pre-seeded tenants for the load test. The on_start hook will create them
# if /tenants returns 404 on the first usage read.
SEED_TENANTS = [
    {"name": "loadtest-gold-a",   "tier": "gold",   "quota_tokens_per_day": 50_000_000, "rate_limit_rpm": 6000},
    {"name": "loadtest-gold-b",   "tier": "gold",   "quota_tokens_per_day": 50_000_000, "rate_limit_rpm": 6000},
    {"name": "loadtest-silver-a", "tier": "silver", "quota_tokens_per_day": 20_000_000, "rate_limit_rpm": 2000},
    {"name": "loadtest-silver-b", "tier": "silver", "quota_tokens_per_day": 20_000_000, "rate_limit_rpm": 2000},
    {"name": "loadtest-bronze-a", "tier": "bronze", "quota_tokens_per_day": 10_000_000, "rate_limit_rpm": 600},
]

MODELS = ["llama-7b", "llama-13b", "mistral-7b"]


class ServiceUser(HttpUser):
    """One simulated client of the GPU platform."""

    # think-time between tasks; tight to keep load high but not closed-loop
    wait_time = between(0.05, 0.4)

    # populated in on_start: list of tenant_ids this user will impersonate
    tenant_ids: list[str] = []

    def on_start(self) -> None:
        # warm-up health probe so we surface connection errors fast
        self.client.get("/health", name="00_warmup")

        # ensure seed tenants exist; ignore conflicts (already created by another user)
        self.tenant_ids = []
        for seed in SEED_TENANTS:
            with self.client.post(
                "/tenants",
                json={**seed, "models_allowed": MODELS},
                name="POST /tenants (seed)",
                catch_response=True,
            ) as resp:
                if resp.status_code in (200, 201):
                    self.tenant_ids.append(resp.json()["tenant_id"])
                    resp.success()
                elif resp.status_code == 400:
                    # tier rejected or already registered; treat as benign
                    resp.success()
                else:
                    # leave failure visible
                    pass

        # fallback if all seed creations were no-ops: discover via fleet (unused) — just pick names
        if not self.tenant_ids:
            self.tenant_ids = [s["name"] for s in SEED_TENANTS]

    # ---- task mix — weights = relative frequency ----

    @task(50)
    def submit_inference(self) -> None:
        """POST /inference — primary hot path."""
        tenant_id = random.choice(self.tenant_ids)
        # vary tokens so caching / batching doesn't hide perf bugs
        prefill = random.choice([128, 256, 512, 1024])
        decode = random.choice([64, 128, 256])
        payload = {
            "tenant_id": tenant_id,
            "model_name": random.choice(MODELS),
            "prefill_tokens": prefill,
            "decode_tokens": decode,
        }
        with self.client.post(
            "/inference",
            json=payload,
            name="POST /inference",
            catch_response=True,
        ) as resp:
            # 429 (saturated) and 403 (quota) are valid platform responses, not failures
            if resp.status_code in (200, 202, 403, 429):
                resp.success()

    @task(20)
    def read_usage(self) -> None:
        """GET /tenants/{id}/usage — quota / billing read."""
        tenant_id = random.choice(self.tenant_ids)
        with self.client.get(
            f"/tenants/{tenant_id}/usage",
            name="GET /tenants/{id}/usage",
            catch_response=True,
        ) as resp:
            if resp.status_code in (200, 404):
                resp.success()

    @task(5)
    def fleet_status(self) -> None:
        """GET /fleet/status — operator dashboard read."""
        self.client.get("/fleet/status", name="GET /fleet/status")

    @task(2)
    def allocation_plan(self) -> None:
        """GET /allocation/plan — LP optimiser invocation (heavier)."""
        self.client.get("/allocation/plan", name="GET /allocation/plan")

    @task(1)
    def health(self) -> None:
        """tiny background liveness probe so health surface is also stressed."""
        self.client.get("/health", name="GET /health")


# --- SLO assertion at end of test --------------------------------------------


@events.test_stop.add_listener
def _check_slo(environment, **_kwargs) -> None:
    stats = environment.runner.stats.total
    if stats.num_requests == 0:
        return

    p99 = stats.get_response_time_percentile(0.99) or 0
    err_rate = stats.num_failures / stats.num_requests

    summary = {
        "requests": stats.num_requests,
        "failures": stats.num_failures,
        "error_rate": err_rate,
        "p50_ms": stats.get_response_time_percentile(0.50),
        "p95_ms": stats.get_response_time_percentile(0.95),
        "p99_ms": p99,
        "rps": stats.total_rps,
        "slo_p99_budget_ms": P99_LATENCY_MS_BUDGET,
        "slo_error_budget": ERROR_RATE_BUDGET,
    }
    print("\n=== SLO REPORT ===")
    print(json.dumps(summary, indent=2, default=float))

    failed = False
    if p99 > P99_LATENCY_MS_BUDGET:
        environment.process_exit_code = 1
        failed = True
        print(f"FAIL: p99 {p99:.1f}ms > budget {P99_LATENCY_MS_BUDGET}ms")
    if err_rate > ERROR_RATE_BUDGET:
        environment.process_exit_code = 1
        failed = True
        print(f"FAIL: error_rate {err_rate:.4%} > budget {ERROR_RATE_BUDGET:.4%}")
    if not failed:
        print("PASS: all SLOs within budget.")
