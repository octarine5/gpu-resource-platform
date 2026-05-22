# GPU Resource Management Platform

A cloud service for multi-tenant GPU sharing with per-token pricing,
supply-demand matching via linear programming, and auto-scaling.

## Features

- **Multi-tenant GPU sharing** with quota enforcement and tier-based pricing
- **Fleet management** with container-level GPU virtualization
- **Supply-demand matching** using linear programming (SciPy)
- **Auto-scaling** based on demand forecasting
- **Observability** with per-tenant metrics and heartbeat monitoring

## Quick Start

```bash
pip install -e ".[dev]"
uvicorn gpu_platform.app:app --reload
```

## Running Tests

```bash
pytest tests/
```

---

## Source control & CI

This repo is part of the [project-archiving-logistics](https://github.com/octarine5/project-archiving-logistics) portfolio sweep. It ships with:

- **One-command local boot**: `make up` (docker-compose: service + Prometheus + Grafana)
- **GitHub Actions CI** ([`.github/workflows/ci.yml`](.github/workflows/ci.yml)) — lint + tests + Docker image build to GHCR
- **Nightly load test** ([`.github/workflows/loadtest.yml`](.github/workflows/loadtest.yml)) — locust → artifact CSVs (08:23 UTC daily)
- **Daily local sync** — uncommitted work gets auto-committed and pushed each morning by a launchd job in the archiving hub

## Sample artifacts

Sample request/response pairs (or evaluation outputs, for training projects) live in [`artifacts/samples/`](artifacts/samples/) — small, committed, illustrative.
