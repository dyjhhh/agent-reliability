"""Staleness paging that does not fire on host sleep. A pure function over reader timestamps and saved state.

A watchdog runs every few minutes on a laptop and checks the readers on the same host: a mail reader,
a receipt reader, a scheduled worker. Each reader reports the time of its last good read. While the
lid is closed nothing runs, the watchdog included, so the first check after wake sees every reader
hours behind before any of them has had a chance to run. Paging on that is paging on sleep.

`tick` makes four decisions:

- Awake clock. A gap between watchdog ticks longer than `wake_gap` means the host slept, rebooted or
  the watchdog was not running, so the awake clock restarts at this tick. A caller that can read the
  host's own wake time may pass it as `woke_at`, which catches a sleep shorter than the gap.
- Reader status. `fresh` is a good read within `stale_after`. A time up to `write_skew` after `now`
  is fresh too: a reader on the same host can write while the check is running. `waiting` is an old
  read on a host that has not been awake for `stale_after` yet. `stale` is an old read on a host that
  has been awake long enough. `future` is a time further ahead than the skew allows.
- Confirmation. A `stale` or `future` reader is a fault only when the previous sample, at most
  `confirm_gap` earlier, showed the same fault. Faults already in an open incident stay confirmed, so
  a restart that loses the previous sample never closes and reopens a live incident.
- Incident. The first confirmed fault returns one `open` notice. Every reader must then be `fresh`
  for `clear_hold` before one `recovered` notice; a fault inside that window keeps the incident open
  without a notice. `waiting` is not evidence of recovery and also restarts the hold.

Nothing here reads clocks, files or processes, and nothing is sent. Notices are returned for the
caller to deliver, for example through the alert gate in `reliability.py`.
"""
import json
import re
from dataclasses import dataclass, fields

from reliability import seconds

NAME = re.compile(r"[A-Za-z0-9_.-]{1,80}")
FAULTS = ("stale", "future")


@dataclass(frozen=True)
class Policy:
    stale_after: float = 900
    write_skew: float = 120
    wake_gap: float = 1800
    confirm_gap: float = 720
    clear_hold: float = 1800

    def __post_init__(self):
        for item in fields(self):
            seconds(getattr(self, item.name))
        if min(self.stale_after, self.wake_gap, self.confirm_gap) <= 0:
            raise ValueError("stale_after, wake_gap and confirm_gap must be positive")


def _status(last, now, awake_since, policy):
    if last is not None and last > now + policy.write_skew:
        return "future"
    if last is not None and now - last <= policy.stale_after:
        return "fresh"
    return "waiting" if now - awake_since <= policy.stale_after else "stale"


def tick(state, now, readers, policy=Policy(), woke_at=None):
    """One watchdog run. `readers` maps a reader name to its last good read time, or None if it never had one."""
    seconds(now)
    if not isinstance(readers, dict) or not readers:
        raise ValueError("readers must be a non-empty mapping")
    for name, last in readers.items():
        if not isinstance(name, str) or not NAME.fullmatch(name):
            raise ValueError("reader names must be short labels")
        if last is not None:
            seconds(last)
    if woke_at is not None and seconds(woke_at) > now:
        raise ValueError("wake time is after the tick")
    state = json.loads(json.dumps(state or {}))
    previous = state.get("last_tick")
    if previous is not None and now <= previous:
        return {"state": state, "decision": "out-of-order", "readers": {}, "faults": [], "pending": [], "notices": []}

    if previous is None or now - previous > policy.wake_gap:
        state["awake_since"] = now
    if woke_at is not None:
        state["awake_since"] = max(state["awake_since"], woke_at)
    state["last_tick"] = now
    status = {name: _status(last, now, state["awake_since"], policy) for name, last in sorted(readers.items())}
    candidates = sorted(f"{name}:{value}" for name, value in status.items() if value in FAULTS)

    sample = state.get("sample") or {}
    sampled_at = sample.get("at")
    seen = set()
    if sampled_at is not None and 0 < now - sampled_at <= policy.confirm_gap:
        seen = set(sample.get("faults", []))
    incident = state.get("incident")
    if incident:
        seen |= set(incident["faults"])
    confirmed = [code for code in candidates if code in seen]
    state["sample"] = {"at": now, "faults": candidates}

    notices = []
    if not incident:
        if confirmed:
            state["incident"] = {"opened_at": now, "faults": confirmed, "clear_since": None}
            notices.append({"kind": "open", "at": now, "faults": confirmed})
            decision = "opened"
        else:
            decision = "quiet"
    elif confirmed or any(value != "fresh" for value in status.values()):
        incident["faults"] = sorted(set(incident["faults"]) | set(confirmed))
        incident["clear_since"] = None
        decision = "open"
    else:
        incident["clear_since"] = incident["clear_since"] if incident["clear_since"] is not None else now
        if now - incident["clear_since"] >= policy.clear_hold:
            notices.append({"kind": "recovered", "at": now, "faults": incident["faults"],
                            "opened_at": incident["opened_at"]})
            state["incident"] = None
            decision = "recovered"
        else:
            decision = "clearing"
    return {"state": state, "decision": decision, "readers": status, "faults": confirmed,
            "pending": sorted(set(candidates) - set(confirmed)), "notices": notices}
