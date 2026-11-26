"""A blocked client is not a dead source. Pacing, failure classes and coverage for a crawler that reads
many third-party sources. No I/O.

A crawler reads a directory of public sources. Each source is hosted by one of a few providers, and
each provider sits behind its own edge. `fetch` and the clock are supplied by the caller; this module
never opens a connection or sleeps on its own.

- The crawler says who it is. `Identity` builds a user agent with a name, a version and a contact
  URL, and refuses anything that looks like a browser. A pinned browser string is what got blocked.
- Each provider has a request ceiling per minute. A rate signal (HTTP 429, or a 403/406/429 that the
  provider's edge marks as its own block) pauses the whole provider and halves its rate, at most once
  per pause window. Sustained success restores the rate in small steps.
- A human-verification challenge is `access_challenged`. It is never retried and never solved. After
  `breaker` challenges in a row, the rest of that provider is not contacted, and every skipped source
  is recorded as challenged, so the run cannot call itself complete.
- Transient failures (rate, 5xx, timeouts, network) get a few slower recovery rounds after a
  cool-down, inside a wall-clock budget. What still fails stays an exact, classified gap.
- `coverage` separates dead sources (404/410, a name that does not resolve, or the provider's own
  structured "not public" error) from real gaps. With an exact inventory, dead sources are listed and
  do not block COMPLETE. Every other failure class blocks, and so does a collapse in items against
  the previous run, because a provider that broke its API looks like every source died at once.
"""
from dataclasses import dataclass, field
import json
import math
import re

DEAD = ("dead_not_found", "dead_dns", "dead_unavailable")
RECOVERABLE = ("throttled", "transient_server", "transient_timeout", "transient_network", "unknown")
BLOCKING = ("access_challenged", "access_denied", "client_error") + RECOVERABLE
CLASSES = ("ok",) + DEAD + BLOCKING
TRANSPORT_ERRORS = {"timeout": "transient_timeout", "nxdomain": "dead_dns", "dns": "transient_network",
                    "network": "transient_network"}
BROWSER_LIKE = re.compile(r"^Mozilla/|\b(?:Chrome|Safari|Firefox|Gecko|Edg|OPR)/", re.I)
TOKEN = re.compile(r"^[A-Za-z0-9._-]+$")


@dataclass(frozen=True)
class Identity:
    name: str
    version: str
    contact: str  # an https page that says who runs the crawler and how to reach them

    def __post_init__(self):
        for part in ("name", "version"):
            if not isinstance(getattr(self, part), str) or not TOKEN.match(getattr(self, part)):
                raise ValueError(f"{part} must be a short token")
        if not isinstance(self.contact, str) or not re.match(r"^https://\S+$", self.contact):
            raise ValueError("contact must be an https URL")
        if BROWSER_LIKE.search(self.user_agent):
            raise ValueError("a crawler must not identify as a browser")

    @property
    def user_agent(self):
        return f"{self.name}/{self.version} (+{self.contact})"


@dataclass(frozen=True)
class Provider:
    id: str
    rpm: int = 240                 # request ceiling per minute
    min_rpm: int = 20              # the rate never halves below this
    pause: float = 120.0           # seconds the provider is left alone after a rate signal
    max_pause: float = 900.0       # the pause doubles on each back-off up to this
    restore_after: int = 200       # successes in a row before the rate rises by a quarter
    breaker: int = 10              # challenges in a row before the rest of the provider is not contacted
    challenge_header: tuple = ("x-verification", r"\bchallenge\b")
    challenge_body: str = r"verify you are (?:a )?human|human verification"
    edge_header: tuple = ("x-edge-result", r"\bblocked\b")

    def __post_init__(self):
        if not isinstance(self.id, str) or not self.id:
            raise ValueError("id must be a non-empty string")
        for name in ("rpm", "min_rpm", "restore_after", "breaker"):
            value = getattr(self, name)
            if type(value) is not int or value < 1:
                raise ValueError(f"{name} must be a positive integer")
        if self.min_rpm > self.rpm:
            raise ValueError("min_rpm cannot exceed rpm")
        if not 0 < self.pause <= self.max_pause:
            raise ValueError("pause must be positive and no more than max_pause")


@dataclass(frozen=True)
class Recovery:
    rounds: int = 4
    cooldown: float = 45.0         # round r waits r times this before it starts
    budget: float = 45 * 60.0      # wall-clock seconds for all rounds of one provider


@dataclass(frozen=True)
class Response:
    status: int = None             # None when no HTTP answer came back
    headers: dict = field(default_factory=dict)
    body: str = ""
    error: str = None              # timeout, nxdomain, dns or network when the transport failed
    items: tuple = ()              # what a successful read returned


def _header(headers, rule):
    name, pattern = rule
    for key, value in headers.items():
        if str(key).lower() == name and re.search(pattern, str(value), re.I):
            return True
    return False


def _native_unavailable(response):
    """The provider's own small JSON error that repeats the HTTP status: the source is not public."""
    if response.status in (408, 425, 429) or not 400 <= response.status < 500:
        return False
    body = response.body.strip()
    if not body.startswith("{") or len(body) > 4096:
        return False
    try:
        parsed = json.loads(body)
    except ValueError:
        return False
    return (isinstance(parsed, dict) and isinstance(parsed.get("code"), str) and bool(parsed["code"])
            and type(parsed.get("status")) is int and parsed["status"] == response.status)


def classify(provider, response):
    """One of CLASSES. A challenge or an edge block is read before the status, which it would otherwise hide."""
    if response.error is not None:
        return TRANSPORT_ERRORS.get(response.error, "unknown")
    status = response.status
    if type(status) is not int:
        return "unknown"
    ok = 200 <= status < 300
    if _header(response.headers, provider.challenge_header) or (
            not ok and re.search(provider.challenge_body, response.body[:20000], re.I)):
        return "access_challenged"
    if status in (403, 406, 429) and _header(response.headers, provider.edge_header):
        return "throttled"
    if ok:
        return "ok"
    if status in (404, 410):
        return "dead_not_found"
    if _native_unavailable(response):
        return "dead_unavailable"
    if status in (401, 403):
        return "access_denied"
    if status == 429:
        return "throttled"
    if status in (408, 425):
        return "transient_timeout"
    if status >= 500:
        return "transient_server"
    if status >= 400:
        return "client_error"
    return "unknown"


class Pacer:
    """Request ceiling plus additive-increase, multiplicative-decrease back-off for one provider."""

    def __init__(self, provider):
        self.provider = provider
        self.rate = provider.rpm
        self.pause = provider.pause
        self.next_at = None
        self.paused_until = float("-inf")
        self.streak = 0
        self.backoffs = 0
        self.requests = 0

    def reserve(self, now):
        """The time the next request may go out. The slot is taken."""
        at = max(now, self.paused_until, now if self.next_at is None else self.next_at)
        self.next_at = at + 60.0 / self.rate
        self.requests += 1
        return at

    def success(self):
        self.streak += 1
        if self.streak >= self.provider.restore_after and self.rate < self.provider.rpm:
            self.rate = min(self.provider.rpm, math.ceil(self.rate * 1.25))
            self.streak = 0
        if self.streak >= 2 * self.provider.restore_after:
            self.pause = self.provider.pause

    def throttled(self, now):
        self.streak = 0
        if self.paused_until > now:
            return  # one back-off per pause window, however many requests were already in flight
        self.backoffs += 1
        self.rate = max(self.provider.min_rpm, self.rate // 2)
        self.paused_until = now + self.pause
        self.pause = min(self.provider.max_pause, self.pause * 2)


def crawl(provider, entries, fetch, clock, identity, recovery=Recovery()):
    """Read every entry of one provider, one request at a time. Returns a JSON-ready report.

    `fetch(entry, headers)` returns a Response. `clock` has `now()` and `sleep(seconds)`.
    """
    if not isinstance(identity, Identity):
        raise ValueError("identity must be an Identity")
    entries = list(entries)
    if len(set(entries)) != len(entries) or not all(isinstance(e, str) and e for e in entries):
        raise ValueError("entries must be unique non-empty strings")
    headers = {"user-agent": identity.user_agent}
    pacer = Pacer(provider)
    read, failed, not_contacted, rounds = {}, {}, [], []

    def attempt(entry):
        at = pacer.reserve(clock.now())
        if at > clock.now():
            clock.sleep(at - clock.now())
        response = fetch(entry, dict(headers))
        kind = classify(provider, response)
        if kind == "throttled":
            pacer.throttled(clock.now())
        elif kind == "ok":
            pacer.success()
        if kind == "ok":
            read[entry] = len(response.items)
            failed.pop(entry, None)
        else:
            failed[entry] = kind
        return kind

    challenges, breaker_open = 0, False
    for entry in entries:
        if breaker_open:
            failed[entry] = "access_challenged"
            not_contacted.append(entry)
            continue
        kind = attempt(entry)
        challenges = challenges + 1 if kind == "access_challenged" else 0
        breaker_open = challenges >= provider.breaker

    deadline = clock.now() + recovery.budget
    for number in range(1, recovery.rounds + 1):
        todo = sorted(e for e, kind in failed.items() if kind in RECOVERABLE)
        if not todo or clock.now() >= deadline:
            break
        clock.sleep(min(recovery.cooldown * number, max(0.0, deadline - clock.now())))
        recovered = 0
        for entry in todo:
            if clock.now() >= deadline:
                break
            recovered += attempt(entry) == "ok"
        rounds.append({"round": number, "pending": len(todo), "recovered": recovered})

    return {"provider": provider.id, "entries": entries, "read": read, "failed": failed,
            "not_contacted": not_contacted, "breaker_open": breaker_open, "rounds": rounds,
            "requests": pacer.requests, "rate": pacer.rate, "base_rate": provider.rpm, "backoffs": pacer.backoffs}


def _exact(report):
    """Every entry appears exactly once, as read or as one known failure class."""
    entries, read, failed = report.get("entries"), report.get("read"), report.get("failed")
    if not isinstance(entries, list) or not isinstance(read, dict) or not isinstance(failed, dict):
        return False
    if len(set(entries)) != len(entries) or set(read) & set(failed) or set(read) | set(failed) != set(entries):
        return False
    if not all(kind in CLASSES and kind != "ok" for kind in failed.values()):
        return False
    skipped = report.get("not_contacted", [])
    return isinstance(skipped, list) and all(failed.get(e) == "access_challenged" for e in skipped)


def coverage(report, prior_items=None, collapse_min=50, collapse_ratio=0.5):
    """COMPLETE or INCOMPLETE, with reasons, the dead-source inventory and the gaps by class."""
    exact = _exact(report)
    failed = report.get("failed") if isinstance(report.get("failed"), dict) else {}
    read = report.get("read") if isinstance(report.get("read"), dict) else {}
    dead = {kind: sorted(e for e, k in failed.items() if k == kind) for kind in DEAD}
    gaps = {kind: sorted(e for e, k in failed.items() if k == kind) for kind in BLOCKING}
    items = sum(n for n in read.values() if type(n) is int and n >= 0)
    reasons = []
    if not exact:
        reasons.append("inventory_not_exact")  # dead sources are accounted only when the inventory is exact
    if any(gaps.values()):
        reasons.append("unread_gaps")
    if report.get("entries") and not read:
        reasons.append("nothing_read")
    if type(prior_items) is int and prior_items >= collapse_min and items < prior_items * collapse_ratio:
        reasons.append("items_collapse")
    return {"verdict": "INCOMPLETE" if reasons else "COMPLETE", "reasons": reasons, "read": len(read),
            "items": items, "dead": {k: v for k, v in dead.items() if v}, "gaps": {k: v for k, v in gaps.items() if v},
            "not_contacted": len(report.get("not_contacted", []) or [])}
