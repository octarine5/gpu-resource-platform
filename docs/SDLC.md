# GPU Resource Management Platform — SDLC & Usage

How code moves from idea to prod and how a new engineer / operator picks this service up.

## 1. Branching strategy

```
main          ←  always green; tag = release; protected
└── feat/xxx  ←  short-lived feature branches off main; squash-merge
└── fix/xxx   ←  bug fix branches; same flow
└── release/X.Y ← rare; cut for stabilization just before a tag
```

Rules:
- `main` must be green: tests + lint + type-check + capacity-plan check must pass before merge.
- One PR = one logical change; don't pile unrelated fixes (especially mixing allocator changes with pricing changes — they bisect badly).
- Stale branches (>30 days) are pruned weekly.
- Anything that touches the LP solver or pricing engine requires two reviews; everything else, one.

## 2. Local setup (first 5 minutes)

```bash
git clone <repo>
cd gpu-resource-platform
make install      # editable deps + dev extras
make smoke || make up && make smoke   # boot + verify /health
make test         # unit tests
make dev          # hot-reload uvicorn on :8108
```

If `make install` fails: ensure Python ≥ 3.10 and `scipy` builds locally (Apple Silicon needs Xcode CLT). The LP solver pulls scipy.

## 3. Day-to-day developer flow

```mermaid
flowchart LR
    A[Write code] --> B[make test]
    B --> C[make load --headless --duration 30s]
    C --> D[make capacity-check]
    D --> E[git commit + push]
    E --> F[Open PR]
    F --> G{CI green?}
    G -- yes --> H[Review]
    G -- no  --> A
    H --> I[Squash-merge to main]
    I --> J[Auto-deploy to staging]
    J --> K[Soak 1h + canary]
    K --> L[Tag → deploy to prod]
```

## 4. CI/CD (what runs on every PR)

| Stage | Gate | Tool | Fails the PR? |
|---|---|---|---|
| Lint | format + import order | `ruff` | yes |
| Type-check | static types | `mypy` | yes |
| Unit tests | `tests/` directory | `pytest` | yes |
| Build container | `docker build` | docker buildx | yes |
| Smoke test on built image | `/health`, `/ready`, `/metrics` return 200 | curl in CI container | yes |
| Short load test | 30 s, 20 vusers, SLO gate from `locustfile.py` | locust headless | yes (perf regression) |
| **Capacity-plan check** | run `GET /allocation/plan` against forecasted next-week demand vs. current fleet; fail if `unserved_tenants` non-empty for gold tier | custom `tools/capacity_check.py` (added in v1.0) | yes — blocks deploy |
| Image scan | CVE scan of built image | trivy | yes (high+critical) |
| Deploy to staging (on `main` merge only) | green checks | helm / kubectl | no (manual rollback) |
| Smoke on staging | external probe of `/health` + a probe inference | curl + httpx | yes |
| Canary (prod) | 5% traffic for 15 min, watch p99 + 5xx | argo rollouts | yes (auto-rollback) |

The capacity-plan check is the load-bearing gate: it runs the same LP solver used in prod against next-week forecasted demand. If the gold tier would have any `unserved_tenants`, the PR cannot deploy.

A sample GitHub Actions workflow is at `.github/workflows/ci.yml` (add via `make ci-init` if missing).

## 5. Release flow

```
feat/x merged → main  → auto deploy to staging → soak 1h
                                              ↓
                       manual tag (semver) → canary 5% prod (15 min)
                                              ↓
                       100% prod rollout    → SLO burn watch 24h
                                              ↓
                       if burn > 5× budget  → auto-rollback
```

Versioning: **semver** (`MAJOR.MINOR.PATCH`). MAJOR for breaking API change (rare; 90-day deprecation notice to tenants), MINOR for new endpoints, PATCH for fixes.

## 6. Production usage / operator runbook

### Deploy

```bash
make k8s-up           # apply Namespace + Deployment + Service + HPA
kubectl -n gpu-platform rollout status deployment/gpu-platform
```

### Observe

```bash
make dash             # opens Grafana + Prometheus
kubectl -n gpu-platform logs -f deploy/gpu-platform
```

- Dashboard: `monitoring/grafana/dashboard.json` (UID `gpu-platform`).
- Alerts: stubbed in `monitoring/prometheus.yml`.
- HTTP RED metrics at `/metrics` (installed via `monitoring/observability.py`).
- Domain KPIs (GPU util %, $/tenant, queue depth) tracked in `gpu_platform/observability.py`.

### Common operator tasks

| Task | Command |
|---|---|
| Restart service | `kubectl -n gpu-platform rollout restart deploy/gpu-platform` |
| Scale up | `kubectl -n gpu-platform scale deploy/gpu-platform --replicas=N` |
| Inspect fleet | `curl http://gpu-platform/fleet/status \| jq` |
| Re-plan allocation now | `curl http://gpu-platform/allocation/plan \| jq` |
| Rollback | `kubectl -n gpu-platform rollout undo deploy/gpu-platform` |
| Tail SLO burn | Grafana → "SLO burn-rate" panel |

### Runbook — noisy-neighbour isolation

Symptom: gold-tier p99 climbs above 50 ms; one tenant's per-token throughput is 5× the median.

1. Identify the offender: Grafana → "tokens/sec by tenant" panel; or `curl /tenants/{id}/usage` for top suspects.
2. Capture state for the postmortem: `kubectl -n gpu-platform exec deploy/gpu-platform -- curl localhost:8108/allocation/plan > /tmp/plan.json`.
3. Quarantine: lower the tenant's `rate_limit_rpm` to 10% of current via tenant-update API (v1.0); or pin to a dedicated server with `PATCH /tenants/{id}` `{"pinned_server_id": "..."}` (also v1.0).
4. Confirm gold p99 recovers in Grafana within 5 min.
5. File an incident note in `docs/incidents/YYYY-MM-DD-noisy-neighbour.md`.

### Runbook — GPU pool drain

Symptom: an A100 server needs maintenance / firmware update.

1. Mark `DRAINING`: `curl -XPOST http://gpu-platform/fleet/servers/{server_id}/drain`.
2. SupplyDemandMatcher will stop placing new requests on that server; existing in-flight requests complete.
3. Wait for `GET /fleet/status` to show `utilization=0.0` for that server (typically < 60 s for inference, longer if batch).
4. Re-plan: `GET /allocation/plan` — confirm `unserved_tenants` is empty. If not, surge capacity *before* taking the server down.
5. Take server offline.
6. After maintenance, `POST /fleet/servers` re-registers it; matcher resumes placement automatically.

### Runbook — tenant quota override (emergency)

Use when a gold-tier customer hits quota during an incident and needs a temporary lift.

1. Validate request comes from authorized contact + an open SEV ticket.
2. `curl -XPATCH http://gpu-platform/tenants/{id} -d '{"quota_tokens_per_day": <new>, "override_until": "<ISO8601>"}'`.
3. Override auto-expires at the timestamp; no manual revert needed.
4. Log to `docs/quota-overrides.log` with ticket ID, requester, before/after, and expiration.
5. After the incident, do a finance-side reconciliation — the override usage is billed at gold tier price.

### When the pager fires

1. Check Grafana dashboard's burn-rate panel.
2. If `5xx rate > 5× budget`: roll back the most recent deploy.
3. If `p99 latency >> SLO`: check the saturation panel; check for noisy-neighbour pattern (one tenant dominating tokens/sec).
4. If `unserved_tenants` non-empty in `/allocation/plan`: cluster is over-committed — surge capacity or temporarily downgrade a bronze tenant's quota.
5. Document the incident: short post-mortem in `docs/incidents/YYYY-MM-DD.md`.

## 7. Testing strategy

| Test type | Where | Trigger | Goal |
|---|---|---|---|
| Unit | `tests/` | every PR | logic correctness; LP solver invariants |
| Integration | `tests/integration/` | every PR | wired-up paths (inference → quota → fleet) |
| Load (smoke) | `loadtest/locustfile.py` 30 s | every PR | catch HTTP-layer perf regression |
| Load (full) | `loadtest/locustfile.py` 5 min | nightly | confirm gold p99 ≤ 50 ms holds |
| Traffic sim | `loadtest/traffic_simulator.py` | weekly | diurnal mix; bronze burst patterns |
| Capacity plan check | `tools/capacity_check.py` | every PR + nightly | confirm forecast fits fleet |
| Chaos | TBD (toxiproxy / litmus) | pre-release | server failures, network partitions |

## 8. Onboarding checklist (new engineer)

- [ ] Clone repo, run `make install up smoke`
- [ ] Read `docs/PROPOSAL.md` (business why) and `docs/PRODUCT.md` (personas, tiers)
- [ ] Read `docs/DESIGN.md` (architecture + SLOs)
- [ ] Skim `docs/PERFORMANCE.md` (real numbers)
- [ ] Run `make load` and open Grafana — see your own traffic
- [ ] Walk through the noisy-neighbour runbook end-to-end against a local instance
- [ ] Pick a `good-first-issue` PR; ship one small change end-to-end
- [ ] Shadow oncall for one rotation

---
*Last updated: 2026-05-21. Owner: GPU Platform team.*
