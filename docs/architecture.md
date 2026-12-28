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
| `src/aggregate.blood` | Groups and aggregates: parsing, computing, merging |
| `src/command.blood`, `src/partition.blood` | Commands that change data, and one partition that executes them |
| `src/engine.blood` | All partitions, collections, routing, paging, maintenance |
| `src/raft/` | Raft as pure logic, without clock, network or disk |
| `src/topology.blood` | The cluster map: servers, ranges, where partitions should live |
| `src/ledger.blood`, `src/journal.blood` | The log file of a server, and the log of one partition in it |
| `src/group.blood` | Drives a Raft group, splits, moves and transfers data |
| `src/confirm.blood`, `src/raft/lead.blood` | Strong reads in a single round trip |
| `src/peers.blood`, `src/messages.blood`, `src/wire.blood` | Connections and messages between servers |
| `src/export.blood`, `src/backup.blood` | Backups: the server side, and the program that writes and reads the file |
| `src/api.blood`, `src/main.blood` | HTTP and program start |

## Threads

Reactors accept HTTP requests and worker pools answer them. All of them share one `Engine`. In a cluster every
Raft group has a thread of its own, plus threads for connections and for requests from other servers. A write from
another server goes straight to the thread of its group, which also sends the answer. Only reads and data transfers
occupy one of the 32 threads for requests.

**Reads from memory skip the workers.** On a single server, the reactor answers a read of one document itself, because
handing it over and back costs several times as much as the read. A reactor serves many connections, so it must never
wait. It only tries the lock of the partition, and it reads through a file system that refuses everything
(`std.sys.Fs.Empty`). If the partition is in use or the document is not in memory, a worker takes over as usual. In
memory means in the write buffer of `kv`, 16 MiB per partition including the index, so this helps with recently
written data. A table mapped into memory does not count: a page of it that is not there stops the thread, and nothing
says so beforehand. That is why a partition remembers what it has written since the last table. A partition where such reads keep failing only tries one in 64 until one succeeds.

**On Linux, a single server has up to four reactors**, half as many as CPUs. Each has a socket of its own on the same port
(`SO_REUSEPORT`) and its share of the workers. Such sockets would not notice a second server on that port, so the
server first opens the port without sharing it. macOS does not spread connections over such sockets, and in a cluster
the reactor is not the bottleneck, so both have one. `http` uses `io_uring` where the system allows it (Docker does not by
default) and `epoll` otherwise.

## Data in a partition

Every partition covers a range of hashes, and together they cover all 64 bits. The hash is FNV-1a followed by a mixing
step, because ranges depend on the upper bits, which FNV alone mixes poorly for short keys. One more partition holds the
collections and, in a cluster, the cluster map.

| Key | Value |
|---|---|
| `d` · collection · partition key · id | counter, expiry, document as JSON |
| `i` · collection · path · value · partition key · id | empty (index entry) |
| `f` · collection · counter | partition key · id (change feed) |
| `e` · collection · expiry · partition key · id | empty (documents that expire) |
| `x` · collection | empty (collection is dropped) |
| `c`, `a`, `r` | change counter, last applied log entry, range of hashes |

- Keys sort like what they describe. In texts, `00` becomes `00 FF` and the end is `00 01`. Numbers are stored as f64
  with flipped bits so that they sort correctly.
- Document, index, feed and counter are written in one atomic batch.
- **The counter is the ETag.** It only grows, even across deleting and recreating a document, and it orders the change
  feed. Every partition counts for itself.
- Collection ids are never reused, so leftovers of a dropped collection cannot reappear.
- Tables on disk are mapped into memory. `kv` only does that when it opens a folder and reads tables written later with
  several system calls per lookup, so a partition asks for it after every flush. A disk that fails to deliver a mapped
  page ends the process, instead of returning an error to one request.

## Index and queries

- All scalar fields are indexed: nested ones as `a.b`, array elements as `tags[]`. Paths can be excluded per
  collection, including whole subtrees.
- The index only yields candidates; the filters are checked again on the document. This is skipped only if the range in
  the index expresses all filters exactly (`Query.is_exact_on`): all of them on the same field, not inside an array, and no
  text as long as the 256 bytes the index keeps. Expiry and leftovers of a split are always checked.
- In a cluster, a query that uses an index, sorts or computes groups asks each server once for all partitions it leads. Along with their
  pages, the others say whether the asking server still leads its own. A server stops after 2 seconds or 16 MiB, and
  whatever is missing then, or has moved away, is asked for on its own.
- `=` with a partition key reads an exact range. Ranges such as `<` with a partition key also read index keys of other
  partition keys, but not their documents. `!=` and `contains` use no index.
- If a range matches several elements of an array, only the smallest matching index key counts. A document therefore
  appears once, even across pages.
- `order_by` reads all candidates for every page and only keeps the page in memory (limit 64 MiB).
- **Aggregates are computed where the data is.** A partition returns partial groups, and the asking server merges them.
  One request covers many read steps, up to 250 ms or 1 to 8 MiB of groups; between steps, writers get to the partition.
  If the partition is split or leaves the server meanwhile, the whole piece is discarded and requested again.
- Where the pieces are cut depends on timing, so sums are kept exactly and rounded only once at the end. Otherwise the
  last digit could differ between two pages, and with it the order of the groups. Numbers from 2^900 (about 8e270) on
  make `sum` and `avg` `null`, because adding them could overflow.
- Every page of groups computes all of them again and holds them in memory (limit 64 MiB, estimated). Group keys above
  4 KiB are sorted by their first 4 KiB and then by a hash, to keep continuations short.
- Pages are not a snapshot: changes between two pages can become visible. A continuation refers to hashes, not to
  partitions, so it stays valid when a partition is split between two pages.
- Numbers compare as f64, so whole numbers above 2^53 can count as equal. Field names with `.`, `[` or `]` are stored
  but cannot be queried.

## Writing

**The log.** A server has one log file for all partitions. Everything that arrives while a sync is running shares the
next one. The log consists of segments of 64 MiB that have their full size before they are used and are overwritten later.
Because the size never changes, `fdatasync` is enough on Linux, and the file system has nothing of its own to store.
Every record has a checksum. On start, an unfinished one at the very end is dropped. A damaged one before that is an
error, because it was confirmed. A partition that holds back old segments is asked to sync its data and let go of them,
and one with few entries is asked early, because for it that is cheap.

**The next segment is written in the background**, once a quarter of the current one is used and no old one has become
free by then. Handing the disk 64 MiB at once kept syncs of the log waiting for up to 400 ms, so it is written and synced
in steps of 1 MiB with pauses.

**Data moves into tables ahead of time.** `kv` collects 16 MiB in memory, and then the next write has to turn them into
a table: hashing, writing and about eight syncs, 100 to 150 ms on a virtual machine and up to a second when several do
it at once. That used to happen to all partitions within seconds, as they grow at the same rate, and to all three
copies of a partition in the same moment, as they have the same content. Now a thread does it, one partition at a time.
Followers start at 55, 65 or 75 % and leaders at 90 %. Only this partition has to wait, and in a cluster its group keeps
storing entries and sending heartbeats meanwhile. A table is durable, so the log can let go of what it contains without
syncing the data. If a partition fills up faster than the thread gets to it, for example while loading, `kv` still does
it during a write.

**Single server.** A change is first logged and then applied, so readers only see what is durable. All changes waiting for
a partition go into the log together. A rejected change does not affect the others. If the disk is full, the server
answers with 507 and nothing has happened. If writing fails otherwise, it is unclear whether the change counts after a
restart, and the answer is 504.

**Cluster.** Every partition is a Raft group of three servers. A change is confirmed once two of them have stored it
durably. The log contains the request, not its effect: every server executes the same commands in the same order and
gets the same result, which is why the time is part of the command.

- Followers store new entries while the leader still does.
- The data itself is written without a sync, because it can be rebuilt from the log. The log is compacted up to what is
  in tables. Only if that does not happen for 24,576 entries or 64 MiB, or if the log asks for it, the data is synced
  first.
- A server that has fallen too far behind gets a copy of the partition from a pinned snapshot. It is built up in a
  separate folder and replaces the old data atomically.
- If storing fails, the server stops instead of confirming something it might forget.

Read-only servers hold a copy of every partition, do not vote and never lead.

## Changing a cluster

**The cluster map** lists servers, ranges and the target servers of each partition. It is replicated in the partition
with the collections, which every server has a copy of. Requests under `/cluster` only change the map. The leader of each
partition compares it with reality four times per second or so and takes the next step. This survives any failure,
because whoever leads next simply continues.

**Moving a partition** changes one member at a time. A new server first joins as a silent copy, receives the data, and
only gets a vote once it has caught up. Only when all new servers can vote do the old ones leave, the leader last. With
one voter at a time, any old and any new majority share a server, so there can never be two leaders in one term. The next
change waits until the previous one is committed.

**A server that no longer belongs to a partition** checks that with the server in charge of the map and then deletes its
copy. It keeps term and vote, so that it cannot vote twice if it comes back. A blank server does not vote at all, because
it no longer knows what it once confirmed. Replies carry the number of the entry that added the server, so late replies
from an earlier stay do not count. Both rules exist because the simulation found a counterexample without them.

**Splitting** is an entry in the log of the partition. Each server applies it at the same position, copies the upper half
of the hashes into a new partition, and only then gives up that half. All of them get the same content, so the new group
starts without transferring anything. It takes over the change counter, and session tokens and change feed positions from
before the split also count for the new partition. Leftovers in the old partition are invisible at once and are removed
in the background.

**The partition stops while the copy is being made.** With 150,000 documents of about 350 bytes and three servers on one
laptop, writers waited for up to 2.4 seconds; with little data it takes about half a second. Requests that arrive meanwhile
wait, and get a 503 or 504 if it takes too long. Other partitions are not affected. So split early, while partitions are small. Preparing the copy in advance would shorten this, but is not built.

A server that still uses an old map is told so, fetches the new one and repeats the request; nothing has happened until
then.

## Reading in a cluster

| `Consistency` | Answered by | Guarantee |
|---|---|---|
| `strong` (default) | leader, after a majority confirms that it still leads | everything confirmed before |
| `session` | this server, once it has reached the `Session-Token` | your own writes, never backwards |
| `eventual` | this server at once | some earlier state |

Strong reads do not rely on clocks, and usually take a single round trip (`src/confirm.blood`):

- The server that forwards a read sends along which term of the partition it is in. If it has a vote, that and the leader
  are a majority of three, so the leader answers at once.
- A leader that is asked directly gets the same statement from the others, with one message for all partitions a query
  needs.

This is enough because of an order: **a server shows a new term before it sends a vote in it.** So whoever is still in the
old term after the read began has not helped to elect a newer leader before that, and such a leader cannot have confirmed
anything the read would miss. `Engine.send_raft` keeps back every message from a term that does not show yet, so a wrong
order would mean no votes instead of stale reads. The leader itself only answers this way once it has applied an entry
from its own term.

In all other cases, such as a change of leader or four voters during a move, the read goes through the thread of the Raft
group, which asks a majority itself. The rule is in `src/raft/lead.blood`, and the model checker tests it together with
Raft. A server whose copy is still on its way, or was just removed, passes on every read.

## Connections between servers

Every server dials every other one and only sends on its own connections. Whoever has a message sends it right away; a thread
per connection only steps in when the network takes no more. Each message has a length and a checksum. The
first one carries the shared key and the list the cluster was started with; it identifies the cluster, and a server with a
different list is refused. Whatever cannot be delivered is dropped, Raft and the timeouts deal with it. Traffic is **not
encrypted**, so the servers belong in a trusted network.

## Backup and restore

`bbank backup` is an ordinary HTTP client. It asks for one partition after the other: the leader pins the current state
(a snapshot in `kv`) and hands it out in pieces of about 2 MiB while clients keep reading and writing.

- **Every partition is saved as of one moment, but not all of them as of the same one.** Batches never span partition
  keys, so none is saved in part. Changes to different partition keys may be: a backup can contain a later change and miss
  an earlier one.
- Everything confirmed before the backup began is in it. Collections created later are not; collections dropped
  meanwhile are, but possibly only in part.
- The position is with the client, so the server only has to remember its pins. It releases one after two minutes without
  a request, because pins keep deleted data on disk. If a server goes away, the client truncates the file to the last
  complete partition and reads the current one again.
- `POST /backup/start` returns the collections and a position, `POST /backup/read` a piece and, in headers, the next
  position, `POST /backup/write` takes lines from a backup.

**The file** has one JSON object per line: the collections, then the documents, last their number and a CRC-32C of
everything before. It says nothing about partitions, servers or the format of the data folder. So it fits any number
of partitions and servers, and it is the way to carry data to a version with a different data format. The file is written
under a temporary name, and renamed once it is complete and synced.

**Restoring** first reads the whole file and refuses it if anything is wrong, and it only goes into a database that has none
of its collections. Documents are written as ordinary changes, several thousand per log entry. They replace
themselves when repeated, so unclear answers do no harm. ETags and positions in the change feed are new. The expiry time
stays the same, and expired documents are left out.

## Maintenance

Once per second: expire documents, remove data of dropped collections, and compact a partition once 64 MiB of large
documents have been overwritten. The partition pauses during that last step; up to 250 ms were measured.

## Tests

- **`blood test`**: key order, index maintenance, ETags, batches, expiry, change feed, broken network messages. Random
  queries across all pages are compared with a full scan, and random groups with a second, simple implementation. Two
  partitions that get the same commands in different portions must end up byte-identical.
- **Simulated power loss**: a simulated disk forgets whatever was not synced, or keeps parts of it, and also refuses to write
  at random moments. Afterwards a single server must still have every confirmed change, and Raft its log and votes. Rebuilding
  the data itself is covered for a single server, not for a whole cluster.
- **Raft model checking**: all orders and losses of messages for small cases with three servers, about 2 million states,
  including a voter that joins, leaves or is wiped.
  The checker drives the real code, not a separate model. Larger cases are only covered by random simulation, with loss,
  duplication, reordering, partitions, crashes, compaction, data transfer and changing members.
- **`tests/chaos.py`**: real processes that are killed, frozen and cut off while clients read and write. Every key has
  one writer with increasing numbers, which determines what each strong read may return. Inserts that clients never repeat
  prove that no change is applied twice: in twelve runs on Linux with 145 failures, about 41,000 confirmed inserts were
  neither lost nor duplicated.
- **The same script also grows and shrinks a cluster under load**: from one server to five, with splits, moves, a crash and
  a network partition in between, until the first server is removed. Meanwhile scans over documents that never change must
  return each of them exactly once, aggregates over them must always be right, and the change feed must end with the latest
  version of every document.
- **Backups in `tests/chaos.py`**: servers are killed and partitions split while backups are made and clients write. Each
  backup must contain every unchanged document exactly once, no batch in part and nothing older than what was confirmed
  before it began. The last one is restored into another cluster, also with failures, and compared.
- **`tests/e2e.py`**: the HTTP interface, backups including damaged files, and `kill -9` in the middle of writing.
- **`tests/image.sh`**: the container image: start, restart, clean stop, backup and restore.
- **`tests/mutants.py`**: plants 85 bugs and demands that the tests find every one.

GitHub runs all of this except the planted bugs for every pull request on Linux x86-64 and arm64, and without the chaos
tests on macOS.

Not tested: power loss on real hardware, full or failing disks, data larger than memory, long-term operation.

## Comparison with MongoDB

MongoDB 8.3.18, everything in Linux arm64 containers (Docker on an Apple M4 Max), one database at a time. 100,000
documents of about 350 bytes, 1,000 partition keys. Operations per second as the median of four rounds (slowest–fastest
round), p99 latency as the median. Run it with `bench/run.sh`. Measured before clusters could grow and shrink; five
alternating rounds of both versions showed no clear difference since.

**One server**, 8 CPUs and 4 GB, writes confirmed after a sync (`stable`, `{w: 1, j: true}`):

| Workload | Clients | Bloodbank | MongoDB, all fields indexed | MongoDB, only needed indexes |
|---|---|---|---|---|
| Load, batches of 100 (documents/s) | 16 | 358,118 (334,072–377,422) | 195,604 (158,455–198,111) | 404,898 (395,938–434,518) |
| Read one document | 1 | 19,295 (18,575–20,686), p99 0.1 ms | 34,760 (34,605–35,074), p99 < 0.1 ms | 34,682 (31,518–36,114), p99 < 0.1 ms |
| Read one document | 64 | 151,456 (142,331–159,260), p99 0.9 ms | 171,342 (168,631–192,471), p99 2.7 ms | 169,332 (162,251–172,820), p99 2.5 ms |
| `=` across all partitions, 20 matches | 1 | 5,122 (4,649–5,647), p99 0.3 ms | 15,070 (14,630–17,852), p99 0.1 ms | 15,818 (14,098–15,870), p99 0.1 ms |
| `=` across all partitions, 20 matches | 64 | 57,986 (51,287–60,330), p99 4.0 ms | 83,652 (80,445–85,048), p99 2.6 ms | 82,745 (78,777–88,357), p99 2.7 ms |
| Range within a partition key, 20 matches | 1 | 8,706 (8,396–9,710), p99 0.2 ms | 14,760 (11,910–18,641), p99 0.1 ms | 15,988 (12,385–17,674), p99 0.1 ms |
| Range within a partition key, 20 matches | 64 | 90,658 (90,017–93,772), p99 1.5 ms | 84,476 (77,952–89,432), p99 2.6 ms | 81,219 (79,918–84,227), p99 2.7 ms |
| Update | 1 | 1,894 (1,596–2,111), p99 1.3 ms | 1,540 (471–1,861), p99 1.3 ms | 1,751 (836–2,182), p99 2.3 ms |
| Update | 64 | 19,666 (11,686–21,700), p99 6.9 ms | 37,338 (16,539–42,347), p99 7.4 ms | 47,206 (39,182–49,808), p99 2.0 ms |
| Insert | 1 | 1,888 (1,441–2,029), p99 0.9 ms | 1,784 (1,301–2,238), p99 1.8 ms | 2,098 (1,556–2,169), p99 0.7 ms |
| Insert | 64 | 16,044 (11,581–18,836), p99 9.3 ms | 42,074 (32,234–45,720), p99 4.3 ms | 47,814 (39,844–49,617), p99 2.3 ms |

**Three servers**, 4 CPUs and 3 GB each, writes confirmed by a majority after a sync (`{w: "majority", j: true}`), MongoDB
with an index on all fields:

| Workload | Clients | Bloodbank | MongoDB |
|---|---|---|---|
| Load, batches of 100 (documents/s) | 16 | 152,286 (133,640–157,595) | 104,412 (97,235–111,890) |
| Read one document | 1 | 3,551 (3,088–3,678), p99 0.5 ms | 31,237 (29,211–33,020), p99 0.1 ms |
| Read one document | 64 | 80,305 (62,640–83,734), p99 1.7 ms | 85,362 (83,353–87,492), p99 4.7 ms |
| `=` across all partitions, 20 matches | 1 | 1,676 (1,539–1,710), p99 1.3 ms | 14,234 (11,595–14,905), p99 0.1 ms |
| `=` across all partitions, 20 matches | 64 | 11,366 (5,829–12,814), p99 9.3 ms | 65,445 (52,163–69,723), p99 4.4 ms |
| Range within a partition key, 20 matches | 1 | 2,809 (1,984–2,924), p99 0.5 ms | 13,456 (12,415–13,998), p99 0.2 ms |
| Range within a partition key, 20 matches | 64 | 49,210 (36,661–51,602), p99 2.9 ms | 67,906 (63,657–69,228), p99 4.2 ms |
| Update | 1 | 660 (234–990), p99 4.5 ms | 566 (286–861), p99 7.3 ms |
| Update | 64 | 4,978 (4,445–5,564), p99 52.0 ms | 18,166 (12,661–21,022), p99 9.8 ms |
| Insert | 1 | 864 (337–947), p99 1.7 ms | 882 (642–948), p99 3.3 ms |
| Insert | 64 | 5,026 (3,072–5,685), p99 39.8 ms | 20,662 (18,179–21,921), p99 7.1 ms |

- **MongoDB is faster in most cases**, most clearly for durable writes under load and for queries across all partitions
  in a cluster. Bloodbank is ahead when loading batches with all fields indexed, and roughly level with one writer.
- **Reads of one document on one server have become faster since**, see [Threads](#threads). The table has not been measured
  again. Six alternating rounds on a very busy machine gave medians of 26,299 reads per second with one client (4,756
  before, MongoDB 15,748) and 73,231 with 64 (65,214 before, MongoDB 62,850); the latter varied too much to rank them.
- **Reads in the cluster are not equivalent.** Bloodbank confirms with a majority that the leader still leads. MongoDB
  reads from its primary with the default read concern, which does not.
- **Durable writes under load are limited by syncs.** Measured in a cluster with 64 clients, a group thread spent 88 % of
  its time waiting for the log to be synced, about 5 ms per sync compared to 0.6 ms with one client. `kv` grows its log
  file with every write. A preallocated log file would probably help, but has not been tried.
- **Caveats.** All three servers share one virtual disk, and syncs in the Docker VM vary a lot and may not reach the
  physical disk; that applies to both databases. All data fits into memory. The client only counts responses instead of
  decoding them, because its garbage collector had slowed MongoDB down considerably in an earlier run.

## Known limits

- Splitting and rebalancing only happen on request, not automatically. Partitions cannot be merged.
- A cluster can have at most 64 partitions and 64 servers over its lifetime; ids are not reused.
- A database started without `--peers` cannot become a cluster or split its partitions. Start with a one-server cluster
  (`--peers host:7071 --id 0`) to keep that option.
- A cluster that starts on `127.0.0.1` cannot be extended to other machines,
  because servers know each other by these addresses.
- The first start of a cluster server takes about three seconds, because it prepares a folder for every partition it might
  get one day.
- Transactions only work within one partition key.
- If much is deleted while a backup runs, the leader briefly needs memory for everything deleted between two
  documents that still exist. The same goes for data transfers between servers.
- Backups are always complete; there are no incremental ones. They are neither compressed nor encrypted.
- No joins or SQL. Groups cannot be filtered by their aggregates, and there is no `count` of different values.
- Aggregates read all matching documents, even where the index would be enough. They run at normal priority, so many large
  ones at once slow down other requests.
- After a write error on disk, a single server accepts no changes until a restart.
- A server needs at least 128 MiB for its log, usually up to 384 MiB.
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
