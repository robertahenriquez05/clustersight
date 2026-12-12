"""
Node health state machine.

This file has no database or network code on purpose: every rule about which state a node may
move to lives here, so it can be unit-tested on its own and read in one sitting.

    healthy --> degraded --> draining --> in_repair --> returned --> healthy
                   ^  |          |                         |
                   |  +-> healthy (false alarm, note req.) +--> degraded (failed validation)
                   +-------------+ (drain cancelled)

Guards fail closed: if we cannot read the telemetry a guard needs, the transition is refused.
Wrong state here has real cost (pulling a node mid-job, or returning a broken node to service),
so "unknown" is never treated as "fine".
"""

from dataclasses import dataclass
from enum import Enum


class NodeState(str, Enum):
    HEALTHY = "healthy"
    DEGRADED = "degraded"
    DRAINING = "draining"
    IN_REPAIR = "in_repair"
    RETURNED = "returned"


ALLOWED = {
    NodeState.HEALTHY: {NodeState.DEGRADED},
    NodeState.DEGRADED: {NodeState.DRAINING, NodeState.HEALTHY},
    NodeState.DRAINING: {NodeState.IN_REPAIR, NodeState.DEGRADED},
    NodeState.IN_REPAIR: {NodeState.RETURNED},
    NodeState.RETURNED: {NodeState.HEALTHY, NodeState.DEGRADED},
}

# Automation (Alertmanager) may only flag problems. Moving a node toward service is a human call.
AUTOMATED_ALLOWED = {
    (NodeState.HEALTHY, NodeState.DEGRADED),
    (NodeState.RETURNED, NodeState.DEGRADED),
}

# Validation thresholds a returned node must meet before going back into service.
MAX_HEALTHY_GPU_TEMP_C = 80.0
MAX_ECC_ERRORS_DURING_VALIDATION = 0
MIN_VALIDATION_LOAD = 0.80   # an idle GPU runs cool even when broken, so validate under load


@dataclass
class Telemetry:
    """Live readings for one node. None means 'could not read it'."""
    jobs_running: float | None = None
    max_gpu_temp_c: float | None = None
    ecc_errors_recent: float | None = None
    up: float | None = None
    sustained_load_1m: float | None = None   # lowest avg GPU utilization over the last minute


class TransitionError(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


def check_transition(current: NodeState, target: NodeState, *, actor: str,
                     note: str | None, telemetry: Telemetry) -> None:
    """Raise TransitionError if moving current -> target is not allowed right now."""
    if target not in ALLOWED[current]:
        raise TransitionError("not_allowed", f"cannot go from {current.value} to {target.value}")

    automated = actor != "operator"
    if automated and (current, target) not in AUTOMATED_ALLOWED:
        raise TransitionError("not_allowed", f"automation cannot move a node from {current.value} to {target.value}")

    has_note = bool(note and note.strip())

    if current == NodeState.DEGRADED and target == NodeState.HEALTHY:
        if not has_note:
            raise TransitionError("note_required", "explain why this was a false alarm before clearing it")
        # A "false alarm" must actually look normal right now.
        _require_normal_readings(telemetry, require_load=False)

    if current == NodeState.DRAINING and target == NodeState.IN_REPAIR:
        if telemetry.jobs_running is None:
            raise TransitionError("telemetry_unavailable", "cannot confirm the node is empty; refusing to pull it")
        if telemetry.jobs_running > 0:
            raise TransitionError("guard_failed", f"{int(telemetry.jobs_running)} job(s) still running; wait for the drain")

    if current == NodeState.IN_REPAIR and target == NodeState.RETURNED and not has_note:
        raise TransitionError("note_required", "record what was repaired")

    if current == NodeState.RETURNED and target == NodeState.HEALTHY:
        _require_normal_readings(telemetry, require_load=True)


def _require_normal_readings(telemetry: Telemetry, *, require_load: bool) -> None:
    """Temperature and ECC must be normal. For post-repair validation, the node must also have
    been under sustained load, because a GPU with a bad heatsink reads fine at idle."""
    needed = [telemetry.max_gpu_temp_c, telemetry.ecc_errors_recent]
    if require_load:
        needed.append(telemetry.sustained_load_1m)
    if any(v is None for v in needed):
        raise TransitionError("telemetry_unavailable", "cannot confirm the node is healthy without live telemetry")
    if require_load and telemetry.sustained_load_1m < MIN_VALIDATION_LOAD:
        raise TransitionError("guard_failed",
                              f"validation needs 1 minute at >= {MIN_VALIDATION_LOAD:.0%} GPU load "
                              f"(lowest so far {telemetry.sustained_load_1m:.0%}); burn-in still running")
    if telemetry.max_gpu_temp_c >= MAX_HEALTHY_GPU_TEMP_C:
        raise TransitionError("guard_failed",
                              f"hottest GPU is {telemetry.max_gpu_temp_c:.1f} C (limit {MAX_HEALTHY_GPU_TEMP_C:.0f} C)")
    if telemetry.ecc_errors_recent > MAX_ECC_ERRORS_DURING_VALIDATION:
        raise TransitionError("guard_failed", f"{telemetry.ecc_errors_recent:.0f} new ECC error(s) in the last 2 minutes")


def allowed_targets(current: NodeState) -> list[str]:
    return sorted(s.value for s in ALLOWED[current])
