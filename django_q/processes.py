"""How the library starts its processes: the `start_method` and `gc_freeze` settings."""

import gc
import multiprocessing

from django.core.exceptions import ImproperlyConfigured

from django_q.conf import Conf


def get_context():
    """
    Where every process, queue, lock and shared value of the library comes from.
    They can not be mixed: what is made for one start method is refused by the
    processes of another. The default of the hosting process is left alone, as it
    may start processes of its own.
    """
    if Conf.START_METHOD is not None:
        try:
            return multiprocessing.get_context(Conf.START_METHOD)
        except (ValueError, TypeError):
            # Refused by check_settings, when a cluster starts. Without one these
            # objects do not leave the process, as in sync mode, and any will do.
            pass
    # it has the methods of a context, those of the default one
    return multiprocessing


def effective_start_method() -> str:
    """
    The start method in use. With `get_start_method()` alone, asking would also
    set it for the whole process, when nothing has chosen one yet.
    """
    return (
        Conf.START_METHOD
        or multiprocessing.get_start_method(allow_none=True)
        or multiprocessing.get_all_start_methods()[0]
    )


def check_settings():
    """
    Makes a cluster that can not work as configured fail when it starts. Not when the
    settings are loaded: every process of the project does that, also the ones that
    never start a cluster.
    """
    if Conf.START_METHOD is not None and get_context() is multiprocessing:
        available = ", ".join(multiprocessing.get_all_start_methods())
        raise ImproperlyConfigured(
            f"The start_method {Conf.START_METHOD!r} is not available here. "
            f"Use one of: {available}."
        )
    method = effective_start_method()
    if Conf.GC_FREEZE and method != "fork":
        raise ImproperlyConfigured(
            f"gc_freeze only works with the fork start method, and it is {method} "
            "here. Set start_method to 'fork', or leave gc_freeze off."
        )


def freeze_heap():
    """
    Called right before a fork when `gc_freeze` is enabled. A collection writes to
    every object it goes through, so the first one in a child would copy the memory
    it shares with its parent. Frozen objects are left out of it.
    """
    if Conf.GC_FREEZE:
        # what is garbage now would never be freed after the freeze
        gc.collect()
        gc.freeze()
