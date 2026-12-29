# Update Log

## 2026-12-29
* **Creation**: [Merge and release](/playbooks/merge-and-release.md), after `main` and the release tags were protected.
* **Update**: [Merge and release](/playbooks/merge-and-release.md) with the Blood scanner, which is not required for merging.
* **Update**: [Raft group](/system/raft-group.md) and [cluster map](/system/cluster-map.md) after handing over leadership and copying in a thread of its own.
* **Update**: [Partition](/system/partition.md), [Raft group](/system/raft-group.md) and [Run the checks](/playbooks/run-the-checks.md) after full disks and little memory were tested.

## 2026-12-28
* **Creation**: [HTTP interface](/system/http.md), with reads answered on the reactor and several reactors on Linux.
* **Update**: [Raft group](/system/raft-group.md) and [queries](/system/queries.md) after strong reads with one round trip and exact index ranges.
* **Creation**: First version with [system](/system/index.md), [decisions](/decisions/index.md) and [playbooks](/playbooks/index.md).
* **Update**: Aggregates added to [Queries](/system/queries.md).
* **Update**: [Partition](/system/partition.md) maps its tables, a [Raft group](/system/raft-group.md) answers forwarded writes itself.
* **Update**: Partitions move data into tables ahead of time, see [Partition](/system/partition.md) and [Raft group](/system/raft-group.md).
