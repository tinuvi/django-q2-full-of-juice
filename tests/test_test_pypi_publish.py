"""The script of the CI that publishes every pull request on Test PyPI."""

import importlib.util
from pathlib import Path
from unittest import mock

from django.test import SimpleTestCase

SCRIPT = Path(__file__).parents[1] / ".github/workflows/test_pypi_publish.py"
spec = importlib.util.spec_from_file_location("test_pypi_publish", SCRIPT)
script = importlib.util.module_from_spec(spec)
spec.loader.exec_module(script)


class Poetry:
    """Stands for the commands, with the version that `pyproject.toml` has."""

    def __init__(self, version):
        self.version = version
        self.published = []
        self.commands = 0

    def __call__(self, command, path=None):
        self.commands += 1
        if type(command) is str:
            self.published.append(self.version)
        elif command[2:] == ["prerelease"]:
            self.version = "1.10.1a0"
        elif command[2:] == ["-s"]:
            return f"{self.version}\n"
        elif command[2:]:
            self.version = command[2]
        return f"a-package {self.version}\n"


class TestPyPIPublishTests(SimpleTestCase):
    def publish(self, already_there):
        poetry = Poetry("1.10.0")
        with (
            mock.patch.object(script, "execute_command", poetry),
            mock.patch.object(
                script, "versions_on_test_pypi", return_value=set(already_there)
            ),
            mock.patch("builtins.print"),
        ):
            script.publish_test_pypi()
        self.assertEqual(len(poetry.published), 1)
        return poetry

    def test_the_version_of_the_project_when_it_is_free(self):
        self.assertEqual(self.publish([]).published, ["1.10.0"])

    def test_the_first_prerelease(self):
        self.assertEqual(self.publish(["1.10.0"]).published, ["1.10.1a0"])

    def test_the_one_after_the_last_whatever_the_number_of_them(self):
        few = self.publish(["1.10.0", "1.10.1a0"])
        # by number and not by text, and without filling the gaps
        many = self.publish(["1.10.0", *(f"1.10.1a{n}" for n in range(3, 300))])
        self.assertEqual(few.published, ["1.10.1a1"])
        self.assertEqual(many.published, ["1.10.1a300"])
        self.assertEqual(few.commands, many.commands)

    def test_other_versions_do_not_count(self):
        others = ["1.10.0", "1.10.1", "1.10.1b7", "1.10.10a8", "1.10.1a2.post1"]
        self.assertEqual(self.publish(others).published, ["1.10.1a0"])
