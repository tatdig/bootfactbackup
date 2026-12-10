# Contributing

Thank you for wanting to help. Here is how it works for Bootfact Backup.

## Issues: yes, please

Issues are taken in one place, the GitHub mirror:
<https://github.com/tatdig/bootfactbackup/issues>. Open one - choose **Bug report**,
**Feature request** or **Question**, each a short form - for:

* **a bug**: what you did, what you expected, what happened instead, and the version
  (on the manager: *Get support*, top right, shows it);
* **a feature request**: what you are trying to do and why the current way does not
  get you there (needed sooner? sponsored development is possible: sponsor@bootfact.org);
* **a question** the documentation did not answer.

Issues are public. Never paste passwords, keys, addresses or logs into one. If we need
to look at your setup, we will ask for a **support bundle**: you read it before it
goes, secrets and names are taken out, and it is sealed so that only we can open it.
E-mail it to support@bootfact.org (the manager's *Get support* page shows the
address too) with the issue's number in the subject. Never attach it to the
issue.

## Pull requests: no

We do not accept pull requests or patches, and pull requests are switched off here.
This is not about the quality of anyone's work: every line in this repository is
written and maintained by the project, which keeps its licensing simple and its
responsibility clear.

If you have found a fix, describe the problem and the idea in an issue. We will write
the change ourselves. Please do not paste code into issues for us to copy: describe it
instead.

## Forks

Bootfact Backup is free software under the GNU AGPL-3.0. You are free to fork it and
change it under that licence; your changes stay yours.

## Security problems: not in an issue

A vulnerability is reported privately, by e-mail to security@bootfact.org, never in
a public issue. [SECURITY.md](SECURITY.md) says what to send and what happens next.

## Running the tests and the checks

The tests ship with the source, and anyone can run them. On a machine with Python
3.9 or later and PHP 8:

    cd backend
    python3 -m venv .venv && . .venv/bin/activate
    pip install -e '.[dev]'
    python -m pytest            # the manager and the agents (a few minutes)
    cd ../frontend && php tests/run.php   # the web interface

No hypervisor, share or network is needed: the tests make their own repositories,
stand-ins for the tools they call, and throwaway databases.

The sign-in's database behaviour (lockout, sessions, the audit log) has its own
test, `frontend/tests/db.php`, which needs a MariaDB with `deploy/sql/schema.sql`
loaded and empties its tables - a throwaway one, never a manager's. Its header says
which variables point it there; without them it says it skipped.

The linter and the static analysis, from the top of the source:

    ruff check .                # pyflakes and bandit's security rules (ruff.toml)
    find . -name '*.sh' -exec shellcheck -S warning {} +

A release is made only when all of these pass: the release script runs them and
refuses on any test failure or finding. Where a rule must be broken on purpose, the
line says why beside its `# noqa`, and ruff.toml gives the reason for each rule left
out.

## Tests come with every change

Every change the project makes comes with tests: a new feature with tests of what
it promises, a fixed bug with a test that failed before the fix. The CHANGELOG
says what changed for people running it.
