import stat
import tempfile
from pathlib import Path
from typing import Any

from django.core.exceptions import ImproperlyConfigured

from django_q.conf import logger


class Heartbeat:
    """
    A file whose modification date tells that the sentinel is alive, so that a
    probe does not have to load Django. Does nothing without a path.
    """

    def __init__(self, path=None):
        self.path: Any = Path(path) if path else None
        self.failing = False

    def prepare(self):
        """
        Removes what a previous run left and makes sure the file can be written.
        The file itself is not created: a probe would take it for a cluster that
        is already up.
        """
        if not self.path:
            return
        try:
            self.remove_leftover()
            # never shows up under the name of the heartbeat, and on Linux under
            # no name at all
            with tempfile.TemporaryFile(dir=self.path.parent):
                pass
        except OSError as error:
            raise ImproperlyConfigured(
                f"The heartbeat_file {self.path} can not be written: {error}"
            ) from error

    def remove_leftover(self):
        try:
            leftover = self.path.lstat()
        except FileNotFoundError:
            return
        # a heartbeat is an empty file: anything else is a mistake in the settings,
        # and deleting it could not be undone
        if not stat.S_ISREG(leftover.st_mode) or leftover.st_size:
            raise ImproperlyConfigured(
                f"The heartbeat_file {self.path} exists and is not an empty file. "
                "Remove it or choose another path."
            )
        self.path.unlink(missing_ok=True)

    def beat(self):
        """
        Sets the date of the file to now. A failure ends up in the log once, not
        at every beat, and never in the caller.
        """
        if not self.path:
            return
        try:
            self.path.touch()
        except OSError as error:
            if not self.failing:
                logger.error(
                    "Could not update the heartbeat file %s: %s", self.path, error
                )
            self.failing = True
            return
        if self.failing:
            logger.info("The heartbeat file %s is updated again", self.path)
        self.failing = False
