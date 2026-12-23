import json
import os
import subprocess
import sys
from unittest import mock

from django.core.exceptions import ValidationError
from django.test import SimpleTestCase

from django_q import conf
from django_q.conf import Conf
from django_q.models import Schedule, validate_cron
from django_q.queues import Queue

# Runs in an interpreter of its own: this one has already imported the library.
IMPORT_EVERY_MODULE = """
import json, multiprocessing, pkgutil, sys
from multiprocessing import resource_tracker, synchronize

created = []
processes = ("subprocess.Popen", "os.fork", "os.forkpty", "os.posix_spawn")
sys.addaudithook(lambda event, args: event in processes and created.append(event))
create_semaphore = synchronize.SemLock.__init__

def record_semaphore(self, *args, **kwargs):
    created.append("semaphore")
    create_semaphore(self, *args, **kwargs)

synchronize.SemLock.__init__ = record_semaphore
# as on Python 3.14: a semaphore also starts the resource tracker
multiprocessing.set_start_method("spawn")

import django
django.setup()
import django_q

modules = [m.name for m in pkgutil.walk_packages(django_q.__path__, "django_q.")]
for module in modules:
    __import__(module)
print(json.dumps({
    "modules": modules,
    "created": created,
    "resource_tracker": resource_tracker._resource_tracker._pid,
    "croniter": "croniter" in sys.modules,
}))
"""

WITHOUT_CRONITER = """
import json, sys
sys.modules["croniter"] = None

import django
django.setup()
from django_q import conf
from django_q.admin import ScheduleAdmin
from django_q.models import Schedule, validate_cron

def error_of(function, *args):
    try:
        function(*args)
    except Exception as error:
        return f"{type(error).__name__}: {error}"

print(json.dumps({
    "croniter": conf.croniter,
    "readonly_fields": ScheduleAdmin.readonly_fields,
    "validate": error_of(validate_cron, "* * * * *"),
    "next_run": error_of(
        Schedule(schedule_type=Schedule.CRON, cron="* * * * *").calculate_next_run
    ),
}))
"""


def run_python(code):
    process = subprocess.run(
        [sys.executable, "-W", "ignore", "-c", code],
        capture_output=True,
        text=True,
        timeout=60,
        env=os.environ,
    )
    if process.returncode:
        raise AssertionError(process.stderr)
    return json.loads(process.stdout.splitlines()[-1])


class ImportTests(SimpleTestCase):
    def test_importing_the_library_creates_no_process_and_no_semaphore(self):
        result = run_python(IMPORT_EVERY_MODULE)

        for module in ("conf", "cluster", "admin", "management.commands.qcluster"):
            self.assertIn(f"django_q.{module}", result["modules"])
        self.assertEqual(result["created"], [])
        self.assertIsNone(result["resource_tracker"])
        # some of its versions run a subprocess when they are imported, the one
        # installed here may not
        self.assertFalse(result["croniter"])


class CroniterTests(SimpleTestCase):
    def test_is_still_a_name_of_the_conf_module(self):
        from croniter import croniter as expected

        from django_q.conf import croniter

        self.assertIs(croniter, expected)

    def test_validates_and_calculates_cron_expressions(self):
        self.assertIsNone(validate_cron("0 22 * * 1-5"))
        with self.assertRaisesRegex(ValidationError, "out of range"):
            validate_cron("0 25 * * *")
        schedule = Schedule(schedule_type=Schedule.CRON, cron="30 4 * * *")
        next_run = schedule.calculate_next_run()
        self.assertEqual((next_run.hour, next_run.minute), (4, 30))

    def test_stays_optional(self):
        result = run_python(WITHOUT_CRONITER)

        missing = "ImportError: Please install croniter to enable cron expressions"
        self.assertEqual(
            result,
            {
                "croniter": None,
                "readonly_fields": ["cron"],
                "validate": missing,
                "next_run": missing,
            },
        )

    def test_other_unknown_names_of_the_conf_module_are_still_errors(self):
        self.assertFalse(hasattr(conf, "cronitor"))


class QueueSizeSupportTests(SimpleTestCase):
    def setUp(self):
        # as if nothing had asked for it yet
        support = mock.patch.object(Conf, "QSIZE", conf.QueueSizeSupport())
        support.start()
        self.addCleanup(support.stop)

    def test_is_found_out_once(self):
        with mock.patch("django_q.queues.Queue", side_effect=Queue) as queue:
            self.assertIs(Conf.QSIZE, True)
            self.assertIs(Conf.QSIZE, True)
        queue.assert_called_once_with()

    def test_is_false_where_a_queue_can_not_tell_its_size(self):
        for error in (NotImplementedError, OSError):
            with self.subTest(error=error.__name__):
                Conf.QSIZE = conf.QueueSizeSupport()
                with mock.patch("django_q.queues.Queue", side_effect=error):
                    self.assertIs(Conf.QSIZE, False)
