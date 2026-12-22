"""The arguments of a schedule, stored as the text of Python literals."""

import ast

from django_q.exceptions import ScheduleArgumentsError

# what ast.literal_eval says it can raise, and what it does for a complex number too large
UNREADABLE = (
    ValueError,
    TypeError,
    SyntaxError,
    MemoryError,
    RecursionError,
    OverflowError,
)
# Not just any false value: the one of a schedule that was not read from the database
# is not a text yet.
NOTHING = (None, "")


def read_arguments(schedule):
    """See `django_q.tasks.schedule_arguments`."""
    return _read_args(schedule.args), _read_kwargs(schedule.kwargs)


def _read_args(text):
    if text in NOTHING:
        return ()
    readable, args = _literal(str(text))
    if not readable:
        raise ScheduleArgumentsError("args can not be read: not Python literals")
    # a single value is not a tuple
    return args if type(args) is tuple else (args,)


def _read_kwargs(text):
    if text in NOTHING:
        return {}
    text = str(text)
    # the syntax of a dict, else the one of a call
    readable, kwargs = _literal(text)
    if not readable:
        readable, kwargs = _call_keywords(text)
    if not readable:
        raise ScheduleArgumentsError("kwargs can not be read: not Python literals")
    if not isinstance(kwargs, dict):
        raise ScheduleArgumentsError(
            f"kwargs can not be read: a {type_name(type(kwargs))}, not a dict"
        )
    if not all(isinstance(key, str) for key in kwargs):
        raise ScheduleArgumentsError("kwargs can not be read: a key is not a str")
    q_options = kwargs.get("q_options")
    if q_options and not isinstance(q_options, dict):
        raise ScheduleArgumentsError(
            f"kwargs['q_options'] can not be read: a {type_name(type(q_options))}, "
            "not a dict"
        )
    return kwargs


def _literal(node_or_text):
    """
    Whether it is a literal, and its value. Not an exception: the one of `ast` has the
    text, and would stay reachable from the one raised in its place.
    """
    try:
        return True, ast.literal_eval(node_or_text)
    except UNREADABLE:
        return False, None


def _call_keywords(text):
    """Read `a=1, b=2`."""
    try:
        # on a line of its own, no comment in the text can hide the last parenthesis
        call = ast.parse(f"f({text}\n)", mode="eval").body
    except UNREADABLE:
        return False, None
    # nothing but keywords: what is dropped here would be missed by the function
    if (
        not isinstance(call, ast.Call)
        or not isinstance(call.func, ast.Name)
        or call.args
        # a comment and nothing else
        or (text.strip() and not call.keywords)
    ):
        return False, None
    if len({keyword.arg for keyword in call.keywords}) < len(call.keywords):
        return False, None
    # `**` has no name and is refused with the keys that are not a str
    kwargs = {}
    for keyword in call.keywords:
        readable, kwargs[keyword.arg] = _literal(keyword.value)
        if not readable:
            return False, None
    return True, kwargs


def refuse_unreadable_arguments(args, kwargs):
    """
    Raise a ScheduleArgumentsError for what would not be the same once stored and read
    back, such as a UUID, a Decimal, a datetime or an enum.
    """
    for name, value in (("args", args), ("kwargs", kwargs)):
        if not _survives(value):
            position, culprit = _find_unreadable(name, value)
            raise ScheduleArgumentsError(
                f"{position} is a {type_name(type(culprit))} that can not be stored: once "
                "read back it would not be the same. Use Python literals: strings, "
                "bytes, numbers, tuples, lists, dicts, sets, booleans and None."
            )


def _survives(value):
    try:
        return bool(ast.literal_eval(repr(value)) == value)
    except Exception:
        # the repr and the comparison are code of the value, they can raise anything
        return False


def _find_unreadable(position, value):
    """The innermost value that does not survive, and where it is."""
    seen = set()
    while id(value) not in seen:
        seen.add(id(value))
        for inner_position, inner in _items(position, value):
            if id(inner) not in seen and not _survives(inner):
                position, value = inner_position, inner
                break
        else:
            break
    return position, value


def _items(position, value):
    if type(value) in (tuple, list):
        for index, item in enumerate(value):
            yield f"{position}[{index}]", item
    elif type(value) is dict:
        for index, (key, item) in enumerate(value.items()):
            # the names of the arguments and of the options. Any other key can be data.
            if position in ("kwargs", "kwargs['q_options']"):
                yield f"{position}[{key!r}]", item
            else:
                yield f"{position}{{key {index}}}", key
                yield f"{position}{{value {index}}}", item
    elif type(value) is set:
        for item in value:
            yield f"{position}{{item}}", item


def type_name(kind):
    if kind.__module__ == "builtins":
        return kind.__qualname__
    return f"{kind.__module__}.{kind.__qualname__}"
