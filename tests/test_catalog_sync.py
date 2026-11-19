import json
from types import SimpleNamespace
import unittest
from catalog_sync import Blocked, Source, closure, mark, pending, tick

DAY = 86400
T0 = 1_000_000


class Catalog:
    """A synthetic public catalog: a directory of publishers, each with a list of (seq, title) releases."""

    def __init__(self, publishers):
        self.publishers = {name: list(releases) for name, releases in publishers.items()}
        self.fail = {}      # publisher -> exception class raised by its release page, or "directory"
        self.shell = False  # the directory answers with an empty page
        self.reads = 0

    def read(self, unit):
        self.reads += 1
        if unit["kind"] == "directory":
            if "directory" in self.fail:
                raise self.fail["directory"]("synthetic directory failure")
            names = [] if self.shell else sorted(self.publishers)
            return {"records": [{"layer": "publisher", "identity": "pub:" + n, "hash": n} for n in names],
                    "units": [{"kind": "releases", "publisher": n} for n in names]}
        name = unit["publisher"]
        if name in self.fail:
            raise self.fail[name]("synthetic release page failure")
        return {"records": [{"layer": "release", "identity": f"rel:{seq}", "hash": title,
                             "data": {"publisher": name, "seq": seq, "title": title}}
                            for seq, title in self.publishers[name]],
                "read_publisher": name}


def catalog():
    return Catalog({"ash": [(101, "ash 1.0"), (102, "ash 1.1")],
                    "birch": [(103, "birch 0.9")],
                    "cedar": [(104, "cedar 2.0"), (105, "cedar 2.1")]})


SOURCE = Source("synthetic-catalog")


def run(state, cat, now, source=SOURCE, force=False):
    """Tick until the cycle finishes or a tick reads nothing."""
    report = None
    for _ in range(50):
        state, report = tick(state, source, now, cat.read, force=force)
        if report["finished"] or not report["ran"] or (report["units_read"] == 0 and report["blocked"]):
            return state, report
        force = False
    return state, report


def kinds(report):
    return {layer: {k: v for k, v in row.items() if v} for layer, row in report["finished"]["counts"].items()}


class FirstReadTests(unittest.TestCase):
    def test_the_first_complete_cycle_is_a_baseline_not_a_flood(self):
        state, report = run({}, catalog(), T0)
        self.assertTrue(report["finished"]["complete"])
        self.assertEqual(kinds(report)["release"], {"seen": 5, "baseline_catchup": 5})
        self.assertEqual(report["finished"]["new_candidates"], [])
        self.assertEqual(state[SOURCE.id]["last_full_success"]["cutoff"], T0)
        self.assertEqual(state[SOURCE.id]["high_water"], 105)

    def test_a_release_after_a_complete_baseline_is_new(self):
        cat = catalog()
        state, _ = run({}, cat, T0)
        cat.publishers["ash"].append((106, "ash 1.2"))
        state, report = run(state, cat, T0 + 8 * DAY)
        self.assertEqual(kinds(report)["release"], {"seen": 6, "new": 1, "unchanged": 5})
        self.assertEqual(len(report["finished"]["new_candidates"]), 1)

    def test_a_late_release_at_a_publisher_already_read_is_new(self):
        cat = catalog()
        state, _ = run({}, cat, T0)
        cat.publishers["ash"].append((100, "ash 0.9 backport"))
        state, report = run(state, cat, T0 + 8 * DAY)
        self.assertEqual(kinds(report)["release"]["new"], 1)
        self.assertEqual(report["finished"]["baseline_catchup"], [])

    def test_an_old_backlog_found_at_a_newly_listed_publisher_is_catch_up(self):
        cat = catalog()
        state, _ = run({}, cat, T0)
        cat.publishers["dogwood"] = [(50, "dogwood 0.1"), (99, "dogwood 0.2"), (110, "dogwood 0.3")]
        state, report = run(state, cat, T0 + 8 * DAY)
        self.assertEqual(report["finished"]["baseline_catchup"], ["rel:50", "rel:99"])
        self.assertEqual(kinds(report)["release"]["new"], 1)
        self.assertEqual(kinds(report)["publisher"]["new"], 1)

    def test_a_publisher_listed_while_its_page_failed_is_not_counted_as_read(self):
        cat = catalog()
        state, _ = run({}, cat, T0)
        cat.publishers["dogwood"] = [(60, "dogwood 0.1"), (70, "dogwood 0.2")]
        cat.fail["dogwood"] = TimeoutError
        state, report = run(state, cat, T0 + 8 * DAY)
        self.assertFalse(report["finished"]["complete"])
        self.assertNotIn("dogwood", state[SOURCE.id]["read_publishers"])
        del cat.fail["dogwood"]
        state, report = run(state, cat, T0 + 16 * DAY)
        self.assertEqual(report["finished"]["baseline_catchup"], ["rel:60", "rel:70"])
        self.assertEqual(report["finished"]["new_candidates"], [])


class PartialReadTests(unittest.TestCase):
    def setUp(self):
        self.cat = catalog()
        self.state, _ = run({}, self.cat, T0)
        self.mark = self.state[SOURCE.id]["last_full_success"]

    def test_a_failed_unit_holds_the_watermark_and_marks_nothing_missing(self):
        self.cat.fail["cedar"] = TimeoutError
        self.cat.publishers["ash"].append((106, "ash 1.2"))
        state, report = run(self.state, self.cat, T0 + 8 * DAY)
        done = report["finished"]
        self.assertFalse(done["complete"])
        self.assertEqual(done["gaps"], [{"unit": {"kind": "releases", "publisher": "cedar"}, "error": "TimeoutError"}])
        self.assertEqual(state[SOURCE.id]["last_full_success"], self.mark)
        self.assertEqual(done["counts"]["release"]["missing"], 0)
        self.assertNotIn("missing_since", state[SOURCE.id]["processed"]["rel:104"])

    def test_a_partial_cycle_still_reports_what_it_read_once(self):
        self.cat.fail["cedar"] = TimeoutError
        self.cat.publishers["ash"].append((106, "ash 1.2"))
        state, report = run(self.state, self.cat, T0 + 8 * DAY)
        self.assertEqual(len(report["finished"]["new_candidates"]), 1)
        del self.cat.fail["cedar"]
        state, report = run(state, self.cat, T0 + 16 * DAY)
        self.assertTrue(report["finished"]["complete"])
        self.assertEqual(report["finished"]["new_candidates"], [])
        self.assertEqual(len(pending(state, SOURCE.id, "score")), 1)

    def test_a_short_answer_is_a_shell_page_not_mass_removal(self):
        self.cat.shell = True
        state, report = run(self.state, self.cat, T0 + 8 * DAY)
        done = report["finished"]
        self.assertFalse(done["complete"])
        self.assertEqual([g["unit"]["layer"] for g in done["gaps"]], ["publisher", "release"])
        self.assertEqual(state[SOURCE.id]["last_full_success"], self.mark)
        self.assertFalse(any("missing_since" in p for p in state[SOURCE.id]["processed"].values()))

    def test_the_yield_floor_applies_to_large_layers_only(self):
        source = Source("synthetic-catalog", yield_floor_min=4)
        cat = Catalog({f"p{i}": [(i, f"p{i} 1")] for i in range(10)})
        state, _ = run({}, cat, T0, source)
        for i in range(6):
            del cat.publishers[f"p{i}"]
        state, report = run(state, cat, T0 + 8 * DAY, source)
        self.assertFalse(report["finished"]["complete"])
        cat = Catalog({"ash": [(1, "a"), (2, "b")]})
        state, _ = run({}, cat, T0, source)
        cat.publishers["ash"] = [(2, "b")]
        state, report = run(state, cat, T0 + 8 * DAY, source)
        self.assertTrue(report["finished"]["complete"])
        self.assertEqual(report["finished"]["counts"]["release"]["missing"], 1)

    def test_a_wrong_payload_shape_fails_the_unit(self):
        bad = lambda unit: {"records": [{"layer": "release", "identity": "rel:1", "hash": "x", "data": {"seq": "1"}}]}
        state, report = run(self.state, SimpleNamespace(read=bad), T0 + 8 * DAY)
        self.assertFalse(report["finished"]["complete"])
        self.assertEqual(report["finished"]["gaps"][0]["error"], "ValueError")
        self.assertEqual(state[SOURCE.id]["last_full_success"], self.mark)

    def test_a_refusal_ends_the_tick_and_the_cycle_resumes_later(self):
        self.cat.fail["directory"] = Blocked
        state, report = tick(self.state, SOURCE, T0 + 8 * DAY, self.cat.read)
        self.assertTrue(report["blocked"])
        self.assertEqual((report["units_read"], report["finished"]), (0, None))
        del self.cat.fail["directory"]
        state, report = run(state, self.cat, T0 + 8 * DAY + 3600)
        self.assertTrue(report["finished"]["complete"])

    def test_a_cycle_spans_ticks_and_survives_a_restart(self):
        source = Source("synthetic-catalog", tick_units=2)
        state, report = tick(self.state, source, T0 + 8 * DAY, self.cat.read)
        self.assertEqual((report["units_read"], report["finished"]), (2, None))
        self.assertEqual(state[SOURCE.id]["last_full_success"], self.mark)
        state = json.loads(json.dumps(state))
        state, report = tick(state, source, T0 + 8 * DAY + 600, self.cat.read)
        self.assertTrue(report["finished"]["complete"])
        self.assertEqual(report["finished"]["cutoff"], T0 + 8 * DAY)


class ClosureTests(unittest.TestCase):
    def setUp(self):
        self.cat = catalog()
        self.state, _ = run({}, self.cat, T0)
        self.cat.publishers["birch"] = []

    def cycles(self, n, start=1):
        for k in range(start, start + n):
            self.state, report = run(self.state, self.cat, T0 + k * 8 * DAY)
        return report

    def test_disappearance_alone_is_never_closure(self):
        self.cycles(5)
        self.assertEqual(closure(self.state, SOURCE, "rel:103", "present"), "missing")
        self.assertEqual(closure(self.state, SOURCE, "rel:101", "removed"), "open")

    def test_an_access_failure_is_not_evidence(self):
        self.cycles(5)
        self.assertEqual(closure(self.state, SOURCE, "rel:103", "error"), "missing")

    def test_closure_needs_enough_complete_absent_cycles_and_a_removed_page(self):
        self.cycles(2)
        self.assertEqual(closure(self.state, SOURCE, "rel:103", "removed"), "missing")
        self.cycles(1, start=3)
        self.assertEqual(closure(self.state, SOURCE, "rel:103", "removed"), "closed")

    def test_a_partial_cycle_restarts_the_absent_run(self):
        self.cycles(2)
        self.cat.fail["cedar"] = TimeoutError
        self.cycles(1, start=3)
        del self.cat.fail["cedar"]
        self.cycles(2, start=4)
        self.assertEqual(self.state[SOURCE.id]["processed"]["rel:103"]["absent_cycles"], 2)
        self.assertEqual(closure(self.state, SOURCE, "rel:103", "removed"), "missing")

    def test_an_item_that_returns_is_open_again(self):
        self.cycles(3)
        self.cat.publishers["birch"] = [(103, "birch 0.9")]
        self.cycles(1, start=4)
        self.assertEqual(closure(self.state, SOURCE, "rel:103", "removed"), "open")


class RerunTests(unittest.TestCase):
    def setUp(self):
        self.cat = catalog()
        self.state, _ = run({}, self.cat, T0)
        self.cat.publishers["ash"].append((106, "ash 1.2"))
        self.cat.publishers["cedar"][1] = (105, "cedar 2.1 security fix")
        self.state, self.report = run(self.state, self.cat, T0 + 8 * DAY)
        ids = pending(self.state, SOURCE.id, "score")
        self.state = mark(mark(self.state, SOURCE.id, ids, "score"), SOURCE.id, ids, "notify")

    def test_new_and_changed_releases_become_one_candidate_each(self):
        self.assertEqual(sorted(c["kind"] for c in self.state[SOURCE.id]["candidates"].values()), ["changed", "new"])

    def test_an_immediate_second_tick_is_not_due_and_reads_nothing(self):
        reads = self.cat.reads
        state, report = tick(self.state, SOURCE, T0 + 8 * DAY + 60, self.cat.read)
        self.assertFalse(report["ran"])
        self.assertEqual(self.cat.reads, reads)
        self.assertEqual(state, self.state)

    def test_a_forced_second_run_scores_nothing_and_notifies_nothing(self):
        state, report = run(self.state, self.cat, T0 + 8 * DAY + 60, force=True)
        self.assertTrue(report["finished"]["complete"])
        self.assertEqual(kinds(report)["release"], {"seen": 6, "unchanged": 6})
        self.assertEqual(report["finished"]["new_candidates"], [])
        self.assertEqual(pending(state, SOURCE.id, "score"), [])
        self.assertEqual(pending(state, SOURCE.id, "notify"), [])

    def test_a_later_edit_is_one_new_changed_candidate(self):
        self.cat.publishers["birch"][0] = (103, "birch 1.0")
        state, report = run(self.state, self.cat, T0 + 16 * DAY)
        self.assertEqual(len(report["finished"]["new_candidates"]), 1)
        self.assertEqual(len(pending(state, SOURCE.id, "score")), 1)

    def test_a_page_that_flips_between_two_versions_notifies_each_version_once(self):
        state, scored = self.state, []
        for k, title in enumerate(["birch 0.9 (mirror)", "birch 0.9", "birch 0.9 (mirror)", "birch 0.9"], start=2):
            self.cat.publishers["birch"][0] = (103, title)
            state, _ = run(state, self.cat, T0 + k * 8 * DAY)
            ids = pending(state, SOURCE.id, "score")
            scored.append(len(ids))
            state = mark(mark(state, SOURCE.id, ids, "score"), SOURCE.id, ids, "notify")
        self.assertEqual(scored, [1, 1, 0, 0])
        flips = [c for c in state[SOURCE.id]["candidates"].values() if c["identity"] == "rel:103"]
        self.assertEqual(sorted(c["hash"] for c in flips), ["birch 0.9", "birch 0.9 (mirror)"])

    def test_tick_does_not_change_its_input(self):
        before = json.dumps(self.state, sort_keys=True)
        tick(self.state, SOURCE, T0 + 16 * DAY, self.cat.read)
        self.assertEqual(json.dumps(self.state, sort_keys=True), before)


class InputTests(unittest.TestCase):
    def test_invalid_settings_and_arguments_are_rejected(self):
        for settings in ({"period": 0}, {"tick_units": True}, {"yield_floor": 0}, {"closure_cycles": -1}, {"id": ""}):
            with self.subTest(settings=settings), self.assertRaises(ValueError):
                Source(**{"id": "s", **settings})
        state, _ = run({}, catalog(), T0)
        with self.assertRaises(ValueError):
            closure(state, SOURCE, "rel:101", "gone")
        with self.assertRaises(KeyError):
            closure(state, SOURCE, "rel:999", "removed")
        with self.assertRaises(ValueError):
            pending(state, SOURCE.id, "send")
        with self.assertRaises(KeyError):
            mark(state, SOURCE.id, ["unknown"], "score")


if __name__ == "__main__":
    unittest.main()
