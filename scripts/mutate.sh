#!/usr/bin/env bash

# Mutation tests of files of the library. Shows each mutant that no test noticed:
#
#   scripts/mutate.sh django_q/tasks.py [another file]... [-- pattern of mutants]...
#   scripts/mutate.sh django_q/tasks.py -- '*async_iter*'
#   TESTS="tests/test_cached.py tests/test_options.py" scripts/mutate.sh django_q/tasks.py
#
# It works on a copy: what mutmut keeps from one run gives wrong results in the next one
# when the code has changed.
set -euo pipefail

files=()
patterns=()
while [ $# -gt 0 ]; do
    if [ "$1" = "--" ]; then
        shift
        patterns=("$@")
        break
    fi
    case "$1" in
        django_q/*.py) [ -f "$1" ] || { echo "$1 does not exist" >&2; exit 2; } ;;
        *) echo "$1 is not a file of django_q/" >&2; exit 2 ;;
    esac
    files+=("$1")
    shift
done
if [ ${#files[@]} -eq 0 ]; then
    echo "usage: scripts/mutate.sh django_q/file.py... [-- pattern...]" >&2
    exit 2
fi
if [ ${#patterns[@]} -eq 0 ]; then
    for file in "${files[@]}"; do
        module=${file%.py}
        module=${module%/__init__}
        patterns+=("${module//\//.}.*")
    done
fi

copy=$(mktemp -d)
cp -R .github django_q tests conftest.py manage.py pyproject.toml "$copy"
cd "$copy"
read -ra tests <<< "${TESTS:-tests/}"
quoted() { printf '"%s", ' "$@"; }
sed -i \
    -e "s|^\[tool\.mutmut\]$|&\nonly_mutate = [$(quoted "${files[@]}")]|" \
    -e "s|^\(pytest_add_cli_args_test_selection\) = .*|\1 = [$(quoted "${tests[@]}")]|" \
    pyproject.toml

mutmut run --max-children "${MAX_CHILDREN:-$(nproc)}" "${patterns[@]}"

echo
mutmut results | sed -n "/: \(not checked\|caught by type check\)$/!s/^ *//p" | tee left.txt
sed -n "s/: survived$//p" left.txt | xargs -r -P "$(nproc)" -I{} sh -c 'diff=$(mutmut show "{}"); printf "\n%s\n" "$diff"'
