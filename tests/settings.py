import os
import tempfile

import django

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


# Quick-start development settings - unsuitable for production
# See https://docs.djangoproject.com/en/5.1/howto/deployment/checklist/

SECRET_KEY = ")cqmpi+p@n&!u&fu@!m@9h&1bz9mwmstsahe)nf!ms+c$uc=x7"

DEBUG = True

ALLOWED_HOSTS = []


INSTALLED_APPS = (
    "django.contrib.admin",
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "django.contrib.staticfiles",
    "django_q",
)


MIDDLEWARE = (
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
)

ROOT_URLCONF = "tests.urls"

TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "DIRS": [],
        "APP_DIRS": True,
        "OPTIONS": {
            "context_processors": [
                "django.template.context_processors.debug",
                "django.template.context_processors.request",
                "django.contrib.auth.context_processors.auth",
                "django.contrib.messages.context_processors.messages",
            ],
        },
    },
]


# Where the suite keeps what its processes share. Not inside the repository: it is
# often a bind mount, slow for SQLite and a place where a crashed run leaves files.
TEST_DATA_DIR = os.path.join(tempfile.gettempdir(), "django_q_tests")
os.makedirs(TEST_DATA_DIR, exist_ok=True)

# the processes of a cluster write to the same file as the test
SQLITE_OPTIONS = {"timeout": 30}
if django.VERSION >= (5, 1):
    # wait for the write lock when a transaction starts, instead of failing when
    # a transaction that began by reading needs it
    SQLITE_OPTIONS["transaction_mode"] = "IMMEDIATE"

DATABASES = {
    "default": {
        "ENGINE": "django.db.backends.sqlite3",
        "NAME": os.path.join(BASE_DIR, "db.sqlite3"),
        "OPTIONS": SQLITE_OPTIONS,
        "TEST": {
            # a file, not memory: the clusters the tests fork read their queue from it
            "NAME": os.path.join(TEST_DATA_DIR, "test_db.sqlite3"),
        },
    },
    # only used by the tests of the `orm` setting
    "queue": {
        "ENGINE": "django.db.backends.sqlite3",
        "NAME": os.path.join(TEST_DATA_DIR, "queue.sqlite3"),
        "OPTIONS": SQLITE_OPTIONS,
        "TEST": {"NAME": os.path.join(TEST_DATA_DIR, "test_queue.sqlite3")},
    },
}

DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"


LANGUAGE_CODE = "en-us"

TIME_ZONE = "Europe/Amsterdam"

USE_I18N = True

USE_TZ = True

LOGGING = {
    "version": 1,
    "disable_existing_loggers": False,
    "handlers": {
        "console": {
            "class": "logging.StreamHandler",
        },
    },
    "loggers": {
        "django_q": {
            "handlers": ["console"],
            "level": "INFO",
        },
    },
}

STATIC_URL = "/static/"

# The status of a cluster is read from the cache by other processes, so the cache
# has to be shared across them. A file cache needs no extra service.
CACHES = {
    "default": {
        "BACKEND": "django.core.cache.backends.filebased.FileBasedCache",
        "LOCATION": os.path.join(TEST_DATA_DIR, "cache"),
        # never cull: it would drop entries the tests still wait for
        "OPTIONS": {"MAX_ENTRIES": 1_000_000},
    }
}

Q_CLUSTER = {
    "name": "django_q_test",
    "cpu_affinity": 1,
    "testing": True,
    "log_level": "DEBUG",
}

# Default test runner; overridden on the CLI when running with xmlrunner.
TEST_RUNNER = "django.test.runner.DiscoverRunner"

# XMLTestRunner output (xmlrunner.extra.djangotestrunner.XMLTestRunner) — picked up by SonarCloud.
TEST_OUTPUT_DIR = os.path.join(BASE_DIR, "tests-reports")
TEST_OUTPUT_FILE_NAME = "junit.xml"
