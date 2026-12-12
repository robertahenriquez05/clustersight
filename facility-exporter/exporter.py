"""
Facility exporter: polls rack cooling (CRAC) and power (PDU) readings over Modbus TCP
and republishes them as Prometheus metrics on :9200.

This is the "OT -> IT" bridge: facility equipment speaks Modbus, the monitoring stack speaks
Prometheus. The exporter also reports on itself (modbus_up, read errors), because a monitor
that silently stops reading is worse than no monitor.
"""

import logging
import os
import time

from prometheus_client import Counter, Gauge, start_http_server
from pymodbus.client import ModbusTcpClient
from pymodbus.exceptions import ModbusException

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("facility-exporter")

MODBUS_HOST = os.getenv("MODBUS_HOST", "simulator")
MODBUS_PORT = int(os.getenv("MODBUS_PORT", "5020"))
RACKS = os.getenv("RACKS", "A,B").split(",")
POLL_SECONDS = float(os.getenv("POLL_SECONDS", "5"))

# Must match the register map in simulator/sim.py (documented in the README).
RACK_BASE = 10
REGISTERS_PER_RACK = 5

SUPPLY = Gauge("clustersight_facility_coolant_supply_celsius", "CRAC coolant supply temperature", ["rack", "unit"])
RETURN = Gauge("clustersight_facility_coolant_return_celsius", "CRAC coolant return temperature", ["rack", "unit"])
FLOW = Gauge("clustersight_facility_coolant_flow_lpm", "CRAC coolant flow (L/min)", ["rack", "unit"])
STATUS = Gauge("clustersight_facility_cooling_alarm", "1 if the CRAC reports an alarm", ["rack", "unit"])
PDU_KW = Gauge("clustersight_facility_pdu_power_kw", "Rack PDU power draw (kW)", ["rack", "pdu"])
MODBUS_UP = Gauge("clustersight_facility_modbus_up", "1 if the last Modbus poll succeeded")
READ_ERRORS = Counter("clustersight_facility_modbus_read_errors", "Failed Modbus polls")


def poll(client):
    for idx, rack in enumerate(RACKS):
        result = client.read_holding_registers(idx * RACK_BASE, count=REGISTERS_PER_RACK, slave=1)
        if result.isError():
            raise ModbusException(f"rack {rack}: {result}")
        supply, ret, flow, status, kw = result.registers
        unit, pdu = f"crac-{rack.lower()}", f"pdu-{rack.lower()}"
        SUPPLY.labels(rack, unit).set(supply / 10)
        RETURN.labels(rack, unit).set(ret / 10)
        FLOW.labels(rack, unit).set(flow)
        STATUS.labels(rack, unit).set(1 if status == 2 else 0)
        PDU_KW.labels(rack, pdu).set(kw / 10)


def main():
    start_http_server(9200)
    client = ModbusTcpClient(MODBUS_HOST, port=MODBUS_PORT, timeout=3)
    log.info("polling %s:%s every %ss", MODBUS_HOST, MODBUS_PORT, POLL_SECONDS)
    while True:
        try:
            if not client.connected:
                client.connect()
            poll(client)
            MODBUS_UP.set(1)
        except Exception as exc:  # keep running no matter what the device does
            MODBUS_UP.set(0)
            READ_ERRORS.inc()
            log.warning("modbus poll failed: %s", exc)
            client.close()
        time.sleep(POLL_SECONDS)


if __name__ == "__main__":
    main()
