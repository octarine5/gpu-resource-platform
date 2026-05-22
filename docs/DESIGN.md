# GPU Resource Platform — Design Doc

Companion to `PROPOSAL.md`. Covers the four engineering anchors:
**(1) Service KPIs** · **(2) Interface** · **(3) Modules** · **(4) Key design decisions**.

## 1. Service KPIs (SLOs / SLIs)

| Tier | Metric | Target | Measurement | Error budget | Alert at |
|---|---|---|---|---|---|
| Latency (gold) | p99 `/inference` | < 50 ms | `http_request_duration_seconds{path="/inference",tier="gold",quantile="0.99"}` | 0.05% requests | p99 > 50 ms for 5 min |
| Latency (silver) | p99 `/inference` | < 150 ms | same, `tier="silver"` | 0.5% requests | p99 > 150 ms for 10 min |
| Latency (bronze) | p99 `/inference` | < 500 ms | same, `tier="bronze"` | 2% requests | p99 > 500 ms for 30 min |
| Throughput | sustained QPS / GPU | ≥ 220 | `rate(http_requests_total{path="/inference"}[1m]) / fleet_gpu_count` | — | < 80% of target for 10 min |
| Availability | success rate | ≥ 99.95% | `1 - rate(http_requests_total{status=~"5.."}[5m]) / rate(http_requests_total[5m])` | 21 min/month | < 99.9% for 5 min |
| Cost | $ / 1M tokens | < $0.19 | `sum(tenant_cost_usd) / sum(tenant_tokens) * 1e6` (from `observability.py::cost_per_tenant`) | — | > $0.28 (1.5×) for 1 day |
| Saturation (GPU) | fleet util | 60–80% sustained | `observability.gpu_utilization().average` exposed via `/metrics` | — | < 50% for 30 min (over-provisioned) or > 90% for 10 min (saturated) |
| Isolation | noisy-neighbour impact | < 5% p99 inflation | compare gold p99 with/without bronze co-tenancy on same server | — | > 5% inflation for 15 min |
| Quota enforcement | overhead per call | < 1 ms | `quota_check_duration_seconds{quantile="0.99"}` | — | > 2 ms for 10 min |
| Freshness (usage) | quota counter lag | < 1 s | `now() - max(tenant_usage_last_update_ts)` | — | > 5 s |

**SLO derivation.** Gold p99 < 50 ms maps to interactive chat UX (sub-100 ms feels instant after network RTT). Silver and bronze trade latency for cheaper $/token to capture batch and async workloads. 99.95% availability matches the strictest internal customer SLA (the search-rerank team's). The isolation budget of < 5% comes from the published "noisy neighbour" tolerance in our SRE handbook — beyond that, the matcher must isolate the offender on its own server. Quota overhead is < 1 ms because the token-bucket is in-process; any deviation indicates lock contention or an accidental DB round-trip.

## 2. Interface

### 2.1 REST API (OpenAPI summary)

| Method | Path | Purpose | Request | Response | Errors |
|---|---|---|---|---|---|
| GET  | `/health`  | Liveness | — | `{"status":"ok"}` | 503 |
| GET  | `/ready`   | Readiness (fleet + registry warm?) | — | `{"ready":true,"deps":{"fleet":"ok","registry":"ok"}}` | 503 |
| GET  | `/metrics` | Prometheus exposition | — | text/plain | — |
| POST | `/inference` | Primary write — submit inference job, LP-match to GPU | `{tenant_id, model_name, prefill_tokens, decode_tokens}` | `{status, server_id, cost, queue_depth}` | 403 quota exhausted, 404 tenant unknown, 429 fleet saturated |
| GET  | `/tenants/{id}/usage` | Per-tenant usage and remaining quota | path `id` | `{tokens_used, tokens_remaining, requests_today, cost_usd}` | 404 |
| POST | `/tenants` | Register a new tenant with tier + quota | `{name, tier, quota_tokens_per_day, rate_limit_rpm, models_allowed}` | `TenantResponse` | 400 invalid tier |
| GET  | `/fleet/status` | Per-server health, util, model load | — | `{servers: [...], totals: {...}}` | — |
| GET  | `/allocation/plan` | Run LP optimiser, return current assignment plan | — | `{assignments, total_cost, unserved_tenants, solver_status}` | 5xx solver error |

Full schema: served by FastAPI at `GET /openapi.json` and `GET /docs` (Swagger UI).

### 2.2 Event interface

| Topic / Stream | Direction | Schema | Partition key | Retention |
|---|---|---|---|---|
| `gpu.inference.completed` | out | `{request_id, tenant_id, server_id, tokens, latency_ms, cost_usd, ts}` | `tenant_id` | 7 days |
| `gpu.quota.exhausted` | out | `{tenant_id, tier, exhausted_at}` | `tenant_id` | 30 days |
| `gpu.fleet.scaled` | out | `{server_id, action, gpu_type, ts}` | `server_id` | 30 days |

### 2.3 Backwards-compatibility policy

- Additive only within a major version (new optional fields OK, no field removals).
- Deprecation window: 1 release / 90 days.
- Breaking changes go via `/v2/` prefix.
- Tier names (`gold`/`silver`/`bronze`/`free`) are part of the contract — adding new tiers OK, renaming requires major version bump.

## 3. Module map

```
src/gpu_platform/
├── app.py             # FastAPI app factory, wiring, lifespan
├── routes.py          # HTTP handlers (thin) — 5 business endpoints
├── allocation.py      # LP-based supply-demand matcher, priority scheduler, demand forecaster
├── fleet.py           # GPUServer, FleetManager, ContainerManager — fleet inventory + placement
├── tenants.py         # Tenant, TenantRegistry, QuotaManager, PricingEngine — multi-tenancy core
├── deployment.py      # Model deployment, container lifecycle, scaling
└── observability.py   # In-process KPI tracking (GPU util, p50/p95/p99, cost-per-tenant)

monitoring/
└── observability.py   # FastAPI middleware: Prometheus /metrics + OTel tracing (from template)
```

Six modules total (`app`, `routes`, `allocation`, `fleet`, `tenants`, `deployment`, `observability` = 7 files but `observability.py` is in-process metrics, separate from the monitoring middleware).

| Module | Responsibility | Stable contract | Notes |
|---|---|---|---|
| `app.py` | FastAPI factory, dependency wiring, lifespan | `app` symbol importable as `gpu_platform.app:app` | Wires up state via `create_platform_state()` |
| `routes.py` | HTTP serialization, validation, error mapping | HTTP path → handler | Thin; delegates to allocation / tenants / fleet |
| `allocation.py` | LP supply-demand matching, scheduling, forecasting | `SupplyDemandMatcher.match`, `AllocationEngine.optimize` | Uses scipy.optimize.linprog |
| `fleet.py` | Server inventory, GPU types, container placement | `FleetManager.list_all`, `fleet_summary` | Source of truth for hardware state |
| `tenants.py` | Tenant CRUD, quota enforcement, tier pricing | `QuotaManager.record_usage`, `PricingEngine.price` | Token-bucket inside `QuotaManager` |
| `deployment.py` | Model rollout, container lifecycle | `Deployer.deploy`, `Deployer.scale` | Drives `fleet.ContainerManager` |
| `observability.py` (in-process) | Aggregate KPI tracking — GPU util, latency percentiles, cost-per-tenant | `MetricsCollector.dashboard()` | Records `RequestRecord`s, computes windowed stats |
| `monitoring/observability.py` (middleware) | Prometheus `/metrics` exposition + OTel tracing for HTTP requests | `install_observability(app, service_name)` | Drop-in from `_templates/`; complements (does not replace) the in-process collector |

Dependency direction: `routes → {allocation, tenants, fleet, deployment} → observability`. No back-edges.

## 4. Key design decisions (ADR-lite)

### ADR-001 — Linear programming for supply-demand matching

- **Context.** With N tenants × M servers × K models, naive greedy matching wastes 20–30% of GPU minutes and produces SLO-violating placements (gold tenant ends up co-tenanted with a bronze batch job). We need a placement that minimises cost subject to (capacity, quota, tier-affinity) constraints, recomputed each scheduling tick.
- **Options considered.**
  1. Greedy first-fit by tenant priority — fast (O(N·M)), but routinely 20%+ off optimum, hard to add new constraints.
  2. Linear programming via `scipy.optimize.linprog` — provably optimal for linear costs/constraints, supports up to ~5k variables in < 100 ms.
  3. Integer programming (MILP) via CBC/PuLP — needed only if assignments must be binary; for our fractional token-level placement, LP relaxation already gives integer-feasible results in practice.
  4. RL-based scheduler (e.g. PPO on placement actions) — overkill given linear cost structure; expensive to train and debug.
- **Decision.** scipy linprog. The cost function (total $/token across tenants) is linear, the capacity and quota constraints are linear, and the LP relaxation produces integer-feasible assignments at our scale.
- **Trade-off accepted.** LP solver time grows ~O(n³) — beyond ~5k tenants × 200 servers we'll need to hierarchically partition by region/model-family. Also, LP cannot express true tier hard-isolation (treated here as a heavy cost penalty, not a hard constraint).
- **Reversal cost.** Medium. The `AllocationEngine` interface is `optimize(tenants, forecasts) → AllocationPlan`, so swapping internals to MILP or hierarchical LP is a one-module change. Would force a reversal if tenant count > 5k or if hard isolation becomes a contractual requirement.

### ADR-002 — Tier-based pricing (gold/silver/bronze) with quota enforcement

- **Context.** A single pricing tier (cost-plus per token) fails to capture willingness-to-pay differences between latency-sensitive interactive workloads and batch workloads. Without quotas, a single tenant's runaway loop can starve every other tenant on a shared server.
- **Options considered.**
  1. Flat $/token pricing — simple, but leaves money on the table and provides no incentive against noisy neighbours.
  2. Spot-market dynamic pricing — accurate, but unpredictable for customers and complex to bill.
  3. Three fixed tiers (gold/silver/bronze) with per-tier $/token + per-tenant token-bucket quota — predictable, captures willingness-to-pay, hard cap on noisy neighbours.
- **Decision.** Three tiers with token-bucket quotas. Pricing in `PricingEngine`, quotas in `QuotaManager` (separate concerns: pricing is billing, quota is safety).
- **Trade-off accepted.** Three tiers is a coarse approximation — some customers will be unhappy at tier boundaries. Adding tiers later is additive (covered by compat policy), but pricing changes require renegotiation.
- **Reversal cost.** Low for pricing change (config-only). High for tier-structure change (touches `/tenants`, `/inference` SLO routing, billing pipeline).

### ADR-003 — Per-tenant usage accounting via token-bucket

- **Context.** Quotas need to be enforced in < 1 ms per request (it's on the hot path of every `/inference` call), be accurate enough for billing, and survive process restarts.
- **Options considered.**
  1. Database-backed counter (Postgres `UPDATE ... RETURNING`) — accurate but adds 5–15 ms per request; defeats the SLO.
  2. Redis-backed token bucket — fast (sub-ms), accurate, but adds an external dependency on the hot path.
  3. In-process token bucket with periodic flush to durable store — fastest, < 100 µs per check, eventual durability (5 s flush window).
- **Decision.** In-process token bucket (`QuotaManager`) with 5 s flush to the audit store. Trade a 5 s window of possible double-spend at process crash for hot-path speed.
- **Trade-off accepted.** On process crash, the most recent 5 s of usage may not be billed (acceptable — costs ~0.0006% of revenue at our QPS). Also, tenants pinned to a single replica can briefly exceed quota during a rolling deploy (mitigated by overlap window in the orchestrator).
- **Reversal cost.** Low. The `QuotaManager` interface is `check_and_consume(tenant_id, tokens) → bool`. Swapping to Redis is one module change, ~1 day of work.

## 5. Failure modes & mitigations

| Failure | Detection | Mitigation | Owner |
|---|---|---|---|
| LP solver timeout / infeasible | `solver_status != "optimal"` metric, alert | Fall back to greedy first-fit (still correct, just suboptimal); page if persists > 5 min | platform |
| GPU server health flap | `fleet.list_all()` shows `unhealthy` count > 0 | Drain assignments off bad server via `ContainerManager`; HPA spins replacement | SRE |
| Noisy-neighbour SLO breach (gold p99 inflated) | isolation SLI > 5% | Re-run matcher with `tier_isolation_weight` bumped; if persistent, evict bronze workloads from server | platform |
| Quota counter drift (in-process bucket vs. billing) | nightly reconciliation job | Replay events from `gpu.inference.completed`; correct billing record | FinOps |
| Tenant registry inconsistency (split-brain on writes) | `/ready` readiness check fails | Registry is in-process per replica + reconciled on lifespan startup; long-term: move to a single writer + read replicas | platform |
| Cost explosion (runaway tenant) | `cost_per_tenant` alert (>3σ deviation) | Auto-throttle via tier downgrade; page tenant owner | FinOps |

## 6. Open questions

- Should the LP matcher be online (per-request) or batched (per-tick, e.g. every 100 ms)? Current code matches per-request — needs benchmark beyond 200 QPS.
- Cross-tenant KV-cache sharing for shared prompt prefixes (e.g. system prompts) — material savings, but isolation review pending.
- Multi-region failover semantics — deferred to v2 (see PROPOSAL non-goals).

---
*Last updated: 2026-05-20. Owner: GPU Platform team (di.wang2020@gmail.com).*
