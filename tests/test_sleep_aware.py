import json
import math
import unittest

from sleep_aware import Policy, tick

MIN = 60
HOUR = 3600
START = 10 * 86400
READERS = ("mail", "receipts", "worker")


def healthy(now, broken=(), last_good=None):
    """Every reader read a minute ago, except broken ones, which stopped at `last_good`."""
    return {name: (last_good if name in broken else now - MIN) for name in READERS}


class Run:
    def __init__(self, policy=Policy()):
        self.policy, self.state, self.rows = policy, {}, []

    def at(self, now, readers, **kwargs):
        row = tick(self.state, now, readers, self.policy, **kwargs)
        self.state = row["state"]
        self.rows.append(row)
        return row

    def every(self, start, stop, step=5 * MIN, **kwargs):
        now = start
        while now < stop:
            self.at(now, healthy(now, **kwargs))
            now += step
        return now

    def notices(self):
        return [notice["kind"] for row in self.rows for notice in row["notices"]]


class SleepTests(unittest.TestCase):
    def test_overnight_sleep_never_pages(self):
        run = Run()
        lid_closed = run.every(START, START + HOUR)
        wake = lid_closed + 8 * HOUR
        first = run.at(wake, {name: lid_closed - MIN for name in READERS})  # nothing ran while asleep
        self.assertEqual(set(first["readers"].values()), {"waiting"})
        self.assertEqual(first["pending"], [])
        run.every(wake + 5 * MIN, wake + 2 * HOUR)
        self.assertEqual(run.notices(), [])

    def test_reported_wake_time_covers_a_sleep_shorter_than_the_tick_gap(self):
        run = Run()
        lid_closed = run.every(START, START + HOUR)
        wake = lid_closed + 20 * MIN  # under wake_gap: the tick gap alone does not show the sleep
        readers = {name: lid_closed - MIN for name in READERS}
        self.assertEqual(set(run.at(wake, readers)["readers"].values()), {"stale"})
        run = Run()
        run.every(START, START + HOUR)
        self.assertEqual(set(run.at(wake, readers, woke_at=wake - 30)["readers"].values()), {"waiting"})

    def test_short_sleep_without_wake_time_is_one_unconfirmed_sample(self):
        run = Run()
        lid_closed = run.every(START, START + HOUR)
        wake = lid_closed + 20 * MIN
        row = run.at(wake, {name: lid_closed - MIN for name in READERS})
        self.assertEqual(row["pending"], ["mail:stale", "receipts:stale", "worker:stale"])
        run.every(wake + 5 * MIN, wake + HOUR)  # readers catch up on the next sample
        self.assertEqual(run.notices(), [])

    def test_reader_broken_while_awake_pages_once_and_recovers_once(self):
        run = Run()
        broke = START + HOUR
        fixed = run.every(START, broke)
        fixed = run.every(fixed, broke + 3 * HOUR, broken=("receipts",), last_good=broke)
        run.every(fixed, fixed + 2 * HOUR)
        self.assertEqual(run.notices(), ["open", "recovered"])
        opened = next(row for row in run.rows if row["notices"])
        self.assertEqual(opened["faults"], ["receipts:stale"])
        self.assertGreater(opened["notices"][0]["at"], broke + Policy().stale_after)

    def test_reader_still_broken_after_wake_waits_then_stays_open(self):
        run = Run()
        broke = START + HOUR
        lid_closed = run.every(START, broke)
        lid_closed = run.every(lid_closed, broke + HOUR, broken=("worker",), last_good=broke)
        self.assertEqual(run.notices(), ["open"])
        wake = lid_closed + 8 * HOUR
        after = run.every(wake, wake + 2 * HOUR, broken=("worker",), last_good=broke)
        statuses = [row["readers"]["worker"] for row in run.rows if row["readers"] and row["readers"]["worker"] != "stale"]
        self.assertIn("waiting", statuses)
        self.assertEqual(run.notices(), ["open"])  # waiting is not a recovery, and no second open
        run.every(after, after + HOUR)
        self.assertEqual(run.notices(), ["open", "recovered"])

    def test_waiting_after_wake_is_not_a_recovery_even_with_a_short_hold(self):
        run = Run(Policy(clear_hold=5 * MIN))  # shorter than the waiting period on purpose
        broke = START + HOUR
        lid_closed = run.every(START, broke)
        lid_closed = run.every(lid_closed, broke + HOUR, broken=("worker",), last_good=broke)
        wake = lid_closed + 8 * HOUR
        run.every(wake, wake + 15 * MIN + 1, broken=("worker",), last_good=broke)
        self.assertEqual(run.rows[-1]["readers"]["worker"], "waiting")
        self.assertEqual(run.notices(), ["open"])

    def test_never_succeeded_reader_gets_one_period_then_faults(self):
        run = Run()
        rows = [run.at(START + step * 5 * MIN, {"mail": None}) for step in range(8)]
        self.assertEqual([row["readers"]["mail"] for row in rows[:4]], ["waiting"] * 4)
        self.assertEqual(rows[4]["readers"]["mail"], "stale")
        self.assertEqual(run.notices(), ["open"])
        self.assertEqual(rows[5]["notices"][0]["faults"], ["mail:stale"])


class ClockTests(unittest.TestCase):
    def test_a_read_written_during_the_check_is_fresh(self):
        for ahead in (3, 8, 119, 120):
            row = tick({}, START, {"mail": START + ahead})
            self.assertEqual(row["readers"]["mail"], "fresh", ahead)

    def test_a_read_beyond_the_skew_is_a_fault_after_confirmation(self):
        run = Run()
        first = run.at(START, {"mail": START + 3 * MIN})
        self.assertEqual(first["pending"], ["mail:future"])
        second = run.at(START + 5 * MIN, {"mail": START + 8 * MIN})
        self.assertEqual(second["faults"], ["mail:future"])
        self.assertEqual(run.notices(), ["open"])

    def test_out_of_order_or_repeated_tick_changes_nothing(self):
        run = Run()
        run.every(START, START + HOUR)
        before = json.dumps(run.state, sort_keys=True)
        for now in (START + 10 * MIN, run.state["last_tick"]):
            row = run.at(now, healthy(now, broken=READERS, last_good=0))
            self.assertEqual(row["decision"], "out-of-order")
            self.assertEqual(json.dumps(row["state"], sort_keys=True), before)


class ConfirmationTests(unittest.TestCase):
    def test_samples_too_far_apart_are_not_consecutive(self):
        run = Run(Policy(wake_gap=4 * HOUR))  # isolate the confirmation gap from the sleep rule
        now = run.every(START, START + HOUR)
        first = run.at(now, {name: START for name in READERS})
        self.assertEqual(len(first["pending"]), 3)
        run.at(now + 20 * MIN, {name: START for name in READERS})  # the watchdog missed three runs
        self.assertEqual(run.notices(), [])
        run.at(now + 25 * MIN, {name: START for name in READERS})
        self.assertEqual(run.notices(), ["open"])

    def test_flap_inside_the_clear_hold_sends_nothing(self):
        run = Run()
        broke = START + HOUR
        now = run.every(START, broke)
        now = run.every(now, broke + HOUR, broken=("mail",), last_good=broke)
        now = run.every(now, now + 20 * MIN)  # clear for 20 minutes
        row = run.at(now, healthy(now, broken=("mail",), last_good=broke))
        self.assertEqual(row["decision"], "open")  # one stale sample, already part of the incident
        now = run.every(now + 5 * MIN, now + 25 * MIN)  # 20 more clear minutes: hold restarted, not done
        self.assertEqual(run.notices(), ["open"])
        run.every(now, now + HOUR)
        self.assertEqual(run.notices(), ["open", "recovered"])

    def test_lost_sample_record_never_closes_and_reopens_an_incident(self):
        run = Run()
        broke = START + HOUR
        now = run.every(START, broke)
        now = run.every(now, broke + HOUR, broken=("mail",), last_good=broke)
        run.state.pop("sample")  # a restart or an older version that did not save it
        row = run.at(now, healthy(now, broken=("mail",), last_good=broke))
        self.assertEqual(row["faults"], ["mail:stale"])
        self.assertEqual(row["decision"], "open")
        self.assertEqual(run.notices(), ["open"])

    def test_state_survives_a_json_round_trip_and_inputs_are_not_mutated(self):
        state = {}
        readers = healthy(START)
        row = tick(state, START, readers)
        self.assertEqual(state, {})
        self.assertEqual(json.loads(json.dumps(row["state"])), row["state"])
        self.assertEqual(readers, healthy(START))


class InputTests(unittest.TestCase):
    def test_bad_input_is_rejected(self):
        for readers in ({}, [], {"bad name": START}, {"mail": -1}, {"mail": math.nan}, {"mail": True}):
            with self.assertRaises(ValueError, msg=readers):
                tick({}, START, readers)
        with self.assertRaises(ValueError):
            tick({}, START, {"mail": START}, woke_at=START + 1)
        with self.assertRaises(ValueError):
            tick({}, math.inf, {"mail": START})
        for bad in ({"stale_after": 0}, {"confirm_gap": -1}, {"wake_gap": 0}, {"clear_hold": math.nan}):
            with self.assertRaises(ValueError, msg=bad):
                Policy(**bad)


if __name__ == "__main__":
    unittest.main()
