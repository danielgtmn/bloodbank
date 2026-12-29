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
| `src/memory.blood` | How much memory there is and who gets it |
| `src/system.blood` | What has to be asked of the operating system directly |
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
answers with 507 and nothing has happened. If writing to the log fails otherwise, it is unclear whether the change counts
after a restart, and the answer is 504.

**What was logged but cannot be applied is taken out of the log again**, usually because the disk is full: the log has its
room already, the data does not. The answer is 500 and nothing has changed. Otherwise the server could not start as long
as the disk is full, because it would fail at the same entry. The exception is a crash exactly in between. The entry might
have been confirmed then, so the server refuses to start until there is room.

**Cluster.** Every partition is a Raft group of three servers. A change is confirmed once two of them have stored it
durably. The log contains the request, not its effect: every server executes the same commands in the same order and
gets the same result, which is why the time is part of the command.

- Followers store new entries while the leader still does.
- The data itself is written without a sync, because it can be rebuilt from the log. The log is compacted up to what is
  in tables. Only if that does not happen for 24,576 entries or 4 to 64 MiB, depending on the [memory](#memory), or if the
  log asks for it, the data is synced first. At least 2,048 entries or half of the allowed size stay for servers that are
  slightly behind.
- A server that has fallen too far behind gets a copy of the partition from a pinned snapshot. It is built up in a
  separate folder and replaces the old data atomically.
- If storing fails, the server stops instead of confirming something it might forget. It also stops if its own data is
  damaged where a command needs it: the others accept that command, and this copy would differ from then on.
- A transfer that fails, for example because the receiver has no room, is repeated after 1 to 30 seconds. Its remains are
  deleted at once.
- The thread of a group cannot send heartbeats while it waits for the disk. Another one repeats the last heartbeat for up to
  ten seconds. Without that, merging files under constant load led to one election after the other.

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

**Moving hardly stops writes**, but it takes three things:

- A leader that has to leave **hands over** first (`Raft.hand_over`). It accepts nothing new until its successor has the
  whole log, and then tells it to campaign at once. That takes about 40 ms. Without it, the others only notice after a
  timeout of 0.5 to 1 second. It is an ordinary election that starts early, so it can do no harm.
- A removed server **hears about it**: the leader sends it the entry that removes it. Otherwise it would campaign on its own,
  and if it came back soon after, its high term would push out the leader.
- For a few seconds, a removed server still has its copy but no leader. It **asks around** for requests to that partition
  instead of waiting for one.

Without a leader, a server also votes for candidates it does not know as members. It may be the one that is behind, and the
simulation found a case in which nobody could win without that vote.

**A server that no longer belongs to a partition** checks that with the server in charge of the map and then deletes its
copy. It keeps term and vote, so that it cannot vote twice if it comes back. A blank server does not vote at all, because
it no longer knows what it once confirmed. Replies carry the number of the entry that added the server, so late replies
from an earlier stay do not count. Both rules exist because the simulation found a counterexample without them.

**Splitting** is an entry in the log of the partition. Each server applies it at the same position, copies the upper half
of the hashes into a new partition, and only then gives up that half. All of them get the same content, so the new group
starts without transferring anything. It takes over the change counter, and session tokens and change feed positions from
before the split also count for the new partition. Leftovers in the old partition are invisible at once and are removed
in the background.

**The partition stops while the copy is being made.** With three servers on one laptop and 144 clients writing, the longest
wait was about 0.6 seconds with little data and 1.1 to 1.4 seconds with 25,000 documents. With 150,000 documents of about
350 bytes, it was 1.8 seconds. Requests that arrive meanwhile wait, and get a 503 or 504 if it takes too long. Other partitions
are not affected. So split early, while partitions are small. Preparing the copy in advance would shorten this, but is not
built.

**Without room for the copy, a server waits at the split.** What follows in the log builds on it, so there is no going on
without the copy, and all servers must split at the same place. But the group can stop there: it stores, votes and shows
signs of life, and only applies nothing. The remains of the copy are deleted, and it is tried again after 5 to 60 seconds.
Meanwhile a leader accepts neither changes nor strong reads and offers the lead to one server after the other, so one with
room takes over. If all of them lack the room, only eventual reads work in this partition; the others are not affected.
Since nothing can leave the log during that time, a server stops once more than twice the allowed size has piled up.

A thread of its own makes the copy (`Engine.run_builder`), so the group keeps showing signs of life. All servers copy at the
same time. Whoever leads the old partition campaigns for the new one at once, because nobody else would for a while.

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
documents have been overwritten. The partition pauses during that last step; up to 250 ms were measured. How much has been
overwritten is stored with the data, because a server that restarts often would otherwise never clean up. If the disk
fails, the pauses grow up to a minute.

## Memory

A server uses what its container may use, or else what the machine has. `--memory` sets that by hand. It is not a strict
limit, it decides about sizes:

| Use | Share | Limits |
|---|---|---|
| Changes not yet in tables, all partitions together | 1/8 | 1 to 16 MiB per partition |
| Logs in memory in a cluster, all partitions together | 1/8 | 4 to 64 MiB per partition |
| A segment of the log file; a start reads all of them | 1/16 | 16 to 64 MiB |
| Documents on one page | 1/256 | 1 to 8 MiB |
| Large requests at the same time | 1/4 | at least 64 MiB |
| Pools of the C library on Linux | one per 256 MiB | 2 to 64 pools |

- Documents, index and change feed stay on disk. Memory depends on the number of partitions and on requests at the same
  time, not on the amount of data.
- Bodies from 64 KB on, pages of more than 100 documents and queries with `group_by` count as large. Whoever finds no room
  within five seconds gets a 503.
- Log entries for a slow server are dropped beyond 16 MiB per connection, and beyond 32 MiB on the receiving side. Raft
  sends them again.
- While sorting, a partition only returns what can be on the page.
- Once a server uses more than half of its memory, it gives unused memory back ten times per second.
- The runtime frees a local variable only at the end of its function. A loop that waits for work must therefore handle it
  in a function of its own, or every idle thread keeps its last answer.

## Tests

- **`blood test`**: key order, index maintenance, ETags, batches, expiry, change feed, broken network messages. Random
  queries across all pages are compared with a full scan, and random groups with a second, simple implementation. Two
  partitions that get the same commands in different portions must end up byte-identical.
- **Simulated power loss**: a simulated disk forgets whatever was not synced, or keeps parts of it, and also refuses to write
  at random moments. Afterwards a single server must still have every confirmed change, and Raft its log and votes. Rebuilding
  the data itself is covered for a single server, not for a whole cluster.
- **Raft model checking**: all orders and losses of messages for small cases with three servers, about 2 million states,
  including a voter that joins, leaves or is wiped, and a leader that hands over.
  The checker drives the real code, not a separate model. Larger cases are only covered by random simulation, with loss,
  duplication, reordering, partitions, crashes, compaction, data transfer, changing members and handing over.
- **`tests/chaos.py`**: real processes that are killed, frozen and cut off while clients read and write. Every key has
  one writer with increasing numbers, which determines what each strong read may return. Inserts that clients never repeat
  prove that no change is applied twice: in twelve runs on Linux with 145 failures, about 41,000 confirmed inserts were
  neither lost nor duplicated.
- **The same script also grows and shrinks a cluster under load**: from one server to five, with splits, moves, a crash and
  a network partition in between, until the first server is removed. Meanwhile scans over documents that never change must
  return each of them exactly once, aggregates over them must always be right, and the change feed must end with the latest
  version of every document.
- **It measures the longest wait for a write** while partitions move to a new server, one splits and a server leaves, without
  any failure: usually 0.1 to 0.7 seconds, at most 3 are allowed.
- **Backups in `tests/chaos.py`**: servers are killed and partitions split while backups are made and clients write. Each
  backup must contain every unchanged document exactly once, no batch in part and nothing older than what was confirmed
  before it began. The last one is restored into another cluster, also with failures, and compared.
- **`tests/e2e.py`**: the HTTP interface, backups including damaged files, and `kill -9` in the middle of writing.
- **`tests/image.sh`**: the container image: start, restart, clean stop, backup and restore.
- **`tests/mutants.py`**: plants 102 bugs and demands that the tests find every one. A bug that keeps a
  test from ending counts as found.
- **`src/fault_tests.blood`**: lets every single write to a simulated disk fail once and damages tables at many places. Every
  answer must have been true, and no server may reject what the others accept.
- **`tests/hardening.py`**: servers in containers that run out of something, see below.

GitHub runs all of this except the planted bugs for every pull request on Linux x86-64 and arm64, and without the chaos
tests on macOS.

Pushing to a branch named `harden/…` also runs `tests/hardening.py` and the planted bugs, on arm64 and x86-64.

Not tested: power loss on real hardware, disks that return wrong data or get stuck without an error, more than a few
gigabytes of documents, more than an hour of operation.

### When something runs out

`tests/hardening.py` runs servers in Linux containers with volumes of a fixed size, little memory or few open files. The
numbers are from GitHub runners with arm64 and x86-64, one server per container in the last two jobs.

| Job | What happens |
|---|---|
| `full-disk` | A single server fills its disk six times. Nothing confirmed was lost and nothing refused was stored, 20,000 to 41,000 inserts per run. Reads go on, and without requests it uses at most 1 % of a core |
| `cluster-one-full` | The server with the full disk stops, the other two carry on. With room again, it catches up |
| `cluster-all-full` | No majority, no confirmation; the last server still answers eventual reads. Ready 1 s after making room and starting again |
| `transfer` | A server without room for a copy keeps running, and gets the copy within 15 s once there is room. Before failed transfers were paused, it was sent 953 MB per second in vain, now 5 to 8 |
| `split` | Without room for half a partition, servers wait at the split and keep running. If only one lacks it, the others split at once. Complete 1 to 17 s after making room, without a restart |
| `backup` | A backup to a full disk leaves no file. A restore without room says so, and works once there is room |
| `file-size` | Writing fails although there is room (a limit on the size of files) |
| `damaged` | Tables are cut off while a server runs. It says why it ends, and why it does not start again |
| `open-files` | At most 256 open files until a server asks for more. 500 MB were 30 files on one server and 149 in a cluster |
| `burst` | 512 MB of memory and 64 scans, 64 sorted queries or 32 batches of 7 MB at once. About 50 of the sorted queries and 20 of the batches got a 503; at most 380 MB were used |
| `large`, `large-cluster` | More documents than memory, see below |
| `soak` | Everything at once with restarts, compared with what the clients know |

Servers with 512 MB of memory and no swap, documents of 0.3, 2 and 30 KB:

| | One server, 2 GB | Three servers, 1 GB each |
|---|---|---|
| Loading | 23 to 31 s, 170 MB of memory | 31 to 42 s, 220 MB |
| Reading everything in pages | 10 to 15 s, 158 MB | 6 to 8 s, 217 MB |
| Reading the change feed | 11 to 15 s, 160 MB | 6 to 7 s, 220 MB |
| Ready after a restart or `kill -9` | 0.4 to 1.1 s | 0.4 to 1.2 s |
| Splitting a partition of 250 MB | | 5 to 9 s |
| Backup, server | 28 s, 71 MB | 12 to 15 s, 219 MB |

**Soak test.** 50 minutes of reads, writes, queries, deletes, expiry and dropped collections, with a restart every 90
seconds, for a single server and a cluster at the same time, on both architectures. At the end every document, the change
feed and the copies on all servers were right. Averages of the cluster server that never restarts, in ten equal parts:

| | Memory in MB |
|---|---|
| arm64, `--memory 512` | 157 178 182 186 202 206 206 211 214 214 |
| x86-64, `--memory 512` | 162 184 191 206 206 207 209 209 209 213 |
| arm64, 16 GB | 184 231 257 279 301 316 352 354 354 360 |
| x86-64, 16 GB | 176 224 287 310 326 374 387 389 408 408 |

With 16 GB, memory still rises after 50 minutes. The same load stays level with `--memory 512`, so this is buffers and
pools that may grow larger, and not a leak. Disk use, the log (100 to 200 MB), open files (150) and latency did not grow.

## Comparison with MongoDB

MongoDB 8.3.18, 100,000 documents of about 350 bytes, 1,000 partition keys, everything in Linux arm64 containers, one database at a
time. Operations per second as the median of three rounds (slowest–fastest round), p99 latency as the median. Measured in
December 2026 on two machines, because the result depends on the machine. `bench/run.sh` runs it locally; a push to a branch
named `bench/…` runs it on GitHub.

Writes are confirmed after a sync, with three servers by a majority (`{w: 1, j: true}` and `{w: "majority", j: true}`).
With three servers, MongoDB has an index on all fields and is measured twice: with its default reads, and with read concern
`linearizable`, where a majority confirms that the primary still leads. **That is what every strong read in Bloodbank does.**
MongoDB only guarantees it for reads of a single document, not for queries with several matches.

### GitHub runner

Four processors, shared by the servers and the client. Nothing else runs there. One server:

| Workload | Clients | Bloodbank | MongoDB, all fields indexed |
|---|---|---|---|
| Load, batches of 100 (documents/s) | 16 | 137,943 (137,705–138,280) | 76,528 (75,003–78,539) |
| Read one document | 1 | 7,929 (7,909–8,131), p99 0.2 ms | 3,983 (3,897–4,154), p99 0.4 ms |
| Read one document | 64 | 63,431 (63,373–65,182), p99 4.4 ms | 13,600 (13,376–14,247), p99 8.8 ms |
| `=` across all partitions, 20 matches | 1 | 2,001 (1,995–2,023), p99 0.6 ms | 2,503 (2,479–2,552), p99 0.5 ms |
| `=` across all partitions, 20 matches | 64 | 10,459 (10,094–10,598), p99 18.0 ms | 10,532 (10,469–10,648), p99 14.6 ms |
| Range within a partition key, 20 matches | 1 | 3,058 (2,958–3,150), p99 0.4 ms | 2,696 (2,584–2,827), p99 0.4 ms |
| Range within a partition key, 20 matches | 64 | 23,433 (23,116–24,419), p99 7.0 ms | 10,937 (10,729–11,077), p99 13.1 ms |
| Update | 1 | 2,104 (2,073–2,264), p99 0.7 ms | 1,654 (1,624–1,720), p99 1.0 ms |
| Update | 64 | 16,035 (15,724–17,128), p99 8.0 ms | 9,060 (9,049–9,100), p99 15.6 ms |
| Insert | 1 | 2,013 (1,983–2,047), p99 0.7 ms | 1,888 (1,788–2,000), p99 1.0 ms |
| Insert | 64 | 15,779 (15,323–17,634), p99 9.8 ms | 11,843 (10,747–12,095), p99 14.5 ms |

Three servers:

| Workload | Clients | Bloodbank | MongoDB, reads confirmed too | MongoDB, default reads |
|---|---|---|---|---|
| Load, batches of 100 (documents/s) | 16 | 85,149 (74,474–86,532) | 47,138 (44,757–49,639) | 45,287 (43,355–46,744) |
| Read one document | 1 | 6,300 (6,292–6,341), p99 0.2 ms | 1,756 (1,706–1,763), p99 1.1 ms | 15,270 (15,257–15,313), p99 0.1 ms |
| Read one document | 64 | 43,633 (42,940–45,068), p99 4.0 ms | 22,484 (21,762–22,485), p99 5.2 ms | 55,544 (54,720–57,323), p99 3.5 ms |
| `=` across all partitions, 20 matches | 1 | 3,140 (2,762–3,358), p99 0.4 ms | 1,523 (1,517–1,529), p99 0.9 ms | 8,494 (8,388–8,548), p99 0.2 ms |
| `=` across all partitions, 20 matches | 64 | 12,429 (11,830–13,201), p99 16.4 ms | 15,929 (15,593–15,976), p99 7.9 ms | 28,030 (27,866–29,139), p99 8.4 ms |
| Range within a partition key, 20 matches | 1 | 4,128 (4,056–4,157), p99 0.3 ms | 1,598 (1,587–1,606), p99 0.9 ms | 9,051 (8,901–9,135), p99 0.2 ms |
| Range within a partition key, 20 matches | 64 | 24,320 (24,235–25,391), p99 6.7 ms | 15,954 (15,539–16,314), p99 7.9 ms | 29,182 (28,447–29,375), p99 8.3 ms |
| Update | 1 | 2,728 (2,703–2,735), p99 0.6 ms | 1,413 (1,402–1,423), p99 1.1 ms | 1,390 (1,383–1,405), p99 1.3 ms |
| Update | 64 | 12,441 (12,292–12,961), p99 22.1 ms | 7,190 (7,068–7,408), p99 25.9 ms | 7,340 (7,179–7,702), p99 26.9 ms |
| Insert | 1 | 2,428 (2,351–2,511), p99 0.6 ms | 1,443 (1,431–1,454), p99 1.4 ms | 1,463 (1,457–1,472), p99 1.3 ms |
| Insert | 64 | 12,422 (12,117–12,662), p99 41.9 ms | 9,035 (8,547–9,211), p99 20.0 ms | 8,999 (7,647–9,243), p99 22.1 ms |

### Apple M4 Max

Docker on a laptop that was also doing other things. A single server has 8 CPUs and 4 GB, each of three servers 4 CPUs and
3 GB, the client 4 CPUs. One server:

| Workload | Clients | Bloodbank | MongoDB, all fields indexed | MongoDB, only needed indexes |
|---|---|---|---|---|
| Load, batches of 100 (documents/s) | 16 | 353,368 (347,667–393,900) | 188,164 (149,101–190,844) | 430,811 (417,301–503,769) |
| Read one document | 1 | 49,697 (49,674–52,507), p99 < 0.1 ms | 34,910 (33,963–35,108), p99 < 0.1 ms | 36,358 (35,128–37,251), p99 < 0.1 ms |
| Read one document | 64 | 210,228 (209,519–218,612), p99 1.5 ms | 175,204 (174,558–184,657), p99 2.3 ms | 174,505 (167,525–174,592), p99 2.4 ms |
| `=` across all partitions, 20 matches | 1 | 6,575 (6,542–7,091), p99 0.2 ms | 15,431 (13,368–16,058), p99 0.1 ms | 17,725 (16,206–18,223), p99 0.1 ms |
| `=` across all partitions, 20 matches | 64 | 62,157 (61,609–63,124), p99 3.7 ms | 88,481 (77,943–88,594), p99 2.4 ms | 86,255 (80,197–87,678), p99 2.4 ms |
| Range within a partition key, 20 matches | 1 | 13,081 (12,266–14,263), p99 0.1 ms | 15,881 (14,903–16,942), p99 0.1 ms | 16,793 (16,198–19,295), p99 0.1 ms |
| Range within a partition key, 20 matches | 64 | 113,503 (110,280–126,575), p99 2.0 ms | 86,038 (78,159–88,135), p99 2.5 ms | 85,329 (80,188–89,268), p99 2.5 ms |
| Update | 1 | 2,113 (1,556–2,128), p99 0.9 ms | 1,507 (307–1,682), p99 2.7 ms | 1,938 (1,696–2,077), p99 1.2 ms |
| Update | 64 | 35,351 (24,186–36,588), p99 4.1 ms | 43,806 (30,763–46,497), p99 2.8 ms | 47,211 (46,786–47,922), p99 2.2 ms |
| Insert | 1 | 1,660 (1,370–1,702), p99 1.2 ms | 1,850 (1,579–2,039), p99 0.9 ms | 1,920 (1,890–2,011), p99 0.9 ms |
| Insert | 64 | 22,845 (16,878–28,969), p99 6.4 ms | 42,597 (21,988–42,982), p99 3.5 ms | 43,033 (30,314–52,024), p99 2.6 ms |

Three servers, only reads. The writes varied between a few hundred and 18,000 per second within the same database, for both of
them, because syncs in the Docker VM sometimes stall:

| Workload | Clients | Bloodbank | MongoDB, reads confirmed too | MongoDB, default reads |
|---|---|---|---|---|
| Load, batches of 100 (documents/s) | 16 | 160,112 (136,233–211,412) | 99,519 (21,423–106,456) | 103,404 (24,372–114,666) |
| Read one document | 1 | 11,591 (10,733–14,209), p99 0.2 ms | 710 (185–922), p99 2.9 ms | 31,381 (29,965–31,828), p99 < 0.1 ms |
| Read one document | 64 | 130,460 (128,166–134,840), p99 1.5 ms | 24,221 (3,029–27,045), p99 8.1 ms | 83,987 (81,333–85,562), p99 5.0 ms |
| `=` across all partitions, 20 matches | 1 | 4,350 (4,028–4,768), p99 0.3 ms | 684 (74–809), p99 2.6 ms | 15,432 (15,100–15,486), p99 0.1 ms |
| `=` across all partitions, 20 matches | 64 | 37,873 (32,758–41,266), p99 13.9 ms | 21,197 (1,318–22,665), p99 6.0 ms | 70,645 (70,386–71,732), p99 4.3 ms |
| Range within a partition key, 20 matches | 1 | 5,907 (5,778–6,710), p99 0.2 ms | 739 (13–926), p99 2.4 ms | 16,515 (15,156–16,663), p99 0.1 ms |
| Range within a partition key, 20 matches | 64 | 76,307 (72,258–80,884), p99 2.3 ms | 22,667 (594–24,759), p99 5.9 ms | 74,625 (72,246–75,940), p99 3.5 ms |

### What this says

- **Reads with many clients**: Bloodbank is ahead on one server on both machines. With three servers it is about twice as fast
  as MongoDB if both confirm that the leader still leads. Against MongoDB's default reads it is behind on GitHub and
  ahead on the laptop.
- **Queries across all partitions** are the weak spot. Every query searches all 16 partitions, while MongoDB only has
  one index to look at.
- **Writes on one server** depend on the machine. With few processors Bloodbank is ahead, with more of them MongoDB, by almost a
  factor of two for inserts on the laptop. With three servers on GitHub, Bloodbank is ahead.
- **One client**: with three servers, MongoDB's default reads are 2 to 4 times as fast, because they need no second server.
- **Caveats.** All three servers share one machine and one disk, and syncs in a VM may not reach the physical disk; that applies
  to both databases. All data fits into memory. On one server, Bloodbank answers most of these reads
  from what was written recently, see [Threads](#threads). The client only counts responses instead of decoding them, because
  its garbage collector had slowed MongoDB down considerably in an earlier run.

## Known limits

- Splitting and rebalancing only happen on request, not automatically. Partitions cannot be merged.
- A cluster can have at most 64 partitions and 64 servers over its lifetime; ids are not reused.
- A database started without `--peers` cannot become a cluster or split its partitions. Start with a one-server cluster
  (`--peers host:7071 --id 0`) to keep that option.
- A cluster that starts on `127.0.0.1` cannot be extended to other machines,
  because servers know each other by these addresses.
- The first start of a cluster server takes about half a second, because it prepares a folder for every partition it might
  get one day. On a laptop whose disk is busy, it was 2.3 seconds.
- A server that was removed from the cluster no longer gets answers. Clients that still use it wait for five seconds and then
  get a 504. Point them to other servers first.
- Transactions only work within one partition key.
- If much is deleted while a backup runs, the leader briefly needs memory for everything deleted between two
  documents that still exist. The same goes for data transfers between servers.
- Backups are always complete; there are no incremental ones. They are neither compressed nor encrypted.
- No joins or SQL. Groups cannot be filtered by their aggregates, and there is no `count` of different values.
- Aggregates read all matching documents, even where the index would be enough. They run at normal priority, so many large
  ones at once slow down other requests.
- After an error while writing its log, a single server accepts no changes until a restart. If it was the data of a
  partition, that applies to the partition. Reads go on.
- A full disk also prevents deleting. Room has to be made outside the database.
- A split needs room for half the partition on every server that holds it. While the copy is tried, the disk is completely full
  for a moment. If another partition or the log needs room right then, the server stops after all.
- If the disk does not deliver a part of a table, the process ends with `SIGBUS` and says why. The same request will do that
  again after a restart.
- Up to 64 MiB of overwritten large documents per partition stay on disk until they are cleaned up.
- Request bodies are in memory before anybody can refuse them. 64 batches of 7 MB at once kill a server with 512 MB.
- A server needs at least 128 MiB of disk for its log, usually up to 384 MiB. With less than 1 GB of memory, it is less.
- A runtime trap ends the whole server. Run it under something that restarts it.
- Without pre-vote, a server that returns after a network partition can trigger one unnecessary election.

## Notes on Blood 0.0.23

- A `linear struct` is not `Shareable`. To share one between workers, put it in a `Mutex` inside an ordinary struct. A
  layer takes that struct as a plain parameter, not as a `view` or `Shared`.
- On Linux, the runtime sets the `mmap` threshold of glibc to 32 MB with its first large allocation, and thereby replaces
  whatever a program has set before.
- A `fork` cannot take over a linear value such as a socket. A `Channel` can hand it over.
- `priv fn Type.method` is only visible in its own file, and so are methods of a `priv struct`.
- `http` rejects `%2F`, control characters and trailing dots in a path segment with a bare 400. That is why ids must not
  contain them.
- `ab -k` (HTTP/1.0) ran into its timeout against the `http` server. The cause is unknown; HTTP/1.1 clients are fine.
- In a fresh container, run `blood pkg fetch` before `blood build`. Cross-compiling for Linux on a Mac fails at the
  linker; building in a container works.
- Runtime traps in an HTTP handler end the whole process. Use `get_view`, `checked_add` and `parse_*` for request data.
