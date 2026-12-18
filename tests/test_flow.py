import copy
import json

import httpx
import pytest
from fastapi.testclient import TestClient

import dcms.main as dcms
import gateway.main as gateway
import idms.main as idms
import umms.main as umms


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(gateway, "TRACE_LOG", tmp_path / "traces.jsonl")
    monkeypatch.setattr(dcms, "DEVICES", copy.deepcopy(dcms.DEVICES))

    with TestClient(gateway.app) as test_client:
        gateway.app.state.client = httpx.AsyncClient(
            mounts={
                "all://localhost:8001": httpx.ASGITransport(app=idms.app),
                "all://localhost:8002": httpx.ASGITransport(app=dcms.app),
                "all://localhost:8003": httpx.ASGITransport(app=umms.app),
            }
        )
        yield test_client


def logged_traces() -> list[dict]:
    lines = gateway.TRACE_LOG.read_text(encoding="utf-8").splitlines()
    return [json.loads(line) for line in lines]


def test_allowed_request_changes_device_state(client):
    response = client.post(
        "/request",
        json={
            "user_id": "user_01",
            "device_id": "thermostat_01",
            "action": "set_temperature",
            "payload": {"temperature": 24},
            "origin": "web",
        },
    )

    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "success"
    assert body["decision"] == "ALLOW"
    assert body["device"]["state"] == {
        "power": "on",
        "target_temperature": 24,
        "current_temperature": 22.5,
    }

    [trace] = logged_traces()
    assert trace["trace_id"] == body["trace_id"]
    assert trace["context"]["user_role"] == "user"
    assert trace["target"]["device_type"] == "thermostat"
    assert trace["status"] == "success"
    assert trace["device_state"] == {
        "power": "on",
        "target_temperature": 21,
        "current_temperature": 22.5,
    }


def test_read_status_is_traced_and_changes_nothing(client):
    before = copy.deepcopy(dcms.DEVICES["thermostat_01"]["state"])

    response = client.post(
        "/request",
        json={"user_id": "user_01", "device_id": "thermostat_01", "action": "read_status"},
    )

    assert response.status_code == 200
    assert response.json()["device"]["state"] == before
    assert dcms.DEVICES["thermostat_01"]["state"] == before

    [trace] = logged_traces()
    assert trace["action"] == "read_status"
    assert trace["status"] == "success"
    assert "label" not in trace
    assert "ground_truth" not in trace


def test_guest_cannot_read_the_thermostat(client):
    response = client.post(
        "/request",
        json={"user_id": "guest_01", "device_id": "thermostat_01", "action": "read_status"},
    )

    assert response.status_code == 403
    assert response.json()["status"] == "denied"


def test_guest_cannot_unlock_the_door(client):
    response = client.post(
        "/request",
        json={"user_id": "guest_01", "device_id": "lock_01", "action": "unlock"},
    )

    assert response.status_code == 403
    assert response.json()["status"] == "denied"
    assert dcms.DEVICES["lock_01"]["state"] == {"locked": True}

    [trace] = logged_traces()
    assert trace["status"] == "denied"
    assert trace["decision"] is None
    assert trace["device_state"] == {"locked": True}


def test_unknown_user_is_denied(client):
    response = client.post(
        "/request",
        json={"user_id": "nobody", "device_id": "lamp_01", "action": "turn_on"},
    )

    assert response.status_code == 403
    assert response.json()["reason"] == "unknown user"


def test_unknown_device_returns_404(client):
    response = client.post(
        "/request",
        json={"user_id": "user_01", "device_id": "toaster_01", "action": "turn_on"},
    )

    assert response.status_code == 404


def test_unsupported_action_is_logged_as_failed(client):
    response = client.post(
        "/request",
        json={"user_id": "user_01", "device_id": "lamp_01", "action": "set_temperature"},
    )

    assert response.status_code == 400
    assert response.json()["status"] == "failed"
    assert logged_traces()[0]["status"] == "failed"


def test_each_trace_snapshots_the_state_before_its_action(client):
    for action in ("turn_off", "read_status"):
        client.post(
            "/request",
            json={"user_id": "user_01", "device_id": "thermostat_01", "action": action},
        )

    first, second = logged_traces()
    assert first["device_state"]["power"] == "on"
    assert second["device_state"]["power"] == "off"


def test_simulated_time_is_ignored_outside_simulation_mode(client):
    client.post(
        "/request",
        json={"user_id": "user_01", "device_id": "lamp_01", "action": "turn_on"},
        headers={"X-Sim-Time": "2020-01-01T00:00:00+00:00"},
    )

    [trace] = logged_traces()
    assert not trace["timestamp"].startswith("2020")


def test_simulated_time_is_used_in_simulation_mode(client, monkeypatch):
    monkeypatch.setattr(gateway, "SIMULATION_MODE", True)
    client.post(
        "/request",
        json={"user_id": "user_01", "device_id": "lamp_01", "action": "turn_on"},
        headers={"X-Sim-Time": "2020-01-01T00:00:00+00:00"},
    )

    [trace] = logged_traces()
    assert trace["timestamp"] == "2020-01-01T00:00:00Z"


def test_idms_rejects_a_tampered_device_state(client):
    client.post(
        "/request",
        json={"user_id": "user_01", "device_id": "thermostat_01", "action": "read_status"},
    )
    [trace] = logged_traces()
    trace["status"] = "pending"
    trace["decision"] = None
    trace["device_state"]["current_temperature"] = 30.0

    with TestClient(idms.app) as idms_client:
        verdict = idms_client.post("/analyze", json=trace).json()

    assert verdict["decision"] == "REJECT"


def test_idms_rejects_a_tampered_trace():
    trace = {
        "trace_id": "tr_x",
        "timestamp": "2026-10-06T15:30:12.421Z",
        "context": {"user_id": "user_01", "user_role": "user"},
        "target": {"service": "DCMS", "device_id": "lamp_01", "device_type": "lamp"},
        "action": "turn_on",
        "status": "pending",
        "trace_hash": "not-the-real-hash",
    }

    with TestClient(idms.app) as idms_client:
        verdict = idms_client.post("/analyze", json=trace).json()

    assert verdict["decision"] == "REJECT"
