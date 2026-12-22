import enum
import uuid
from collections import OrderedDict, namedtuple
from datetime import datetime
from decimal import Decimal

from django.test import TestCase
from django.utils.safestring import mark_safe

from django_q.exceptions import ScheduleArgumentsError
from django_q.models import Schedule
from django_q.tasks import schedule, schedule_arguments

SECRET = "maria@example.com"
Point = namedtuple("Point", "x")


class Color(enum.StrEnum):
    RED = "red"


class Size(enum.IntEnum):
    BIG = 1


class ReadTests(TestCase):
    def read(self, args=None, kwargs=None):
        return schedule_arguments(Schedule(func="f", args=args, kwargs=kwargs))

    def test_readable(self):
        for args, kwargs, expected in (
            (None, None, ((), {})),
            ("", "", ((), {})),
            ("()", "{}", ((), {})),
            (None, " \n", ((), {})),
            ("1", "a=1", ((1,), {"a": 1})),
            ("1, 'b'", "{'a': 1}", ((1, "b"), {"a": 1})),
            ("[1, 2]", "a=[1], b={'c': 2},", (([1, 2],), {"a": [1], "b": {"c": 2}})),
            (
                "None",
                "q_options={'timeout': 3}",
                ((None,), {"q_options": {"timeout": 3}}),
            ),
        ):
            with self.subTest(args=args, kwargs=kwargs):
                self.assertEqual(self.read(args, kwargs), expected)

    def test_a_schedule_that_was_not_read_from_the_database(self):
        # the value is still there, and not its text
        for args, expected in (
            ((1, "b"), (1, "b")),
            ((), ()),
            (0, (0,)),
            (False, (False,)),
            ([], ([],)),
            ({}, ({},)),
        ):
            with self.subTest(args):
                s = Schedule.objects.create(func="f", args=args, kwargs={})
                self.assertEqual(schedule_arguments(s), (expected, {}))
                s.refresh_from_db()
                self.assertEqual(schedule_arguments(s), (expected, {}))

    def test_unreadable(self):
        for args, kwargs in (
            ("1" * 401 + "+1j", None),
            (f"'{SECRET}', <User: 1>", None),
            (f"UUID('{SECRET}')", None),
            (f"'{SECRET}", None),
            ("(" * 500, None),
            (None, f"{{'email': '{SECRET}', 'user': <User: 1>}}"),
            (None, f"email='{SECRET}', user=User(1)"),
            # would lose something without a word
            (None, f"# email='{SECRET}'"),
            (None, "\\"),
            (None, f"'{SECRET}', a=1"),
            (None, f"a=1, **{{'b': '{SECRET}'}}"),
            (None, "a=1)(b=2"),
            (None, f"a=1) # '{SECRET}'"),
            (None, f"a='{SECRET}', a=2"),
            (None, f"q_options='{SECRET}'"),
            (None, f"{{'q_options': ['{SECRET}']}}"),
            (None, f"'{SECRET}'"),
            (None, f"{{1: '{SECRET}'}}"),
        ):
            with self.subTest(args=args, kwargs=kwargs):
                with self.assertRaises(ScheduleArgumentsError) as raised:
                    self.read(args, kwargs)
                error = raised.exception
                self.assertIn("can not be read", str(error))
                self.assertNotIn(SECRET, str(error))
                # nor through the exception it comes from
                self.assertIsNone(error.__context__)


class StoreTests(TestCase):
    def test_what_is_stored_is_read_back(self):
        args = (1, -1.5, 2j, "a'b\n\x00", b"\xff", None, True, [1, (2, {3})], set(), {})
        kwargs = {"a": {"b": [1]}, "q_options": {"timeout": 3}}
        s = schedule("math.floor", *args, **kwargs)
        s.refresh_from_db()
        self.assertEqual(schedule_arguments(s), (args, kwargs))

    def test_a_subclass_that_is_read_back_equal_is_accepted(self):
        s = schedule("math.floor", mark_safe("<b>"))
        s.refresh_from_db()
        self.assertEqual(schedule_arguments(s), (("<b>",), {}))

    def test_what_would_not_come_back_is_refused(self):
        recursive = []
        recursive.append(recursive)
        for args, kwargs, position in (
            ((1, uuid.uuid4()), {}, "args[1] is a uuid.UUID "),
            ((Decimal("1.5"),), {}, "args[0] is a decimal.Decimal "),
            (
                (),
                {"when": datetime(2026, 1, 2)},
                "kwargs['when'] is a datetime.datetime ",
            ),
            ((Color.RED,), {}, f"args[0] is a {__name__}.Color "),
            ((), {"size": Size.BIG}, f"kwargs['size'] is a {__name__}.Size "),
            ((Point(1),), {}, f"args[0] is a {__name__}.Point "),
            ((OrderedDict(a=1),), {}, "args[0] is a collections.OrderedDict "),
            ((float("nan"),), {}, "args[0] is a float "),
            (([1, float("inf")],), {}, "args[0][1] is a float "),
            ((recursive,), {}, "args[0] is a list "),
            ((object(),), {}, "args[0] is a object "),
            (
                (),
                {"q_options": {"group": uuid.uuid4()}},
                "kwargs['q_options']['group'] is a uuid.UUID ",
            ),
            # the keys inside of an argument are data too
            (
                (),
                {"users": {"ok": 1, SECRET: [0, uuid.uuid4()]}},
                "kwargs['users']{value 1}[1] is a uuid.UUID ",
            ),
            (({uuid.uuid4(): SECRET},), {}, "args[0]{key 0} is a uuid.UUID "),
            (({uuid.uuid4()},), {}, "args[0]{item} is a uuid.UUID "),
        ):
            with self.subTest(position):
                with self.assertRaises(ScheduleArgumentsError) as raised:
                    schedule("math.floor", *args, **kwargs)
                message = str(raised.exception)
                self.assertTrue(message.startswith(position), message)
                self.assertNotIn(SECRET, message)
        self.assertFalse(Schedule.objects.exists())

    def test_it_is_a_value_error(self):
        with self.assertRaises(ValueError):
            schedule("math.floor", object())
