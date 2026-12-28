---
type: Decision
title: Partitions are hash ranges
description: Ranges of hashes can be split without moving other data.
tags: [cluster, partitioning]
status: stable
generated: { by: claude-code/claude-opus-5-6, at: 2026-12-28T20:25:00Z }
sources:
  - id: architecture
    resource: https://github.com/danielgtmn/bloodbank/blob/main/docs/architecture.md
    title: Architecture
    last_modified: 2026-12-28
---

# Decision

A partition covers a contiguous range of 64-bit hashes. Splitting halves one range and leaves all others alone.
FNV-1a alone mixes the upper bits of short keys poorly, so a mixing step follows.[^architecture]

# Consequences

- A partition key is mandatory from the start, and transactions stay within one key.
- A very large partition key cannot be split.
- The split is an entry in the log. All members copy their half at the same position, and the partition pauses meanwhile.

# Related

The [cluster map](/system/cluster-map.md) holds the ranges.

[^architecture]: Architecture
