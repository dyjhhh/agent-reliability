#!/bin/bash
# test_route_probe.sh: regression cases for guards/route-probe.sh.
#
# The ssh binary is a fake written into a temporary directory. It logs every call and answers by
# host name, so no network is touched. The cases that matter most: a dead preferred route moves to
# the next one, a changed host key stops the search, and the probe only ever runs `true`.
cd "$(dirname "$0")/.." || exit 1
SRC=guards/route-probe.sh
[ -f "$SRC" ] || { echo "probe not found: $SRC"; exit 1; }
. "$SRC"
declare -F pick_route >/dev/null || { echo "$SRC does not define pick_route"; exit 1; }

tmp=$(mktemp -d) || exit 1
trap 'rm -rf "$tmp"' EXIT
cat >"$tmp/ssh" <<'FAKE'
#!/bin/bash
printf '%s\n' "$*" >>"$FAKE_LOG"
for arg in "$@"; do case "$arg" in HostName=*) host="${arg#HostName=}" ;; esac; done
case " $FAKE_DOWN " in *" $host "*) echo "ssh: connect to host $host port 22: Operation timed out" >&2; exit 255 ;; esac
case " $FAKE_KEYCHANGED " in *" $host "*) echo "Host key verification failed." >&2; exit 255 ;; esac
exit 0
FAKE
chmod +x "$tmp/ssh"
export ROUTE_PROBE_SSH="$tmp/ssh" FAKE_LOG="$tmp/log"
ROUTES=(overlay=agent-host.overlay.example local=agent-host.local)

pass=0; fail=0
check() {  # check <label> <expected stdout> <expected rc> <expected probe count> [down] [keychanged] [args...]
  local label="$1" want="$2" want_rc="$3" want_calls="$4" got rc calls
  shift 4
  : >"$FAKE_LOG"
  got=$(FAKE_DOWN="$1" FAKE_KEYCHANGED="$2" pick_route "${@:3}"); rc=$?
  calls=$(wc -l <"$FAKE_LOG" | tr -d ' ')
  if [ "$got" = "$want" ] && [ "$rc" = "$want_rc" ] && [ "$calls" = "$want_calls" ]; then
    echo "  ok   $label"; pass=$((pass + 1))
  else
    echo "  FAIL $label (got '$got' rc=$rc probes=$calls)"; fail=$((fail + 1))
  fi
}

echo "pick_route ($SRC)"
check "preferred route answers: one probe"          "overlay agent-host.overlay.example" 0 1 "" "" agent-host "${ROUTES[@]}"
check "preferred route down: the next one is used"  "local agent-host.local"             0 2 "agent-host.overlay.example" "" agent-host "${ROUTES[@]}"
check "every route down: nothing chosen"            ""                                   1 2 "agent-host.overlay.example agent-host.local" "" agent-host "${ROUTES[@]}"
check "changed host key stops the search"           ""                                   3 1 "" "agent-host.overlay.example" agent-host "${ROUTES[@]}"
check "a route without a host is refused"           ""                                   2 0 "" "" agent-host overlay= local=agent-host.local
check "an option smuggled as a host is refused"     ""                                   2 0 "" "" agent-host "overlay=-oProxyCommand=x"
check "no routes at all is refused"                 ""                                   2 0 "" "" agent-host
ROUTE_PROBE_TIMEOUT=0 check "a zero connect timeout is refused" "" 2 0 "" "" agent-host "${ROUTES[@]}"

: >"$FAKE_LOG"
pick_route agent-host "${ROUTES[@]}" >/dev/null
want="-n -o BatchMode=yes -o ConnectTimeout=5 -o HostName=agent-host.overlay.example agent-host true"
if [ "$(cat "$FAKE_LOG")" = "$want" ]; then
  echo "  ok   the probe runs only true, in batch mode, with a connect timeout"; pass=$((pass + 1))
else
  echo "  FAIL probe arguments: $(cat "$FAKE_LOG")"; fail=$((fail + 1))
fi
echo "  -> ${pass} passed, ${fail} failed"
[ "$fail" -eq 0 ]
