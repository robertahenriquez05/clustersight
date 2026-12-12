# ClusterSight

**Observability and node-health tracking for a (simulated) GPU supercompute cluster, including the power and cooling that keep it running.**

ClusterSight simulates two racks of 8-GPU nodes plus each rack's cooling unit and power distribution unit. It watches all of it with Prometheus, predicts trouble before it happens, and tracks every node through a repair lifecycle with a state machine that refuses unsafe transitions.

![Operator console](docs/operator-console.png)

## What it does

- **GPU telemetry → Prometheus.** Per-GPU temperature, utilization, power draw, and ECC memory errors for 128 simulated GPUs.
- **Facility telemetry over Modbus TCP.** Coolant supply/return temperature, flow, alarms, and rack power are served over Modbus (how real CRACs and PDUs talk) and bridged into Prometheus by a separate exporter.
- **Predictive alerting.** `predict_linear` flags a GPU that is *on track* to pass 90 °C within 10 minutes, while it's still fine, so it can be drained before jobs crash.
- **Facility-aware alert routing.** When a rack's cooling fails, every node in that rack trends hot. Alertmanager suppresses those per-node predictions and shows a single rack-level incident with its impact (nodes, GPUs, jobs at risk), so operators see the real cause instead of eight separate symptoms.
- **Node-health state machine (FastAPI + PostgreSQL).** `healthy → degraded → draining → in_repair → returned → healthy`, with guarded transitions, optimistic locking, and an append-only audit log.
- **Operator console (React)** and a **Grafana dashboard** for the cluster and the facility.

## Architecture

```mermaid
flowchart LR
    subgraph sim[Simulator]
        N[GPU nodes<br/>:9100 metrics]
        F[CRAC + PDU<br/>:5020 Modbus TCP]
        C[Control API<br/>:8001 faults / drain / repair]
    end
    F -- Modbus poll --> FX[Facility exporter<br/>:9200]
    N -- scrape --> P[(Prometheus)]
    FX -- scrape --> P
    P -- alerts --> AM[Alertmanager]
    AM -- webhook --> API[ClusterSight API<br/>FastAPI]
    API <--> DB[(PostgreSQL<br/>state + audit log)]
    API -- guard queries --> P
    API -- drain / repair --> C
    UI[React console] --> API
    G[Grafana] --> P
```

## Quick start

Requires Docker Desktop (or Docker Engine with Compose).

```bash
git clone https://github.com/robertahenriquez05/clustersight.git
cd clustersight
docker compose up --build
```

| Service | URL |
|---|---|
| Operator console | http://localhost:8080 |
| Grafana dashboard | http://localhost:3000 |
| Prometheus (alerts tab) | http://localhost:9090/alerts |
| API docs (Swagger) | http://localhost:8000/docs |

## Demo walkthrough

Open the console and expand **Demo: inject faults**.

1. **Bad GPU on one node.** Select `gpu-a03` → *hot gpu*. Within about a minute, `GPUWillOverheat` fires (prediction), then `GPUOverheating`. Alertmanager calls the API and the node flips to **degraded** automatically, with the alert recorded as the reason.
2. **Try to pull it too early.** Move it to **draining**, then immediately try **in repair**. It's refused: *"3 job(s) still running; wait for the drain."* Watch the jobs count fall, then try again.
3. **Repair and validate.** Move to **returned** with a note ("reseated heatsink on GPU 2"). Try **healthy** right away. It's refused because validation needs a full minute of sustained load (the burn-in). After a minute it passes.
4. **A repair that didn't work.** Repeat on another node, but inject *hot gpu* again right after returning it. During burn-in, the alert fires and automation sends the node back to **degraded**. It cannot be cleared as a "false alarm" while it's still hot.
5. **Cooling failure.** *Fail cooling A.* Coolant supply climbs from ~18 °C, rack A GPUs heat up together, and a rack-level banner shows the impact. Individual nodes aren't blamed for a facility problem. *Restore A* to recover.

## The state machine

| From | To | Rule |
|---|---|---|
| healthy | degraded | Operator or automation (alert) |
| degraded | draining | Operator. Scheduler stops placing new jobs |
| degraded | healthy | Operator, **note required**, and live readings must be normal |
| draining | in_repair | **Only when 0 jobs are running** |
| draining | degraded | Drain cancelled |
| in_repair | returned | **Note required** (what was repaired). Burn-in load starts |
| returned | healthy | **≥ 80% GPU load sustained for 1 min, hottest GPU < 80 °C, no new ECC errors** |
| returned | degraded | Operator or automation (failed validation) |

Design decisions:

- **Guards fail closed.** If Prometheus can't be reached, a guard refuses instead of assuming everything is fine. A wrong "healthy" puts a broken node back into a training job.
- **Automation can flag, never restore.** Alerts can move a node *out* of service. Moving it back always takes a person.
- **Optimistic locking.** Every transition sends the version it was based on. Two operators acting on stale screens get a `409` instead of silently overwriting each other.
- **One transaction per change.** The state update and its audit event commit together or not at all (`SELECT … FOR UPDATE`).
- **Idempotent webhook.** Alertmanager re-sends alerts; a node that's already flagged is left alone.

### Bugs found by testing end to end

Two of the rules above came from running the full stack, not from the first design:

1. **Validation at idle passed a broken GPU.** A drained node has no load, so a GPU with a failed heatsink reads about 60 °C and looked healthy. Fix: post-repair validation requires a 1-minute burn-in at ≥ 80% load.
2. **A node re-flagged during burn-in could be cleared as a "false alarm" at 98 °C.** Fix: clearing a false alarm also checks that live readings are normal.

Both have regression tests.

## Modbus register map

Holding registers. Each rack uses a block of 10 starting at `10 × rack_index` (rack A = 0, rack B = 10).

| Offset | Value | Scale |
|---|---|---|
| 0 | Coolant supply temperature | °C × 10 |
| 1 | Coolant return temperature | °C × 10 |
| 2 | Coolant flow | L/min |
| 3 | Cooling unit status | 1 = OK, 2 = alarm |
| 4 | Rack power (PDU) | kW × 10 |

The exporter also reports `clustersight_facility_modbus_up` and a read-error counter, and `FacilityTelemetryLost` fires if facility data stops arriving. A monitor that silently stops reading is worse than no monitor.

## Alert rules

| Alert | Fires when | Effect |
|---|---|---|
| `GPUWillOverheat` | Linear trend over 5 min predicts > 90 °C within 10 min (and GPU > 78 °C) | Node → degraded (suppressed during a rack cooling incident) |
| `GPUOverheating` | Hottest GPU > 88 °C for 30 s | Node → degraded |
| `GPUECCErrorsIncreasing` | > 10 ECC errors in 2 min | Node → degraded |
| `NodeDown` | Node stops reporting for 20 s | Node → degraded |
| `CoolantSupplyTemperatureHigh` | Rack supply > 22 °C for 30 s | Rack incident + impact |
| `CoolingUnitAlarm` | CRAC alarm bit set over Modbus | Rack incident |
| `FacilityTelemetryLost` | No Modbus data for 30 s | Facility unmonitored |

Timings are shortened so the demo moves quickly.

## Project layout

```
simulator/          GPU cluster + facility physics, Prometheus metrics, Modbus server, control API
facility-exporter/  Modbus TCP -> Prometheus bridge
api/                FastAPI service: state machine, Alertmanager webhook, impact view
  app/state_machine.py   every transition rule, no I/O (start here)
  tests/                 unit tests + API tests against real Postgres
prometheus/         scrape config + alert rules
alertmanager/       routing + inhibition (facility alerts suppress per-node predictions)
grafana/            provisioned datasource + cluster/facility dashboard
ui/                 React operator console (Vite), served by nginx
```

## Tests

```bash
cd api
pip install -r requirements-dev.txt
TEST_DATABASE_URL=postgresql://postgres@localhost:5432/clustersight_test pytest -v
```

CI (GitHub Actions) runs the API tests against Postgres, validates the Prometheus rules, the Alertmanager config, and the compose file, and builds the UI.

## Roadmap

- Kubernetes manifests / Helm chart
- Read job placement from a real scheduler (Slurm) instead of the simulator
- OPC-UA alongside Modbus for facility data
- Long-term metrics storage (VictoriaMetrics) and capacity-planning views
- Auth and roles for operators vs. technicians
