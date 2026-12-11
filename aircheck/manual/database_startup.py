"""Bounded PostgreSQL readiness for the recorder's initial configuration."""

import time
from concurrent.futures import Future, InvalidStateError
from threading import Thread

import psycopg2
from django.core.exceptions import ImproperlyConfigured
from django.db import DEFAULT_DB_ALIAS, DatabaseError, OperationalError, connections

READINESS_SECONDS = 60
RETRY_SECONDS = 2
CONNECT_SECONDS = 5
DEADLINE_MESSAGE = "Manual Aircheck: PostgreSQL did not become ready before the startup deadline."
PERMANENT_MESSAGE = "Manual Aircheck: permanent PostgreSQL startup failure."


class StartupDatabaseError(RuntimeError):
    pass


def _transient(error):
    cause = error.__cause__
    if not isinstance(error, OperationalError) or not isinstance(cause, psycopg2.OperationalError):
        return False
    if cause.pgcode is not None:
        return cause.pgcode in {"08006", "57P01", "57P02", "57P03"}
    # Without SQLSTATE, every address must have a recognized transient
    # failure. A refusal on one address cannot hide an authentication,
    # configuration or unrecognized failure on another.
    transport = {
        "connection refused", "connection timed out", "operation timed out",
        "timeout expired", "connection reset by peer", "server closed the connection unexpectedly",
    }
    server_startup = {
        "the database system is starting up",
        "the database system is shutting down",
        "the database system is in recovery mode",
        "the database system is not yet accepting connections",
    }
    continuations = {
        "is the server running on that host and accepting tcp/ip connections?",
        "is the server running locally and accepting connections on that socket?",
        "this probably means the server terminated abnormally",
        "before or while processing the request.",
    }
    retryable = False
    for line in str(cause).splitlines():
        reason = line.strip().casefold()
        if not reason or (retryable and (reason in continuations or reason.startswith(("detail:", "hint:")))):
            continue
        if reason.startswith("connection to server "):
            reason = reason.partition(" failed:")[2].strip()
        if reason.startswith("fatal:"):
            if reason.removeprefix("fatal:").strip() not in server_startup:
                return False
        elif reason not in transport and reason not in server_startup:
            return False
        retryable = True
    return retryable


def _check_connection(candidate, remaining):
    settings = candidate.settings_dict
    options = dict(settings.get("OPTIONS", {}))
    # libpq uses a two-second minimum. The caller enforces the finer
    # outer deadline, including name resolution and connection setup.
    timeout = max(2, min(CONNECT_SECONDS, int(remaining)))
    configured = options.get("connect_timeout")
    if configured is not None and int(configured) > 0:
        timeout = min(timeout, int(configured))
    candidate.settings_dict = {**settings, "OPTIONS": {**options, "connect_timeout": timeout}}
    try:
        with candidate.cursor() as cursor:
            cursor.execute("SELECT 1")
    finally:
        candidate.settings_dict = settings


def _probe(candidate, deadline, warn):
    retried = False
    while (remaining := deadline - time.monotonic()) > 0:
        try:
            _check_connection(candidate, remaining)
        except (DatabaseError, ImproperlyConfigured, TypeError, ValueError) as exc:
            candidate.close()
            if not _transient(exc):
                raise StartupDatabaseError(PERMANENT_MESSAGE) from None
            if not retried:
                warn("Manual Aircheck: PostgreSQL temporarily unavailable; waiting for startup.")
            retried = True
            time.sleep(max(0, min(RETRY_SECONDS, deadline - time.monotonic())))
        else:
            if time.monotonic() < deadline:
                return retried
            break
    raise StartupDatabaseError(DEADLINE_MESSAGE)


def wait_for_database(*, warn, info):
    """Open a Django connection by the deadline and reuse it on success."""
    started = time.monotonic()
    deadline = started + READINESS_SECONDS
    try:
        original = connections[DEFAULT_DB_ALIAS]
        candidate = original.copy()
    except (DatabaseError, ImproperlyConfigured, TypeError, ValueError, AttributeError):
        raise StartupDatabaseError(PERMANENT_MESSAGE) from None
    result = Future()

    def open_connection():
        keep_connection = False
        candidate.inc_thread_sharing()
        try:
            try:
                retried = _probe(candidate, deadline, warn)
            except Exception as exc:
                result.set_exception(exc)
            else:
                result.set_result(retried)
                keep_connection = True
        except InvalidStateError:
            # The caller timed out. This private wrapper was never attached
            # to its connection handler and can now be closed here.
            pass
        finally:
            try:
                if not keep_connection and candidate.connection is not None:
                    candidate.close()
            finally:
                candidate.dec_thread_sharing()

    # Keep potentially blocking libpq work off the command thread. If the
    # kernel/driver blocks, CommandError can still end this startup without
    # Django's command cleanup trying to close the in-flight connection.
    Thread(target=open_connection, name="aircheck-db-startup", daemon=True).start()
    try:
        retried = result.result(timeout=max(0, deadline - time.monotonic()))
    except TimeoutError:
        if not result.cancel() and candidate.connection is not None:
            candidate.close()
        raise StartupDatabaseError(DEADLINE_MESSAGE) from None
    if original.connection is None:
        connections[DEFAULT_DB_ALIAS] = candidate
    else:
        # Preserve an existing caller connection and its transaction state.
        candidate.close()
    if retried:
        info(f"Manual Aircheck: PostgreSQL recovered after {time.monotonic() - started:.1f} seconds.")
