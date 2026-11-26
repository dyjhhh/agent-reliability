import json
import unittest
from polite_fetch import (BLOCKING, Identity, Pacer, Provider, Recovery, Response, classify, coverage, crawl)

ME = Identity("synthetic-crawler", "1.4", "https://crawler.example.com/about")
A = Provider("provider-a")
OK = Response(200, items=("item-1", "item-2"))


class Clock:
    def __init__(self, t=0.0):
        self.t = t
        self.slept = []

    def now(self):
        return self.t

    def sleep(self, seconds):
        self.slept.append(seconds)
        self.t += seconds


class Site:
    """A synthetic provider. `answers[entry]` is a Response or a list of Responses used in order."""

    def __init__(self, clock, answers=None, default=OK, burst=None):
        self.clock, self.answers, self.default, self.burst = clock, dict(answers or {}), default, burst
        self.calls, self.times = [], []

    def fetch(self, entry, headers):
        self.calls.append((entry, headers))
        self.times.append(self.clock.now())
        if self.burst is not None:  # the edge's own rule: more than `burst` requests in 60 seconds is blocked
            recent = [t for t in self.times if t > self.clock.now() - 60]
            if len(recent) > self.burst:
                return Response(429, {"X-Edge-Result": "blocked; rate rule"})
        answer = self.answers.get(entry, self.default)
        if isinstance(answer, list):
            return answer.pop(0) if len(answer) > 1 else answer[0]
        return answer


def names(n, prefix="src"):
    return [f"{prefix}-{i:03d}" for i in range(n)]


class IdentityTests(unittest.TestCase):
    def test_the_user_agent_names_the_crawler_and_a_contact(self):
        self.assertEqual(ME.user_agent, "synthetic-crawler/1.4 (+https://crawler.example.com/about)")

    def test_a_browser_like_identity_is_refused(self):
        for name, version in (("Mozilla", "5.0"), ("Chrome", "131.0"), ("Safari", "17")):
            with self.subTest(name=name), self.assertRaises(ValueError):
                Identity(name, version, "https://crawler.example.com/about")
        for contact in ("http://crawler.example.com", "", "mailto:nobody"):
            with self.subTest(contact=contact), self.assertRaises(ValueError):
                Identity("synthetic-crawler", "1.4", contact)
        with self.assertRaises(ValueError):
            Identity("two words", "1.4", "https://crawler.example.com/about")

    def test_every_request_carries_the_honest_identity(self):
        clock = Clock()
        site = Site(clock)

        def fetch(entry, headers):  # this edge challenges anything that claims to be a browser
            if headers["user-agent"].startswith("Mozilla/"):
                return Response(405, body="<h1>Human Verification</h1>")
            return site.fetch(entry, headers)

        report = crawl(A, names(12), fetch, clock, ME)
        self.assertEqual(len(report["read"]), 12)
        self.assertEqual({h["user-agent"] for _, h in site.calls}, {ME.user_agent})
        self.assertEqual(classify(A, fetch("src-000", {"user-agent": "Mozilla/5.0 Chrome/131.0"})), "access_challenged")


class ClassifyTests(unittest.TestCase):
    def test_a_challenge_is_read_from_the_header_or_from_an_error_page(self):
        self.assertEqual(classify(A, Response(403, {"X-Verification": "challenge"})), "access_challenged")
        self.assertEqual(classify(A, Response(200, {"x-verification": "managed challenge"})), "access_challenged")
        self.assertEqual(classify(A, Response(405, body="Please verify you are a human")), "access_challenged")
        self.assertEqual(classify(A, Response(200, body="How we verify you are human", items=(1,))), "ok")
        self.assertEqual(classify(A, Response(405, body="method not allowed")), "client_error")

    def test_an_edge_block_is_a_rate_signal_not_a_refusal(self):
        for status in (403, 406, 429):
            with self.subTest(status=status):
                self.assertEqual(classify(A, Response(status, {"x-edge-result": "Blocked"})), "throttled")
        self.assertEqual(classify(A, Response(429)), "throttled")
        self.assertEqual(classify(A, Response(403)), "access_denied")
        self.assertEqual(classify(A, Response(401)), "access_denied")

    def test_dead_sources_have_three_shapes(self):
        self.assertEqual(classify(A, Response(404)), "dead_not_found")
        self.assertEqual(classify(A, Response(410)), "dead_not_found")
        self.assertEqual(classify(A, Response(error="nxdomain")), "dead_dns")
        native = json.dumps({"code": "SITE_NOT_PUBLIC", "status": 422})
        self.assertEqual(classify(A, Response(422, body=native)), "dead_unavailable")
        self.assertEqual(classify(A, Response(401, body=json.dumps({"code": "PRIVATE", "status": 401}))),
                         "dead_unavailable")

    def test_lookalike_errors_are_not_dead(self):
        self.assertEqual(classify(A, Response(422, body=json.dumps({"code": "X", "status": 400}))), "client_error")
        self.assertEqual(classify(A, Response(429, body=json.dumps({"code": "SLOW", "status": 429}))), "throttled")
        self.assertEqual(classify(A, Response(422, body="<html>not public</html>")), "client_error")
        self.assertEqual(classify(A, Response(422, body=json.dumps({"code": "", "status": 422}))), "client_error")
        self.assertEqual(classify(A, Response(error="dns")), "transient_network")

    def test_transient_failures(self):
        self.assertEqual(classify(A, Response(503)), "transient_server")
        self.assertEqual(classify(A, Response(408)), "transient_timeout")
        self.assertEqual(classify(A, Response(error="timeout")), "transient_timeout")
        self.assertEqual(classify(A, Response(error="network")), "transient_network")
        self.assertEqual(classify(A, Response(error="cosmic ray")), "unknown")
        self.assertEqual(classify(A, Response()), "unknown")


class PacerTests(unittest.TestCase):
    def test_requests_are_spaced_by_the_ceiling(self):
        pacer = Pacer(Provider("p", rpm=60))
        self.assertEqual([pacer.reserve(0) for _ in range(4)], [0, 1, 2, 3])
        self.assertEqual(pacer.reserve(10), 10)

    def test_a_rate_signal_halves_the_rate_and_pauses_once_per_window(self):
        pacer = Pacer(Provider("p", rpm=240, min_rpm=50, pause=120, max_pause=300))
        pacer.throttled(0)
        pacer.throttled(5)  # already paused: requests in flight do not halve the rate again
        self.assertEqual((pacer.rate, pacer.backoffs, pacer.paused_until), (120, 1, 120))
        self.assertEqual(pacer.reserve(10), 120)
        pacer.throttled(200)
        pacer.throttled(500)
        self.assertEqual((pacer.rate, pacer.backoffs), (50, 3))
        self.assertEqual(pacer.paused_until, 500 + 300)

    def test_sustained_success_restores_the_rate_in_small_steps(self):
        pacer = Pacer(Provider("p", rpm=240, restore_after=10))
        pacer.throttled(0)
        rates = []
        for _ in range(50):
            pacer.success()
            rates.append(pacer.rate)
        self.assertEqual(sorted(set(rates)), [120, 150, 188, 235, 240])
        self.assertEqual(pacer.pause, 240)  # not yet 2 * restore_after clean successes at the full rate
        for _ in range(20):
            pacer.success()
        self.assertEqual(pacer.pause, 120)


class CrawlTests(unittest.TestCase):
    def test_a_burst_rule_is_met_with_back_off_and_recovery(self):
        clock = Clock()
        site = Site(clock, burst=100)
        report = crawl(Provider("provider-b", rpm=240), names(300), site.fetch, clock, ME)
        self.assertEqual(coverage(report)["verdict"], "COMPLETE")
        self.assertEqual(len(report["read"]), 300)
        self.assertGreaterEqual(report["backoffs"], 1)
        self.assertLessEqual(report["rate"], 240)
        self.assertTrue(any(gap >= 120 for gap in (b - a for a, b in zip(site.times, site.times[1:]))))

    def test_a_challenge_is_never_retried_and_opens_the_breaker(self):
        clock = Clock()
        site = Site(clock, default=Response(403, {"x-verification": "challenge"}))
        report = crawl(Provider("provider-c", breaker=5), names(20), site.fetch, clock, ME)
        self.assertEqual(len(site.calls), 5)
        self.assertTrue(report["breaker_open"])
        self.assertEqual(len(report["not_contacted"]), 15)
        self.assertEqual(set(report["failed"].values()), {"access_challenged"})
        self.assertEqual(report["rounds"], [])
        row = coverage(report)
        self.assertEqual((row["verdict"], len(row["gaps"]["access_challenged"]), row["not_contacted"]),
                         ("INCOMPLETE", 20, 15))

    def test_a_real_answer_breaks_the_challenge_streak(self):
        clock = Clock()
        challenge = Response(403, {"x-verification": "challenge"})
        answers = {e: challenge for i, e in enumerate(names(20)) if i % 4}
        site = Site(clock, answers)
        report = crawl(Provider("provider-c", breaker=4), names(20), site.fetch, clock, ME)
        self.assertFalse(report["breaker_open"])
        self.assertEqual(len(site.calls), 20)

    def test_transient_failures_get_slower_recovery_rounds(self):
        clock = Clock()
        site = Site(clock, {"src-001": [Response(503), Response(503), OK], "src-002": Response(503)})
        report = crawl(A, names(4), site.fetch, clock, ME)
        self.assertIn("src-001", report["read"])
        self.assertEqual(report["failed"], {"src-002": "transient_server"})
        self.assertEqual([r["recovered"] for r in report["rounds"]], [0, 1, 0, 0])
        self.assertEqual([c for c, _ in site.calls].count("src-002"), 5)
        self.assertEqual([s for s in clock.slept if s >= 45], [45, 90, 135, 180])
        self.assertEqual(coverage(report)["gaps"], {"transient_server": ["src-002"]})

    def test_recovery_stops_at_its_budget(self):
        clock = Clock()
        site = Site(clock, default=Response(503))
        report = crawl(A, names(3), site.fetch, clock, ME, Recovery(rounds=10, cooldown=60, budget=150))
        self.assertLessEqual(clock.now(), 150 + 10)
        self.assertLess(len(report["rounds"]), 10)

    def test_invalid_inputs_are_rejected(self):
        clock = Clock()
        with self.assertRaises(ValueError):
            crawl(A, ["dup", "dup"], Site(clock).fetch, clock, ME)
        with self.assertRaises(ValueError):
            crawl(A, ["a"], Site(clock).fetch, clock, "Mozilla/5.0")
        for settings in ({"rpm": 0}, {"min_rpm": 500}, {"breaker": True}, {"pause": 0}, {"pause": 1000}):
            with self.subTest(settings=settings), self.assertRaises(ValueError):
                Provider("p", **settings)


class CoverageTests(unittest.TestCase):
    def daily(self, answers, n=10, prior=None):
        clock = Clock()
        report = crawl(A, names(n), Site(clock, answers).fetch, clock, ME)
        return report, coverage(report, prior)

    def test_a_long_dead_source_does_not_keep_the_run_incomplete(self):
        prior = None
        for day in range(30):
            report, row = self.daily({"src-003": Response(404), "src-007": Response(error="nxdomain")}, prior=prior)
            with self.subTest(day=day):
                self.assertEqual(row["verdict"], "COMPLETE")
                self.assertEqual(row["dead"], {"dead_not_found": ["src-003"], "dead_dns": ["src-007"]})
            prior = row["items"]

    def test_dead_sources_are_accounted_only_with_an_exact_inventory(self):
        report, _ = self.daily({"src-003": Response(404)})
        for tamper in (lambda r: r["failed"].pop("src-003"), lambda r: r["read"].update({"src-003": 0}),
                       lambda r: r["failed"].update({"src-004": "ok"}), lambda r: r["entries"].append("src-001"),
                       lambda r: r["not_contacted"].append("src-003")):
            copy = json.loads(json.dumps(report))
            tamper(copy)
            with self.subTest(tamper=tamper):
                row = coverage(copy)
                self.assertEqual(row["verdict"], "INCOMPLETE")
                self.assertIn("inventory_not_exact", row["reasons"])

    def test_every_other_failure_class_still_blocks(self):
        report, _ = self.daily({})
        for kind in BLOCKING:
            copy = json.loads(json.dumps(report))
            del copy["read"]["src-005"]
            copy["failed"]["src-005"] = kind
            with self.subTest(kind=kind):
                self.assertEqual(coverage(copy)["reasons"], ["unread_gaps"])

    def test_a_collapse_against_the_previous_run_blocks(self):
        answers = {e: Response(404) for e in names(40)[8:]}
        _, row = self.daily(answers, n=40, prior=80)
        self.assertEqual((row["verdict"], row["reasons"], row["items"]), ("INCOMPLETE", ["items_collapse"], 16))
        _, row = self.daily(answers, n=40, prior=30)  # below the minimum the ratio is not applied
        self.assertEqual(row["verdict"], "COMPLETE")

    def test_nothing_read_is_never_complete(self):
        _, row = self.daily({e: Response(404) for e in names(10)})
        self.assertEqual((row["verdict"], row["reasons"]), ("INCOMPLETE", ["nothing_read"]))
        self.assertEqual(len(row["dead"]["dead_not_found"]), 10)


if __name__ == "__main__":
    unittest.main()
