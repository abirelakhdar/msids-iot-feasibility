"""What the SGMS reads from the traces: what an account did over the last 10 minutes.

Each finished trace (executed, refused by the UMMS, blocked by the IDMS) is added
to the window of its account, and the window is described by seven numbers. They
describe behaviour over time, not the content of one request, which is the IDMS's
job, and they do not include the IDMS's decisions. The
same code is used to train the SGMS and inside the service.
"""
import math
import statistics
from collections import Counter, defaultdict, deque
from typing import Any

from features.extract import moment, state_after

WINDOW = 600.0  # seconds
FEATURES = ["requests", "refused", "max_device_changes", "devices", "hour_sin", "hour_cos", "median_gap"]
# An Isolation Forest only cuts between the lowest and highest value seen in
# training, so a count that never varied there (a visitor never refused) gives it
# nothing to cut on. A window whose count is above the account's highest in
# training is therefore also an alert.
COUNTS = FEATURES[:4]


def account_of(trace: dict[str, Any]) -> str:
    """The account without its home: one model per account of the home."""
    return trace["context"]["user_id"].rpartition("/")[2]


class AccountWindows:
    def __init__(self) -> None:
        # (home, account) -> (time, refused, device, changed the device, trace id)
        self.events: dict[tuple, deque] = defaultdict(deque)

    def add(self, trace: dict[str, Any]) -> tuple[list[float], list[str]]:
        """Adds the trace and returns the numbers of its account's window, with the
        trace ids the window holds."""
        when = moment(trace)
        now = when.timestamp()
        status = trace["status"]
        changed = status == "success" and state_after(trace) != (trace["device_state"] or {})
        events = self.events[(trace["context"].get("home_id"), trace["context"]["user_id"])]
        events.append((now, status == "denied", trace["target"]["device_id"], changed, trace["trace_id"]))
        while now - events[0][0] > WINDOW:
            events.popleft()

        times = [e[0] for e in events]
        gaps = [b - a for a, b in zip(times, times[1:])]
        changes = Counter(e[2] for e in events if e[3])
        hour = when.hour + when.minute / 60
        numbers = [
            len(events),
            sum(e[1] for e in events),
            max(changes.values(), default=0),
            len({e[2] for e in events}),
            math.sin(2 * math.pi * hour / 24),
            math.cos(2 * math.pi * hour / 24),
            statistics.median(gaps) if gaps else WINDOW,
        ]
        return numbers, [e[4] for e in events]
