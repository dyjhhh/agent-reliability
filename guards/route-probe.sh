#!/bin/bash
# route-probe.sh: pick a working network route for a shell job before it runs anything real.
#
# A shell job that copies a file from an always-on host cannot easily tell, after the fact, whether
# a failed `scp` or `ssh` ever reached the host. So it does not try to. It probes first: each route
# runs the remote command `true` with BatchMode and a short connect timeout, and the first route
# that answers is the one the real command uses, once, with no retry. Running `true` twice is
# harmless, so a probe may fail over on any error except one.
#
# The exception: a host key that failed verification stops the search. A key that changed on the
# preferred route is a reason to look, not a reason to quietly take another path.
#
# The route can still drop between the probe and the real command. The real command then fails
# and is not retried, which is the safe direction for a command that is not idempotent.
#
# Usage:  . guards/route-probe.sh
#         read -r route host < <(pick_route agent-host overlay=agent-host.overlay.example local=agent-host.local) || exit 1
#         scp -o BatchMode=yes -o "HostName=$host" agent-host:state/summary.json "$tmp"
#         echo "route=$route" >> "$receipt"
#
# Prints "<name> <host>" for the chosen route and returns 0. Returns 1 when no route answered,
# 2 for malformed arguments and 3 when a host key failed verification; in those cases it prints
# nothing on stdout. ROUTE_PROBE_SSH and ROUTE_PROBE_TIMEOUT override the ssh binary and the
# connect timeout (default 5 seconds).

pick_route() {
  local alias="$1" pair name host err ssh="${ROUTE_PROBE_SSH:-ssh}" timeout="${ROUTE_PROBE_TIMEOUT:-5}"
  [[ "$alias" =~ ^[A-Za-z0-9_.-]{1,40}$ ]] || return 2
  [[ "$timeout" =~ ^[1-9][0-9]?$ ]] || return 2
  shift
  [ "$#" -gt 0 ] || return 2
  for pair in "$@"; do
    [[ "$pair" =~ ^[A-Za-z0-9_.-]{1,40}=[A-Za-z0-9]([A-Za-z0-9.-]*[A-Za-z0-9])?$ ]] || return 2
  done
  for pair in "$@"; do
    name="${pair%%=*}" host="${pair#*=}"
    if err=$("$ssh" -n -o BatchMode=yes -o "ConnectTimeout=$timeout" -o "HostName=$host" "$alias" true 2>&1 >/dev/null); then
      printf '%s %s\n' "$name" "$host"
      return 0
    fi
    case "$err" in
      *"Host key verification failed"*|*"REMOTE HOST IDENTIFICATION HAS CHANGED"*) return 3 ;;
    esac
  done
  return 1
}
