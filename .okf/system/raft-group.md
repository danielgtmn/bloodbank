---
type: Component
title: Raft group
description: Replicates one partition to three servers and applies its log.
resource: https://github.com/danielgtmn/bloodbank/blob/main/src/group.blood
tags: [raft, replication]
status: stable
generated: { by: claude-code/claude-opus-5-6, at: 2026-12-28T20:25:00Z }
sources:
  - id: architecture
    resource: https://github.com/danielgtmn/bloodbank/blob/main/docs/architecture.md
    title: Architecture
    last_modified: 2026-12-28
  - id: raft
    resource: https://github.com/danielgtmn/bloodbank/blob/main/src/raft/raft.blood
    title: Raft as pure logic
    last_modified: 2026-12-28
---

# Overview

Every partition of a cluster is a Raft group with a thread of its own. The rules are pure logic in `src/raft/`, without
clock, network or disk.[^raft] That is what makes [model checking](/playbooks/run-the-checks.md) possible. `src/group.blood`
drives it: collect events, decide, store, send, apply.

# Rules

- Store first, then send. The one exception is new entries of a leader, which followers may store at the same time.[^architecture]
- All partitions of a server share one log file and its syncs (`src/ledger.blood`). Whoever waits for a sync is woken directly;
  queueing for a lock to learn the result would mean sitting through the syncs of others.
- Commands from other servers go straight to the group, which answers them itself. No thread waits for them.
- The group must not wait for its partition while that moves data into tables (`Lane.is_storing`). Otherwise it stops
  sending heartbeats, and the others elect somebody else.
- A server that cannot store stops instead of confirming something it might forget. It also stops if its own data is damaged
  where a command needs it, because its copy would differ from the others.
- Without room for the copy, a server waits at the split and applies nothing after it. It must not skip it: all copies split at
  the same place in the log.
- A leader that waits for its disk is still the leader: another thread repeats its last heartbeat.
- Show a new term before sending anything in it, above all a vote. Strong reads rely on that, see `src/confirm.blood`.
  `Engine.send_raft` keeps back everything else.
- Members change one voter at a time, and only after the previous change is committed.
- A leader that has to leave hands over first, and a removed server is told so. Otherwise a move costs a timeout.
- The group must not copy data itself when its partition splits. `Engine.run_builder` does that, for the same reason as above.
- A server without a leader also votes for candidates it does not know as members. It may be the one that is behind.
- A blank server does not vote, see [blank servers](/decisions/blank-servers-do-not-vote.md).

# Related

What the group replicates is described in [replicated commands](/decisions/replicate-commands.md). Where its members
should be comes from the [cluster map](/system/cluster-map.md).

[^architecture]: Architecture
[^raft]: Raft as pure logic
