# From a private runtime to a portable example

The private system uses shell scripts, scheduled jobs, and machine-specific health probes. Those integrations are deliberately absent here. The public example takes structured observations so a reader can inspect the policy without installing jobs or connecting accounts. Lessons from running the private system are in [operations-notes.md](operations-notes.md).

The earlier implementation supplied the core alert policy: boot suppression, host-health suppression, spaced confirmations, deduplication, and escalation. Its job audit supplied the distinction between process liveness and evidence of successful work. This edition implements those ideas with explicit clocks and transactional state, rather than presenting the operational scripts as a reusable library.

## Alert lifecycle

```mermaid
flowchart LR
    A[Observation] --> B{Boot or host suppression?}
    B -->|Yes| C[Record suppression]
    B -->|No| D{Enough spaced evidence?}
    D -->|No| C
    D -->|Yes| E{Pending attempt or recent delivery?}
    E -->|Yes| C
    E -->|No, or yellow-to-red after a delivery| F[Pending outbox entry]
    F --> G{Caller acknowledgement}
    G -->|Success| H[Start dedupe window]
    G -->|Failure| I[Allow a later observation to retry]
```

Each observation, its state change and any outbox entry are committed in one SQLite transaction. The transport is outside that transaction, so this design does not promise exactly-once notification delivery.

Event IDs make exact retries idempotent. Reusing an ID for a different payload fails. The stored policy must match on reopen so a process cannot silently reinterpret an existing confirmation history with new thresholds.

A clear observation resets the incident and cancels pending attempts. Cancellation cannot retract a message already sent by an external worker. A real adapter needs its own claim, cancellation and reconciliation rules.

## Deliberate trade-offs

- Time is supplied by the caller for reproducible tests. Production deployments need a defined clock source and skew policy.
- A pending attempt blocks new attempts, including escalation. This avoids duplicate ownership but requires operational resolution of abandoned attempts. The demo never guesses whether a timed-out delivery actually happened.
- The policy uses one incident class at a time. Confirmation is about a persistent problem in that class, rather than independent statistical evidence.
- The outbox contains metadata only. A real transport should keep sensitive message bodies out of general logs and apply retention rules.
- `job_health` assumes a fixed expected period plus grace. [`schedule.py`](../schedule.py) adds the calendar side as pure functions: `due_slots` replays launchd-style calendar specs inside a two-hour catch-up window, at most once per slot, and `audit` grades run evidence per job, ignoring zero-byte logs and giving a newly installed job one period before it can be late. It does not read plists or logs, start jobs, model daylight-saving transitions, replay per-minute schedules, or know about holidays and other planned skips.

## Delivery reconciliation

[`delivery.py`](../delivery.py) keeps four tables for one poller: the seen set, the delivery ledger, a re-delivery queue and the time of the last successful poll.

```mermaid
flowchart LR
    A[List the inbox] -->|fails| B[Change nothing]
    A -->|ok| C[Unseen or queued message]
    C --> D{Body fetched?}
    D -->|No| E[Leave unseen]
    D -->|Yes| F{Sender returned True?}
    F -->|No| E
    F -->|Yes| G[Seen + ledger + dequeue in one transaction]
    H[Audit: inbox vs ledger] -->|missing| I[Queue it, drop it from seen]
    I -->|still missing after grace| J[Escalate once]
```

- `poll` always writes the seen set and the ledger together, yet they stay separate tables. The audit compares the inbox with the ledger, never with the seen set, so it also catches ids an earlier poller marked seen too soon. A re-queued id is removed from the seen set.
- A message is expected in the ledger only if it arrived at least `settle` seconds before the last successful poll. A message that arrived after the last real poll is not missing yet.
- A poll whose list call succeeded refreshes the marker even when a fetch failed. The failed message stays unseen and inside the lookback window. If it keeps failing, the audit queues it, and the grace period decides when a person hears about it.
- The poll window is at least `lookback` seconds and reaches back to the last successful poll after an outage. Queued messages are retried even when they are older than that window.
- Escalated messages stay queued, so polls keep retrying them. Escalation is returned once per message, and the module sends nothing.

## Listener receiving check

[`listener.py`](../listener.py) is a pure function over ticks. Each tick has a process state, the provider's count of waiting updates and the update ids the listener recorded since the previous tick.

- A tick that consumed updates is never deaf, even with updates waiting, because a busy chat can always have one waiting at the moment of the check.
- Only consecutive deaf ticks count. Any other verdict resets the count, including `unknown` when the provider could not be asked. This is the conservative choice: a flaky provider delays a restart rather than causing one.
- A gap or an inconclusive id sequence is reported and never restarts anything. Restarting cannot recover updates another consumer already took.
- `down` is left to the process check. This module adds the receiving check on top of it and does not replace it.

## Sleep-aware staleness

[`sleep_aware.py`](../sleep_aware.py) is a pure function over one watchdog tick: reader times in, saved state and returned notices out.

- Age is measured from the later of the last good read and the start of the current awake period. After a wake, every reader gets one full `stale_after` to run before it can be stale; until then it is `waiting`.
- `waiting` is neither a fault nor a recovery. An open incident stays open and its recovery hold restarts, because silence after a wake is not evidence that a broken reader works again.
- Confirmation needs the same fault in the previous sample, no more than `confirm_gap` earlier. A sample after a missed run is a first sample again.
- One `open` notice per incident and one `recovered` notice after `clear_hold` of fresh reads. A fault inside the hold restarts it without a notice, so a flap never produces a recovery.

## Route fallback

[`route_fallback.py`](../route_fallback.py) tries SSH routes in order and decides after each attempt whether the next route is safe.

- The question is not whether the call failed but whether a session ever existed. Only a status of 255 with nothing but pre-session lines on stderr moves on. Any other line, including output from the remote command, makes the attempt `uncertain`.
- A connect or lookup error counts only when it names the route's own host. A remote command that runs its own ssh to another host and fails prints the same kind of line, and retrying on it would run the outer command twice.
- A changed host key, uncaptured stderr and a subprocess timeout all stop the run. The first is a security signal; the other two leave no way to tell whether the command ran.
- A subprocess timeout must be longer than every route's connect timeout, or a dead route would time out as `uncertain` and never fall through. `run` refuses that configuration instead of silently losing the fallback.
- The receipt names the route used and sets `primary_down` when the first route never connected, so a push that worked over the second route still reports that the first one is broken.

## Poison-message quarantine

[`quarantine.py`](../quarantine.py) keeps a cursor, per-message handler attempts, a bounded quarantine and the last run's status for one ordered consumer.

```mermaid
flowchart LR
    A[Next message after the cursor] --> B{Fetched as bytes?}
    B -->|No| C[Stop: degraded, cursor stays]
    B -->|Yes| D{Readable plain, html or calendar part?}
    D -->|No| H{Room in quarantine and under burst?}
    D -->|Yes| E{Handler returned True?}
    E -->|Yes| F[Advance the cursor]
    E -->|No, under max_attempts| G[Stop: degraded, retry next run]
    E -->|No, max_attempts reached| H
    H -->|Yes| I[Hold with reason, advance the cursor]
    H -->|No| C
```

- Parse and handler failures are told apart because only one of them can heal by itself. The same bytes parse the same way on every run, so an unparseable message is held at once. A handler can fail for a reason outside the message, so it gets `max_attempts` runs, and the cursor waits on it to keep the order.
- Transport is never the message's fault. A fetch that raises or returns something other than bytes stops the run with the cursor in place. This keeps a provider outage loud, at the cost that a message whose fetch always fails also blocks.
- The quarantine has a capacity and each run has a `burst` limit. When either is reached the run stops before the next failing message instead of holding it, so a parser break cannot quietly drain the inbox into quarantine.
- Holding a message and moving the cursor past it happen in one transaction. A rerun lists only messages after the cursor, so it refetches nothing it held and handles nothing twice.
- `health` reports the last run's status and the quarantine count separately. A held message is a reason for a person to look, not an outage, and the count never hides it. `release` marks held messages for one retry on the next run; one that fails again goes back with its attempt count raised.

## What changed for publication

The release adds transactional decisions, input validation, explicit delivery acknowledgement and concurrency tests. The fixture timeline is invented and does not reproduce a private incident. The release does not claim these new components are deployed in the original runtime.

`schedule.py` is a new implementation of the private dispatcher and job audit rules; the private scripts read plists, logs and `launchctl` directly and are not published. It differs from them on purpose in four places: it rejects entries without `Minute` or with both `Day` and `Weekday` instead of guessing, its catch-up window can cross midnight, a calendar job's period is its longest real gap rather than a rounded estimate, and an interval job whose only signal is a loaded status is `UNKNOWN` rather than `OK`. `delivery.py` and `listener.py` are new implementations of two checks the private system gained in late September 2026; the private scripts read a real inbox, a delivery ledger file, the provider's API and the listener's log, and are not published. They differ on purpose in four places: escalated messages stay queued here (the private audit drops them from its queue), a tick that consumed updates is never deaf here (the private watchdog looks only at the waiting count), the contiguity result here sits in the same verdict as the deaf check instead of a separate log, and an `unknown` tick resets the deaf count here, while the private watchdog leaves its count unchanged when the provider cannot be asked. Their fixtures are synthetic and reproduce the failure shapes, not the incidents' data; their tests show what the public modules do, not what the private scripts do.

`guards/notify-guard.sh` is adapted from the private guard: its patterns are the same, the first lines are read with bash builtins instead of a pipe, and its test fixtures are neutral sentences.

`state_guard.py`, `acceptance.py`, `stores.py` and `budget.py` are new implementations of fixes the private system gained after four incidents in late October 2026; the private scripts read real state files, a desktop app's databases and a scoring job's ledger, and are not published. They differ on purpose in four places: the private write guard protects one history file, while `guard_write` covers any writer that calls it and takes the real home from the password database; the private acceptance check also verifies who made each observation, which `acceptance.py` leaves to the caller; when no store can be read, the private check falls back to the legacy store path, while `stores.py` returns `unknown`; and the private job recognizes one phrasing of a spend or usage limit, while `budget.py` also accepts "limit reached" and credit limits. Their fixtures are synthetic: invented item names, jobs and times, not the incidents' data.

`sleep_aware.py` combines two private fixes: a check that restarts an awake clock when its own runs stop for 30 minutes (October 2026), and the November 18, 2026 change that accepts reads written during the check and waits for two consecutive samples before paging on laptop and reader faults. It differs on purpose in three places: the private awake rule applies to one scheduled job and this one applies to every reader; the private confirmation applies to laptop and reader faults only, while here every fault needs it; and the private recovery hold counts any sample without a paging fault, while here only fresh reads count. The fixtures are invented reader names and times.

`catalog_sync.py` is a new implementation of the incremental read rules of a private weekly watcher; the private module reads several public sites and is not published. It differs on purpose in four places: the private watcher retries a failed unit on later ticks with a backoff, while `tick` retries inside the cycle at once; the private catch-up line is one source's numeric id plus a publication-date rule for another, while `catalog_sync.py` has one integer sequence; the private closure is a separate check that needs consecutive daily complete inventories and, for some items, a manual check, while `closure` counts complete cycles and takes the item's own page as the second signal; and the private watcher clears a missing mark only on a complete cycle, while here any successful sighting clears it. Its fixtures are invented publishers and releases, not the private watcher's data.

`route_fallback.py` and `guards/route-probe.sh` are new implementations of the transport fix the private system gained on 2026-11-25; the private module serves one fixed host alias with two routes and is not published. They differ on purpose in four places: the private check accepts a pre-session phrase anywhere in stderr, while `classify` needs every line to be a pre-session line and the connect or lookup line to name the route's own host; the private module does not compare the subprocess timeout with the connect timeout, while `run` refuses a timeout that would hide a dead route; the private module tags the result with the route, while `run` returns a receipt that also lists every attempt and flags a dead primary; and the private shell probe falls back on any probe failure, while `pick_route` stops on a host key that failed verification. The hosts and commands in the tests are invented.

`quarantine.py` is a new implementation of a fix the private mail consumer gained on November 25, 2026; the private script reads live mail and is not published. It differs on purpose in four places: the private consumer holds a message as soon as the classify step raises, while here a handler failure gets `max_attempts` runs; the private consumer still holds every failing message in a run and marks the run degraded when three or more fail, while here the run stops at the `burst` limit; the private quarantine has no capacity, while this one stops the cursor when full; and the private calendar reader converts the event's time zone and keeps more fields, while `extract_text` returns the title and the start as written. Its fixtures are invented messages and a synthetic calendar entry.

`polite_fetch.py` is a new implementation of the November 25, 2026 pacing and coverage fixes in a private crawler; the private crawler reads several public sites and is not published. It differs on purpose in three places: the private crawler runs several requests per provider at once behind a shared pacer, while `crawl` sends one at a time; the private fix drops the pinned browser string for the crawler's default user agent, while `Identity` also requires a contact URL and refuses any browser-like string; and the private coverage check has no `nothing_read` rule, which is added here because the collapse rule cannot fire on a first run. Its providers, markers and sources are invented.
