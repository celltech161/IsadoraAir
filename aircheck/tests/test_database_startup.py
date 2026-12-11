import io
import time
from threading import Event
from types import SimpleNamespace
from unittest import mock

import psycopg2
from django.core.exceptions import ValidationError
from django.core.management.base import CommandError
from django.db import OperationalError, ProgrammingError
from django.test import SimpleTestCase

from aircheck.management.commands import run_manual_aircheck as command
from aircheck.manual import database_startup as startup


REFUSED = 'connection to server at "private-station" failed: Connection refused'


def connection_error(reason):
    error = OperationalError("private connection settings")
    error.__cause__ = psycopg2.OperationalError(reason)
    return error


class ReadinessTests(SimpleTestCase):
    def setUp(self):
        self.elapsed = 0
        self.candidate = mock.MagicMock()
        self.warn = mock.Mock()
        self.enterContext(mock.patch.object(
            startup, "time", SimpleNamespace(monotonic=lambda: self.elapsed, sleep=self.advance),
        ))

    def advance(self, seconds):
        self.elapsed += seconds

    def test_transient_startup_retries_and_reuses_the_successful_probe(self):
        outcomes = iter([connection_error(REFUSED), connection_error(
            'connection to server at "private-station" failed: FATAL:  the database system is starting up',
        ), None])
        attempts = []

        def check(candidate, remaining):
            attempts.append((candidate, self.elapsed, remaining))
            error = next(outcomes)
            if error:
                raise error

        with mock.patch.object(startup, "_check_connection", side_effect=check):
            self.assertTrue(startup._probe(self.candidate, 60, self.warn))
        self.assertEqual(attempts, [(self.candidate, 0, 60), (self.candidate, 2, 58), (self.candidate, 4, 56)])
        self.assertEqual(self.candidate.close.call_count, 2)
        self.warn.assert_called_once()
        self.assertNotIn("private", self.warn.call_args.args[0])

    def test_entire_window_has_thirty_attempts_and_one_warning(self):
        with mock.patch.object(startup, "_check_connection", side_effect=connection_error(REFUSED)) as check:
            with self.assertRaisesMessage(startup.StartupDatabaseError, startup.DEADLINE_MESSAGE):
                startup._probe(self.candidate, 60, self.warn)
        self.assertEqual(self.elapsed, 60)
        self.assertEqual([call.args[1] for call in check.call_args_list], list(range(60, 0, -2)))
        self.assertEqual(self.candidate.close.call_count, 30)
        self.warn.assert_called_once()

    def test_probe_completing_after_deadline_is_rejected(self):
        with mock.patch.object(startup, "_check_connection", side_effect=lambda *_: self.advance(5)):
            with self.assertRaisesMessage(startup.StartupDatabaseError, startup.DEADLINE_MESSAGE):
                startup._probe(self.candidate, 3, self.warn)
        self.warn.assert_not_called()

    def test_permanent_failures_surface_immediately_with_no_details(self):
        for detailed_error in (
            connection_error('FATAL: password authentication failed for user "private-station"'),
            connection_error('could not translate host name "private-station" to address'),
            connection_error('FATAL: database "private-station" does not exist'),
            connection_error('FATAL: permission denied for database "private-station"'),
            OperationalError("private failure without a driver cause"), ValueError("private option"),
        ):
            with self.subTest(kind=type(detailed_error).__name__):
                self.candidate.reset_mock()
                with mock.patch.object(startup, "_check_connection", side_effect=detailed_error) as check:
                    with self.assertRaisesMessage(startup.StartupDatabaseError, "permanent") as raised:
                        startup._probe(self.candidate, 60, self.warn)
                check.assert_called_once()
                self.candidate.close.assert_called_once()
                self.assertNotIn("private", str(raised.exception))
        self.assertEqual(self.elapsed, 0)
        self.warn.assert_not_called()

    def test_driver_sqlstate_limits_the_retryable_errors(self):
        class DriverError(psycopg2.OperationalError):
            @property
            def pgcode(self):
                return self.args[0]

        for sqlstate, expected in (("57P03", True), ("08006", True), ("28P01", False),
                                   ("3D000", False), ("42501", False), ("08004", False)):
            with self.subTest(sqlstate=sqlstate):
                error = OperationalError("database operation failed")
                error.__cause__ = DriverError(sqlstate)
                self.assertEqual(startup._transient(error), expected)

    def test_permanent_errors_win_in_both_address_orderings(self):
        refused = REFUSED + "\n\tIs the server running on that host and accepting TCP/IP connections?"
        for permanent in (
            'connection to server at "private-host" failed: FATAL:  password authentication failed for user "private-user"',
            'connection to server at "private-host" failed: FATAL:  database "private-db" does not exist',
            'connection to server at "private-host" failed: FATAL:  permission denied for database "private-db"',
            'could not translate host name "private-host" to address: Name or service not known',
        ):
            for lines in ((refused, permanent), (permanent, refused)):
                with self.subTest(lines=lines):
                    error = connection_error("\n".join(lines))
                    self.assertFalse(startup._transient(error))
                    self.candidate.reset_mock()
                    with mock.patch.object(startup, "_check_connection", side_effect=error) as check:
                        with self.assertRaisesMessage(startup.StartupDatabaseError, startup.PERMANENT_MESSAGE):
                            startup._probe(self.candidate, 60, self.warn)
                    check.assert_called_once()
                    self.candidate.close.assert_called_once()
        self.assertEqual(self.elapsed, 0)
        self.warn.assert_not_called()

    def test_multiple_transient_addresses_and_known_driver_continuations_retry(self):
        error = connection_error(
            REFUSED + "\n\tIs the server running on that host and accepting TCP/IP connections?\n"
            'connection to server at "other-host" failed: FATAL:  the database system is starting up\n'
            "DETAIL:  Consistent recovery state has not been yet reached.\n"
            'connection to server at "third-host" failed: server closed the connection unexpectedly\n'
            "\tThis probably means the server terminated abnormally\n"
            "\tbefore or while processing the request.\n"
        )
        self.assertTrue(startup._transient(error))

    def test_unknown_missing_file_and_missing_socket_fail_closed_even_with_a_refusal(self):
        for reason in (
            'connection to server at "unknown" failed: an unrecognized driver response',
            'root certificate file "private-cert" does not exist',
            'connection to server on socket "/fixture/.s.PGSQL.5432" failed: No such file or directory\n'
            "\tIs the server running locally and accepting connections on that socket?",
            'connection to server at "private-host" failed: FATAL:  extension says: connection refused',
        ):
            with self.subTest(reason=reason):
                self.assertFalse(startup._transient(connection_error(reason)))
                self.assertFalse(startup._transient(connection_error(f"{REFUSED}\n{reason}")))

    def test_lightweight_query_and_per_attempt_driver_cap(self):
        for remaining, configured, expected in ((60, None, 5), (3.9, 20, 3), (0.5, 20, 2), (60, 3, 3)):
            with self.subTest(remaining=remaining, configured=configured):
                settings = {"OPTIONS": {} if configured is None else {"connect_timeout": configured}}
                self.candidate.settings_dict = settings

                def cursor():
                    self.assertEqual(self.candidate.settings_dict["OPTIONS"]["connect_timeout"], expected)
                    return cursor_context

                cursor_context = mock.MagicMock()
                self.candidate.cursor.side_effect = cursor
                startup._check_connection(self.candidate, remaining)
                cursor_context.__enter__.return_value.execute.assert_called_once_with("SELECT 1")
                self.assertIs(self.candidate.settings_dict, settings)


class StartupDeadlineTests(SimpleTestCase):
    def test_blocked_driver_cannot_hold_the_command_or_replace_its_connection(self):
        entered, release, closed = Event(), Event(), Event()
        candidate = mock.Mock(connection=object())
        original = mock.Mock(connection=None)
        original.copy.return_value = candidate
        aliases = {"default": original}
        candidate.close.side_effect = closed.set

        def blocked(*_):
            entered.set()
            release.wait(2)

        started = time.monotonic()
        with (
            mock.patch.object(startup, "READINESS_SECONDS", 0.1),
            mock.patch.object(startup, "connections", aliases),
            mock.patch.object(startup, "_check_connection", side_effect=blocked),
        ):
            try:
                with self.assertRaisesMessage(startup.StartupDatabaseError, startup.DEADLINE_MESSAGE):
                    startup.wait_for_database(warn=mock.Mock(), info=mock.Mock())
                self.assertTrue(entered.is_set())
                self.assertLess(time.monotonic() - started, 1)
                self.assertIs(aliases["default"], original)
                candidate.close.assert_not_called()
            finally:
                release.set()
                self.assertTrue(closed.wait(1))


class RecorderCommandStartupTests(SimpleTestCase):
    def setUp(self):
        self.command = command.Command(stdout=io.StringIO(), stderr=io.StringIO())
        self.flow = mock.Mock()
        self.ready = self.enterContext(mock.patch.object(command, "wait_for_database", self.flow.ready))
        self.requested = self.enterContext(mock.patch.object(command, "requested_configuration", self.flow.requested))
        self.requested.return_value.enabled = True
        self.enterContext(mock.patch.object(command, "native_rate", return_value=48000))
        self.enterContext(mock.patch.object(command, "LiveConfiguration", self.flow.live))
        self.flow.live.return_value.bound = ("fixture-stage", "fixture-mount", "fixture-dest", "fixture-mount")
        self.enterContext(mock.patch.object(command.source, "resolve", self.flow.source))
        self.stage = self.enterContext(mock.patch.object(command.storage, "Staging"))
        self.enterContext(mock.patch.object(command.storage, "PublicationStore"))
        self.enterContext(mock.patch.object(command, "Authority"))
        self.recorder = self.enterContext(mock.patch.object(command, "Recorder"))
        self.enterContext(mock.patch.object(command, "recording_settings"))
        self.enterContext(mock.patch.object(command, "boot_identity"))
        self.worker = self.enterContext(mock.patch.object(command.maintenance, "Worker"))
        self.run = self.enterContext(mock.patch.object(command.runtime, "run"))

    def test_normal_startup_and_disabled_behavior(self):
        self.requested.return_value.enabled = False
        self.command.handle(runtime_dir="fixture-runtime")
        self.assertIn("disabled", self.command.stdout._out.getvalue())
        self.flow.source.assert_not_called()
        self.stage.assert_not_called()
        self.flow.reset_mock()
        self.requested.return_value.enabled = True
        self.command.handle(runtime_dir="fixture-runtime")
        self.assertEqual([call[0] for call in self.flow.mock_calls if call[0] in ("ready", "requested", "source")],
                         ["ready", "requested", "source"])
        self.worker.return_value.initialize.assert_called_once_with()
        self.run.assert_called_once()
        self.assertEqual(self.run.call_args.args[:3], (
            self.recorder.return_value, self.flow.source.return_value, "fixture-runtime",
        ))

    def test_schema_failure_after_connectivity_does_not_retry_or_expose_details(self):
        self.requested.side_effect = ProgrammingError("private schema error")
        with self.assertRaisesMessage(CommandError, "could not read recorder configuration"):
            self.command.handle(runtime_dir="fixture-runtime")
        self.ready.assert_called_once()
        self.requested.assert_called_once()
        self.flow.source.assert_not_called()

    def test_storage_codec_and_source_failures_remain_outside_the_readiness_retry(self):
        for target, error in (
            (self.stage, OSError("fixture storage failure")),
            (self.recorder, ValidationError("fixture codec failure")),
            (self.flow.source, command.source.SourceTopologyError("fixture capture-source failure")),
        ):
            with self.subTest(error=error):
                target.side_effect = error
                self.flow.reset_mock()
                with self.assertRaisesMessage(CommandError, str(error)):
                    self.command.handle(runtime_dir="fixture-runtime")
                self.ready.assert_called_once()
                self.requested.assert_called_once()
                self.run.assert_not_called()
                target.side_effect = None
