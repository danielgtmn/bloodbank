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
- Commands must be deterministic: every server applies them on its own. No clock, no randomness, no iteration over
  hash maps inside `Part.execute`.
- Whatever a split leaves behind differs between servers. Commands must not depend on it.
- Runtime traps in an HTTP handler take the whole server down. For request data only use operations that return a
  recoverable error (`get_view`, `checked_add`, `parse_*`).
