from email.mime.application import MIMEApplication
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from quarantine import Consumer, QuarantinePolicy, Unparseable, extract_text

START = 100000
HOUR = 3600

INVITE = "\r\n".join([
    "BEGIN:VCALENDAR", "METHOD:REQUEST", "BEGIN:VTIMEZONE", "TZID:Synthetic", "BEGIN:STANDARD",
    "SUMMARY:zone label, not the event", "END:STANDARD", "END:VTIMEZONE", "BEGIN:VEVENT",
    "SUMMARY:Quarterly planning review\\, room B", "DTSTART;TZID=Synthetic:20261130T150000",
    "ATTENDEE;CN=Someone:placeholder-attendee", "DESCRIPTION:long text that is not needed",
    "END:VEVENT", "END:VCALENDAR", ""])


def plain(body="synthetic notification body"):
    return MIMEText(body, "plain").as_bytes()


def invite_with_empty_plain(calendar=INVITE):
    """The incident's shape: an empty text/plain alternative and the content only in text/calendar."""
    message = MIMEMultipart("alternative")
    message.attach(MIMEText("", "plain"))
    message.attach(MIMEText(calendar, "calendar"))
    return message.as_bytes()


def image_only():
    message = MIMEMultipart("mixed")
    message.attach(MIMEText("", "plain"))
    part = MIMEApplication(b"\x89PNG synthetic", "png")
    part.add_header("Content-Disposition", "attachment", filename="scan.png")
    message.attach(part)
    return message.as_bytes()


class FakeSource:
    """Synthetic ordered inbox. Transport failures are scripted per message."""

    def __init__(self, messages=()):
        self.messages, self.fetch_failures, self.fetches = {}, {}, []
        self.list_error, self.raw_override = None, {}
        for seq, (message_id, raw) in enumerate(messages, start=1):
            self.add(seq, message_id, raw)

    def add(self, seq, message_id, raw):
        self.messages[message_id] = (seq, raw)

    def list(self, after):
        if self.list_error:
            raise self.list_error
        return [(seq, key) for key, (seq, _) in self.messages.items() if seq > after]

    def fetch(self, message_id):
        self.fetches.append(message_id)
        remaining = self.fetch_failures.get(message_id, 0)
        if remaining:
            self.fetch_failures[message_id] = remaining - 1
            raise TimeoutError("synthetic fetch timeout")
        if message_id in self.raw_override:
            return self.raw_override[message_id]
        return self.messages[message_id][1]


class FakeHandler:
    """Records every call. Scripted results per message are used in order, then every call succeeds."""

    def __init__(self, **scripted):
        self.scripted = {key: list(value) for key, value in scripted.items()}
        self.calls, self.texts = [], {}

    def __call__(self, message_id, text):
        self.calls.append(message_id)
        results = self.scripted.get(message_id, [])
        result = results.pop(0) if results else True
        if isinstance(result, Exception):
            raise result
        if result is True:
            self.texts[message_id] = text
        return result


class ExtractTextTests(unittest.TestCase):
    def test_an_empty_plain_part_falls_back_to_the_calendar_part(self):
        kind, text = extract_text(invite_with_empty_plain())
        self.assertEqual(kind, "calendar")
        self.assertEqual(text, "Calendar invitation: Quarterly planning review, room B\nStarts: 20261130T150000")
        self.assertNotIn("placeholder-attendee", text)
        self.assertNotIn("zone label", text)

    def test_a_cancellation_is_labelled_as_one(self):
        _, text = extract_text(invite_with_empty_plain(INVITE.replace("METHOD:REQUEST", "METHOD:CANCEL")))
        self.assertTrue(text.startswith("Calendar cancellation: Quarterly planning review"))

    def test_a_folded_calendar_line_is_unfolded(self):
        folded = INVITE.replace("SUMMARY:Quarterly planning review\\, room B", "SUMMARY:Quarterly plan\r\n ning review")
        self.assertIn("Quarterly planning review", extract_text(invite_with_empty_plain(folded))[1])

    def test_html_only_mail_is_read_without_its_markup(self):
        raw = MIMEText("<html><style>p{color:red}</style><p>Build&nbsp;finished</p><p>3 &amp; 4 passed</p></html>",
                       "html").as_bytes()
        self.assertEqual(extract_text(raw), ("html", "Build finished\n3 & 4 passed"))

    def test_plain_text_wins_over_html_and_calendar(self):
        message = MIMEMultipart("alternative")
        for body, subtype in (("plain wins", "plain"), ("<p>html loses</p>", "html"), (INVITE, "calendar")):
            message.attach(MIMEText(body, subtype))
        self.assertEqual(extract_text(message.as_bytes()), ("plain", "plain wins"))

    def test_attachments_are_never_read_and_their_absence_is_explained(self):
        with self.assertRaises(Unparseable) as caught:
            extract_text(image_only())
        self.assertIn("text/plain empty", str(caught.exception))
        self.assertIn("application/png attachment", str(caught.exception))

    def test_an_unknown_charset_still_reads(self):
        raw = b"Content-Type: text/plain; charset=x-synthetic\r\n\r\nreadable anyway\r\n"
        self.assertEqual(extract_text(raw), ("plain", "readable anyway"))


class ConsumerTests(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.open()

    def open(self, policy=QuarantinePolicy(), name="consumer.sqlite"):
        self.consumer = Consumer(Path(self.temp.name) / name, policy)
        self.addCleanup(self.consumer.close)

    def test_the_incident_replayed_one_poison_message_for_nine_hourly_days(self):
        source = FakeSource([("n1", plain()), ("n2", image_only()), ("n3", invite_with_empty_plain()), ("n4", plain())])
        handler = FakeHandler()
        first = self.consumer.run(source, handler, START)
        self.assertEqual((first["status"], first["handled"], first["quarantined"]), ("ok", ["n1", "n3", "n4"], ["n2"]))
        self.assertTrue(handler.texts["n3"].startswith("Calendar invitation:"))
        statuses = {self.consumer.run(source, handler, START + hour * HOUR)["status"] for hour in range(1, 216)}
        self.assertEqual(statuses, {"ok"})
        self.assertEqual(handler.calls, ["n1", "n3", "n4"])   # 215 reruns handle nothing twice
        self.assertEqual(source.fetches.count("n2"), 1)       # and never refetch the poison message
        health = self.consumer.health()
        self.assertEqual((health["status"], health["quarantined"], health["cursor"]), ("healthy", 1, 4))
        [entry] = self.consumer.held()
        self.assertEqual((entry["id"], entry["stage"], entry["attempts"], entry["held_at"]), ("n2", "parse", 1, START))
        self.assertIn("no readable text", entry["reason"])

    def test_a_transient_handler_failure_is_retried_in_order_and_never_quarantined(self):
        source = FakeSource([("n1", plain()), ("n2", plain()), ("n3", plain())])
        handler = FakeHandler(n2=[RuntimeError("synthetic"), False])
        runs = [self.consumer.run(source, handler, START + i * HOUR) for i in range(3)]
        self.assertEqual([r["status"] for r in runs], ["degraded", "degraded", "ok"])
        self.assertEqual([r["reason"] for r in runs], ["handler-retry", "handler-retry", None])
        self.assertEqual(handler.calls, ["n1", "n2", "n2", "n2", "n3"])  # n3 waits behind n2
        self.assertEqual(self.consumer.held(), [])

    def test_a_handler_that_keeps_failing_is_quarantined_after_max_attempts_runs(self):
        source = FakeSource([("n1", plain()), ("n2", plain())])
        handler = FakeHandler(n1=[False, "ok", None, 1])
        runs = [self.consumer.run(source, handler, START + i * HOUR) for i in range(4)]
        self.assertEqual([r["status"] for r in runs], ["degraded", "degraded", "ok", "ok"])
        self.assertEqual((runs[2]["quarantined"], runs[2]["handled"]), (["n1"], ["n2"]))
        [entry] = self.consumer.held()
        self.assertEqual((entry["stage"], entry["attempts"], entry["reason"]), ("handler", 3, "handler did not confirm"))
        self.assertEqual(handler.calls, ["n1", "n1", "n1", "n2"])

    def test_a_fetch_timeout_is_transport_and_is_never_quarantined(self):
        source = FakeSource([("n1", plain()), ("n2", plain()), ("n3", plain())])
        source.fetch_failures["n2"] = 5
        handler = FakeHandler()
        for i in range(5):
            row = self.consumer.run(source, handler, START + i * HOUR)
            self.assertEqual((row["status"], row["reason"], row["cursor"]), ("degraded", "transport", 1))
        self.assertEqual(self.consumer.held(), [])
        self.assertEqual(self.consumer.run(source, handler, START + 5 * HOUR)["handled"], ["n2", "n3"])

    def test_a_fetch_that_returns_no_bytes_is_transport_too(self):
        source = FakeSource([("n1", plain())])
        source.raw_override["n1"] = None
        row = self.consumer.run(source, FakeHandler(), START)
        self.assertEqual((row["reason"], self.consumer.held()), ("transport", []))

    def test_a_failed_list_changes_nothing_and_is_degraded(self):
        source = FakeSource([("n1", plain())])
        source.list_error = OSError("synthetic list failure")
        row = self.consumer.run(source, FakeHandler(), START)
        self.assertEqual((row["status"], row["reason"], row["cursor"]), ("degraded", "list-failed:OSError", -1))
        self.assertEqual(self.consumer.health()["status"], "degraded")

    def test_a_malformed_listing_is_a_list_failure_not_a_quarantine(self):
        for listing in ([(1, "n1"), (1, "n2")], [(1, "bad id")], [("1", "n1")], [(1,)]):
            source = FakeSource()
            source.list = lambda after, rows=listing: rows
            row = self.consumer.run(source, FakeHandler(), START)
            self.assertEqual(row["reason"], "list-failed:ValueError")
        self.assertEqual(self.consumer.held(), [])

    def test_a_full_quarantine_stops_the_cursor_instead_of_dropping(self):
        self.open(QuarantinePolicy(capacity=2), "small.sqlite")
        source = FakeSource([("p1", image_only()), ("n1", plain()), ("p2", image_only()), ("p3", image_only()), ("n2", plain())])
        handler = FakeHandler()
        first = self.consumer.run(source, handler, START)
        self.assertEqual((first["quarantined"], first["status"], first["reason"]), (["p1", "p2"], "degraded", "quarantine-full"))
        again = self.consumer.run(source, handler, START + HOUR)
        self.assertEqual((again["reason"], again["cursor"], again["handled"]), ("quarantine-full", 3, []))
        handled, held = set(handler.calls), {row["id"] for row in self.consumer.held()}
        waiting = {key for key, (seq, _) in source.messages.items() if seq > self.consumer.cursor()}
        self.assertEqual(handled | held | waiting, set(source.messages))  # every message is accounted for
        self.assertEqual(waiting, {"p3", "n2"})

    def test_a_burst_of_unparseable_messages_stops_the_run_as_a_parser_fault(self):
        source = FakeSource([(f"p{i}", image_only()) for i in range(1, 6)])
        row = self.consumer.run(source, FakeHandler(), START)
        self.assertEqual((row["quarantined"], row["status"], row["reason"], row["cursor"]),
                         (["p1", "p2"], "degraded", "burst", 2))
        self.assertEqual(self.consumer.health()["quarantined"], 2)

    def test_release_after_a_fix_retries_held_messages_once(self):
        source = FakeSource([("p1", image_only()), ("p2", image_only()), ("n1", plain())])
        handler = FakeHandler()
        self.consumer.run(source, handler, START)
        self.assertEqual(self.consumer.release(START + 10), ["p1", "p2"])
        self.assertEqual(self.consumer.release(START + 11), [])         # already released
        source.raw_override["p1"] = plain("now readable")             # the fix: p1 parses, p2 still does not
        row = self.consumer.run(source, handler, START + HOUR)
        self.assertEqual((row["status"], row["recovered"], row["requarantined"]), ("ok", ["p1"], ["p2"]))
        [entry] = self.consumer.held()
        self.assertEqual((entry["id"], entry["attempts"], entry["released_at"]), ("p2", 2, None))
        quiet = self.consumer.run(source, handler, START + 2 * HOUR)
        self.assertEqual((quiet["recovered"], quiet["requarantined"]), ([], []))  # one retry per release

    def test_a_release_retry_that_hits_transport_stays_released(self):
        source = FakeSource([("p1", image_only())])
        self.consumer.run(source, FakeHandler(), START)
        self.consumer.release(START + 1)
        source.fetch_failures["p1"] = 1
        self.assertEqual(self.consumer.run(source, FakeHandler(), START + HOUR)["reason"], "transport")
        self.assertIsNotNone(self.consumer.held()[0]["released_at"])

    def test_a_reopened_database_keeps_the_cursor_quarantine_and_attempts(self):
        source = FakeSource([("p1", image_only()), ("n1", plain())])
        handler = FakeHandler(n1=[False])
        self.consumer.run(source, handler, START)
        self.consumer.close()
        self.open()
        self.assertEqual((self.consumer.cursor(), len(self.consumer.held())), (1, 1))
        self.consumer.run(source, handler, START + HOUR)
        self.assertEqual(handler.calls, ["n1", "n1"])
        self.assertEqual(self.consumer.health()["cursor"], 2)

    def test_health_before_any_run_and_policy_checks(self):
        self.assertEqual(self.consumer.health()["status"], "never-ran")
        self.consumer.close()
        with self.assertRaises(ValueError):
            self.open(QuarantinePolicy(capacity=5))
        for bad in (0, -1, True, 1.5):
            with self.assertRaises(ValueError):
                QuarantinePolicy(burst=bad)


if __name__ == "__main__":
    unittest.main()
