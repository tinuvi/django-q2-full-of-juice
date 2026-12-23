"""The options of a task, and what to do with the ones that do not exist."""

from collections.abc import Mapping
from typing import NamedTuple, Optional

from django_q.conf import logger

# what goes from the options of a task into its package
OPTION_KEYS = (
    "hook",
    "group",
    "save",
    "sync",
    "cached",
    "ack_failure",
    "iter_count",
    "iter_cached",
    "chain",
    "broker",
    "cluster",
    "timeout",
)

# what `q_options` accepts
TASK_OPTIONS = frozenset((*OPTION_KEYS, "task_name"))
# a broker can not be stored, only named
SCHEDULE_OPTIONS = TASK_OPTIONS - {"broker"} | {"broker_name"}


class Origin(NamedTuple):
    """
    The schedule a task comes from. Only the scheduler makes one, as the `schedule` of
    the `q_options` it gives to `async_task`. It is not an option: `schedule` can be the
    name of an argument of the function, and nobody else can say where a task comes from.
    """

    id: int
    name: Optional[str]
    revision: Optional[int]

    @classmethod
    def of(cls, task):
        """The origin in the package of a task, `None` when no schedule made it."""
        try:
            return cls(**task["schedule"])
        except (KeyError, TypeError):
            # a receiver of the signals can have a key of its own with this name
            return None


def refuse_unknown_options(q_options, known=TASK_OPTIONS):
    """
    Raise a TypeError for a key of `q_options` that is not an option.

    Only `q_options` can be checked: next to it, a keyword that is not an option is
    an argument of the function.
    """
    unknown = _unknown(q_options, known)
    if unknown:
        raise TypeError(
            f"q_options got an unexpected key: {_names(unknown)}. "
            f"The options are: {', '.join(sorted(known))}."
        )


def drop_unknown_options(q_options, kind, label, known=TASK_OPTIONS):
    """
    Remove from `q_options` the keys that are not an option, with a warning.

    For what is already stored: refusing it would stop a schedule or a chain that
    has been running until now.
    """
    unknown = _unknown(q_options, known)
    if unknown:
        logger.warning(
            "Ignored an unexpected key in the q_options of %s [%s]: %s",
            kind,
            label,
            _names(unknown),
        )
        for key in unknown:
            del q_options[key]


def link_options(link):
    """The `q_options` of a link of a chain, as given to `async_chain`."""
    kwargs = link[2] if type(link) is tuple and len(link) > 2 else None
    return (kwargs or {}).get("q_options")


def named_cluster(kwargs):
    """The `cluster` in the keywords given to `async_task`. `q_options` wins there too."""
    q_options = kwargs.get("q_options")
    if isinstance(q_options, Mapping) and "cluster" in q_options:
        return q_options["cluster"]
    return kwargs.get("cluster")


def _unknown(q_options, known):
    if q_options and not isinstance(q_options, Mapping):
        # its content is not a list of keys, it can be anything
        raise TypeError(
            f"q_options has to be a dictionary, not {type(q_options).__name__}"
        )
    return [key for key in q_options or () if key not in known]


def _names(keys):
    return ", ".join(repr(key) for key in keys)
