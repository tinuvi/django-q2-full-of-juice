import os
import sys

from django.core.management.base import BaseCommand
from django.utils.translation import gettext as _

from django_q.cluster import Cluster
from django_q.conf import Conf


class Command(BaseCommand):
    # Translators: help text for qcluster management command
    help = _("Starts a Django Q Cluster.")

    def add_arguments(self, parser):
        parser.add_argument(
            "--run-once",
            action="store_true",
            dest="run_once",
            default=False,
            help="Run once and then stop.",
        )
        parser.add_argument(
            "-n",
            "--name",
            dest="cluster_name",
            default=None,
            help="Set alternative cluster name instead of the name in Q_CLUSTER settings (for multi-queue setup). "
            "On Linux you should set name through `Q_CLUSTER_NAME=cluster_name python manage.py qcluster` instead.",
        )

    def handle(self, *args, **options):
        # Set alternative cluster_name before creating the cluster (cluster_name is broker's queue_name, too)
        cluster_name = options.get("cluster_name")
        if cluster_name:
            os.environ["Q_CLUSTER_NAME"] = cluster_name

        q = Cluster()
        q.start()
        if not q.is_running and not q.stop_requested:
            # the sentinel ended before the cluster was up: that is never a success
            sys.exit(q.wait() or 1)
        if options.get("run_once", False):
            q.stop()
        elif Conf.EXIT_ON_ABNORMAL_DEATH:
            # keep the exit code of the cluster visible to whoever supervises it
            exit_code = q.wait()
            if exit_code:
                sys.exit(exit_code)
