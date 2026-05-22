# GPU Resource Management Platform — Product Model

Companion to `PROPOSAL.md` (business anchor) and `DESIGN.md` (system design). Where the proposal answers *why-now / how-big*, this doc answers *who-buys / what-they-get / when*.

## 1. Personas

| Persona | Role | Pain we remove | Time-to-value we promise |
|---|---|---|---|
| **ML team — Gold tier** | Latency-sensitive product team running revenue-facing inference (search ranking, copilots, RAG over hot indexes). | Noisy-neighbour tail latency on shared clusters; opaque pricing; getting bumped during fleet incidents. | First request served in < 5 min after registration; p99 ≤ 50 ms gold-tier SLO from day one. |
| **ML team — Silver tier** | Mid-priority workloads (batch scoring, internal copilots, weekly model evals). | "Best-effort with no numbers" on shared clusters; can't tell whether queue depth is fault or expected. | Predictable quotas + p99 ≤ 200 ms; visibility into queue depth and quota burn. |
| **ML team — Bronze tier** | Research / experimental workloads, low-priority batch. | Getting starved on shared clusters when prod traffic spikes; no clear cost number. | Cheap, capacity available off-peak, transparent eviction policy. |
| **Platform engineer** | Owns the fleet, capacity model, and incident response. | Manual placement decisions; no LP-based plan; reactive scaling; no isolation knob for noisy tenants. | Allocation plan endpoint that the team trusts; one-click tenant override; runbooks for drain + isolation. |
| **GPU finance / cost owner** | Finance + infra lead reconciling chargebacks and forecasting GPU spend. | Cost-per-tenant not observable; pricing tiers drift from actual usage; no per-token billing. | Per-token unit economics + tenant-level $/day rollup; tier-based price anchors that match reality. |

## 2. Core jobs-to-be-done

1. **"Serve a multi-tenant inference workload with per-tier SLOs in one cluster."** Measured by: gold p99 ≤ 50 ms while bronze still gets served at off-peak.
2. **"Know what each tenant is costing us, in dollars, per day."** Measured by: `GET /tenants/{id}/usage` returns token + $ totals; finance dashboard reconciles to within 1% of cloud-provider GPU-hour bill.
3. **"Re-plan placement when fleet shape changes, in seconds not hours."** Measured by: `GET /allocation/plan` returns LP-optimal placement in < 2 s for ≤ 1000 tenants × 64 servers.
4. **"Surface and isolate noisy tenants before gold SLOs burn."** Measured by: noisy-neighbour runbook can quarantine a tenant in < 60 s.

## 3. Feature inventory & phasing

| # | Feature | Phase | Status | KPI it moves |
|---|---|---|---|---|
| F1 | `POST /inference` — token-aware request placement | MVP | ✅ shipped | DESIGN.md §3 (p99 latency) |
| F2 | Tenant registry + tier-based quotas (`POST /tenants`, `GET /tenants/{id}/usage`) | MVP | ✅ shipped | DESIGN.md §4 (quota burn) |
| F3 | Fleet status + heartbeat (`GET /fleet/status`) | MVP | ✅ shipped | DESIGN.md §5 (fleet visibility) |
| F4 | LP-based allocation plan (`GET /allocation/plan`) | MVP | ✅ shipped | DESIGN.md §6 (placement quality) |
| F5 | Per-tier pricing engine + per-token cost | MVP | ✅ shipped | finance KPI (cost / tenant) |
| F6 | Noisy-neighbour isolation API + runbook | v1.0 | 🚧 in progress | gold-tier p99 stability |
| F7 | Tenant-level Grafana panel | v1.0 | 📋 planned | operator MTTR |
| F8 | Capacity plan gate in CI (blocks deploy if forecast > headroom) | v1.0 | 📋 planned | over-commit avoidance |
| F9 | Spot / preemptible GPU lane for bronze tier | v1.1 | 📋 planned | $/token bronze |
| F10 | Multi-region active-active | v2.0 | 💭 idea | regional failover |

Legend: ✅ shipped · 🚧 in progress · 📋 planned · 💭 idea · ❌ dropped

## 4. Roadmap (rolling 6 months)

```
2026-Q2 (now)         →  2026-Q3                →  2026-Q4                →  2027-Q1
MVP                      v1.0                      v1.1                      v2.0
F1–F5 stable             F6 isolation API          F9 spot bronze lane       F10 multi-region
fleet seed via /tenants  F7 Grafana per-tenant     model-aware autoscale     active-active
LP allocator             F8 capacity-plan CI gate  fractional GPU sharing    cross-region quota
```

## 5. Out of scope (deliberate non-goals)

- **Training workloads.** This is an *inference* platform. Training jobs have very different scheduling needs (gang scheduling, checkpoint I/O) and should run on a separate cluster.
- **Bring-your-own GPU.** All GPUs are owned by the platform; tenants don't bring hardware.
- **On-prem air-gapped install.** Cloud + private cloud only through v1.x.
- **Custom auth provider.** Tenant identity comes from the platform's existing OIDC; we do not implement our own user store.

## 6. Pricing / business model

Tier prices anchor what the **PricingEngine** charges in `src/gpu_platform/tenants.py`. Numbers below are list price; large customers negotiate.

| Tier | Target persona | What's included | Price anchor |
|---|---|---|---|
| **Bronze** | Research / experimental | Best-effort placement, off-peak preferred, eviction on contention. p99 not guaranteed. | $0.50 per 1M tokens |
| **Silver** | Mid-priority production / batch | Reserved share of fleet, p99 ≤ 200 ms, no eviction within quota. | $2.00 per 1M tokens |
| **Gold** | Latency-sensitive revenue workloads | Priority placement, p99 ≤ 50 ms, dedicated headroom, 24/7 support. | $5.00 per 1M tokens |
| **Enterprise add-on** | Large org | SSO, dedicated GPU pool, audit log, custom SLA. | Contact |

## 7. Adoption KPIs (product, not infra)

These complement the infra SLOs in `DESIGN.md`:

| Product KPI | Target (90 days post-launch) | Source |
|---|---|---|
| Tenants registered | ≥ 25 | `TenantRegistry` count |
| Daily inference RPS (platform total) | ≥ 200 sustained | Prometheus `http_requests_total{path="/inference"}` |
| Gold-tier p99 (rolling 7d) | ≤ 50 ms | Prometheus latency histogram + tier label |
| Cost per 1M tokens served | ≤ $1.20 (cost basis) | finance reconciliation × token counter |
| Tenant Wk-4 / Wk-1 retention | ≥ 80% | weekly cohort on usage records |
| Allocation-plan staleness | < 60 s (re-plan after fleet change) | `/allocation/plan` solver_status + timestamp |

## 8. Open product questions

- Should bronze tier eviction be silent (drop) or surfaced (HTTP 429 with retry-after)? Current impl returns 429 — confirm.
- Do we expose `/allocation/plan` to tenants, or operator-only? Currently public; finance wants tenant-scoped view.
- Per-token vs. per-second-of-GPU-time pricing — current model is per-token, but H100 vs L40S have very different $/token cost basis. Re-evaluate when we add F9.

---
*Last updated: 2026-05-21. Owner: GPU Platform team.*
