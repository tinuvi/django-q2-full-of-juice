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

- Without `--` and its patterns, it mutates the whole file. Without `TESTS`, it runs the whole suite, which takes much longer.
- `MAX_CHILDREN` limits how many mutants run at the same time.
- It ends with exit code 0 even when mutants survive. The output ends with the diff of each one.

## Read each mutant left

- `no tests`: `TESTS` misses the module that covers it, or nothing does.
- `timeout`: caught, unless the machine was overloaded.
- `survived`: run it again with the whole suite before you call it a gap.
  - It changes what a user of the library gets: write the test.
  - It changes nothing, or only the text of a message: accept it.
  - It shows that the code is wrong: report the defect. Never change `django_q/` just to kill a mutant.

mutmut skips decorated functions, properties and code outside functions, and the tests that read a traceback are left out (`pytest_add_cli_args` in `pyproject.toml`). Break by hand what only those cover.

## Close

Run the new tests with `python manage.py test`, and then the same mutants again. Report the counts before and after, the survivors you accepted and why, and the defects.
