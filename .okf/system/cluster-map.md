---
type: Component
title: Cluster map
description: Replicated list of servers, hash ranges and where each partition should live.
resource: https://github.com/danielgtmn/bloodbank/blob/main/src/topology.blood
tags: [cluster, topology]
status: stable
generated: { by: claude-code/claude-opus-5-6, at: 2026-12-28T20:25:00Z }
sources:
  - id: architecture
    resource: https://github.com/danielgtmn/bloodbank/blob/main/docs/architecture.md
    title: Architecture
    last_modified: 2026-12-28
  - id: topology
    resource: https://github.com/danielgtmn/bloodbank/blob/main/src/topology.blood
    title: Cluster map
    last_modified: 2026-12-28
---

# Overview

The map states a goal. The leader of each [partition](/system/partition.md) compares it with reality several times per
second and takes the next step.[^architecture] Whoever leads next simply continues, so any failure in between is
harmless.

# Rules

- The map lives in the partition that also manages the collections. Every server has a copy.
- A server with an outdated map is told so with the error `partition_moved`. Nothing has happened then, and it retries.
- Every read that covers a range must say which range it expects. Otherwise a split goes unnoticed.
- A removed server still has its copy for a few seconds, but no leader. It must ask others instead of waiting for one.
- Ids of servers and partitions are never reused.

Changes to the map are applied by `Topology.apply`, which depends on nothing but its arguments.[^topology]

# Related

[Splitting by hash range](/decisions/hash-ranges.md) explains why ranges were chosen.

[^architecture]: Architecture
[^topology]: Cluster map
