---
type: Playbook
title: Merge and release
description: What GitHub enforces on main and on release tags, and how to work with it.
tags: [contributing, release, github]
status: stable
generated: { by: claude-code/claude-opus-5-6, at: 2026-12-29T18:00:00Z }
sources:
  - id: ci
    resource: https://github.com/danielgtmn/bloodbank/blob/main/.github/workflows/ci.yml
    title: CI workflow
    last_modified: 2026-12-29
  - id: release
    resource: https://github.com/danielgtmn/bloodbank/blob/main/.github/workflows/release.yml
    title: Release workflow
    last_modified: 2026-12-29
  - id: rules
    resource: https://github.com/danielgtmn/bloodbank/rules
    title: Rules of the repository
  - id: stacks
    resource: https://docs.github.com/en/pull-requests/reference/stacked-pull-requests
    title: Stacked pull requests
---

# Merge

`main` only changes through pull requests, and nobody is exempt.[^rules] No approval is needed, but the five jobs of the
CI workflow must pass.[^ci] Checks from outside apps are not required, because an outage there would block every merge.

The same goes for the job `scan` (`blood-scan.yml`). It fails on findings rated high. The medium ones about native code and
`std.crypto` are known and stay: they are for little memory and many open files, for comparing the key and against
hash flooding.

- Squash is the only way to merge. The title and description of the pull request become the commit, so keep them current.
- `gh pr merge --squash --auto` merges as soon as the required checks are green.
- The branch does not have to be up to date with `main`. If `main` changed in the same place, update the branch first.
- The branch is deleted after the merge. In a stack, GitHub then rebases the next pull request onto `main`, and its checks run
  again. Every layer of a stack has to meet the rules for `main`.[^stacks]
- A pull request that is based on another branch without being in a stack only gets a new base. Remove the commits that were
  already squashed: `git rebase --onto origin/main <old base commit> <branch>`, then `git push --force-with-lease`.
- The names of the jobs in `ci.yml` are part of the rule. To rename, add or remove one, change the rule `main` at the same
  time, or pull requests wait forever for a check that never comes.
- Actions must be pinned by full commit. GitHub refuses to run others. Dependabot suggests updates once a month.

# Release

Set the version in `package.blood`, merge that, and push the tag `v<version>` on the commit in `main`. The workflow tests,
then publishes the image and the downloads.[^release]

A tag that starts with `v` cannot be moved or deleted. Check version and commit before pushing it. If the workflow fails
for an outside reason, run it again. If the commit is wrong, use the next version.

# Emergencies

If GitHub itself is the problem, the owner can disable a rule under Settings, Rules, Rulesets, and has to enable it again
afterwards. Agents use the owner's login, so an exemption for the owner would be one for them too. They do not touch
the rules without being asked.

[^ci]: CI workflow
[^release]: Release workflow
[^rules]: Rules of the repository
[^stacks]: Stacked pull requests
