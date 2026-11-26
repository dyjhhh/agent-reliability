"""Synthetic timeline, explicit clock, temporary database, no messages sent."""
from contextlib import closing
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from pathlib import Path
import sqlite3
import subprocess
from tempfile import TemporaryDirectory
from acceptance import classify, decide
from budget import budget, classify_run, record, settle
from catalog_sync import Source, closure, mark, pending, tick as catalog_tick
from delivery import DeliveryLedger
from listener import check
from polite_fetch import Identity, Provider, Response, classify as fetch_class, coverage, crawl
from quarantine import Consumer
from reliability import AlertGate, job_health
from route_fallback import Route, run as route_run
from sleep_aware import tick as sleep_tick
from stores import scheduler_health


def alert_demo(temp):
    gate = AlertGate(Path(temp) / "demo.sqlite")
    try:
        for event_id, at, uptime, healthy in [
            ("boot", 100, 100, True),
            ("host", 1400, 1400, False),
            ("first", 2000, 2000, True),
            ("too-soon", 2060, 2060, True),
            ("confirmed", 2180, 2180, True),
        ]:
            row = gate.observe(event_id, "demo-job", "yellow", at, uptime, healthy)
            print(f"{event_id:12} {row['decision']:8} {row['reason']}")
        gate.acknowledge("confirmed", delivered=False, at=2181)
        row = gate.observe("retry", "demo-job", "yellow", 2182, 2182)
        print(f"{'retry':12} {row['decision']:8} {row['reason']} (failed delivery did not silence it)")
        gate.acknowledge("retry", delivered=True, at=2183)
        for event_id, severity, at in [("duplicate", "yellow", 2184), ("escalation", "red", 2185), ("recovery", "clear", 2186)]:
            row = gate.observe(event_id, "demo-job", severity, at, at)
            print(f"{event_id:12} {row['decision']:8} {row['reason']}")
    finally:
        gate.close()
    print("Job evidence:", job_health(4000, None, 600), "/", job_health(4000, 1000, 600))


class DemoInbox:
    def __init__(self):
        self.messages = {"note-1": 1000, "note-2": 1010, "note-3": 1020}
        self.timeouts = {"note-2": 1, "note-3": 99}
        self.list_fails = False

    def list(self, since):
        if self.list_fails:
            raise OSError("synthetic list failure")
        return [(key, arrived) for key, arrived in self.messages.items() if arrived > since]

    def fetch(self, message_id):
        if self.timeouts.get(message_id, 0):
            self.timeouts[message_id] -= 1
            raise TimeoutError("synthetic fetch timeout")
        return "synthetic body"


def delivery_demo(temp):
    print("\nDelivery reconciliation (synthetic inbox; the sender is a stub that only records)")
    inbox, sent = DemoInbox(), []

    def send(message_id, body):
        sent.append(message_id)
        return True
    ledger = DeliveryLedger(Path(temp) / "delivery.sqlite", started_at=0)
    try:
        def poll(label, now):
            row = ledger.poll(inbox, send, now)
            print(f"{label:12} {row['status']:12} delivered={row['delivered']} fetch_failed={row['fetch_failed']}")
        poll("poll", 2000)
        inbox.list_fails = True
        poll("poll", 3800)
        print(f"{'':12} success marker still at {ledger.marker():.0f}, so the next window reaches back to it")
        inbox.list_fails = False
        poll("poll", 5600)
        for label, now in (("audit", 9000), ("audit", 9000 + 72000)):
            row = ledger.audit(inbox, now)
            print(f"{label:12} {row['status']:12} requeued={row['requeued']} escalate={row['escalate']}")
    finally:
        ledger.close()
    print(f"{'':12} sent {sent}; note-3 never fetched, so it is escalated once instead of marked seen")


def listener_demo():
    print("\nListener ticks (the process is alive on every tick)")
    ticks = [{"alive": True, "pending": 0, "consumed": []}] + \
            [{"alive": True, "pending": 1, "consumed": []}] * 3 + \
            [{"alive": True, "pending": 0, "consumed": [101]},
             {"alive": True, "pending": 0, "consumed": [104]}]
    for number, row in enumerate(check(ticks, last_consumed=100), 1):
        extra = " restart" if row["restart"] else f" missing={row['missing']}" if row["missing"] else ""
        print(f"tick {number:<7} {row['verdict']}{extra}")


def evidence_demo():
    print("\nAcceptance evidence (the phone alarm test is five days old; its window is four)")
    day = 86400
    validity = {"phone_alarm": 4 * day, "desktop_alarm": 4 * day}
    receipt = {"phone_alarm": {"status": "PASS", "observed_at": 95 * day, "evidence": "synthetic"},
               "desktop_alarm": {"status": "PASS", "observed_at": 99 * day, "evidence": "synthetic"}}
    state, sent, pages = {}, 0, 0
    for _ in range(32 * 12):  # every five minutes for 32 hours
        row = decide(classify(receipt, 100 * day, validity), state)
        state, sent, pages = row["state"], sent + len(row["notices"]), pages + len(row["page"])
    print(f"{'384 checks':12} reminders={sent} pages={pages}")
    receipt["phone_alarm"] = {"status": "FAILED", "observed_at": 100 * day, "evidence": "synthetic"}
    row = decide(classify(receipt, 100 * day, validity), state)
    print(f"{'retest':12} {row['decision']} {row['page']} (an explicit failure still pages)")


def store_demo(temp):
    print("\nScheduler stores (an update moved the run record to a new file)")
    old, new = Path(temp) / "state-legacy.db", Path(temp) / "state.db"
    for path, last_run in ((old, 1000), (new, 50000)):
        with closing(sqlite3.connect(path)) as conn:
            conn.execute("CREATE TABLE jobs (id TEXT PRIMARY KEY, status TEXT, last_run_at REAL)")
            conn.execute("INSERT INTO jobs VALUES ('demo-job', 'ACTIVE', ?)", (last_run,))
            conn.commit()
    for label, paths in (("old only", [old]), ("both", [old, new])):
        row = scheduler_health(paths, "demo-job", 50060, 600)
        print(f"{label:12} {row['verdict']:6} from {Path(row['store']).name}")


def budget_demo():
    print("\nDaily cap (a spend-limit refusal, then a complete run)")
    ledger, state = [], {"watermark": 0, "queue": ["item-1", "item-2"]}
    for code, text, scored in ((1, "You've hit your monthly spend limit", 0), (0, "", 2)):
        outcome = classify_run(code, text, queued=2, scored=scored, complete=bool(scored))
        ledger = record(ledger, "day-1", "window-1", outcome, 2, scored)
        state = settle(state, outcome, 3600, ["item-1", "item-2"][:scored])
        row = budget(ledger, "day-1", "window-1")
        print(f"{outcome:13} used={row['used']} attempts={row['attempts']} watermark={state['watermark']} "
              f"queue={len(state['queue'])}")


def sleep_demo():
    print("\nLaptop sleep (every reader eight hours behind at wake, then one reader breaks while awake)")
    state, notices, now = {}, [], 36000
    phases = [("awake", 3600, None), ("woke", 300, "asleep"), ("awake", 3600, None),
              ("broken", 7200, "receipts"), ("fixed", 3600, None)]
    lid_closed = now + 3600
    for label, length, odd in phases:
        if odd == "asleep":
            now += 8 * 3600
        start = now
        while now < start + length:
            seen = {name: now - 60 for name in ("mail", "receipts", "worker")}
            if odd == "asleep":
                seen = {name: lid_closed - 60 for name in seen}  # nothing ran while the lid was closed
            elif odd == "receipts":
                seen["receipts"] = start
            row = sleep_tick(state, now, seen)
            state, notices = row["state"], notices + [n["kind"] for n in row["notices"]]
            now += 300
        print(f"{label:12} {row['decision']:9} {sorted(set(row['readers'].values()))} notices so far={notices}")


def catalog_demo():
    print("\nCatalog sync (a directory of publishers, then each publisher's releases)")
    pages, down, week = {"ash": [(101, "ash 1.0")], "birch": [(102, "birch 0.9")]}, set(), 7 * 86400

    def read(unit):
        names = sorted(pages)
        if unit["kind"] == "directory":
            return {"records": [{"layer": "publisher", "identity": "pub:" + n, "hash": n} for n in names],
                    "units": [{"kind": "releases", "publisher": n} for n in names]}
        if unit["publisher"] in down:
            raise TimeoutError("synthetic timeout")
        return {"records": [{"layer": "release", "identity": f"rel:{seq}", "hash": title,
                             "data": {"publisher": unit["publisher"], "seq": seq}} for seq, title in pages[unit["publisher"]]],
                "read_publisher": unit["publisher"]}

    source, state = Source("demo-catalog"), {}
    for label, at, change in (("baseline", 0, None), ("birch timeout", week, "partial"), ("birch back", 2 * week, "empty"),
                              ("rerun", 2 * week + 60, None)):
        if change == "partial":
            pages["ash"].append((103, "ash 1.1"))
            pages["cedar"] = [(50, "cedar 0.1"), (104, "cedar 0.2")]
            down.add("birch")
        elif change == "empty":
            down.clear()
            pages["birch"] = []
        state, report = catalog_tick(state, source, at, read, force=label == "rerun")
        done, row = report["finished"], state[source.id]
        ids = pending(state, source.id, "score")
        state = mark(state, source.id, ids, "score")
        print(f"{label:14} complete={str(done['complete']):5} new={len(done['new_candidates'])} "
              f"catch-up={len(done['baseline_catchup'])} missing={done['counts']['release']['missing']} "
              f"scored={len(ids)} watermark={row['last_full_success']['cutoff']}")
    print(f"{'rel:102':14} {closure(state, source, 'rel:102', 'error')} (absent, but an unreadable page closes nothing)")


def route_demo():
    print("\nRoute fallback (overlay VPN first, local network second; no socket is opened)")
    routes = (Route("overlay", "agent-host.overlay.example"), Route("local", "agent-host.local", connect_timeout=4))
    timed_out = "ssh: connect to host agent-host.overlay.example port 22: Operation timed out"
    dropped = "Connection to agent-host.overlay.example closed by remote host."
    for label, first in (("overlay up", (0, "")), ("overlay dead", (255, timed_out)), ("dropped", (255, dropped)),
                         ("remote error", (1, "Traceback: synthetic"))):
        ran = []

        def runner(argv, **kwargs):
            code, err = first if not ran else (0, "")
            ran.append(argv[6].split("=", 1)[1])
            return subprocess.CompletedProcess(argv, code, "", err)

        _, receipt = route_run(runner, "agent-host", ["receive", "--append"], routes, input="{}")
        print(f"{label:14} route={receipt['route']:8} {receipt['stopped']:13} attempts={len(ran)} "
              f"primary_down={receipt['primary_down']}")


def quarantine_demo(temp):
    print("\nPoison message (an invite with an empty plain part, and one message with no readable text)")
    def mail(*parts):
        message = MIMEMultipart("alternative")
        for body, subtype in parts:
            message.attach(MIMEText(body, subtype))
        return message.as_bytes()

    invite = "BEGIN:VCALENDAR\r\nBEGIN:VEVENT\r\nSUMMARY:Planning review\r\nDTSTART:20261130T150000Z\r\nEND:VEVENT\r\nEND:VCALENDAR\r\n"
    inbox = {"note-1": mail(("first", "plain")), "invite": mail(("", "plain"), (invite, "calendar")),
             "blank": mail(("", "plain"), ("<p> </p>", "html")), "note-2": mail(("second", "plain"))}

    class Source:
        def list(self, after):
            return [(seq, key) for seq, key in enumerate(inbox, start=1) if seq > after]

        def fetch(self, key):
            return inbox[key]

    handled = []
    consumer = Consumer(Path(temp) / "quarantine.sqlite")
    try:
        row = consumer.run(Source(), lambda key, text: handled.append(key) or True, 0)
        print(f"{'first run':12} {row['status']:9} handled={row['handled']} quarantined={row['quarantined']}")
        statuses = {consumer.run(Source(), lambda key, text: handled.append(key) or True, hour * 3600)["status"]
                    for hour in range(1, 216)}
        health = consumer.health()
        print(f"{'215 reruns':12} {sorted(statuses)} handler calls={len(handled)} health={health['status']} "
              f"quarantined={health['quarantined']} cursor={health['cursor']}")
        print(f"{'held':12} {consumer.held()[0]['id']}: {consumer.held()[0]['reason']}")
    finally:
        consumer.close()


def polite_demo():
    print("\nPolite fetching (three synthetic providers, one honest identity, a virtual clock)")

    class Clock:
        t = 0.0

        def now(self):
            return self.t

        def sleep(self, seconds):
            self.t += seconds

    me = Identity("demo-crawler", "1.0", "https://crawler.example.com/about")
    challenge = Response(403, {"x-verification": "challenge"})

    def site_a(entry, headers):  # a bot manager that challenges anything claiming to be a browser
        if headers["user-agent"].startswith("Mozilla/"):
            return Response(405, body="Human Verification")
        if entry == "a-007":
            return Response(404)
        return Response(200, items=("item",) * 3)

    a = Provider("provider-a")
    pinned = sum(fetch_class(a, site_a(f"a-{i:03d}", {"user-agent": "Mozilla/5.0 Chrome/131.0"})) == "access_challenged"
                 for i in range(40))
    print(f"{'pinned UA':12} challenged on {pinned}/40 sources (the old configuration)")
    clock = Clock()
    row = coverage(crawl(a, [f"a-{i:03d}" for i in range(40)], site_a, clock, me))
    print(f"{'provider-a':12} {row['verdict']:10} read={row['read']} dead={row['dead']}")

    clock, times = Clock(), []

    def site_b(entry, headers):  # an edge rule: more than 100 requests in a minute blocks the client
        times.append(clock.now())
        if len([t for t in times if t > clock.now() - 60]) > 100:
            return Response(429, {"x-edge-result": "blocked"})
        return Response(200, items=("item",))

    report = crawl(Provider("provider-b"), [f"b-{i:03d}" for i in range(300)], site_b, clock, me)
    row = coverage(report)
    print(f"{'provider-b':12} {row['verdict']:10} read={row['read']} back-offs={report['backoffs']} "
          f"rate={report['rate']}/{report['base_rate']} rpm recovered={[r['recovered'] for r in report['rounds']]}")

    clock, calls = Clock(), []

    def site_c(entry, headers):
        calls.append(entry)
        return challenge

    report = crawl(Provider("provider-c", breaker=10), [f"c-{i:03d}" for i in range(200)], site_c, clock, me)
    row = coverage(report)
    print(f"{'provider-c':12} {row['verdict']:10} contacted={len(calls)} not contacted={row['not_contacted']} "
          f"gaps={ {k: len(v) for k, v in row['gaps'].items()} }")


def main():
    with TemporaryDirectory() as temp:
        alert_demo(temp)
        delivery_demo(temp)
        quarantine_demo(temp)
        listener_demo()
        evidence_demo()
        store_demo(temp)
    budget_demo()
    sleep_demo()
    catalog_demo()
    route_demo()
    polite_demo()
    print("Delivery acknowledgements and sends above are simulated. No notification was sent.")


if __name__ == "__main__":
    main()
