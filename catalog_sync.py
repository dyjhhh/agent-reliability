"""A partial read is not a snapshot. Incremental sync for a two-level catalog watcher. No I/O.

A watcher reads a public catalog on a schedule: a directory of publishers, then each publisher's
release list. One cycle is a queue of read units, worked through over several ticks under a per-tick
budget. The queue lives in plain JSON state, so a cycle survives a restart. `read` is supplied by the
caller; this module never fetches anything.

- Only a complete cycle (every unit read, and no layer far below its known size) advances the
  source's full-success watermark, marks anything missing, makes a layer's baseline reliable or
  raises the high-water sequence. A partial cycle still reports what it did read.
- An identity seen for the first time is `new` only when its layer has a reliable baseline. A release
  from a publisher whose own list was never read before is `new` only when its sequence is above the
  high-water mark of the last complete cycle; otherwise it is `baseline_catchup`, listed but not
  queued. A publisher counts as read only after its own release list was read, never because the
  directory listed it.
- Disappearance is recorded as `missing_since`, never as closure. `closure` needs several complete
  cycles in a row without the item and the item's own page read as removed. An access failure is
  not evidence of anything.
- Candidates are keyed by identity, kind and content hash, so a second run over the same catalog adds
  no candidate, scores nothing and notifies nothing.
"""
import copy
from dataclasses import dataclass, field
import hashlib
import json

LAYERS = ("publisher", "release")
KINDS = ("new", "baseline_catchup", "changed", "unchanged")
STAGES = ("score", "notify")
OWN_PAGE = ("removed", "present", "error")


class Blocked(Exception):
    """The site refused the read (for example HTTP 403 or 429). Ends this source's tick."""


@dataclass(frozen=True)
class Source:
    id: str
    plan: tuple = field(default_factory=lambda: ({"kind": "directory"},))
    period: int = 7 * 86400      # seconds between the end of one cycle and the next due time
    tick_units: int = 50         # read units per tick
    unit_tries: int = 3          # attempts per unit inside one cycle
    yield_floor: float = 0.5     # a layer that yields under this share of its known size is suspect
    yield_floor_min: int = 10    # known size from which the share rule applies
    closure_cycles: int = 3      # complete cycles in a row without the item before it may close

    def __post_init__(self):
        if not isinstance(self.id, str) or not self.id:
            raise ValueError("id must be a non-empty string")
        for name in ("period", "tick_units", "unit_tries", "yield_floor_min", "closure_cycles"):
            value = getattr(self, name)
            if type(value) is not int or value < 1:
                raise ValueError(f"{name} must be a positive integer")
        if not 0 < self.yield_floor <= 1:
            raise ValueError("yield_floor must be in (0, 1]")


def _sha(*parts):
    return hashlib.sha256("|".join(parts).encode()).hexdigest()[:16]


def _fresh():
    return {"processed": {}, "reliable": {}, "read_publishers": {}, "high_water": None,
            "last_full_success": None, "last_cycle": None, "next_due": 0, "cycle": None, "candidates": {}}


def _checked(output):
    """(records, follow-up units, publisher whose list was read). A wrong shape fails the unit."""
    if not isinstance(output, dict) or not isinstance(output.get("records"), list):
        raise ValueError("read must return a dict with a records list")
    for rec in output["records"]:
        if not isinstance(rec, dict) or rec.get("layer") not in LAYERS:
            raise ValueError("record layer must be publisher or release")
        if not isinstance(rec.get("identity"), str) or not rec["identity"] or not isinstance(rec.get("hash"), str):
            raise ValueError("record needs an identity and a hash")
        if rec["layer"] == "release":
            data = rec.get("data")
            if not isinstance(data, dict) or not isinstance(data.get("publisher"), str) or type(data.get("seq")) is not int:
                raise ValueError("a release needs data.publisher and an integer data.seq")
    units = output.get("units", [])
    if not isinstance(units, list) or not all(isinstance(u, dict) for u in units):
        raise ValueError("units must be a list of dicts")
    publisher = output.get("read_publisher")
    if publisher is not None and not isinstance(publisher, str):
        raise ValueError("read_publisher must be a string")
    return output["records"], units, publisher


def tick(state, source, now, read, force=False):
    """Run up to `source.tick_units` read units. Returns (new state, report). The input is not changed."""
    state = copy.deepcopy(state)
    S = state.setdefault(source.id, _fresh())
    report = {"ran": False, "units_read": 0, "unit_failures": 0, "blocked": False, "finished": None}
    if S["cycle"] is None:
        if now < S["next_due"] and not force:
            return state, report
        S["cycle"] = {"started": now, "queue": [dict(u) for u in source.plan], "tries": {}, "failed": [],
                      "records": {}, "read_publishers": []}
    report["ran"] = True
    C = S["cycle"]
    for _ in range(source.tick_units):
        if not C["queue"]:
            break
        unit = C["queue"].pop(0)
        key = json.dumps(unit, sort_keys=True)
        try:
            records, units, publisher = _checked(read(unit))
        except Exception as exc:  # timeouts, refusals, malformed pages: the unit failed, nothing it returned counts
            C["tries"][key] = C["tries"].get(key, 0) + 1
            report["unit_failures"] += 1
            if C["tries"][key] < source.unit_tries:
                C["queue"].append(unit)
            else:
                C["failed"].append({"unit": unit, "error": type(exc).__name__})
            if isinstance(exc, Blocked):
                report["blocked"] = True
                break
            continue
        report["units_read"] += 1
        for rec in records:
            C["records"][rec["identity"]] = {"layer": rec["layer"], "hash": rec["hash"], "data": rec.get("data", {})}
        C["queue"].extend(units)
        if publisher is not None and publisher not in C["read_publishers"]:
            C["read_publishers"].append(publisher)
    if not C["queue"]:
        report["finished"] = _finalize(source, S, now)
    return state, report


def _classify(S, identity, rec):
    prev = S["processed"].get(identity)
    if prev is not None:
        return "unchanged" if prev["hash"] == rec["hash"] else "changed"
    if rec["layer"] not in S["reliable"]:
        return "baseline_catchup"
    if rec["layer"] == "release" and rec["data"]["publisher"] not in S["read_publishers"]:
        line = S["high_water"]
        return "new" if line is not None and rec["data"]["seq"] > line else "baseline_catchup"
    return "new"


def _shortfall(source, S, C):
    """A read that returned far fewer items than the layer is known to hold looks like a shell page."""
    gaps = []
    for layer in LAYERS:
        known = sum(1 for p in S["processed"].values() if p["layer"] == layer and "missing_since" not in p)
        seen = sum(1 for r in C["records"].values() if r["layer"] == layer)
        if (known and not seen) or (known >= source.yield_floor_min and seen < known * source.yield_floor):
            gaps.append({"unit": {"kind": "yield-floor", "layer": layer}, "error": f"saw {seen} of {known}"})
    return gaps


def _finalize(source, S, now):
    C = S["cycle"]
    shortfall = [] if C["failed"] else _shortfall(source, S, C)
    complete = not C["failed"] and not shortfall
    counts = {layer: dict.fromkeys(("seen",) + KINDS + ("missing",), 0) for layer in LAYERS}
    added, listed = [], []
    for identity in sorted(C["records"]):
        rec = C["records"][identity]
        kind = _classify(S, identity, rec)
        counts[rec["layer"]]["seen"] += 1
        counts[rec["layer"]][kind] += 1
        prev = S["processed"].get(identity)
        S["processed"][identity] = {"layer": rec["layer"], "hash": rec["hash"], "first": prev["first"] if prev else now,
                                    "last": now}
        if kind == "baseline_catchup":
            listed.append(identity)
        elif kind in ("new", "changed") and rec["layer"] == "release":
            cid = _sha(identity, kind, rec["hash"])
            if cid not in S["candidates"]:
                S["candidates"][cid] = {"id": cid, "identity": identity, "kind": kind, "hash": rec["hash"],
                                        "data": rec["data"], "first_seen": now, "scored": False, "notified": False}
                added.append(cid)
    # Updated after classifying, so a publisher read for the first time in this cycle is still a first read.
    for publisher in C["read_publishers"]:
        S["read_publishers"].setdefault(publisher, now)
    snapshot = _sha(*sorted(f"{i}={r['hash']}" for i, r in C["records"].items()))
    if complete:
        for identity, p in S["processed"].items():
            if identity not in C["records"]:
                p.setdefault("missing_since", now)
                p["absent_cycles"] = p.get("absent_cycles", 0) + 1
                counts[p["layer"]]["missing"] += 1
        for layer in LAYERS:
            S["reliable"].setdefault(layer, now)
        seqs = [r["data"]["seq"] for r in C["records"].values() if r["layer"] == "release"]
        if seqs:
            line = max(seqs)
            S["high_water"] = line if S["high_water"] is None else max(S["high_water"], line)
        S["last_full_success"] = {"at": now, "cutoff": C["started"], "snapshot": snapshot, "counts": counts}
    else:
        # A partial cycle cannot confirm absence, so any run of absent cycles starts over.
        for p in S["processed"].values():
            if "missing_since" in p:
                p["absent_cycles"] = 0
    S["last_cycle"] = {"at": now, "cutoff": C["started"], "complete": complete, "snapshot": snapshot, "counts": counts,
                       "gaps": C["failed"] + shortfall, "new_candidates": added, "baseline_catchup": listed}
    S["cycle"] = None
    S["next_due"] = now + source.period
    return S["last_cycle"]


def closure(state, source, identity, own_page):
    """'open', 'missing' or 'closed'. `own_page` is what the item's own page said: removed, present or error."""
    if own_page not in OWN_PAGE:
        raise ValueError(f"own_page must be one of {OWN_PAGE}")
    entry = state.get(source.id, {}).get("processed", {}).get(identity)
    if entry is None:
        raise KeyError(identity)
    if "missing_since" not in entry:
        return "open"
    if own_page == "removed" and entry["absent_cycles"] >= source.closure_cycles:
        return "closed"
    return "missing"


def pending(state, source_id, stage):
    """Candidate ids waiting for a stage: `score` (not yet scored) or `notify` (scored, not yet sent)."""
    if stage not in STAGES:
        raise ValueError(f"stage must be one of {STAGES}")
    rows = state.get(source_id, {}).get("candidates", {}).values()
    if stage == "score":
        return sorted(c["id"] for c in rows if not c["scored"])
    return sorted(c["id"] for c in rows if c["scored"] and not c["notified"])


def mark(state, source_id, ids, stage):
    """New state with the given candidates marked scored or notified. Unknown ids are an error."""
    if stage not in STAGES:
        raise ValueError(f"stage must be one of {STAGES}")
    state = copy.deepcopy(state)
    candidates = state.get(source_id, {}).get("candidates", {})
    for cid in ids:
        if cid not in candidates:
            raise KeyError(cid)
        if stage == "notify" and not candidates[cid]["scored"]:
            raise ValueError(f"{cid} has not been scored")
        candidates[cid]["scored" if stage == "score" else "notified"] = True
    return state
