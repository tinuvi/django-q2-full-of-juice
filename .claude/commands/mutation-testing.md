---
description: Find what the tests of django_q/ do not notice, with mutmut and pyrefly, and close those gaps
argument-hint: "[django_q/file.py]..."
---

# Mutation testing

Mutate $ARGUMENTS, or the functions of `django_q/` that the current branch changes when nothing is given, and write the tests that notice the mutants left alive.

## Run

In the background, one file at a time, with the test modules that cover it:

```bash
docker compose -f test-services-docker-compose.yaml run --remove-orphans --rm \
  -e TESTS="tests/test_cached.py tests/test_options.py" \
  integration-tests scripts/mutate.sh django_q/tasks.py -- '*async_iter*' '*async_chain*'
```

- Without `--` and its patterns, it mutates the whole file.
- Without `TESTS`, it takes much longer, and starts with the whole suite on every core. Do it only when the machine is idle: some tests are sensitive to time, and one that fails ends the run.
- `MAX_CHILDREN` limits how many mutants run at the same time, but not that first step.
- It ends with exit code 0 even when mutants survive. The output ends with the diff of each one.

## Read each mutant left

- `no tests`: `TESTS` misses the module that covers it, or nothing does.
- `timeout`: caught, unless the machine was overloaded. A test that runs a real cluster can also fail for that reason and count as a catch: use a low `MAX_CHILDREN` with those.
- `survived`: run it again with the whole suite before you call it a gap.
  - It changes what a user of the library gets: write the test.
  - It changes nothing, or only the text of a message: accept it.
  - It shows that the code is wrong: report the defect. Never change `django_q/` just to kill a mutant.

Break by hand what mutmut can not judge:

- Properties, code outside functions, log lines, and decorated functions other than `@staticmethod` and `@classmethod` are not mutated.
- A function that only runs on import looks like a survivor.
- The tests that read a traceback are left out, see `pytest_add_cli_args` in `pyproject.toml`.

## Close

Run the new tests with `python manage.py test`, and then the same mutants again. Report the counts before and after, the survivors you accepted and why, and the defects.
