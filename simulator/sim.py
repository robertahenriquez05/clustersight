"""
ClusterSight simulator: a fake GPU cluster plus the facility that cools and powers it.

It does three things at once:
  1. Simulates nodes (8 GPUs each) and exposes their telemetry as Prometheus metrics on :9100.
  2. Simulates each rack's cooling unit (CRAC) and power unit (PDU) and serves their readings
     over Modbus TCP on :5020, the way real facility equipment does.
  3. Runs a small HTTP control API on :8001 to inject faults and to drain / repair nodes.

The physics are deliberately simple but connected: GPU temperature follows coolant temperature
plus load, so a cooling failure in a rack shows up as hot GPUs in that rack a minute later.
"""

import asyncio
import json
import logging
import os
import random
import re
import threading
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from prometheus_client import Counter, Gauge, start_http_server
from pymodbus.datastore import ModbusSequentialDataBlock, ModbusServerContext, ModbusSlaveContext
from pymodbus.server import StartAsyncTcpServer

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("simulator")

RACKS = os.getenv("RACKS", "A,B").split(",")
NODES_PER_RACK = int(os.getenv("NODES_PER_RACK", "8"))
GPUS_PER_NODE = int(os.getenv("GPUS_PER_NODE", "8"))
TICK_SECONDS = float(os.getenv("TICK_SECONDS", "1"))

COOLANT_SETPOINT_C = 18.0      # normal CRAC supply temperature
COOLANT_FAILED_C = 31.0        # where supply temperature drifts when cooling fails
NOMINAL_FLOW_LPM = 600.0

# Modbus holding-register map (values scaled x10 so one decimal fits in a 16-bit integer).
# Each rack gets a block of 10 registers starting at RACK_BASE * rack_index.
RACK_BASE = 10
REG_SUPPLY_TEMP = 0   # coolant supply temperature, degC x10
REG_RETURN_TEMP = 1   # coolant return temperature, degC x10
REG_FLOW = 2          # coolant flow, L/min
REG_COOLING_STATUS = 3  # 1 = OK, 2 = alarm
REG_PDU_KW = 4        # rack power draw, kW x10


def clamp(value, low, high):
    return max(low, min(high, value))


@dataclass
class Node:
    id: str
    rack: str
    temps: list = field(default_factory=lambda: [55.0] * GPUS_PER_NODE)
    utils: list = field(default_factory=lambda: [0.0] * GPUS_PER_NODE)
    jobs: int = 2
    draining: bool = False
    burn_in: bool = False        # running a validation load after repair (no real jobs)
    up: bool = True
    hot_gpu: int | None = None   # index of a GPU with a cooling problem (e.g. failed fan / paste)
    ecc_gpu: int | None = None   # index of a GPU throwing memory errors


@dataclass
class Rack:
    name: str
    supply_c: float = COOLANT_SETPOINT_C
    return_c: float = COOLANT_SETPOINT_C + 8
    flow_lpm: float = NOMINAL_FLOW_LPM
    cooling_fault: bool = False
    power_kw: float = 0.0


class Cluster:
    def __init__(self):
        self.lock = threading.Lock()
        self.racks = {r: Rack(r) for r in RACKS}
        self.nodes = {}
        for r in RACKS:
            for i in range(1, NODES_PER_RACK + 1):
                node_id = f"gpu-{r.lower()}{i:02d}"
                node = Node(node_id, r, jobs=random.randint(1, 4))
                # Start at steady-state temperature so there is no fake "warm-up" trend.
                node.temps = [COOLANT_SETPOINT_C + 15 + 0.92 * 40 + random.gauss(0, 0.5)
                              for _ in range(GPUS_PER_NODE)]
                self.nodes[node_id] = node

    # ---------- physics ----------
    def tick(self):
        with self.lock:
            for rack in self.racks.values():
                target = COOLANT_FAILED_C if rack.cooling_fault else COOLANT_SETPOINT_C
                rack.supply_c += (target - rack.supply_c) * 0.03 + random.gauss(0, 0.05)
                rack.flow_lpm = (NOMINAL_FLOW_LPM * (0.55 if rack.cooling_fault else 1.0)
                                 + random.gauss(0, 5))
                rack.power_kw = 0.0

            for node in self.nodes.values():
                rack = self.racks[node.rack]
                self._schedule_jobs(node)
                for g in range(GPUS_PER_NODE):
                    busy = node.up and (node.jobs > 0 or node.burn_in)
                    node.utils[g] = clamp(random.gauss(0.92, 0.04) if busy else random.gauss(0.03, 0.01), 0, 1)
                    target_temp = rack.supply_c + 15 + node.utils[g] * 40
                    if node.hot_gpu == g:
                        target_temp += 28
                    node.temps[g] += (target_temp - node.temps[g]) * 0.06 + random.gauss(0, 0.25)
                    rack.power_kw += (80 + node.utils[g] * 620) / 1000 if node.up else 0

                    errors = 0
                    if node.ecc_gpu == g:
                        errors = random.randint(0, 3)
                    elif random.random() < 0.00003:  # rare stray corrected error
                        errors = 1
                    if errors and node.up:
                        GPU_ECC.labels(node.id, node.rack, str(g)).inc(errors)

            for rack in self.racks.values():
                rack.power_kw += 0.8 * NODES_PER_RACK  # CPUs, NICs, fans: ~0.8 kW per node
                # Heat picked up by the coolant: more power or less flow -> hotter return water.
                rack.return_c = rack.supply_c + rack.power_kw * 0.12 * (NOMINAL_FLOW_LPM / max(rack.flow_lpm, 1))

            self._publish_metrics()

    def _schedule_jobs(self, node):
        if not node.up:
            node.jobs = 0
        elif node.draining:
            # No new work is scheduled; running jobs finish one by one.
            if node.jobs > 0 and random.random() < 0.12:
                node.jobs -= 1
        else:
            if random.random() < 0.02:
                node.jobs = clamp(node.jobs + random.choice([-1, 1]), 1, 4)

    def _publish_metrics(self):
        for node in self.nodes.values():
            NODE_UP.labels(node.id, node.rack).set(1 if node.up else 0)
            NODE_JOBS.labels(node.id, node.rack).set(node.jobs)
            NODE_DRAINING.labels(node.id, node.rack).set(1 if node.draining else 0)
            if not node.up:
                continue  # a dead node stops reporting GPU data, like a real exporter would
            for g in range(GPUS_PER_NODE):
                labels = (node.id, node.rack, str(g))
                GPU_TEMP.labels(*labels).set(round(node.temps[g], 2))
                GPU_UTIL.labels(*labels).set(round(node.utils[g], 3))
                GPU_POWER.labels(*labels).set(round(80 + node.utils[g] * 620, 1))

    # ---------- Modbus ----------
    def modbus_registers(self):
        """Return {rack_index: [registers]} for the Modbus server to publish."""
        with self.lock:
            out = {}
            for idx, rack in enumerate(self.racks.values()):
                out[idx] = [
                    int(round(rack.supply_c * 10)),
                    int(round(rack.return_c * 10)),
                    int(round(rack.flow_lpm)),
                    2 if rack.cooling_fault else 1,
                    int(round(rack.power_kw * 10)),
                ]
            return out

    # ---------- control ----------
    def snapshot(self):
        with self.lock:
            return {
                "racks": {r.name: {"supply_c": round(r.supply_c, 2), "return_c": round(r.return_c, 2),
                                   "flow_lpm": round(r.flow_lpm), "cooling_fault": r.cooling_fault,
                                   "power_kw": round(r.power_kw, 1)} for r in self.racks.values()},
                "nodes": {n.id: {"rack": n.rack, "up": n.up, "jobs": n.jobs, "draining": n.draining,
                                 "max_temp_c": round(max(n.temps), 1), "burn_in": n.burn_in, "hot_gpu": n.hot_gpu,
                                 "ecc_gpu": n.ecc_gpu} for n in self.nodes.values()},
            }

    def inject_fault(self, body):
        kind = body.get("type")
        with self.lock:
            if kind == "cooling":
                self.racks[body["rack"]].cooling_fault = True
            elif kind in ("hot_gpu", "ecc", "node_down"):
                node = self.nodes[body["node"]]
                gpu = int(body.get("gpu", random.randrange(GPUS_PER_NODE)))
                if kind == "hot_gpu":
                    node.hot_gpu = gpu
                elif kind == "ecc":
                    node.ecc_gpu = gpu
                else:
                    node.up = False
            else:
                raise ValueError(f"unknown fault type: {kind}")
        log.warning("fault injected: %s", body)

    def clear_faults(self, body):
        with self.lock:
            racks = [self.racks[body["rack"]]] if body.get("rack") else self.racks.values()
            for rack in racks:
                rack.cooling_fault = False
        log.info("facility faults cleared: %s", body or "all racks")

    def set_draining(self, node_id, draining):
        with self.lock:
            node = self.nodes[node_id]
            node.draining = draining
            if not draining:
                node.burn_in = False  # back in service: real jobs replace the validation load

    def repair(self, node_id):
        """A technician fixed the node: faults are cleared, it boots, and a burn-in load starts
        so validation happens under realistic heat, not at idle."""
        with self.lock:
            node = self.nodes[node_id]
            node.hot_gpu = None
            node.ecc_gpu = None
            node.up = True
            node.burn_in = True
        log.info("node repaired: %s", node_id)


# ---------- Prometheus metrics ----------
GPU_LABELS = ["node", "rack", "gpu"]
NODE_LABELS = ["node", "rack"]
GPU_TEMP = Gauge("clustersight_gpu_temperature_celsius", "GPU die temperature", GPU_LABELS)
GPU_UTIL = Gauge("clustersight_gpu_utilization_ratio", "GPU utilization (0-1)", GPU_LABELS)
GPU_POWER = Gauge("clustersight_gpu_power_watts", "GPU power draw", GPU_LABELS)
GPU_ECC = Counter("clustersight_gpu_ecc_errors", "Corrected GPU memory (ECC) errors", GPU_LABELS)
NODE_UP = Gauge("clustersight_node_up", "1 if the node is reporting, 0 if it is down", NODE_LABELS)
NODE_JOBS = Gauge("clustersight_node_jobs_running", "Training/inference jobs running on the node", NODE_LABELS)
NODE_DRAINING = Gauge("clustersight_node_draining", "1 if the scheduler is draining the node", NODE_LABELS)

cluster = Cluster()
# Create every ECC series at 0 up front, so "no errors" reads as 0 instead of "no data".
for _node in cluster.nodes.values():
    for _g in range(GPUS_PER_NODE):
        GPU_ECC.labels(_node.id, _node.rack, str(_g))


# ---------- HTTP control API ----------
class ControlHandler(BaseHTTPRequestHandler):
    def _send(self, code, payload):
        data = json.dumps(payload).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _body(self):
        length = int(self.headers.get("Content-Length") or 0)
        return json.loads(self.rfile.read(length) or b"{}")

    def do_GET(self):
        if self.path in ("/state", "/"):
            self._send(200, cluster.snapshot())
        elif self.path == "/health":
            self._send(200, {"ok": True})
        else:
            self._send(404, {"error": "not found"})

    def do_POST(self):
        try:
            if self.path == "/faults":
                cluster.inject_fault(self._body())
            elif self.path == "/faults/clear":
                cluster.clear_faults(self._body())
            elif m := re.fullmatch(r"/nodes/([\w-]+)/(drain|undrain|repair)", self.path):
                node_id, action = m.groups()
                if node_id not in cluster.nodes:
                    return self._send(404, {"error": f"unknown node {node_id}"})
                if action == "repair":
                    cluster.repair(node_id)
                else:
                    cluster.set_draining(node_id, action == "drain")
            else:
                return self._send(404, {"error": "not found"})
            self._send(200, {"ok": True})
        except (KeyError, ValueError) as exc:
            self._send(400, {"error": str(exc)})

    def log_message(self, fmt, *args):  # keep logs quiet
        pass


async def physics_loop(context):
    while True:
        cluster.tick()
        for idx, regs in cluster.modbus_registers().items():
            context[0].setValues(3, idx * RACK_BASE, regs)  # 3 = holding registers
        await asyncio.sleep(TICK_SECONDS)


async def main():
    start_http_server(9100)
    threading.Thread(target=ThreadingHTTPServer(("0.0.0.0", 8001), ControlHandler).serve_forever,
                     daemon=True).start()
    store = ModbusSlaveContext(hr=ModbusSequentialDataBlock(0, [0] * (RACK_BASE * len(RACKS) + 10)))
    context = ModbusServerContext(slaves=store, single=True)
    log.info("simulating %d racks x %d nodes x %d GPUs | metrics :9100 | modbus :5020 | control :8001",
             len(RACKS), NODES_PER_RACK, GPUS_PER_NODE)
    asyncio.create_task(physics_loop(context))
    await StartAsyncTcpServer(context=context, address=("0.0.0.0", 5020))


if __name__ == "__main__":
    asyncio.run(main())
