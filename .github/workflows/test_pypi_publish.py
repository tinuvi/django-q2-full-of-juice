import json
import re
import shlex
import subprocess
import urllib.request
from pathlib import Path


def execute_command(command: list[str] | str, path=None) -> str:
    if not path:
        path = Path("./").resolve()

    print(f"{execute_command.__name__}: current path: {path}")

    subprocess_params = {"capture_output": True, "encoding": "utf8", "cwd": str(path)}
    if type(command) is not str:
        return subprocess.run(command, check=True, **subprocess_params).stdout
    else:
        process_list = list()
        previous_process = None
        for command_part in command.split("|"):
            args = shlex.split(command_part)
            if previous_process is None:
                process = subprocess.Popen(
                    args, stdout=subprocess.PIPE, stderr=subprocess.PIPE, cwd=str(path)
                )
            else:
                process = subprocess.Popen(
                    args,
                    stdin=previous_process.stdout,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    cwd=str(path),
                )
            process_list.append(process)
            previous_process = process
        last_process = process_list[-1]
        output, errors = last_process.communicate()
        result = output.decode("utf-8", "ignore")
        if errors:
            result += errors.decode("utf-8", "ignore")
        return result


def set_version(version, path=None):
    """Takes a version or a rule of poetry, such as `prerelease`."""
    print(execute_command(["poetry", "version", version], path=path).strip())
    return execute_command(["poetry", "version", "-s"], path=path).strip()


def versions_on_test_pypi(package_name):
    url = f"https://test.pypi.org/pypi/{package_name}/json"
    try:
        with urllib.request.urlopen(url) as response:
            data = json.loads(response.read().decode())
            return set(data.get("releases", {}))
    except urllib.error.HTTPError:
        return set()


def next_free_version(prerelease, published):
    """
    The one after the last that was published with the same prefix: `1.10.1a19` for
    `1.10.1a0` when there is a `1.10.1a18`. A gap is not free, since the name of a file
    that was deleted can not be used again.
    """
    prefix, number = re.fullmatch(r"(.*?)(\d+)", prerelease).groups()
    used = [
        int(version.removeprefix(prefix))
        for version in published
        if re.fullmatch(re.escape(prefix) + r"\d+", version)
    ]
    return f"{prefix}{max([int(number) - 1, *used]) + 1}"


def publish_test_pypi(path=None):
    first_command = "yes"
    second_command = "poetry publish --build --repository testpypi"
    command_to_publish = "|".join([first_command, second_command])

    version_output = execute_command(["poetry", "version"], path=path).strip()
    package_name, current_version = version_output.rsplit(" ", 1)

    if current_version in versions_on_test_pypi(package_name):
        print(f"Version {current_version} already exists on TestPyPI, bumping...")
        prerelease = set_version("prerelease", path=path)
        # asked again: another pull request may have published in the meantime
        published = versions_on_test_pypi(package_name)
        current_version = set_version(
            next_free_version(prerelease, published), path=path
        )

    print(f"Publishing version: {current_version}")
    result = execute_command(command_to_publish, path=path)
    print(f"Received result from pypi: {result}")
