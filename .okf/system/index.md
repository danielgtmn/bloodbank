# System

* [HTTP interface](http.md) - Reactors accept requests, workers answer them, and reads from memory are answered at once.
* [Partition](partition.md) - One storage engine that holds a range of partition key hashes and executes commands.
* [Raft group](raft-group.md) - Replicates one partition to three servers and applies its log.
* [Cluster map](cluster-map.md) - Replicated list of servers, hash ranges and where each partition should live.
* [Queries](queries.md) - Filters, sorting, aggregates and paging over one or all partitions.
* [Backup and restore](backup.md) - Saves a running database to a JSON Lines file and loads it into any empty one.
