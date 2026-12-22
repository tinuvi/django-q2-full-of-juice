"""How long to wait for the lock of someone else."""

from contextlib import contextmanager

from django.db import OperationalError, connections


class LockedByAnother(Exception):
    """Whoever has the lock did not release it in time."""


def lock_within(seconds, rows):
    """
    Lock the first of these rows and return it, or `None` when there is none any more.
    After a `LockedByAnother` the transaction, or its savepoint, has to be rolled back.

    Better than to try again and again: who waits is in the queue of the lock, and gets
    it even when there is always someone else who wants it.
    """
    try:
        # Not lock_timeout, which starts again for each one that was ahead in the queue
        # and has changed the row: with enough of them the wait would have no end.
        with statement_timeout(seconds, using=rows.db):
            return rows.select_for_update().first()
    except OperationalError as error:
        # the second one when the project has a shorter lock_timeout
        if type(error.__cause__).__name__ in ("QueryCanceled", "LockNotAvailable"):
            raise LockedByAnother from error
        raise


@contextmanager
def statement_timeout(seconds, using):
    """Within a transaction, the longest that each statement can take."""
    connection = connections[using]
    if connection.vendor != "postgresql":
        yield
        return
    with connection.cursor() as cursor:
        cursor.execute("SELECT current_setting('statement_timeout')")
        (before,) = cursor.fetchone()
        # zero would be no limit at all
        _set(cursor, f"{max(1, round(seconds * 1000))}ms")
    yield
    # after an error there is nothing to restore, the transaction does it
    with connection.cursor() as cursor:
        _set(cursor, before)


def _set(cursor, value):
    cursor.execute("SELECT set_config('statement_timeout', %s, true)", [value])
