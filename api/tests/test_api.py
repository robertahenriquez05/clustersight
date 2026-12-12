"""
API tests against a real Postgres (set TEST_DATABASE_URL). Prometheus and the simulator are
replaced with fakes so each test controls exactly what telemetry the guards see.
"""

import os

import psycopg
import pytest
from fastapi.testclient import TestClient

from app.main import create_app
from app.state_machine import Telemetry

DB_URL = os.getenv("TEST_DATABASE_URL", "postgresql://postgres@127.0.0.1:5432/clustersight_test")
NODE = "gpu-a01"


class FakeTelemetry:
    def __init__(self):
        self.readings = {}

    def all_nodes(self):
        return self.readings

    def for_node(self, node_id):
        return self.readings.get(node_id, Telemetry())


class FakeSimulator:
    def __init__(self):
        self.calls = []

    def drain(self, n): self.calls.append(("drain", n))
    def undrain(self, n): self.calls.append(("undrain", n))
    def repair(self, n): self.calls.append(("repair", n))


@pytest.fixture
def env():
    with psycopg.connect(DB_URL, autocommit=True) as conn:
        conn.execute("DROP TABLE IF EXISTS node_events, alerts, nodes")
    tel, sim = FakeTelemetry(), FakeSimulator()
    with TestClient(create_app(DB_URL, telemetry=tel, simulator=sim)) as client:
        yield client, tel, sim


def move(client, target, note="ok", node=NODE):
    version = client.get(f"/nodes/{node}").json()["version"]
    return client.post(f"/nodes/{node}/transition",
                       json={"target": target, "expected_version": version, "note": note})


def test_nodes_are_seeded_healthy(env):
    client, _, _ = env
    nodes = client.get("/nodes").json()
    assert len(nodes) == 16
    assert {n["state"] for n in nodes} == {"healthy"}


def test_full_repair_cycle_with_audit_log_and_side_effects(env):
    client, tel, sim = env
    tel.readings[NODE] = Telemetry(jobs_running=3, max_gpu_temp_c=91, ecc_errors_recent=0)
    assert move(client, "degraded").status_code == 200
    assert move(client, "draining").status_code == 200

    blocked = move(client, "in_repair")
    assert blocked.status_code == 422 and blocked.json()["detail"]["code"] == "guard_failed"

    tel.readings[NODE] = Telemetry(jobs_running=0, max_gpu_temp_c=91, ecc_errors_recent=0)
    assert move(client, "in_repair").status_code == 200
    assert move(client, "returned", note="replaced GPU 3 fan").status_code == 200

    tel.readings[NODE] = Telemetry(jobs_running=0, max_gpu_temp_c=66, ecc_errors_recent=0, sustained_load_1m=0.03)
    assert move(client, "healthy").status_code == 422     # idle validation doesn't count

    tel.readings[NODE] = Telemetry(jobs_running=0, max_gpu_temp_c=71, ecc_errors_recent=0, sustained_load_1m=0.92)
    assert move(client, "healthy").status_code == 200

    events = client.get(f"/nodes/{NODE}").json()["events"]
    assert [e["to_state"] for e in reversed(events)] == ["degraded", "draining", "in_repair", "returned", "healthy"]
    assert events[1]["reason"] == "replaced GPU 3 fan"
    assert sim.calls == [("drain", NODE), ("repair", NODE), ("undrain", NODE)]


def test_false_alarm_clear_checks_live_readings(env):
    client, tel, _ = env
    move(client, "degraded")
    tel.readings[NODE] = Telemetry(jobs_running=2, max_gpu_temp_c=97, ecc_errors_recent=0)
    assert move(client, "healthy", note="looks fine").status_code == 422
    tel.readings[NODE] = Telemetry(jobs_running=2, max_gpu_temp_c=71, ecc_errors_recent=0)
    assert move(client, "healthy", note="sensor glitch, readings normal").status_code == 200


def test_stale_version_is_rejected(env):
    client, _, _ = env
    r = client.post(f"/nodes/{NODE}/transition", json={"target": "degraded", "expected_version": 1})
    assert r.status_code == 200
    # A second operator still looking at version 1 tries to act on the old state.
    stale = client.post(f"/nodes/{NODE}/transition", json={"target": "degraded", "expected_version": 1})
    assert stale.status_code == 409
    assert stale.json()["detail"]["code"] == "version_conflict"


def test_failed_transition_changes_nothing(env):
    client, _, _ = env
    before = client.get(f"/nodes/{NODE}").json()
    r = move(client, "in_repair")
    assert r.status_code == 422
    after = client.get(f"/nodes/{NODE}").json()
    assert (after["state"], after["version"], after["events"]) == (before["state"], before["version"], [])


def alert(status="firing", node=NODE, name="GPUWillOverheat"):
    return {"alerts": [{"status": status, "fingerprint": f"fp-{name}-{node}",
                        "labels": {"alertname": name, "node": node, "rack": "A", "severity": "warning"},
                        "annotations": {"summary": "GPU temp trending past 90 C"},
                        "startsAt": "2026-12-12T10:00:00Z"}]}


def test_firing_alert_flags_node_once(env):
    client, _, _ = env
    assert client.post("/alerts", json=alert()).json() == {"flagged": [NODE]}
    assert client.post("/alerts", json=alert()).json() == {"flagged": []}  # repeat delivery: no-op
    node = client.get(f"/nodes/{NODE}").json()
    assert node["state"] == "degraded"
    assert len(node["events"]) == 1 and node["events"][0]["actor"] == "alertmanager"
    assert len(client.get("/alerts").json()) == 1


def test_resolved_alert_does_not_return_node_to_service(env):
    client, _, _ = env
    client.post("/alerts", json=alert())
    client.post("/alerts", json=alert(status="resolved"))
    assert client.get(f"/nodes/{NODE}").json()["state"] == "degraded"
    assert client.get("/alerts").json() == []


def test_rack_impact(env):
    client, tel, _ = env
    tel.readings = {f"gpu-a0{i}": Telemetry(jobs_running=2) for i in range(1, 9)}
    move(client, "degraded")
    impact = client.get("/impact", params={"rack": "A"}).json()
    assert impact == {"rack": "A", "nodes": 8, "nodes_in_service": 7, "gpus": 64, "jobs_at_risk": 16,
                      "by_state": {"healthy": 7, "degraded": 1, "draining": 0, "in_repair": 0, "returned": 0}}
