import unittest
from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import patch

from job_watcher.infrastructure.runtime import supervise, wait_after_failure


def _wait_then_report(stop, queue):
    queue.put(stop.wait(30))


class RuntimeTests(unittest.TestCase):
    def test_stop_signal_timed_wait_follows_monotonic_clock_not_wall_deadline(self):
        from job_watcher.infrastructure.runtime import StopSignal

        class Event:
            def is_set(self):
                return False

            def wait(self, timeout=None):
                raise AssertionError("a timed wait must not use a wall-clock deadline")

        clock = [1000.0]
        with (
            patch("job_watcher.infrastructure.runtime.monotonic", lambda: clock[0]),
            patch(
                "job_watcher.infrastructure.runtime.sleep",
                lambda seconds: clock.__setitem__(0, clock[0] + seconds),
            ),
        ):
            self.assertFalse(StopSignal(Event()).wait(5))
        self.assertEqual(clock[0], 1005.0)

    def test_stop_signal_crosses_spawned_processes(self):
        import multiprocessing
        from job_watcher.infrastructure.runtime import StopSignal

        context = multiprocessing.get_context("spawn")
        stop, queue = StopSignal(context.Event()), context.Queue()
        process = context.Process(target=_wait_then_report, args=(stop, queue))
        process.start()
        stop.set()
        self.assertTrue(queue.get(timeout=20))
        process.join(10)
        self.assertEqual(process.exitcode, 0)
        queue.close()
        queue.join_thread()

    def test_hirify_cooldown_reports_waiting_without_claiming_jobs(self):
        from job_watcher.infrastructure.runtime import _work

        class Handler:
            def handle(self):
                pass

            def record_failure(self):
                pass

        for delay in (30, 300):
            with self.subTest(delay=delay):
                stop = SimpleNamespace(is_set=lambda: False)
                stop.wait = lambda seconds: setattr(stop, "is_set", lambda: True)
                with (
                    patch(
                        "job_watcher.infrastructure.runtime.make_handler",
                        return_value=Handler().handle,
                    ),
                    patch(
                        "job_watcher.web_reader.hirify_processor.ready_delay", return_value=delay
                    ),
                    patch("job_watcher.infrastructure.runtime.ActivityReporter") as reporter,
                    patch("job_watcher.infrastructure.runtime.run_job_once") as claim,
                ):
                    _work(SimpleNamespace(service="web_reader"), stop)
                reporter.return_value.waiting.assert_called_once_with()
                claim.assert_not_called()

    def test_matcher_startup_retries_transient_connection_failure(self):
        from job_watcher.infrastructure.runtime import register_on_startup

        attempts, waits = [], []

        @contextmanager
        def transaction(settings):
            attempts.append(True)
            if len(attempts) == 1:
                raise RuntimeError("database connection failed")
            yield object()

        class Stop:
            def is_set(self):
                return False

            def wait(self, seconds):
                waits.append(seconds)
                return False

        settings = SimpleNamespace(
            service="matcher", database=None, config=SimpleNamespace(profiles=[])
        )
        with (
            patch("job_watcher.infrastructure.runtime.transaction", transaction),
            patch("job_watcher.matcher.repository.register_profiles", lambda *args: None),
            patch("job_watcher.infrastructure.runtime._report"),
        ):
            self.assertTrue(register_on_startup(settings, Stop()))
        self.assertEqual(len(attempts), 2)
        self.assertEqual(waits, [2])

    def test_matcher_profile_conflict_is_not_retried(self):
        from job_watcher.infrastructure.runtime import register_on_startup

        @contextmanager
        def transaction(settings):
            yield object()

        settings = SimpleNamespace(
            service="matcher", database=None, config=SimpleNamespace(profiles=[])
        )
        stop = SimpleNamespace(is_set=lambda: False)
        with (
            patch("job_watcher.infrastructure.runtime.transaction", transaction),
            patch(
                "job_watcher.matcher.repository.register_profiles",
                side_effect=ValueError("conflict"),
            ),
            self.assertRaises(ValueError),
        ):
            register_on_startup(settings, stop)

    def test_reconnect_wait_is_bounded_and_interruptible(self):
        waits = []

        class Stop:
            def wait(self, seconds):
                waits.append(seconds)
                return True

        self.assertTrue(wait_after_failure(Stop(), 100))
        self.assertEqual(waits, [30])

    def test_child_failure_stops_and_joins_other_processes(self):
        class Process:
            def __init__(self, exitcode):
                self.exitcode = exitcode
                self.joined = False
                self.terminated = False

            def is_alive(self):
                return self.exitcode is None

            def terminate(self):
                self.terminated = True
                self.exitcode = -15

            def join(self, timeout=None):
                self.joined = True

        class Stop:
            stopped = False

            def set(self):
                self.stopped = True

            def is_set(self):
                return self.stopped

            def wait(self, timeout):
                return self.stopped

        dead, live, stop = Process(1), Process(None), Stop()
        with self.assertRaises(RuntimeError):
            supervise([dead, live], stop, grace_seconds=0)
        self.assertTrue(stop.stopped)
        self.assertTrue(dead.joined)
        self.assertTrue(live.joined)
        self.assertTrue(live.terminated)

    def test_original_jobs_continue_while_hirify_is_in_cooldown(self):
        from job_watcher.infrastructure.runtime import _work

        class Handler:
            def handle(self):
                pass

            def record_failure(self):
                pass

        stop = SimpleNamespace(is_set=lambda: False)
        stop.wait = lambda seconds: setattr(stop, "is_set", lambda: True)
        settings = SimpleNamespace(
            service="web_reader",
            config=SimpleNamespace(content=SimpleNamespace(enabled=True), poll_interval_seconds=1),
        )
        with (
            patch("job_watcher.infrastructure.runtime.make_handler", return_value=Handler().handle),
            patch("job_watcher.web_reader.hirify_processor.ready_delay", return_value=300) as gate,
            patch("job_watcher.infrastructure.runtime.run_job_once", return_value=False) as run,
        ):
            _work(settings, stop)
        self.assertEqual(run.call_count, 1)
        gate.assert_not_called()
