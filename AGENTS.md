# Bloodbank

A document database in Blood, modelled after Cosmos DB. An experiment, not for production data.

- Read `docs/architecture.md` first: decisions, data format, guarantees, known pitfalls.
- Everything in this repository is in English.
- Blood lives in `~/.blood/bin` (version 0.0.23). Before commands: `export PATH="$HOME/.blood/bin:$PATH"`.
- Look up the language with `blood guide`, `blood guide std`, `blood guide list`.
- Loop: change, `blood test`. At the end `blood check`, `blood lint`, `blood build -o ./bbank`, then
  `python3 tests/e2e.py ./bbank` and `python3 tests/chaos.py ./bbank`.
- After changes to Raft or queries also run `python3 tests/mutants.py`: a planted bug that goes unnoticed means the tests
  have a gap.
- After changes to the `Dockerfile`: `docker build -t bbank-test .`, then `tests/image.sh bbank-test`.
- To compare the speed with an earlier version and MongoDB on quiet machines, push to a branch named `bench/…`.
- After changes to storage, memory or the log, push to a branch named `harden/…`: full disks, little memory, a soak test and
  the planted bugs, about an hour on GitHub. Locally: `python3 tests/hardening.py` with the name of a job.
- The Blood version is set in two places that have to match: `toolchain` in `package.blood`, and `tools/install-blood.sh` with the
  checksums, for the image and the GitHub workflows. If they differ, the build fails.
- `main` only changes through pull requests: five green CI jobs, squash only, title and description become the commit. When you
  rename a job in `ci.yml`, the rule for `main` has to change too. Details: `.okf/playbooks/merge-and-release.md`.
- To release, set the version in `package.blood` and push the tag `v<version>`. The tag cannot be moved or deleted afterwards.
- Commands must be deterministic: every server applies them on its own. No clock, no randomness, no iteration over
  hash maps inside `Part.execute`.
- Whatever a split leaves behind differs between servers. Commands must not depend on it.
- Runtime traps in an HTTP handler take the whole server down. For request data only use operations that return a
  recoverable error (`get_view`, `checked_add`, `parse_*`).
- `.okf/` holds knowledge about the project in the Open Knowledge Format: rules, decisions, playbooks. Start at
  `.okf/index.md`. When a change affects a concept there, update it in the same pull request and check it with
  `uv run .claude/skills/validate/scripts/okf_validate.py .okf --strict`.
- The skills for that are in `.claude/skills/` (from [okf-skills](https://github.com/scaccogatto/okf-skills) 0.6.0, MIT). The
  [skill for Blood](https://github.com/anomalyco/blood/tree/main/skills/blood) is not included, install it yourself.
