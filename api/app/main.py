"""
ClusterSight API: the source of truth for node health state.

Endpoints
  GET  /nodes                     every node with state, live telemetry, and allowed next states
  GET  /nodes/{id}                one node plus its audit history
  POST /nodes/{id}/transition     move a node to a new state (guarded, version-checked, audited)
  POST /alerts                    Alertmanager webhook: firing node alerts auto-flag nodes as degraded
  GET  /alerts                    currently firing alerts
  GET  /impact?rack=A             what a rack-level problem puts at risk (nodes, GPUs, jobs)
"""

import logging
import os
import time
from contextlib import asynccontextmanager
from pathlib import Path

import psycopg
from fastapi import FastAPI, HTTPException
from fastapi.encoders import jsonable_encoder
from fastapi.middleware.cors import CORSMiddleware
from psycopg.rows import dict_row
from pydantic import BaseModel

from .clients import PrometheusTelemetry, SimulatorClient
from .state_machine import NodeState, Telemetry, TransitionError, allowed_targets, check_transition

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("api")

RACKS = os.getenv("RACKS", "A,B").split(",")
NODES_PER_RACK = int(os.getenv("NODES_PER_RACK", "8"))
GPUS_PER_NODE = int(os.getenv("GPUS_PER_NODE", "8"))


class TransitionRequest(BaseModel):
    target: NodeState
    expected_version: int
    note: str | None = None
    actor: str = "operator"


def node_ids():
    return [(f"gpu-{r.lower()}{i:02d}", r) for r in RACKS for i in range(1, NODES_PER_RACK + 1)]


def create_app(database_url: str | None = None, telemetry=None, simulator=None) -> FastAPI:
    database_url = database_url or os.environ["DATABASE_URL"]
    telemetry = telemetry or PrometheusTelemetry(os.getenv("PROMETHEUS_URL", "http://prometheus:9090"))
    simulator = simulator or SimulatorClient(os.getenv("SIMULATOR_URL", "http://simulator:8001"))

    def db():
        return psycopg.connect(database_url, row_factory=dict_row)

    def init_db():
        for attempt in range(30):  # Postgres may still be starting when the API boots
            try:
                with db() as conn:
                    conn.execute(Path(__file__).with_name("schema.sql").read_text())
                    for node_id, rack in node_ids():
                        conn.execute("INSERT INTO nodes (id, rack) VALUES (%s, %s) ON CONFLICT DO NOTHING",
                                     (node_id, rack))
                return
            except psycopg.OperationalError:
                log.info("waiting for database (attempt %d)", attempt + 1)
                time.sleep(1)
        raise RuntimeError("database never became available")

    @asynccontextmanager
    async def lifespan(_app):
        init_db()
        yield

    app = FastAPI(title="ClusterSight API", lifespan=lifespan)
    app.add_middleware(CORSMiddleware, allow_origins=["*"], allow_methods=["*"], allow_headers=["*"])

    def node_view(row, tel: Telemetry):
        state = NodeState(row["state"])
        return {**row, "allowed_targets": allowed_targets(state), "telemetry": tel.__dict__}

    def apply_side_effects(node_id: str, old: NodeState, new: NodeState):
        """Tell the scheduler / technicians what the new state means. Best effort: the state
        change is already committed, and a failed call is logged rather than undoing it."""
        if new == NodeState.DRAINING:
            simulator.drain(node_id)
        elif old == NodeState.DRAINING and new == NodeState.DEGRADED:
            simulator.undrain(node_id)      # drain cancelled
        elif new == NodeState.RETURNED:
            simulator.repair(node_id)       # technician finished the repair
        elif new == NodeState.HEALTHY:
            simulator.undrain(node_id)      # back in service: accept jobs again (safe to repeat)

    def transition(node_id: str, target: NodeState, *, actor: str, note: str | None,
                   expected_version: int | None, tel: Telemetry):
        """The one place a node's state changes. Locks the row, checks version and rules,
        writes the new state and the audit event in a single transaction."""
        with db() as conn:
            row = conn.execute("SELECT * FROM nodes WHERE id = %s FOR UPDATE", (node_id,)).fetchone()
            if row is None:
                raise HTTPException(404, f"unknown node {node_id}")
            if expected_version is not None and row["version"] != expected_version:
                raise HTTPException(409, {"code": "version_conflict",
                                          "message": f"node changed since you loaded it (now version {row['version']})",
                                          "current": jsonable_encoder(row)})
            current = NodeState(row["state"])
            try:
                check_transition(current, target, actor=actor, note=note, telemetry=tel)
            except TransitionError as err:
                raise HTTPException(422, {"code": err.code, "message": err.message})
            updated = conn.execute(
                "UPDATE nodes SET state = %s, version = version + 1, updated_at = now() "
                "WHERE id = %s RETURNING *", (target.value, node_id)).fetchone()
            conn.execute("INSERT INTO node_events (node_id, from_state, to_state, actor, reason) "
                         "VALUES (%s, %s, %s, %s, %s)", (node_id, current.value, target.value, actor, note))
        log.info("%s: %s -> %s by %s", node_id, current.value, target.value, actor)
        apply_side_effects(node_id, current, target)
        return updated

    @app.get("/health")
    def health():
        return {"ok": True}

    @app.get("/nodes")
    def list_nodes():
        tel = telemetry.all_nodes()
        with db() as conn:
            rows = conn.execute("SELECT * FROM nodes ORDER BY id").fetchall()
        return [node_view(r, tel.get(r["id"], Telemetry())) for r in rows]

    @app.get("/nodes/{node_id}")
    def get_node(node_id: str):
        with db() as conn:
            row = conn.execute("SELECT * FROM nodes WHERE id = %s", (node_id,)).fetchone()
            if row is None:
                raise HTTPException(404, f"unknown node {node_id}")
            events = conn.execute("SELECT * FROM node_events WHERE node_id = %s ORDER BY created_at DESC, id DESC "
                                  "LIMIT 50", (node_id,)).fetchall()
        return {**node_view(row, telemetry.for_node(node_id)), "events": events}

    @app.post("/nodes/{node_id}/transition")
    def post_transition(node_id: str, req: TransitionRequest):
        tel = telemetry.for_node(node_id)
        updated = transition(node_id, req.target, actor=req.actor, note=req.note,
                             expected_version=req.expected_version, tel=tel)
        return node_view(updated, tel)

    @app.post("/alerts")
    def alertmanager_webhook(payload: dict):
        """Record every alert; for firing alerts tied to a node, flag the node as degraded.
        Safe to receive the same alert many times: a node that is already flagged is left alone."""
        flagged = []
        for alert in payload.get("alerts", []):
            labels, ann = alert.get("labels", {}), alert.get("annotations", {})
            node_id, status = labels.get("node"), alert.get("status", "firing")
            with db() as conn:
                conn.execute(
                    """INSERT INTO alerts (fingerprint, alertname, status, severity, node_id, rack, summary, starts_at)
                       VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                       ON CONFLICT (fingerprint) DO UPDATE
                       SET status = EXCLUDED.status, summary = EXCLUDED.summary, updated_at = now()""",
                    (alert.get("fingerprint") or f"{labels.get('alertname')}:{node_id or labels.get('rack')}",
                     labels.get("alertname", "unknown"), status, labels.get("severity"), node_id,
                     labels.get("rack"), ann.get("summary"), alert.get("startsAt")))
                state = None
                if node_id:
                    row = conn.execute("SELECT state FROM nodes WHERE id = %s", (node_id,)).fetchone()
                    state = row and NodeState(row["state"])
            if status == "firing" and state in (NodeState.HEALTHY, NodeState.RETURNED):
                try:
                    transition(node_id, NodeState.DEGRADED, actor="alertmanager",
                               note=f"{labels.get('alertname')}: {ann.get('summary', '')}".strip(),
                               expected_version=None, tel=Telemetry())
                    flagged.append(node_id)
                except HTTPException as exc:
                    log.info("alert did not change %s: %s", node_id, exc.detail)
        return {"flagged": flagged}

    @app.get("/alerts")
    def list_alerts(status: str = "firing"):
        with db() as conn:
            return conn.execute("SELECT * FROM alerts WHERE status = %s ORDER BY starts_at DESC NULLS LAST",
                                (status,)).fetchall()

    @app.get("/impact")
    def impact(rack: str):
        """Site-impact view for a rack-level event (e.g. a cooling unit alarm)."""
        tel = telemetry.all_nodes()
        with db() as conn:
            rows = conn.execute("SELECT id, state FROM nodes WHERE rack = %s ORDER BY id", (rack,)).fetchall()
        if not rows:
            raise HTTPException(404, f"unknown rack {rack}")
        in_service = [r for r in rows if r["state"] == NodeState.HEALTHY.value]
        jobs = sum((tel.get(r["id"]) or Telemetry()).jobs_running or 0 for r in rows)
        return {"rack": rack, "nodes": len(rows), "nodes_in_service": len(in_service),
                "gpus": len(rows) * GPUS_PER_NODE, "jobs_at_risk": int(jobs),
                "by_state": {s.value: sum(r["state"] == s.value for r in rows) for s in NodeState}}

    return app


app = create_app() if os.getenv("DATABASE_URL") else None
