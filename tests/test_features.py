from datetime import datetime, timedelta, timezone

from features.extract import COLUMNS, HomeHistory

START = datetime(2020, 1, 6, 8, 0, tzinfo=timezone.utc)


def trace(seconds, device="lamp_01", action="turn_on", state=None, payload=None, user="admin_01", role="admin",
          origin="mobile", status="success"):
    kinds = {"lamp_01": "lamp", "lock_01": "lock", "thermostat_01": "thermostat"}
    return {
        "trace_id": f"t{seconds}",
        "timestamp": (START + timedelta(seconds=seconds)).isoformat().replace("+00:00", "Z"),
        "context": {"user_id": user, "user_role": role, "origin": origin},
        "target": {"service": "DCMS", "device_id": device, "device_type": kinds[device]},
        "action": action,
        "payload": payload,
        "device_state": state if state is not None else {"power": "off"},
        "status": status,
    }


def play(history, *traces):
    rows = []
    for item in traces:
        rows.append(history.features(item))
        history.update(item)
    return rows


def test_every_declared_column_is_produced():
    row = HomeHistory().features(trace(0))

    assert list(row) == COLUMNS


def test_the_second_within_the_minute_is_not_a_feature():
    # A thermostat schedule fires exactly on the minute. That convention must
    # not reach a detector: the same request 37 seconds later looks the same.
    on_the_minute = HomeHistory().features(trace(0))
    later = HomeHistory().features(trace(37))

    assert on_the_minute == later


def test_the_outcome_of_a_request_does_not_reach_its_own_features():
    # The IDMS meets a request before its outcome exists (status "pending").
    # The stored trace carries the outcome. Both must give the same features.
    history = HomeHistory()
    play(history, trace(0), trace(40, "lock_01", "unlock", {"locked": True}))
    stored = trace(90, "thermostat_01", "set_temperature",
                   {"power": "on", "target_temperature": 21, "current_temperature": 22.0}, {"temperature": 24})
    met_live = {**stored, "status": "pending", "decision": None}

    assert history.features(stored) == history.features(met_live)


def test_the_first_request_of_a_home_has_no_past():
    row = HomeHistory().features(trace(0))

    assert row["gap_home"] is None and row["n_home_1h"] == 0
    assert row["account_requests_so_far"] == 0
    assert row["known_locked"] is None


def test_a_request_does_not_count_itself():
    first, second = play(HomeHistory(), trace(0), trace(30, action="turn_off", state={"power": "on"}))

    assert first["n_home_60s"] == 0
    assert second["n_home_60s"] == 1 and second["gap_home"] == 30
    assert second["n_state_changes_device_10min"] == 1


def test_counts_follow_their_window():
    history = HomeHistory()
    play(history, trace(0), trace(100), trace(1000), trace(4000))
    row = history.features(trace(4005))

    # At 4005 s: one request 5 s ago, one 3005 s ago, the others over an hour old.
    assert (row["n_home_10s"], row["n_home_10min"], row["n_home_1h"]) == (1, 1, 2)


def test_setpoint_is_compared_with_the_room_and_the_target():
    state = {"power": "on", "target_temperature": 21, "current_temperature": 23.0}
    row = HomeHistory().features(
        trace(0, "thermostat_01", "set_temperature", state, {"temperature": 26})
    )

    assert row["requested_minus_room"] == 3 and row["size_of_change"] == 5
    assert row["changes_nothing"] == 0.0 and row["locked"] is None


def test_what_the_home_last_showed_is_remembered_across_devices():
    history = HomeHistory()
    play(history, trace(0, "lock_01", "unlock", {"locked": True}))
    row = history.features(trace(60))

    assert row["known_locked"] == 0.0
    assert row["since_unlock_command"] == 60 and row["since_lock_command"] is None


def test_a_refused_request_changes_nothing_but_is_remembered():
    history = HomeHistory()
    refused = trace(0, "lock_01", "unlock", {"locked": True}, user="guest_01", role="guest", status="denied")
    play(history, refused)
    row = history.features(trace(30, "lock_01", "unlock", {"locked": True}, user="guest_01", role="guest"))

    assert row["known_locked"] == 1.0
    assert row["n_denied_account_10min"] == 1
    assert row["n_state_changes_device_10min"] == 0 and row["since_unlock_command"] is None


def test_an_origin_is_new_only_once_the_account_is_known():
    history = HomeHistory()
    play(history, *[trace(index * 600) for index in range(25)])

    assert history.features(trace(20000, origin="api"))["origin_never_seen"] == 1.0
    assert history.features(trace(20000, origin="mobile"))["origin_never_seen"] == 0.0
    assert HomeHistory().features(trace(0, origin="api"))["origin_never_seen"] == 0.0


def test_profiles_are_kept_per_account():
    history = HomeHistory()
    play(history, *[trace(index * 600) for index in range(30)])
    guest = history.features(trace(20000, user="guest_01", role="guest"))

    assert guest["account_requests_so_far"] == 0 and guest["gap_account"] is None
    assert guest["gap_home"] is not None
