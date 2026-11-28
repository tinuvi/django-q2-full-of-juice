import os
import signal
from multiprocessing.util import Finalize
from time import sleep

from django.core.cache import cache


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


def return_falsy_value():
    return []


def result(obj):
    print(f"RESULT HOOK {obj.name} : {obj.result()}")


def raise_exception():
    raise TaskError("this is an exception!")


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
