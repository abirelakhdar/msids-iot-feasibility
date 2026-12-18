from datetime import datetime
from typing import Any

import pytest
from pydantic import ValidationError

from shared.trace_schema import ExecutionTrace, TraceContext, TraceTarget


def make_trace(**overrides) -> ExecutionTrace:
    fields: dict[str, Any] = dict(
        trace_id="tr_000001",
        timestamp=datetime.fromisoformat("2026-10-06T15:30:12.421+00:00"),
        context=TraceContext(
            user_id="user_01",
            user_role="user",
            origin="web"
        ),
        target=TraceTarget(
            service="DCMS",
            device_id="thermostat_01",
            device_type="thermostat"
        ),
        action="set_temperature",
        payload={
            "temperature": 24
        },
        status="success"
    )
    fields.update(overrides)
    return ExecutionTrace(**fields)


def test_trace_survives_json_round_trip():
    trace = make_trace()
    restored = ExecutionTrace.model_validate_json(trace.model_dump_json())

    assert restored == trace
    assert restored.compute_hash() == trace.compute_hash()


def test_hash_changes_when_request_is_tampered():
    trace = make_trace()
    tampered = make_trace(payload={"temperature": 35})

    assert tampered.compute_hash() != trace.compute_hash()


def test_hash_covers_device_state():
    trace = make_trace(device_state={"power": "on", "current_temperature": 22.5})
    tampered = make_trace(device_state={"power": "on", "current_temperature": 30.0})

    assert tampered.compute_hash() != trace.compute_hash()


def test_device_state_is_optional():
    assert make_trace().device_state is None


def test_hash_ignores_status_and_decision():
    trace = make_trace(status="pending")
    finished = make_trace(status="success", decision="ALLOW")

    assert finished.compute_hash() == trace.compute_hash()


def test_unknown_status_is_rejected():
    with pytest.raises(ValidationError):
        make_trace(status="whatever")
