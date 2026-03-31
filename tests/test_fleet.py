"""Tests for fleet management and container orchestration."""

from __future__ import annotations

import time

import pytest

from gpu_platform.fleet import (
    ContainerManager,
    FleetManager,
    GPUServer,
    GPUType,
    ServerStatus,
)


class TestFleetManager:
    def test_register_and_get(self, fleet: FleetManager):
        server = GPUServer.create(GPUType.H100_80GB)
        fleet.register(server)
        assert fleet.get(server.server_id).gpu_type == GPUType.H100_80GB

    def test_deregister(self, fleet: FleetManager, sample_server: GPUServer):
        fleet.deregister(sample_server.server_id)
        with pytest.raises(KeyError):
            fleet.get(sample_server.server_id)

    def test_deregister_missing_raises(self, fleet: FleetManager):
        with pytest.raises(KeyError):
            fleet.deregister("no-such-id")

    def test_heartbeat_updates_utilization(
        self, fleet: FleetManager, sample_server: GPUServer
    ):
        fleet.heartbeat(sample_server.server_id, utilization=0.75)
        assert sample_server.utilization == 0.75

    def test_heartbeat_clamps_utilization(
        self, fleet: FleetManager, sample_server: GPUServer
    ):
        fleet.heartbeat(sample_server.server_id, utilization=1.5)
        assert sample_server.utilization == 1.0

    def test_check_health_marks_offline(self, fleet: FleetManager):
        server = GPUServer.create(GPUType.A100_40GB)
        server.last_heartbeat = time.time() - 120
        fleet.register(server)
        unhealthy = fleet.check_health()
        assert len(unhealthy) == 1
        assert server.status == ServerStatus.OFFLINE

    def test_healthy_servers(self, fleet: FleetManager, sample_server: GPUServer):
        healthy = fleet.healthy_servers()
        assert len(healthy) == 1
        assert healthy[0].server_id == sample_server.server_id

    def test_fleet_summary(self, fleet: FleetManager, sample_server: GPUServer):
        summary = fleet.fleet_summary()
        assert summary["total_servers"] == 1
        assert summary["healthy"] == 1

    def test_available_memory(self):
        server = GPUServer.create(GPUType.A100_80GB, gpu_count=1)
        server.utilization = 0.5
        assert server.available_memory_gb == 40.0


class TestContainerManager:
    def test_allocate_and_get(
        self,
        containers: ContainerManager,
        sample_server: GPUServer,
    ):
        c = containers.allocate(sample_server.server_id, "llama-7b", 14.0)
        assert containers.get(c.container_id).model_name == "llama-7b"

    def test_allocate_exceeds_memory_raises(
        self,
        containers: ContainerManager,
        sample_server: GPUServer,
    ):
        containers.allocate(sample_server.server_id, "llama-70b", 140.0)
        with pytest.raises(RuntimeError, match="Not enough memory"):
            containers.allocate(sample_server.server_id, "llama-70b", 140.0)

    def test_release(
        self,
        containers: ContainerManager,
        sample_server: GPUServer,
    ):
        c = containers.allocate(sample_server.server_id, "llama-7b", 14.0)
        containers.release(c.container_id)
        with pytest.raises(KeyError):
            containers.get(c.container_id)

    def test_containers_for_model(
        self,
        containers: ContainerManager,
        sample_server: GPUServer,
    ):
        containers.allocate(sample_server.server_id, "llama-7b", 14.0)
        containers.allocate(sample_server.server_id, "mistral-7b", 14.0)
        assert len(containers.containers_for_model("llama-7b")) == 1
        assert len(containers.containers_for_model("mistral-7b")) == 1

    def test_container_load_fraction(
        self,
        containers: ContainerManager,
        sample_server: GPUServer,
    ):
        c = containers.allocate(sample_server.server_id, "llama-7b", 14.0, max_batch_size=10)
        assert c.load_fraction == 0.0
        c.current_batch_size = 5
        assert c.load_fraction == 0.5
        assert c.is_full is False
        c.current_batch_size = 10
        assert c.is_full is True
