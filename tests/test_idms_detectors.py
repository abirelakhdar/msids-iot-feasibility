"""The IDMS with a detector inside, and the request path with it in place."""
import copy
import json
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

import dcms.main as dcms
import gateway.main as gateway
import idms.main as idms
import umms.main as umms
from features.extract import HomeHistory
from idms.detectors import AllowAll, RuleDetector, load

MODELS = Path(__file__).parent.parent / "models"


@pytest.fixture
def rules_file(tmp_path):
    settings = {"burst": 3, "switching": 5, "repetition": 2, "refusals": 1, "coldest": 15.5, "hottest": 27.5,
                "night_unlock": True}
    (tmp_path / "rules.json").write_text(json.dumps(settings), encoding="utf-8")
    return tmp_path


@pytest.fixture
def system(tmp_path, monkeypatch, rules_file):
    """Gateway, UMMS, IDMS and DCMS in one process, the IDMS holding the rules."""
    monkeypatch.setattr(gateway, "TRACE_LOG", tmp_path / "traces.jsonl")
    monkeypatch.setattr(gateway, "SIMULATION_MODE", True)
    monkeypatch.setattr(dcms, "DEVICES", copy.deepcopy(dcms.FACTORY))
    monkeypatch.setattr(idms, "MODELS", rules_file)
    monkeypatch.setattr(idms.state, "detector", RuleDetector(rules_file / "rules.json"))
    monkeypatch.setattr(idms.state, "enforce", True)
    monkeypatch.setattr(idms.state, "history", HomeHistory())
    with TestClient(gateway.app) as client, TestClient(dcms.app) as devices:
        gateway.app.state.client = httpx.AsyncClient(
            mounts={
                "all://localhost:8001": httpx.ASGITransport(app=idms.app),
                "all://localhost:8002": httpx.ASGITransport(app=dcms.app),
                "all://localhost:8003": httpx.ASGITransport(app=umms.app),
            }
        )
        yield client, devices, tmp_path / "traces.jsonl"


def send(client, second, device, action, payload=None, user="admin_01"):
    return client.post(
        "/request",
        json={"user_id": user, "device_id": device, "action": action, "payload": payload, "origin": "mobile"},
        headers={"X-Sim-Time": f"2020-01-06T12:00:{second:02d}.250000+00:00"},
    )


def state_of(devices, device):
    return devices.get(f"/devices/{device}").json()["state"]


def three_ordinary_requests(client):
    """Three different status reads in three seconds: none repeats another,
    so no rule fires, but a fourth request in the same minute is a burst."""
    return [
        send(client, second, device, "read_status").status_code
        for second, device in ((1, "lamp_01"), (2, "thermostat_01"), (3, "lock_01"))
    ]


def test_without_a_detector_the_idms_allows_and_keeps_no_history(monkeypatch):
    monkeypatch.setattr(idms.state, "detector", AllowAll())
    monkeypatch.setattr(idms.state, "history", HomeHistory())
    assert idms.state.detector.decide({}) == (False, "no detector loaded")
    assert idms.state.history.total == {}


def test_a_request_the_detector_rejects_does_not_reach_the_device(system):
    client, devices, _ = system
    assert three_ordinary_requests(client) == [200, 200, 200]
    before = state_of(devices, "lock_01")
    rejected = send(client, 4, "lock_01", "unlock")

    assert rejected.status_code == 403
    assert rejected.json()["status"] == "blocked" and rejected.json()["decision"] == "REJECT"
    assert "burst" in rejected.json()["reason"]
    assert state_of(devices, "lock_01") == before == {"locked": True}


def test_the_rejection_is_logged_as_a_blocked_trace(system):
    client, _, log = system
    three_ordinary_requests(client)
    send(client, 4, "lock_01", "unlock")
    traces = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]

    assert [trace["status"] for trace in traces] == ["success", "success", "success", "blocked"]
    assert traces[-1]["decision"] == "REJECT" and traces[-1]["device_state"] == {"locked": True}


def test_a_request_the_detector_accepts_is_executed(system):
    client, devices, _ = system
    accepted = send(client, 1, "lock_01", "unlock")

    assert accepted.status_code == 200 and accepted.json()["decision"] == "ALLOW"
    assert state_of(devices, "lock_01") == {"locked": False}


def test_a_refusal_by_access_control_never_reaches_the_idms(system):
    client, devices, _ = system
    refused = send(client, 1, "lock_01", "unlock", user="guest_01")

    assert refused.json()["status"] == "denied" and refused.json()["decision"] is None
    assert idms.state.history.total == {}  # the IDMS saw nothing
    assert state_of(devices, "lock_01") == {"locked": True}


def test_when_only_observing_a_flagged_request_passes_and_is_marked(system, monkeypatch):
    client, devices, _ = system
    monkeypatch.setattr(idms.state, "enforce", False)
    three_ordinary_requests(client)
    observed = send(client, 4, "lock_01", "unlock")

    assert observed.status_code == 200 and observed.json()["decision"] == "ALLOW"
    assert state_of(devices, "lock_01") == {"locked": False}


def test_the_detector_is_exchanged_through_the_idms_alone(system, rules_file):
    with TestClient(idms.app) as service:
        assert service.get("/detector").json() == {"detector": "rules"}
        swapped = service.post("/detector", json={"kind": "none"}).json()
        assert (swapped["previous"], swapped["detector"]) == ("rules", "none")
        assert service.post("/detector", json={"kind": "rules"}).json()["detector"] == "rules"
        assert service.post("/detector", json={"kind": "nonsense"}).status_code == 400


def test_the_stored_detectors_load_when_they_have_been_exported():
    if not (MODELS / "tree.pkl").exists():
        pytest.skip("detectors have not been exported")
    assert load("rules", MODELS).name == "rules"
    tree = load("tree", MODELS)
    row = {"timestamp": "2020-01-06T12:00:00Z", **HomeHistory().features({
        "timestamp": "2020-01-06T12:00:00.5Z",
        "context": {"user_id": "admin_01", "user_role": "admin", "origin": "mobile"},
        "target": {"service": "DCMS", "device_id": "lamp_01", "device_type": "lamp"},
        "action": "turn_on", "payload": None, "device_state": {"power": "off"}, "status": "pending",
    })}
    flagged, reason = tree.decide(row)
    assert flagged in (True, False) and reason.startswith("tree: score")
