import gc
import multiprocessing
import os
import signal
import threading
from multiprocessing.util import Finalize
from time import sleep

from django.core.cache import cache
from django.db.models import QuerySet


class TaskError(Exception):
    pass


def countdown(n):
    while n > 0:
        n -= 1


def multiply(x, y):
    return x * y


def count_letters(tup):
    total = 0
    for word in tup:
        total += len(word)
    return total


def count_letters2(obj):
    return count_letters(obj.get_words())


def word_multiply(x, word=""):
    return len(word) * x


def count_forever():
    while True:
        sleep(0.5)


def get_task_name(task):
    return task.name


def get_user_id(user):
    return user.id


def hello():
    return "hello"


def schedules(*fields):
    """A queryset of the schedules, or of the values of these fields."""
    from django_q.models import Schedule

    found = Schedule.objects.order_by("-repeats")
    return found.values_list(*fields, flat=len(fields) == 1) if fields else found


def a_queryset_that_fails():
    return schedules().extra(where=["no_such_column = 1"])


class SlowQuerySet(QuerySet):
    def _fetch_all(self):
        sleep(5)
        super()._fetch_all()


def a_slow_queryset():
    from django_q.models import Schedule

    return SlowQuerySet(Schedule)


def fails_the_first_time_and_then_returns_a_queryset():
    from django_q.models import Task

    if not Task.objects.exists():
        raise TaskError("not yet")
    return schedules("repeats")


def return_falsy_value():
    return []


def result(obj):
    print(f"RESULT HOOK {obj.name} : {obj.result()}")


def raise_exception():
    raise TaskError("this is an exception!")


def enqueue_another(func, *args, **options):
    """Queues a task from inside a task and returns the id of the new one."""
    from django_q.tasks import async_task

    return async_task(func, *args, **options)


def enqueue_what_can_not_be_signed():
    """Fails while it queues a task from inside a task: a lock can not be pickled."""
    from django_q.tasks import async_task

    async_task("math.copysign", threading.Lock())


def set_cache_marker(key):
    """Leaves a mark another process can read, to tell that the task ran."""
    cache.set(key, True, 300)


def exit_nonzero_at_shutdown(code):
    """Makes the worker that runs it end with `code` once it shuts down cleanly."""
    # runs after the queue finalizers, so the result is already handed over
    Finalize(None, os._exit, args=(code,), exitpriority=-100)


def sleep_ignoring_alarm(seconds):
    """Sleeps past its own timeout, so only the sentinel can stop the worker."""
    signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGALRM})
    sleep(seconds)


def report_pid_and_sleep(key, seconds, payload=None):
    """
    Tells which worker picked the task up, then keeps that worker busy. The
    payload only makes the task, and so its result, as large as needed.
    """
    cache.set(key, os.getpid(), 300)
    sleep(seconds)


def report_process():
    """How the process that runs it was started, and how much of its heap is frozen."""
    return type(multiprocessing.current_process()).__name__, gc.get_freeze_count()
