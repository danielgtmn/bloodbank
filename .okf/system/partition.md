---
type: Component
title: Partition
description: One storage engine that holds a range of partition key hashes and executes commands.
resource: https://github.com/danielgtmn/bloodbank/blob/main/src/partition.blood
tags: [storage, data-model]
status: stable
generated: { by: claude-code/claude-opus-5-6, at: 2026-12-28T20:25:00Z }
sources:
  - id: architecture
    resource: https://github.com/danielgtmn/bloodbank/blob/main/docs/architecture.md
    title: Architecture
    last_modified: 2026-12-28
  - id: keys
    resource: https://github.com/danielgtmn/bloodbank/blob/main/src/keys.blood
    title: Key encoding
    last_modified: 2026-12-28
---

# Overview

A partition owns a range of hashes and one `KvDb`, an LSM tree from Blood's `kv` package. Documents, index, change feed
and expiry live side by side as keys that sort like what they describe.[^architecture] The key layout is defined
in `src/keys.blood`.[^keys]

# Rules

- Document, index, feed and counter change in one atomic batch.
- The change counter is the ETag and orders the change feed. It only grows.
- Collection ids are never reused, so leftovers of a dropped collection cannot reappear.
- `pk_hash` must never change. It decides where existing documents are found.
- Everything `Part` writes goes through `Part.commit`, which maps tables that `kv` has just made. Unmapped ones still work,
  but lookups in them are several times slower.
- `Part.stored` says up to where the log is no longer needed, because everything before is in synced tables. It may be
  too low, never too high.
- A mapped table can make a thread wait for the disk without any error. Whoever must not wait asks
  `Part.is_in_memory` first.
- An error of the own disk is never the result of a command. A single server takes what it cannot apply out of its log again.
- Buffers are shares of the memory of the server (`src/memory.blood`), so more partitions do not need more memory.
- Commands must be deterministic, see [replicated commands](/decisions/replicate-commands.md).

# Related

A partition is replicated by a [Raft group](/system/raft-group.md), placed by the [cluster map](/system/cluster-map.md)
and read by [queries](/system/queries.md) and [backups](/system/backup.md).

[^architecture]: Architecture
[^keys]: Key encoding
