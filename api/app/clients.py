"""Clients for the two things the API talks to besides Postgres: Prometheus and the simulator."""

import logging

import httpx

from .state_machine import Telemetry

log = logging.getLogger("api.clients")

# PromQL used by the guards. ECC uses a short window so the demo validates in about two minutes.
Q_JOBS = "sum by (node) (clustersight_node_jobs_running)"
Q_MAX_TEMP = "max by (node) (clustersight_gpu_temperature_celsius)"
Q_ECC = "sum by (node) (increase(clustersight_gpu_ecc_errors_total[2m]))"
Q_UP = "max by (node) (clustersight_node_up)"
# Lowest average GPU load over the last minute: proves validation ran under sustained load.
Q_LOAD_1M = "min_over_time(avg by (node) (clustersight_gpu_utilization_ratio)[1m:5s])"


class PrometheusTelemetry:
    def __init__(self, base_url: str):
        self.base_url = base_url.rstrip("/")

    def _query(self, promql: str) -> dict[str, float] | None:
        try:
            r = httpx.get(f"{self.base_url}/api/v1/query", params={"query": promql}, timeout=3)
            r.raise_for_status()
            return {s["metric"].get("node", ""): float(s["value"][1]) for s in r.json()["data"]["result"]}
        except Exception as exc:
            log.warning("prometheus query failed (%s): %s", promql, exc)
            return None

    def all_nodes(self) -> dict[str, Telemetry]:
        """One round of queries for every node (used by the list view and by guards)."""
        jobs, temps, ecc, up, load = (self._query(q) for q in (Q_JOBS, Q_MAX_TEMP, Q_ECC, Q_UP, Q_LOAD_1M))
        node_ids = set().union(*(d or {} for d in (jobs, temps, ecc, up, load)))
        return {
            n: Telemetry(
                jobs_running=(jobs or {}).get(n),
                max_gpu_temp_c=(temps or {}).get(n),
                ecc_errors_recent=(ecc or {}).get(n),
                up=(up or {}).get(n),
                sustained_load_1m=(load or {}).get(n),
            )
            for n in node_ids
        }

    def for_node(self, node_id: str) -> Telemetry:
        return self.all_nodes().get(node_id, Telemetry())


class SimulatorClient:
    """Stands in for the cluster scheduler (drain/undrain) and the repair technician."""

    def __init__(self, base_url: str):
        self.base_url = base_url.rstrip("/")

    def _post(self, path: str) -> bool:
        try:
            httpx.post(f"{self.base_url}{path}", timeout=3).raise_for_status()
            return True
        except Exception as exc:
            log.warning("simulator call failed (%s): %s", path, exc)
            return False

    def drain(self, node_id): return self._post(f"/nodes/{node_id}/drain")
    def undrain(self, node_id): return self._post(f"/nodes/{node_id}/undrain")
    def repair(self, node_id): return self._post(f"/nodes/{node_id}/repair")
