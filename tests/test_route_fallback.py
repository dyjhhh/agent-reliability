import io
import itertools
import subprocess
import unittest

from route_fallback import Route, classify, run, ssh_argv

OVERLAY = Route("overlay", "agent-host.overlay.example", connect_timeout=8)
LOCAL = Route("local", "agent-host.local", connect_timeout=4)
ROUTES = (OVERLAY, LOCAL)
PUSH = ["/usr/bin/python3", "receive.py", "--append"]

# What SSH prints in each failure shape. Hosts are invented.
TIMED_OUT = "ssh: connect to host agent-host.overlay.example port 22: Operation timed out\n"
REFUSED_LOCAL = "ssh: connect to host agent-host.local port 22: Connection refused\n"
UNRESOLVED = "ssh: Could not resolve hostname agent-host.overlay.example: nodename nor servname provided, or not known\n"
BANNER = "Connection timed out during banner exchange\nConnection to UNKNOWN port 65535 timed out\n"
KEX = "kex_exchange_identification: read: Connection reset by peer\nConnection reset by peer-addr port 22\n"
DROPPED = "Connection to agent-host.overlay.example closed by remote host.\n"
HOST_KEY = "Host key verification failed.\n"
NESTED = "ssh: connect to host backup-store.example port 22: Connection refused\n"


class Runner:
    """Scripted runner. Each outcome is (returncode, stderr), an exception to raise, or a callable."""

    def __init__(self, *outcomes):
        self.outcomes, self.calls = list(outcomes), []

    def __call__(self, argv, **kwargs):
        self.calls.append((argv, kwargs))
        outcome = self.outcomes[len(self.calls) - 1]
        if isinstance(outcome, BaseException):
            raise outcome
        code, err = outcome
        if kwargs.get("check") and code:
            raise subprocess.CalledProcessError(code, argv, "", err)
        return subprocess.CompletedProcess(argv, code, "out", err)

    def hosts(self):
        return [argv[argv.index("-o", 5) + 1] for argv, _ in self.calls]


class ClassifyTests(unittest.TestCase):
    def test_pre_session_errors_for_this_host_never_connected(self):
        for route, err in ((OVERLAY, TIMED_OUT), (OVERLAY, UNRESOLVED), (OVERLAY, BANNER), (OVERLAY, KEX),
                           (LOCAL, REFUSED_LOCAL), (OVERLAY, TIMED_OUT.encode())):
            with self.subTest(err=err):
                self.assertEqual(classify(route, 255, err), "never-connected")

    def test_anything_that_may_have_run_is_uncertain(self):
        cases = (
            (255, DROPPED),                 # the session existed, then dropped
            (255, None),                    # stderr was not captured
            (255, ""),                      # nothing to go on
            (255, HOST_KEY),                # pre-session, but a changed key is a stop
            (255, NESTED),                  # the remote command's own ssh failed, naming another host
            (255, TIMED_OUT + "partial write\n"),  # a pre-session line plus remote output
            (255, "Connection closed by peer-addr port 22\n"),  # only a secondary line: follows a refused login too
            (None, TIMED_OUT), (True, TIMED_OUT),
        )
        for code, err in cases:
            with self.subTest(code=code, err=err):
                self.assertEqual(classify(OVERLAY, code, err), "uncertain")

    def test_a_mixed_case_host_matches_the_lower_case_name_ssh_prints(self):
        route = Route("local", "Agent-Host.local")
        self.assertEqual(classify(route, 255, REFUSED_LOCAL), "never-connected")
        self.assertEqual(classify(route, 255, NESTED), "uncertain")

    def test_a_connect_error_for_the_other_route_does_not_count(self):
        self.assertEqual(classify(OVERLAY, 255, REFUSED_LOCAL), "uncertain")

    def test_other_statuses_are_the_remote_commands_own(self):
        self.assertEqual(classify(OVERLAY, 0, TIMED_OUT), "ok")
        for code in (1, 2, 127, 254):
            self.assertEqual(classify(OVERLAY, code, TIMED_OUT), "remote-failed")


class RunTests(unittest.TestCase):
    def test_first_route_ok_makes_one_call(self):
        runner = Runner((0, ""))
        result, receipt = run(runner, "agent-host", PUSH, ROUTES, input="{}", text=True)
        self.assertEqual((result.stdout, len(runner.calls), receipt["route"]), ("out", 1, "overlay"))
        self.assertFalse(receipt["primary_down"])

    def test_connect_failure_moves_to_the_next_route_with_the_same_command_and_input(self):
        runner = Runner((255, TIMED_OUT), (0, ""))
        _, receipt = run(runner, "agent-host", PUSH, ROUTES, input='{"seq": 7}', capture_output=True, timeout=30)
        self.assertEqual(runner.hosts(), ["HostName=agent-host.overlay.example", "HostName=agent-host.local"])
        (first, first_kw), (second, second_kw) = runner.calls
        self.assertEqual(first[-4:], ["agent-host", *PUSH])
        self.assertEqual(second[-4:], ["agent-host", *PUSH])
        self.assertIn("ConnectTimeout=4", second)
        self.assertEqual(first_kw, second_kw)
        self.assertEqual(receipt, {"route": "local", "outcome": "ok", "stopped": "done", "primary_down": True,
                                   "attempts": [{"route": "overlay", "outcome": "never-connected"},
                                                {"route": "local", "outcome": "ok"}]})

    def test_remote_failure_or_a_dropped_session_is_never_replayed(self):
        for outcome, stopped in (((1, "Traceback: synthetic"), "done"), ((255, DROPPED), "may-have-run"),
                                 ((255, None), "may-have-run"), ((255, HOST_KEY), "may-have-run"),
                                 ((255, NESTED), "may-have-run")):
            with self.subTest(outcome=outcome):
                runner = Runner(outcome, (0, ""))
                result, receipt = run(runner, "agent-host", PUSH, ROUTES)
                self.assertEqual((len(runner.calls), result.returncode), (1, outcome[0]))
                self.assertEqual((receipt["route"], receipt["stopped"]), ("overlay", stopped))

    def test_a_subprocess_timeout_is_raised_with_its_receipt_and_not_retried(self):
        runner = Runner(subprocess.TimeoutExpired("ssh", 30), (0, ""))
        with self.assertRaises(subprocess.TimeoutExpired) as caught:
            run(runner, "agent-host", PUSH, ROUTES, timeout=30)
        self.assertEqual(len(runner.calls), 1)
        self.assertEqual((caught.exception.receipt["outcome"], caught.exception.receipt["stopped"]),
                         ("uncertain", "may-have-run"))

    def test_check_true_falls_back_and_raises_the_last_error_when_both_fail(self):
        runner = Runner((255, TIMED_OUT), (0, ""))
        _, receipt = run(runner, "agent-host", PUSH, ROUTES, check=True, capture_output=True)
        self.assertEqual((len(runner.calls), receipt["route"]), (2, "local"))
        runner = Runner((255, TIMED_OUT), (255, REFUSED_LOCAL))
        with self.assertRaises(subprocess.CalledProcessError) as caught:
            run(runner, "agent-host", PUSH, ROUTES, check=True, capture_output=True)
        self.assertEqual(caught.exception.stderr, REFUSED_LOCAL)
        self.assertEqual((caught.exception.receipt["route"], caught.exception.receipt["stopped"]),
                         ("local", "no-routes-left"))

    def test_both_routes_down_returns_the_last_result(self):
        runner = Runner((255, UNRESOLVED), (255, REFUSED_LOCAL))
        result, receipt = run(runner, "agent-host", PUSH, ROUTES)
        self.assertEqual((result.returncode, len(runner.calls)), (255, 2))
        self.assertEqual((receipt["route"], receipt["outcome"], receipt["stopped"]),
                         ("local", "never-connected", "no-routes-left"))

    def test_a_stdin_stream_is_not_replayed(self):
        for stdin in (io.StringIO("data"), 0):
            with self.subTest(stdin=stdin):
                runner = Runner((255, TIMED_OUT), (0, ""))
                _, receipt = run(runner, "agent-host", PUSH, ROUTES, stdin=stdin)
                self.assertEqual((len(runner.calls), receipt["stopped"]), (1, "stdin-not-replayable"))
        for stdin in (subprocess.DEVNULL, subprocess.PIPE):
            runner = Runner((255, TIMED_OUT), (0, ""))
            self.assertEqual(run(runner, "agent-host", PUSH, ROUTES, stdin=stdin)[1]["route"], "local")

    def test_the_command_runs_at_most_once_in_every_failure_shape(self):
        """A scripted far side counts executions. Only a session that exists runs the command."""
        shapes = {
            "ok": (True, 0, ""), "remote-failed": (True, 3, "Traceback: synthetic"),
            "dropped": (True, 255, DROPPED), "nested": (True, 255, NESTED),
            "uncaptured": (True, 255, None), "timed-out": (False, 255, TIMED_OUT),
            "refused": (False, 255, "ssh: connect to host {host} port 22: Connection refused\n"),
            "unresolved": (False, 255, "ssh: Could not resolve hostname {host}: no address\n"),
            "banner": (False, 255, BANNER), "host-key": (False, 255, HOST_KEY),
        }
        for first, second in itertools.product(shapes, repeat=2):
            seen, executed = [], []

            def runner(argv, **kwargs):
                host = argv[argv.index("-o", 5) + 1].split("=", 1)[1]
                ran, code, err = shapes[second if seen else first]
                seen.append(host)
                if ran:
                    executed.append(host)
                err = err.format(host=host) if isinstance(err, str) else err
                return subprocess.CompletedProcess(argv, code, "", err)

            with self.subTest(first=first, second=second):
                _, receipt = run(runner, "agent-host", PUSH, ROUTES)
                self.assertLessEqual(len(executed), 1)
                self.assertEqual(len(seen) == 2, first in ("timed-out", "refused", "unresolved", "banner"))
                self.assertEqual(receipt["route"], {OVERLAY.host: "overlay", LOCAL.host: "local"}[seen[-1]])

    def test_arguments_are_kept_and_only_the_host_name_is_overridden(self):
        argv = ssh_argv(OVERLAY, "agent-host", ["/bin/cat", "dir with space/file"], ssh="/usr/bin/ssh")
        self.assertEqual(argv, ["/usr/bin/ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=8",
                                "-o", "HostName=agent-host.overlay.example", "agent-host", "/bin/cat", "dir with space/file"])
        self.assertFalse(any("StrictHostKeyChecking" in a or "UserKnownHostsFile" in a for a in argv))

    def test_invalid_inputs_are_rejected(self):
        for kwargs in ({"name": "has space", "host": "h"}, {"name": "a", "host": "-oProxyCommand=x"},
                       {"name": "a", "host": "h", "connect_timeout": 0}, {"name": "a", "host": "h", "connect_timeout": True},
                       {"name": "a", "host": "h", "connect_timeout": "8"}):
            with self.subTest(kwargs=kwargs), self.assertRaises(ValueError):
                Route(**kwargs)
        for args, kwargs in (((), {}), ((OVERLAY, OVERLAY), {}), (ROUTES, {"timeout": 8}), (ROUTES, {"timeout": 5})):
            with self.subTest(args=args, kwargs=kwargs), self.assertRaises(ValueError):
                run(Runner((0, "")), "agent-host", PUSH, args, **kwargs)
        for alias, remote in (("-oProxyCommand=x", PUSH), ("agent-host", []), ("agent-host", "true"), ("agent-host", [1])):
            with self.subTest(alias=alias, remote=remote), self.assertRaises(ValueError):
                ssh_argv(OVERLAY, alias, remote)


if __name__ == "__main__":
    unittest.main()
