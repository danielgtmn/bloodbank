# Architecture

How Bloodbank works, why it is built this way, and what it does not do. For usage see the [README](../README.md).

## Decisions

- **Blood** as the language, because this is an experiment. For real data, Rust would have been the recommendation:
  Blood has no backwards compatibility before 1.0 and its ownership checker has known gaps.
- **Cosmos DB as the model.** A partition key is mandatory from the start, because distribution, transactions and
  parallelism all build on it.
- **Storage is Blood's `kv` package**, an LSM tree with a write-ahead log and snapshots. `KvDb.get` needs exclusive
  access, so every partition has its own `KvDb`.
- **Not planned:** writes in several regions at once, request units, compatibility with the Cosmos SDKs.

## Files

| File | Content |
|---|---|
| `src/keys.blood` | Key encoding, assignment to partitions |
| `src/document.blood`, `src/collection.blood` | Validation, finding the fields for index and filters |
| `src/query.blood` | Parsing queries, choosing an access path, comparing |
| `src/command.blood`, `src/partition.blood` | Commands that change data, and one partition that executes them |
| `src/engine.blood` | All partitions, collections, routing, paging, maintenance |
| `src/raft/` | Raft as pure logic, without clock, network or disk |
| `src/group.blood`, `src/journal.blood` | Drives a Raft group, stores its log, transfers data |
| `src/peers.blood`, `src/messages.blood`, `src/wire.blood` | Connections and messages between servers |
| `src/api.blood`, `src/main.blood` | HTTP and program start |

## Threads

One reactor accepts HTTP requests and a worker pool answers them. All workers share one `Engine`. In a cluster every
Raft group has a thread of its own, plus threads for connections and for requests from other servers.

## Data in a partition

The number of partitions is fixed when the data folder is created. A document belongs to partition
`fnv1a(partition key) mod count`. One more partition holds the collections.

| Key | Value |
|---|---|
| `d` · collection · partition key · id | counter, expiry, document as JSON |
| `i` · collection · path · value · partition key · id | empty (index entry) |
| `f` · collection · counter | partition key · id (change feed) |
| `e` · collection · expiry · partition key · id | empty (documents that expire) |
| `x` · collection | empty (collection is dropped) |
| `c`, `a` | change counter, last applied log entry |

- Keys sort like what they describe. In texts, `00` becomes `00 FF` and the end is `00 01`. Numbers are stored as f64
  with flipped bits so that they sort correctly.
- Document, index, feed and counter are written in one atomic batch.
- **The counter is the ETag.** It only grows, even across deleting and recreating a document, and it orders the change
  feed. Every partition counts for itself.
- Collection ids are never reused, so leftovers of a dropped collection cannot reappear.

## Index and queries

- All scalar fields are indexed: nested ones as `a.b`, array elements as `tags[]`. Paths can be excluded per
  collection, including whole subtrees.
- The index only yields candidates; every filter is checked again on the document. Texts are cut to 256 bytes in the
  index.
- `=` with a partition key reads an exact range. Ranges such as `<` with a partition key also read index keys of other
  partition keys, but not their documents. `!=` and `contains` use no index.
- If a range matches several elements of an array, only the smallest matching index key counts. A document therefore
  appears once, even across pages.
- `order_by` reads all candidates for every page and only keeps the page in memory (limit 64 MiB).
- Pages are not a snapshot: changes between two pages can become visible.
- Numbers compare as f64, so whole numbers above 2^53 can count as equal. Field names with `.`, `[` or `]` are stored
  but cannot be queried.

## Writing

**Single server.** Every partition has a queue in front of its lock. Whoever gets the lock writes everything that is
waiting with one sync. A rejected change does not affect the others; if writing itself fails, all of them fail.

**Cluster.** Every partition is a Raft group of three servers. A change is confirmed once two of them have stored it
durably. The log contains the request, not its effect: every server executes the same commands in the same order and
gets the same result, which is why the time is part of the command.

- All groups of a server share one log file and its syncs. Followers store new entries while the leader still does.
- The data itself is written without a sync, because it can be rebuilt from the log. Before the log is compacted
  (8,192 entries or 64 MiB), the data is synced.
- A server that has fallen too far behind gets a copy of the partition from a pinned snapshot. It is built up in a
  separate folder and replaces the old data atomically.
- If storing fails, the server stops instead of confirming something it might forget.

With more than three voting servers, partition `p` lives on servers `p`, `p+1` and `p+2` (modulo the count). Read-only
servers hold a copy of every partition, do not vote and never lead.

## Reading in a cluster

| `Consistency` | Answered by | Guarantee |
|---|---|---|
| `strong` (default) | leader, after a majority confirms that it still leads | everything confirmed before |
| `session` | this server, once it has reached the `Session-Token` | your own writes, never backwards |
| `eventual` | this server at once | some earlier state |

Strong reads do not rely on clocks. Many reads share one round of confirmation.

## Connections between servers

Every server dials every other one and only sends on its own connections. Each message has a length and a checksum. The
first one carries the shared key and the server list; a server with a different list is refused, because it would count
different majorities. Whatever cannot be delivered is dropped, Raft and the timeouts deal with it. Traffic is **not
encrypted**, so the servers belong in a trusted network.

## Maintenance

Once per second: expire documents, remove data of dropped collections, and compact a partition once 64 MiB of large
documents have been overwritten. The partition pauses during that last step; up to 250 ms were measured.

## Tests

- **`blood test`**: key order, index maintenance, ETags, batches, expiry, change feed, broken network messages. Random
  queries across all pages are compared with a full scan. Two partitions that get the same commands in different
  portions must end up byte-identical.
- **Raft model checking**: all orders and losses of messages for small cases with three servers, about 2 million states.
  The checker drives the real code, not a separate model. Larger cases are only covered by random simulation, with loss,
  duplication, reordering, partitions, crashes, compaction and data transfer.
- **`tests/chaos.py`**: real processes that are killed, frozen and cut off while clients read and write. Every key has
  one writer with increasing numbers, which determines what each strong read may return.
- **`tests/e2e.py`**: the HTTP interface, and `kill -9` in the middle of writing.
- **`tests/mutants.py`**: plants 26 bugs and demands that the tests find every one.

Not tested: power loss, full or failing disks, x86-64, data larger than memory, long-term operation.

@@BENCH@@

## Known limits

- **Partitions cannot be split or moved.** Their number and the list of servers are fixed when a cluster is created.
  Changing them means loading the data into a new cluster, for example through the change feed.
- A single server cannot be turned into a cluster.
- Transactions only work within one partition key.
- No joins, aggregates or SQL.
- After a write error on disk, a partition of a single server accepts no changes until a restart.
- A runtime trap ends the whole server. Run it under something that restarts it.
- Without pre-vote, a server that returns after a network partition can trigger one unnecessary election.

## Notes on Blood 0.0.23

- A `linear struct` is not `Shareable`. To share one between workers, put it in a `Mutex` inside an ordinary struct. A
  layer takes that struct as a plain parameter, not as a `view` or `Shared`.
- A `fork` cannot take over a linear value such as a socket. A `Channel` can hand it over.
- `priv fn Type.method` is only visible in its own file, and so are methods of a `priv struct`.
- `http` rejects `%2F`, control characters and trailing dots in a path segment with a bare 400. That is why ids must not
  contain them.
- `ab -k` (HTTP/1.0) ran into its timeout against the `http` server. The cause is unknown; HTTP/1.1 clients are fine.
- In a fresh container, run `blood pkg fetch` before `blood build`. Cross-compiling for Linux on a Mac fails at the
  linker; building in a container works.
- Runtime traps in an HTTP handler end the whole process. Use `get_view`, `checked_add` and `parse_*` for request data.
