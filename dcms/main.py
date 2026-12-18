import copy
import os
from typing import Any

from fastapi import FastAPI, HTTPException
from pydantic import BaseModel


DEVICES = {
    "lamp_01": {"device_type": "lamp", "state": {"power": "off"}},
    "thermostat_01": {
        "device_type": "thermostat",
        "state": {"power": "on", "target_temperature": 21, "current_temperature": 22.5},
    },
    "lock_01": {"device_type": "lock", "state": {"locked": True}},
}
FACTORY = copy.deepcopy(DEVICES)
# When the platform serves several homes, each home given by `?home=` has its own
# devices, made on first use; without it, DEVICES is used, as before.
HOMES: dict[str, dict[str, Any]] = {}
SIMULATION_MODE = os.getenv("SIMULATION_MODE") == "1"


class ActionRequest(BaseModel):
    action: str
    payload: dict[str, Any] | None = None


app = FastAPI(title="DCMS")


def devices_of(home: str | None) -> dict[str, Any]:
    if home is None:
        return DEVICES
    if home not in HOMES:
        HOMES[home] = copy.deepcopy(FACTORY)
    return HOMES[home]


def get_device(device_id: str, home: str | None = None) -> dict[str, Any]:
    device = devices_of(home).get(device_id)
    if device is None:
        raise HTTPException(status_code=404, detail=f"unknown device '{device_id}'")
    return device


def apply_action(device: dict[str, Any], action: str, payload: dict[str, Any]) -> None:
    device_type = device["device_type"]
    state = device["state"]

    if action == "read_status":
        pass
    elif device_type in ("lamp", "thermostat") and action in ("turn_on", "turn_off"):
        state["power"] = "on" if action == "turn_on" else "off"
    elif device_type == "thermostat" and action == "set_temperature":
        temperature = payload.get("temperature")
        if not isinstance(temperature, (int, float)):
            raise HTTPException(status_code=422, detail="payload.temperature must be a number")
        state["target_temperature"] = temperature
    elif device_type == "lock" and action in ("lock", "unlock"):
        state["locked"] = action == "lock"
    else:
        raise HTTPException(
            status_code=400,
            detail=f"action '{action}' is not supported by '{device_type}' devices",
        )


def same_kind(reported: Any, current: Any) -> bool:
    if isinstance(current, bool) or isinstance(reported, bool):
        return isinstance(current, bool) and isinstance(reported, bool)
    if isinstance(current, (int, float)):
        return isinstance(reported, (int, float))
    return isinstance(reported, type(current))


@app.get("/health")
def health():
    return {"status": "ok", "simulation_mode": SIMULATION_MODE}


@app.post("/reset")
def reset():
    if not SIMULATION_MODE:
        raise HTTPException(status_code=403, detail="reset is only available in simulation mode")
    for device_id, device in FACTORY.items():
        DEVICES[device_id]["state"] = copy.deepcopy(device["state"])
    HOMES.clear()
    return DEVICES


@app.get("/devices")
def list_devices(home: str | None = None):
    return devices_of(home)


@app.get("/devices/{device_id}")
def read_device(device_id: str, home: str | None = None):
    return {"device_id": device_id, **get_device(device_id, home)}


@app.post("/devices/{device_id}/telemetry")
def report_telemetry(device_id: str, reading: dict[str, Any], home: str | None = None):
    """State reported by the device itself: a sensor reading, or a change made
    by hand (a key in the lock, the wall switch). It is not a user request."""
    device = get_device(device_id, home)
    state = device["state"]
    unknown = sorted(set(reading) - set(state))
    if unknown or not reading:
        raise HTTPException(
            status_code=400,
            detail=f"'{device['device_type']}' devices do not report {unknown or 'an empty reading'}",
        )
    for key, value in reading.items():
        if not same_kind(value, state[key]):
            raise HTTPException(status_code=422, detail=f"'{key}' has the wrong type")
    state.update(reading)
    return {"device_id": device_id, **device}


@app.post("/devices/{device_id}/actions")
def run_action(device_id: str, req: ActionRequest, home: str | None = None):
    device = get_device(device_id, home)
    apply_action(device, req.action, req.payload or {})
    return {"device_id": device_id, **device}
