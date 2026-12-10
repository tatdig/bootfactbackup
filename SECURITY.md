# Security policy

Bootfact Backup holds copies of whole machines, and the keys to reach them. A
security problem in it matters, and we want to hear about it first.

## Reporting a vulnerability

**E-mail security@bootfact.org.** Do not open a public issue, and do not describe
the problem anywhere public, until a fix is released.

Say:

* what the problem is, and what someone could do with it;
* how to reproduce it: the steps, and the release (on the manager: *Get support*,
  top right, shows it);
* whether it is already known to others, or being used.

Leave out passwords, keys and your own addresses. If we need to see your setup, we
will ask for a support bundle: you read it before it goes, secrets and names are
taken out, and it is sealed so that only we can open it.

## What happens next

* **Within 14 days** you get a first answer from a person: that we have it, and
  whether we can reproduce it.
* We keep you told how the fix is going, and agree with you when it is published.
* The fix goes out as a signed release. Its CHANGELOG entry names the
  vulnerability (and its CVE, if one is assigned), and thanks you by name unless
  you would rather not be named.

## Which releases

Fixes go into the next release; there are no separate maintenance branches. An
installed manager takes it as a signed update ([the KVM install guide](docs/kvm/INSTALL.md),
*7. Update it*).

## What we do ourselves

Every release is signed with a key only the project holds, and an installed
manager takes an update only if it is signed by a key it already trusts. Before a
release is made its own tests run, and so do a linter and static analysis with
security rules (ruff, with bandit's rules, and shellcheck: CONTRIBUTING.md,
*Running the tests and the checks*).
