"""Unit tests for the transition rules. No database or network needed."""

import pytest

from app.state_machine import NodeState as S
from app.state_machine import Telemetry, TransitionError, check_transition

CLEAN = Telemetry(jobs_running=0, max_gpu_temp_c=65, ecc_errors_recent=0, up=1, sustained_load_1m=0.93)


def ok(current, target, actor="operator", note="checked", tel=CLEAN):
    check_transition(current, target, actor=actor, note=note, telemetry=tel)


def refused(current, target, code, actor="operator", note="checked", tel=CLEAN):
    with pytest.raises(TransitionError) as err:
        check_transition(current, target, actor=actor, note=note, telemetry=tel)
    assert err.value.code == code


def test_full_repair_cycle_is_allowed():
    path = [S.HEALTHY, S.DEGRADED, S.DRAINING, S.IN_REPAIR, S.RETURNED, S.HEALTHY]
    for current, target in zip(path, path[1:]):
        ok(current, target)


@pytest.mark.parametrize("current,target", [
    (S.HEALTHY, S.IN_REPAIR),     # can't skip the drain
    (S.HEALTHY, S.DRAINING),      # must be flagged first
    (S.DEGRADED, S.IN_REPAIR),    # pulling a node with jobs on it
    (S.IN_REPAIR, S.HEALTHY),     # must be validated as "returned" first
    (S.HEALTHY, S.HEALTHY),
])
def test_illegal_jumps_are_refused(current, target):
    refused(current, target, "not_allowed")


def test_cannot_pull_node_while_jobs_are_running():
    refused(S.DRAINING, S.IN_REPAIR, "guard_failed", tel=Telemetry(jobs_running=2))


def test_guards_fail_closed_without_telemetry():
    refused(S.DRAINING, S.IN_REPAIR, "telemetry_unavailable", tel=Telemetry())
    refused(S.RETURNED, S.HEALTHY, "telemetry_unavailable", tel=Telemetry())


def test_returned_node_must_pass_validation():
    refused(S.RETURNED, S.HEALTHY, "guard_failed",
            tel=Telemetry(max_gpu_temp_c=88, ecc_errors_recent=0, sustained_load_1m=0.93))
    refused(S.RETURNED, S.HEALTHY, "guard_failed",
            tel=Telemetry(max_gpu_temp_c=60, ecc_errors_recent=4, sustained_load_1m=0.93))


def test_validation_at_idle_does_not_count():
    # Found in end-to-end testing: a GPU with a bad heatsink reads ~60 C at idle and "passed".
    refused(S.RETURNED, S.HEALTHY, "guard_failed",
            tel=Telemetry(max_gpu_temp_c=60, ecc_errors_recent=0, sustained_load_1m=0.04))


def test_false_alarm_cannot_be_cleared_while_node_is_still_hot():
    # Found in end-to-end testing: a node re-flagged during burn-in was "cleared" at 98 C.
    refused(S.DEGRADED, S.HEALTHY, "guard_failed", tel=Telemetry(max_gpu_temp_c=98, ecc_errors_recent=0))
    refused(S.DEGRADED, S.HEALTHY, "telemetry_unavailable", tel=Telemetry())


def test_notes_required_for_false_alarms_and_repairs():
    refused(S.DEGRADED, S.HEALTHY, "note_required", note="  ")
    refused(S.IN_REPAIR, S.RETURNED, "note_required", note=None)


def test_automation_can_flag_but_never_return_nodes_to_service():
    ok(S.HEALTHY, S.DEGRADED, actor="alertmanager", note=None)
    ok(S.RETURNED, S.DEGRADED, actor="alertmanager", note=None)
    refused(S.DEGRADED, S.DRAINING, "not_allowed", actor="alertmanager")
    refused(S.RETURNED, S.HEALTHY, "not_allowed", actor="alertmanager")
