"""A second network route for a remote command, taken only when the first route never connected.

A laptop pushes small updates to an always-on host over SSH, first through an overlay VPN and, if
that is down, over the local network. The obvious fallback, "if the call failed, try the other
route", can run the command twice: SSH exits 255 both when it never reached the host and when the
session dropped after the remote command had already started. A push that appends to a log, sends a
message or moves a queue must not run twice because the network flickered.

`run` tries the routes in order and moves to the next one only when the attempt is classified
`never-connected`:

- `ok`: exit status 0.
- `remote-failed`: any other status except 255. SSH passes the remote command's own status through,
  so the command ran.
- `never-connected`: status 255 and every stderr line is one SSH prints before a session exists. At
  least one line must be a connect or name-resolution error naming this route's own host, or a
  banner-exchange failure. Nothing ran on the far side.
- `uncertain`: everything else, including a 255 with any other line ("Connection to ... closed by
  remote host"), stderr that was not captured, a host key that failed verification, and a
  subprocess timeout. The command may have run, so nothing is retried.

A host key failure is also pre-session, and it still stops the run: a key that changed is a reason
to look, not a reason to try another path. Input passed as `input=` is replayed to the next route;
a `stdin` file or descriptor is not, because the first attempt may have read from it.

Each call returns a receipt naming the route used, every attempt's outcome and why the run stopped.
`primary_down` is true when the first route never connected, so a caller can report that the
preferred path is broken instead of letting the fallback hide it. Nothing here opens a socket; the
runner is the caller's (for example `subprocess.run`).
"""
import re
import subprocess
from dataclasses import dataclass

NAME = re.compile(r"[A-Za-z0-9_.-]{1,40}")
HOST = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9.-]{0,251}[A-Za-z0-9])?")
OUTCOMES = ("ok", "remote-failed", "never-connected", "uncertain")
# Lines SSH prints when the TCP connection or the banner exchange failed. They only count alongside
# a primary line, because "Connection closed by ... port 22" alone also follows a refused login.
SECONDARY = (re.compile(r"Connection to \S+ port \d+ timed out"),
             re.compile(r"Connection (?:closed|reset) by \S+ port \d+"))


@dataclass(frozen=True)
class Route:
    name: str
    host: str
    connect_timeout: int = 8

    def __post_init__(self):
        if not isinstance(self.name, str) or not NAME.fullmatch(self.name):
            raise ValueError("route names must be short labels")
        if not isinstance(self.host, str) or not HOST.fullmatch(self.host):
            raise ValueError("route host must be a plain host name")
        if type(self.connect_timeout) is not int or not 1 <= self.connect_timeout <= 60:
            raise ValueError("connect_timeout must be an integer from 1 to 60 seconds")


def ssh_argv(route, alias, remote, ssh="ssh"):
    """The SSH call for one route. Only HostName is overridden; user, key and host key checks come from the alias."""
    if not isinstance(alias, str) or not NAME.fullmatch(alias):
        raise ValueError("alias must be a short SSH config alias")
    if not isinstance(remote, (list, tuple)) or not remote or not all(isinstance(a, str) for a in remote):
        raise ValueError("remote must be a non-empty list of strings")
    return [ssh, "-o", "BatchMode=yes", "-o", f"ConnectTimeout={route.connect_timeout}",
            "-o", f"HostName={route.host}", alias, *remote]


def _primary(host):
    # OpenSSH prints the host name in lower case, so "Agent-Host.local" appears as "agent-host.local".
    h = f"(?i:{re.escape(host)})"
    return (re.compile(rf"ssh: connect to host {h} port \d+: .+"),
            re.compile(rf"ssh: Could not resolve hostname {h}: .+"),
            re.compile(r"Connection timed out during banner exchange"),
            re.compile(r"kex_exchange_identification: .+"))


def classify(route, returncode, stderr):
    """One attempt's outcome. See the module docstring for the four values."""
    if type(returncode) is not int:
        return "uncertain"
    if returncode == 0:
        return "ok"
    if returncode != 255:
        return "remote-failed"
    if isinstance(stderr, bytes):
        stderr = stderr.decode("utf-8", "replace")
    if not isinstance(stderr, str):
        return "uncertain"
    lines = [line.strip() for line in stderr.splitlines() if line.strip()]
    primary = _primary(route.host)
    seen_primary = False
    for line in lines:
        if any(p.fullmatch(line) for p in primary):
            seen_primary = True
        elif not any(s.fullmatch(line) for s in SECONDARY):
            return "uncertain"
    return "never-connected" if seen_primary else "uncertain"


def run(runner, alias, remote, routes, ssh="ssh", **kwargs):
    """Call `runner(argv, **kwargs)` on each route in order until one is not `never-connected`.

    Returns `(result, receipt)`. A `CalledProcessError` or `TimeoutExpired` from the last attempt is
    re-raised with the receipt attached as `.receipt`. Other exceptions propagate unchanged.
    """
    routes = tuple(routes)
    if not routes or not all(isinstance(r, Route) for r in routes):
        raise ValueError("routes must be a non-empty sequence of Route")
    if len({r.name for r in routes}) != len(routes):
        raise ValueError("route names must be unique")
    timeout = kwargs.get("timeout")
    if timeout is not None and not timeout > max(r.connect_timeout for r in routes):
        # A subprocess timeout at or under the connect timeout turns a dead route into `uncertain`.
        raise ValueError("timeout must be longer than every route's connect_timeout")
    stdin = kwargs.get("stdin")
    replayable = stdin is None or (type(stdin) is int and stdin in (subprocess.DEVNULL, subprocess.PIPE))
    attempts = []
    for index, route in enumerate(routes):
        argv = ssh_argv(route, alias, remote, ssh)
        raised = None
        try:
            value = runner(argv, **kwargs)
            outcome = classify(route, getattr(value, "returncode", None), getattr(value, "stderr", None))
        except subprocess.CalledProcessError as error:
            value = raised = error
            outcome = classify(route, error.returncode, error.stderr)
        except subprocess.TimeoutExpired as error:
            value = raised = error
            outcome = "uncertain"
        attempts.append({"route": route.name, "outcome": outcome})
        if outcome != "never-connected":
            stopped = "done" if outcome in ("ok", "remote-failed") else "may-have-run"
        elif index == len(routes) - 1:
            stopped = "no-routes-left"
        elif not replayable:
            stopped = "stdin-not-replayable"
        else:
            continue
        receipt = {"route": route.name, "outcome": outcome, "stopped": stopped, "attempts": attempts,
                   "primary_down": attempts[0]["outcome"] == "never-connected"}
        if raised is not None:
            raised.receipt = receipt
            raise raised
        return value, receipt
