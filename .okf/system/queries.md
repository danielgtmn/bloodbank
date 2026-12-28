---
type: Component
title: Queries
description: Filters, sorting, aggregates and paging over one or all partitions.
resource: https://github.com/danielgtmn/bloodbank/blob/main/src/query.blood
tags: [query, index]
status: stable
generated: { by: claude-code/claude-opus-5-6, at: 2026-12-28T20:25:00Z }
sources:
  - id: architecture
    resource: https://github.com/danielgtmn/bloodbank/blob/main/docs/architecture.md
    title: Architecture
    last_modified: 2026-12-28
  - id: query
    resource: https://github.com/danielgtmn/bloodbank/blob/main/src/query.blood
    title: Query planning
    last_modified: 2026-12-28
---

# Overview

All scalar fields are indexed automatically. A query picks the most promising filter that has an index; otherwise it
scans the documents.[^architecture]

# Rules

- The index only yields candidates. Filters are checked again on the document, unless the range expresses all of them
  exactly. `Query.is_exact_on` decides that.[^query]
- In a cluster, a server gets one message for all partitions it leads, also for groups. Its reply is limited in time and
  size; whatever is missing is asked for on its own.
- The key range of a plan may contain too much, but never too little.[^query]
- `index_entries` and `resolve` must see the same values. Otherwise the index finds something else than a scan.
- A continuation refers to hashes, not to partitions, so it survives a split between two pages.
- Pages are not a snapshot.
- Aggregates are computed on the partitions and merged by the server that was asked. Sums are kept exactly, because where the
  work is cut depends on timing, and rounding would otherwise change the order of groups between two pages.

# Related

Queries read [partitions](/system/partition.md) and use the [cluster map](/system/cluster-map.md) to find them. After changes here,
follow [run the checks](/playbooks/run-the-checks.md) including the planted bugs.

[^architecture]: Architecture
[^query]: Query planning
