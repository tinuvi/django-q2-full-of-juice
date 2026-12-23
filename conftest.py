"""Only for pytest, which runs the tests of the mutants. See `scripts/mutate.sh`."""

import os

import pytest


@pytest.fixture(scope="session")
def django_db_modify_db_settings():
    # mutants are tested at the same time: a database and a cache for each process
    from django.conf import settings
    from django.core.cache import caches
    from django.db import connections

    for alias in connections:
        test_settings = connections[alias].settings_dict["TEST"]
        test_settings["NAME"] = f"test_{alias}_{os.getpid()}"
    settings.CACHES["default"]["LOCATION"] += f"-{os.getpid()}"
    caches.__dict__.pop("settings", None)
    caches._settings = None
    if hasattr(caches._connections, "default"):
        del caches["default"]
