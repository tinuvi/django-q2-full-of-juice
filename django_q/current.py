"""What the function of a task can know of the run it is in."""

import os
from contextlib import contextmanager
from contextvars import ContextVar

from django_q.options import Origin

_current: ContextVar = ContextVar("django_q_current_run", default=None)


class Run:
    def __init__(self, task):
        self.origin = Origin.of(task)
        self.end_schedule = False
        self._pid = os.getpid()
        # who came first, a request or the end of the function. setdefault is atomic.
        self._first = {}

    def ask_to_end_schedule(self):
        """Whether there is a schedule to end, and still time to ask for it."""
        # a process that the task forks has a copy of this, and nobody looks at it there
        if self.origin is None or self._pid != os.getpid():
            return False
        return self._first.setdefault("is", "request") == "request"

    def finish(self):
        """The function is over: what it left behind, as a thread, can not ask."""
        self.end_schedule = self._first.setdefault("is", "end") == "request"


@contextmanager
def running(task):
    """While the function of this task runs."""
    run = Run(task)
    token = _current.set(run)
    try:
        yield run
    finally:
        run.finish()
        # back to the task that is running this one inline, if any
        _current.reset(token)


def current_run():
    """The run this code is part of, or `None` out of a task."""
    return _current.get()
