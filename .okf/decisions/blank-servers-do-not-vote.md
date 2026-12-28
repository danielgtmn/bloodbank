---
type: Decision
title: Blank servers do not vote
description: A server without data no longer knows what it once confirmed.
tags: [raft, safety]
status: stable
generated: { by: claude-code/claude-opus-5-6, at: 2026-12-28T20:25:00Z }
sources:
  - id: architecture
    resource: https://github.com/danielgtmn/bloodbank/blob/main/docs/architecture.md
    title: Architecture
    last_modified: 2026-12-28
  - id: mutants
    resource: https://github.com/danielgtmn/bloodbank/blob/main/tests/mutants.py
    title: Planted bugs
    last_modified: 2026-12-28
---

# Decision

A server with an empty log neither votes nor campaigns. Replies carry the number of the entry that added the server,
so late replies from an earlier stay do not count.[^architecture]

# Why

The simulation found a counterexample without each of these rules.[^architecture] A server that was wiped and joins again could
otherwise help to elect a leader that lacks confirmed entries, or vouch for entries it no longer has.

# Consequences

Leaving out either rule is among the planted bugs in `tests/mutants.py` that the tests must find.[^mutants] See the [Raft group](/system/raft-group.md).

[^architecture]: Architecture
[^mutants]: Planted bugs
