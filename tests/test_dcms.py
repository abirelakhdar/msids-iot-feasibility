import copy

import pytest
from fastapi.testclient import TestClient

import dcms.main as dcms


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setattr(dcms, "DEVICES", copy.deepcopy(dcms.DEVICES))
    with TestClient(dcms.app) as test_client:
        yield test_client


def thermostat_action(client, action, payload=None):
    return client.post(
        "/devices/thermostat_01/actions",
        json={"action": action, "payload": payload},
    )


def test_thermostat_state_has_power_and_both_temperatures(client):
    state = client.get("/devices/thermostat_01").json()["state"]

    assert state == {"power": "on", "target_temperature": 21, "current_temperature": 22.5}


def test_read_status_returns_state_without_changing_it(client):
    response = thermostat_action(client, "read_status")

    assert response.status_code == 200
    assert response.json()["state"] == {
        "power": "on",
        "target_temperature": 21,
        "current_temperature": 22.5,
    }


def test_turn_off_then_on_changes_only_power(client):
    off = thermostat_action(client, "turn_off").json()["state"]
    on = thermostat_action(client, "turn_on").json()["state"]

    assert off == {"power": "off", "target_temperature": 21, "current_temperature": 22.5}
    assert on == {"power": "on", "target_temperature": 21, "current_temperature": 22.5}


def test_set_temperature_changes_only_the_target(client):
    state = thermostat_action(client, "set_temperature", {"temperature": 24}).json()["state"]

    assert state == {"power": "on", "target_temperature": 24, "current_temperature": 22.5}


def test_set_temperature_is_stored_while_off(client):
    thermostat_action(client, "turn_off")
    state = thermostat_action(client, "set_temperature", {"temperature": 19}).json()["state"]

    assert state == {"power": "off", "target_temperature": 19, "current_temperature": 22.5}


def test_set_temperature_needs_a_number(client):
    response = thermostat_action(client, "set_temperature", {"temperature": "warm"})

    assert response.status_code == 422


def test_thermostat_rejects_unknown_actions(client):
    response = thermostat_action(client, "unlock")

    assert response.status_code == 400


def test_telemetry_updates_only_the_room_temperature(client):
    response = client.post("/devices/thermostat_01/telemetry", json={"current_temperature": 18.4})

    assert response.status_code == 200
    assert response.json()["state"] == {
        "power": "on",
        "target_temperature": 21,
        "current_temperature": 18.4,
    }


def test_telemetry_is_refused_for_devices_without_a_temperature(client):
    response = client.post("/devices/lamp_01/telemetry", json={"current_temperature": 18.4})

    assert response.status_code == 400


def test_every_device_type_can_be_read_without_changing_it(client):
    on = client.post("/devices/lamp_01/actions", json={"action": "turn_on"})
    lamp = client.post("/devices/lamp_01/actions", json={"action": "read_status"})
    lock = client.post("/devices/lock_01/actions", json={"action": "read_status"})

    assert on.json()["state"] == lamp.json()["state"] == {"power": "on"}
    assert lock.json()["state"] == {"locked": True}


def test_a_change_made_by_hand_is_reported_as_state(client):
    key = client.post("/devices/lock_01/telemetry", json={"locked": False})
    wall = client.post("/devices/thermostat_01/telemetry", json={"target_temperature": 19.5})

    assert key.json()["state"] == {"locked": False}
    assert wall.json()["state"]["target_temperature"] == 19.5


def test_reported_state_must_fit_the_device(client):
    wrong_type = client.post("/devices/lock_01/telemetry", json={"locked": "no"})
    empty = client.post("/devices/lock_01/telemetry", json={})

    assert wrong_type.status_code == 422
    assert empty.status_code == 400
