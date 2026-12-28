---
type: Decision
title: Replicate commands, not effects
description: The log contains requests that every server executes on its own.
tags: [raft, determinism]
status: stable
generated: { by: claude-code/claude-opus-5-6, at: 2026-12-28T20:25:00Z }
sources:
  - id: architecture
    resource: https://github.com/danielgtmn/bloodbank/blob/main/docs/architecture.md
    title: Architecture
    last_modified: 2026-12-28
  - id: command
    resource: https://github.com/danielgtmn/bloodbank/blob/main/src/command.blood
    title: Commands
    last_modified: 2026-12-28
---

# Decision

The Raft log contains the request, not what it changes.[^architecture] Every server executes the same commands in the
same order.

# Consequences

- Commands must be deterministic: no clock, no randomness, no iteration over hash maps. The time is part of the command.[^command]
- Whatever a split leaves behind differs between servers, so commands must not depend on it.
- The index is computed on every server. That costs CPU time and saves bytes in the log.

# Related

Executed by the [partition](/system/partition.md), replicated by the [Raft group](/system/raft-group.md).

[^architecture]: Architecture
[^command]: Commands
