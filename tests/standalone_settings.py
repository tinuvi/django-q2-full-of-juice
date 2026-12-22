"""
The settings of the tests for a process that is not forked from them, and so gets
nothing of what they changed: it finds the test database and the options of its
cluster in the environment.
"""

import json
import os

from tests.settings import *  # noqa: F403

DATABASES["default"]["NAME"] = os.environ["TEST_DATABASE_NAME"]  # noqa: F405
Q_CLUSTER = {**Q_CLUSTER, **json.loads(os.environ["TEST_Q_CLUSTER"])}  # noqa: F405
