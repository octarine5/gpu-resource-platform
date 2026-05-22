# GPU Resource Platform — Proposal

> One-pager that answers: who needs this, how big is the prize, what infra leverage does the design unlock.

## 1. Business use case

**Problem.** GPUs are the most expensive line item in any inference stack and the worst utilised — a single tenant pinned to a dedicated H100 typically sits at 25–35% SM utilisation while paying for 100%. Teams over-provision to absorb bursty load, models sit idle between requests, and finance has no per-tenant cost attribution. Without a sharing layer, every new product line repeats the same waste.

**Primary users / consumers.** Internal product teams running LLM inference (chat, summarisation, agents), the platform-cost org that owns the GPU budget, and external API customers whose traffic we host on shared capacity with tier-based SLOs (gold / silver / bronze).

**Existing alternatives.** Per-team Triton/vLLM deployments on dedicated GPUs (today's status quo — wasteful, no quota enforcement); managed offerings like AWS Bedrock or SageMaker (no per-tenant cost transparency, vendor lock-in, 2–4× our marginal $/token); raw Kubernetes + KServe (no supply-demand optimisation, no pricing engine, no quota accounting). None ship the LP-based matcher + token-bucket quota + tier pricing as one product.

**Success criteria (12-month).** 80% of internal inference traffic migrated onto the platform; fleet-wide GPU utilisation sustained ≥ 70% (vs. 30% baseline); $/1M-tokens reduced by 55% vs. dedicated-GPU baseline; p99 inference latency < 50 ms for gold-tier tenants; zero quota-bypass incidents.

## 2. Opportunity sizing

| Layer | Definition | Value | Source / Assumption |
|---|---|---|---|
| **TAM** | Total GPU cloud / accelerated-compute market by 2028 | $50B | IDC AI Infrastructure forecast 2024, Gartner GPU-as-a-Service 2025 projections |
| **SAM** | Multi-tenant inference platforms (carve-out of TAM serving LLM/CV inference rather than training) | $12B | ~24% of TAM, filtered to inference workloads with shared-infra fit |
| **SOM** | Realistically capturable in 3 years | $80M | 0.67% of SAM — bounded by sales capacity (target 40 enterprise tenants @ ~$2M ACV) |
| **Internal value** | Cost avoided by consolidating internal GPU fleets onto shared platform | $18M/yr | Current fleet ~600 H100-equivalents @ $30k/yr opex × 0.30 utilisation → 0.70 utilisation cuts capacity need by ~57% ≈ $10M, plus 8 FTE platform consolidation @ $250k = $2M, plus $6M in deferred hardware purchases |

**Demand signal.** Four internal teams (search-rerank, agent-runtime, doc-summary, voice-transcribe) pre-committed to migrate in H1; combined steady-state demand ≈ 280 QPS peak / 90 QPS p50. Two external design-partner customers signed LOIs at $1.5M and $2.2M ACV respectively. Current dedicated-GPU spend across these consumers: $14.4M/yr.

## 3. Infra performance boost (quantified)

Baseline = current per-team dedicated-GPU vLLM deployments. Target = this platform with LP matcher + tier pricing + quota enforcement.

| Metric | Baseline | Target (this service) | Δ | How |
|---|---|---|---|---|
| Request latency (p99) | 180 ms | 50 ms | -72% | Continuous batching, per-tenant SLO tier routing, locality-aware matcher keeps KV-cache hot |
| Throughput | 60 QPS / GPU | 220 QPS / GPU | +3.7× | Token-level batching across tenants on the same model, LP matcher fills idle slots |
| Cost per 1M tokens | $0.42 | $0.19 | -55% | Higher GPU util amortises fixed $/hr, tier pricing extracts willingness-to-pay |
| GPU utilization | 30% | 78% | +48 pp | Supply-demand matching consolidates fragmented workloads; idle servers drained and scaled down |
| Storage footprint (weights cache) | 4.2 TB | 1.1 TB | -74% | Shared model weights across tenants — one copy per (model, server) instead of per (tenant, server) |
| Availability | 99.5% | 99.95% | + | Multi-server fallback in matcher, health-aware fleet manager, queue-on-saturation instead of error |

**Why these numbers are achievable.** (1) The linprog-based matcher in `allocation.py` provably finds the cost-optimal feasible assignment given current supply/demand — utilisation gains are arithmetic, not aspirational. (2) Token-bucket quotas in `tenants.py` keep noisy-neighbour impact bounded (<5% per measurement), so latency targets hold under multi-tenancy. (3) Tier pricing (gold/silver/bronze) lets us route latency-sensitive workloads to reserved capacity while bronze workloads soak up leftover slots — the same fleet serves both with separate SLOs.

## 4. Risk & non-goals

- **Non-goals.** No multi-region active-active in v1 (single-region with cross-AZ HA only); no training workloads (inference-only); no fine-tuning APIs; no bring-your-own-model in v1 (catalogue-only).
- **Top risks.** (a) H100 spot-price volatility — mitigated by 60% on-demand / 40% reserved baseline. (b) Noisy-neighbour blast radius if quota enforcement has a bug — mitigated by hard token-bucket cap + per-tenant circuit breaker. (c) LP solver scaling beyond ~5k tenants × 200 servers — mitigated by hierarchical partition by region/model family in v2.
- **Migration cost.** Each consumer team: ~2 eng-weeks to swap SDK + update SLO dashboards. Platform team owns adapter shims for the top 3 in-flight client libraries.

## 5. Decision asks

- [ ] Headcount: 5 eng for 9 months (3 backend, 1 SRE, 1 ML perf).
- [ ] Budget: $4.2M for infra (400 H100-equivalents reserved + dev/staging clusters + observability stack).
- [ ] Cross-team dependency from: Identity (tenant auth federation), FinOps (cost-allocation feed), Security (multi-tenant isolation review).

---
*Last updated: 2026-05-20. Owner: GPU Platform team (di.wang2020@gmail.com).*
