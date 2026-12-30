<p align="center"><img src="docs/logo.svg" width="160" alt="The Bloodbank logo: a drop of blood made of three layers"></p>

# Bloodbank

[![BloodPkg](https://bloodpkg.org/badge/danielgtmn/bloodbank.svg)](https://bloodpkg.org/pkg/danielgtmn/bloodbank/)

A distributed document database written in [Blood](https://github.com/anomalyco/blood), modelled after Azure Cosmos DB.

> [!WARNING]
> **This is an experiment. Do not store data in it that you cannot lose.** Blood is pre-alpha, and this database has
> never run in production. See [what is not tested](docs/architecture.md#tests).

![144 clients write to a cluster on one laptop while a server is added, another one is killed and comes back, and a partition is split. 39,045 confirmed writes, 0 lost, 0 duplicated.](docs/demo/bloodbank-demo.gif)

*A real run on one laptop, in real time. [How it was recorded](docs/demo/record.py), [as a video](docs/demo/bloodbank-demo.mp4).*

<a href="https://www.youtube.com/watch?v=TSAC3fu2NHE"><img src="https://i.ytimg.com/vi/TSAC3fu2NHE/maxresdefault.jpg" width="400" alt="Video: I built a database in Blood. Then I killed a server."></a>

*[The story in ten minutes](https://www.youtube.com/watch?v=TSAC3fu2NHE): how it works, what broke along the way, and how it does against MongoDB.*

- **JSON documents** with a mandatory partition key and atomic batches within one key
- **Automatic index** on every field, including nested ones and array elements
- **Queries** with filters, sorting, paging and aggregates
- **Three replicas per partition** with Raft: automatic failover, and no confirmed write is lost when a server fails
- **Consistency per request**: strong, session or eventual
- **Clusters that grow and shrink while running**: add and remove servers, split and move partitions
- **Read-only copies**, for example in another region
- **ETags** for optimistic locking, **expiring documents** (TTL) and a **change feed**
- **Backup and restore** while the database is running, into a database of any size or a later version
- One binary, plain HTTP and JSON

## Quick start

```sh
docker run -d --name bloodbank -p 127.0.0.1:7070:7070 -v bloodbank:/data \
  -e BLOODBANK_KEY=choose-a-key ghcr.io/danielgtmn/bloodbank
```

The image runs on arm64 and x86-64. It does not start without a key.

```sh
auth='Authorization: Bearer choose-a-key'
json='Content-Type: application/json'
db=http://localhost:7070/collections

# A collection needs to know which field is the partition key
curl $db -H "$auth" -H "$json" -d '{"name":"orders","partition_key":"customer"}'

curl $db/orders/docs -H "$auth" -H "$json" -d '{"id":"1","customer":"ada","total":42,"tags":["new"]}'
curl "$db/orders/docs/1?pk=ada" -H "$auth"
curl $db/orders/query -H "$auth" -H "$json" -d '{"filter":[{"path":"total","op":">","value":10}]}'
```

- The data is in the volume `/data`. The server runs as user 10001, so a folder of your own mounted there has to be
  writable for that user.
- Options go at the end of the command, for example `--partitions 32`. Leave `--port` alone and change the first port of
  `-p` instead.

### Downloads

[Releases](https://github.com/danielgtmn/bloodbank/releases) have the program for `linux-x86_64`, `linux-arm64` and
`macos-arm64`, with checksums in `SHA256SUMS.txt`:

```sh
version=0.1.0 system=linux-x86_64
url=https://github.com/danielgtmn/bloodbank/releases/download/v$version
curl -fLO $url/bbank-$version-$system.tar.gz
curl -fL $url/SHA256SUMS.txt | grep $system | shasum -a 256 -c -
tar -xzf bbank-$version-$system.tar.gz bbank
./bbank --data data        # http://127.0.0.1:7070, only from this machine and without a key
```

They need glibc 2.34 (Debian 12, Ubuntu 22.04) or macOS 15. The processor must support AVX2 on x86-64 and ARMv8.2 on
Linux arm64, which rules out the Raspberry Pi 4. The same goes for the image. For an older processor, build it yourself
with `BLOOD_CPU=generic`.

### Building from source

You need [Blood 0.0.23](https://github.com/anomalyco/blood/releases) and Clang 16 or newer, on macOS (arm64) or Linux.

```sh
git clone https://github.com/danielgtmn/bloodbank && cd bloodbank
blood pkg fetch
blood build -o ./bbank
./bbank --data data
```

## Running a cluster

[compose.yaml](compose.yaml) starts three servers in containers, on the ports 7080 to 7082:

```sh
curl -fLO https://raw.githubusercontent.com/danielgtmn/bloodbank/main/compose.yaml
export BLOODBANK_KEY=choose-a-key
docker compose up -d --wait
curl localhost:7080/status -H "Authorization: Bearer $BLOODBANK_KEY"

docker compose stop db0      # the other two keep working
docker compose start db0     # it catches up
```

In a clone of this repository, the same command builds the image if it has not been published yet.

Without containers, start three servers with the same list. `--id` says which entry a server is.

```sh
peers=127.0.0.1:7071,127.0.0.1:7072,127.0.0.1:7073
./bbank --data d0 --port 7080 --peers $peers --id 0 &
./bbank --data d1 --port 7081 --peers $peers --id 1 &
./bbank --data d2 --port 7082 --peers $peers --id 2 &

curl localhost:7081/status   # servers, partitions and who leads them
```

Every server accepts every request. If one fails, the other two take over, usually within one to two seconds.

- Across machines, set the same `BLOODBANK_KEY` on every server and start with `--public`.
- With more than three servers, each partition lives on three of them.
- Add `/read` to an entry (`host:7074/read`) for a server that holds a copy of everything but has no vote.
- Traffic is **not encrypted**. Keep the servers in a trusted network and put a TLS proxy in front of the HTTP port.

### Growing and shrinking

A cluster can even start with a single server and grow later. All of this works while clients read and write:

```sh
json='Content-Type: application/json'
cluster=http://localhost:7080/cluster

# Add a server: announce it, then start it with the id from the response.
# --peers stays the list the cluster was started with, on every server, forever.
curl $cluster/servers -H "$json" -d '{"host":"127.0.0.1","port":7074}'      # {"id":3}
./bbank --data d3 --port 7083 --peers $peers --id 3 --peer-port 7074 &
curl -X POST $cluster/rebalance                                              # spread the partitions

curl -X POST $cluster/partitions/0/split                                     # {"new_partition":16}
# Once /status lists partition 16:
curl $cluster/partitions/16/move -H "$json" -d '{"servers":[1,2,3]}'
curl -X DELETE $cluster/servers/0                                            # empty it, then stop it
```

These requests only state the goal; the servers then work towards it. `/status` shows for every partition where it is
(`servers`) and where it should be (`target`). A server that is being removed disappears from the list once it is empty.
Do not stop it before that, and point clients to other servers before you remove it.

Splitting stops the affected partition while it is copied: about half a second for a small one, about 2 seconds for 150,000
small documents on a laptop. It is better to split early or to start with enough partitions. While partitions move, writes
wait for a few tenths of a second at most.

## Backup and restore

Both work over HTTP with a running database, a single server as well as a cluster:

```sh
./bbank backup monday.backup --server http://localhost:7070
./bbank restore monday.backup --server http://localhost:7080
```

- Clients can keep reading and writing during a backup. Batches are never saved in part, but documents with different
  partition keys may be saved a few moments apart.
- Restoring needs a database without the collections from the file, and nobody should write to them until it is done.
  The number of partitions and servers does not matter. **To update to a version with a different data format**, back up with
  the old version and restore with the new one.
- A damaged or incomplete file is refused before anything is written.
- The file contains all documents as plain JSON lines, unencrypted. `gzip` makes it a lot smaller.
- With a key, set `BLOODBANK_KEY` for these commands as well.

With the image, next to the container `bloodbank` from above:

```sh
docker run --rm --network container:bloodbank --user "$(id -u)" -v "$PWD:/backup" \
  -e BLOODBANK_KEY=choose-a-key ghcr.io/danielgtmn/bloodbank backup /backup/monday.backup
```

`restore /backup/monday.backup` works the same way.

## API

| Request | Effect |
|---|---|
| `POST /collections` | Create: `{name, partition_key, exclude?, ttl?}` |
| `GET /collections`, `GET` or `DELETE /collections/{c}` | List, inspect, drop |
| `POST /collections/{c}/docs` | Create a document; 409 if it exists. An id is generated if missing |
| `GET /collections/{c}/docs/{id}?pk=…` | Read |
| `PUT /collections/{c}/docs/{id}` | Create or replace |
| `DELETE /collections/{c}/docs/{id}?pk=…` | Delete |
| `POST /collections/{c}/batch` | Several changes within one partition key, all or nothing |
| `POST /collections/{c}/query` | Filter, sort, page, group |
| `POST /collections/{c}/changes` | Documents changed since a position |
| `GET /health`, `GET /status` | Health check, cluster state |
| `POST /cluster/servers`, `DELETE /cluster/servers/{id}` | Add a server (`{host, port, read_only?}`), remove one |
| `POST /cluster/rebalance` | Spread partitions evenly |
| `POST /cluster/partitions/{id}/split` | Split a partition in two |
| `POST /cluster/partitions/{id}/move` | Choose its servers: `{servers: [1, 2, 3]}` |

Errors look like `{"error":{"code":"document_exists","message":"…"}}`. The code is stable, the message is for people.
If changing documents returns 500, 503 or 507, nothing has changed. After a 504 that is unclear; check before repeating it.

### Queries

```json
{
  "partition_key": "ada",
  "filter": [
    {"path": "total", "op": ">=", "value": 10},
    {"path": "tags[]", "op": "=", "value": "new"}
  ],
  "order_by": {"path": "total", "direction": "desc"},
  "limit": 50
}
```

- Everything is optional. Filters are combined with AND; the operators are `=`, `!=`, `<`, `<=`, `>`, `>=` and
  `contains`.
- Paths look like `address.city`, `tags[]` or `items[].price`.
- Send `continuation` from the response along to get the next page, until it is `null`.
- `stats` in the response shows which index was used and how many documents were read.
- Queries with a partition key ask one partition, the others ask all of them.

### Aggregates

The best customers by revenue:

```json
{
  "filter": [{"path": "total", "op": ">", "value": 0}],
  "group_by": ["customer", "address.city"],
  "aggregate": [
    {"name": "orders", "op": "count"},
    {"name": "revenue", "op": "sum", "path": "total"}
  ],
  "order_by": {"path": "revenue", "direction": "desc"},
  "limit": 10
}
```

The response has `groups` instead of `documents`:

```json
{
  "groups": [{"group": {"customer": "ada", "address.city": "London"}, "values": {"orders": 3, "revenue": 42}}],
  "continuation": null,
  "stats": {"index": "total", "keys_read": 3, "documents_read": 3}
}
```

- `op` is `count`, `sum`, `avg`, `min` or `max`. `count` without a `path` counts documents, with one it counts values,
  including `null`. `items[].price` covers all elements of an array.
- `sum` and `avg` only use numbers. `min` and `max` ignore `null` and compare like `order_by` does. If there is nothing to
  compute, `count` and `sum` are 0, the others `null`.
- `aggregate` without `group_by` returns exactly one group, `group_by` without `aggregate` the different values.
- A field that is missing in a document, or is an object or an array, is left out of `group`; `null` stays `null`.
- Groups are sorted by their fields unless `order_by` names an aggregate or a path from `group_by`.
- Up to 8 paths and 16 aggregates. All groups together must fit into 64 MiB, otherwise the query fails with a 400.

### Batches

```json
{
  "partition_key": "ada",
  "operations": [
    {"op": "create", "document": {"id": "2", "customer": "ada", "total": 5}},
    {"op": "replace", "document": {"id": "1", "customer": "ada", "total": 47}, "if_match": "1"},
    {"op": "delete", "id": "0"}
  ]
}
```

The operations are `create`, `upsert`, `replace` and `delete`. If one fails, nothing changes and `operation` in the
error names its position.

### Optimistic locking

Every document carries an `_etag`, also sent as the `ETag` header. A write with `If-Match: "<etag>"` returns 412 if
somebody else changed the document in the meantime. `If-None-Match: *` only writes if the document does not exist.

### Consistency

| `Consistency` header | You see | Works without a majority |
|---|---|---|
| `strong` (default) | everything that was confirmed before | no |
| `session` | at least your own writes; send the `Session-Token` header from the last response along | only if this server is up to date |
| `eventual` | some earlier state, answered by the server you ask | yes |

A write returns once two of three servers have stored it durably. If you get `504 outcome_unknown`, the change may or may
not have taken effect; check before repeating it.

### Expiry

Create a collection with `"ttl": 3600` to expire documents one hour after their last change. A field `ttl` in a document
overrides that, `-1` means never. With `"ttl": -1` on the collection, only documents with their own `ttl` expire.

### Change feed

`POST /collections/{c}/changes` with `{}` returns documents in the order they were changed, plus a `continuation`. Send
it along next time to only get what is new. Each document appears with its latest version; deletions do not appear.

## Options

| Option | Default | |
|---|---|---|
| `--data` | `data` | Data folder |
| `--port` | `7070` | HTTP port |
| `--partitions` | `16` | Only when the data folder is created. A cluster can split them later, a single server cannot |
| `--durability` | `stable` | Without a cluster: `stable` syncs before confirming, `ordered` syncs less strictly, `async` does not wait |
| `--workers` | up to 64 | Requests handled at the same time |
| `--memory` | all there is | Megabytes this server may use, see below |
| `--public` | off | Accept connections from other machines; needs `BLOODBANK_KEY` |
| `--peers`, `--id`, `--peer-port` | | Cluster, see above |

**You rarely need `--memory`.** The server finds out how much its container or machine has and sizes its buffers
accordingly. Set it if the server shares a machine with others, for example with several servers of a cluster or another
database: each of them would otherwise plan with all of it. It is a guideline for the buffers, not a strict limit. 512
is enough for a few gigabytes of documents, but then the server refuses some large requests with a 503 when many arrive
at once, and pages end after 2 MB instead of 8.

If `BLOODBANK_KEY` is set, every request except `/health` needs `Authorization: Bearer <key>`.

## Performance

Operations per second with 64 clients, writes confirmed after syncing to disk, MongoDB with an index on all fields. Everything
runs in containers on one GitHub machine with four processors.

| Three servers | Bloodbank | MongoDB, equally strict reads | MongoDB, default reads |
|---|---|---|---|
| Read one document | 43,633 | 22,484 | **55,544** |
| Query within a partition key | 24,320 | 15,954 | **29,182** |
| Query across all partitions | 12,429 | 15,929 | **28,030** |
| Update | **12,441** | 7,190 | 7,340 |
| Insert | **12,422** | 9,035 | 8,999 |

Before every read, Bloodbank confirms with a majority that the leader still leads, so by default you never get
outdated data. MongoDB can do the same for single documents (`linearizable`), but not by default.

| One server | Bloodbank | MongoDB |
|---|---|---|
| Read one document | **63,431** | 13,600 |
| Query within a partition key | **23,433** | 10,937 |
| Query across all partitions | 10,459 | **10,532** |
| Update | **16,035** | 9,060 |
| Insert | **15,779** | 11,843 |

**It depends on the machine.** On a laptop with more processors, MongoDB was faster at writing on one server (42,597 inserts
per second against 22,845), and Bloodbank read faster with three servers even against MongoDB's default reads (130,460
against 83,987). With a single client and three servers, MongoDB's default
reads are 2 to 4 times as fast. All data fits into memory here; larger amounts have not been compared.
[All numbers and the setup](docs/architecture.md#comparison-with-mongodb)

## Compared with Cosmos DB and MongoDB

Bloodbank follows the model of Cosmos DB and runs on your own machine like MongoDB. The other two are mature products,
this one is an experiment. If you need a database for real data, take one of them.

| | Bloodbank | Azure Cosmos DB (NoSQL API) | MongoDB (self-managed) |
|---|---|---|---|
| Ready for production | **No** | Yes | Yes |
| Where it runs | Your servers, one binary | Azure; an [emulator](https://learn.microsoft.com/en-us/azure/cosmos-db/emulator-linux) for development | Your servers; also as a service (Atlas) |
| License | MIT | Proprietary service | [SSPL](https://www.mongodb.com/legal/licensing/community-edition) or commercial |
| Interface | HTTP and JSON, no client libraries | SDKs, HTTP, SQL-like queries | Drivers for many languages, own query language |
| Partition key | Required | [Required](https://learn.microsoft.com/en-us/azure/cosmos-db/partitioning-overview) | Only for sharded collections |
| Index on all fields | Automatic | [Automatic](https://learn.microsoft.com/en-us/azure/cosmos-db/index-policy) | On request, as a [wildcard index](https://www.mongodb.com/docs/manual/core/indexes/index-types/index-wildcard/) |
| Sums and groups | count, sum, avg, min, max with `group_by` | [Aggregates and `GROUP BY`](https://learn.microsoft.com/en-us/cosmos-db/query/group-by) | Aggregation pipeline, far more capable |
| Joins across documents | No | No, only within a document | Yes (`$lookup`) |
| Transactions | Within a partition key, up to 1,000 changes | [Within a partition key](https://learn.microsoft.com/en-us/azure/cosmos-db/transactional-batch), up to [100 operations](https://learn.microsoft.com/en-us/azure/cosmos-db/concepts-limits) per batch | [Across documents and shards](https://www.mongodb.com/docs/manual/core/transactions/) |
| Largest document | 1 MiB | [2 MB](https://learn.microsoft.com/en-us/azure/cosmos-db/concepts-limits) | [16 MiB](https://www.mongodb.com/docs/manual/reference/limits/) |
| Consistency | Per request: strong, session, eventual | [Five levels](https://learn.microsoft.com/en-us/azure/cosmos-db/consistency-levels) | Read and write concerns per operation |
| Copies of the data | Three (Raft), plus read-only copies | [At least four](https://learn.microsoft.com/en-us/azure/cosmos-db/partitioning-overview) per region | Replica set of a size you choose |
| Writes in several regions | No | [Yes](https://learn.microsoft.com/en-us/azure/cosmos-db/multi-region-writes) | One primary per shard |
| Splitting and balancing | On request; a split pauses that partition | Automatic | [Automatic](https://www.mongodb.com/docs/manual/core/sharding-balancer-administration/) |
| Expiring documents | Yes | Yes | [Yes](https://www.mongodb.com/docs/manual/core/index-ttl/), with a TTL index |
| Change feed | Latest version, no deletions | [Latest version, or all changes](https://learn.microsoft.com/en-us/azure/cosmos-db/change-feed) with deletions | [Change streams](https://www.mongodb.com/docs/manual/changeStreams/), with deletions |
| Backup | Complete, to a file, while running | [Continuous](https://learn.microsoft.com/en-us/azure/cosmos-db/continuous-backup-restore-introduction), any point within 7 to 35 days | `mongodump`, snapshots |
| Users, roles, encryption | One key, no encryption | Yes | Yes |

As of December 2026, from the linked documentation. [Performance](#performance) is only compared with MongoDB, because
Cosmos DB is a hosted service and cannot be measured on the same machine.

## Is it correct?

That is what most of the work went into:

- The Raft code is **model-checked**: about 2 million states with elections, crashes, message loss and changing members,
  explored exhaustively for small cases with three servers.
- **`tests/chaos.py`** kills, freezes and cuts off real servers while clients read and write, and checks every answer.
  It also grows a cluster from one server to five, splits and moves partitions and removes the first server, all under
  load.
- Random queries are compared with a full scan.
- **102 bugs are planted on purpose** to prove that the tests notice them.
- **Full disks, damaged tables and little memory** are tested in containers. Nothing confirmed was lost, and a cluster
  carries on when the disk of one server is full.

Power loss is only simulated, and nothing covers failing disks or months of operation. [Details](docs/architecture.md#tests).

## Development

```sh
blood test                          # unit tests, model checking, simulation
python3 tests/e2e.py ./bbank        # HTTP from start to finish, with kill -9
python3 tests/chaos.py ./bbank      # cluster and backups under failures
tests/image.sh IMAGE                # the container image, needs Docker
python3 tests/hardening.py          # full disks, little memory, long runs; needs Docker
python3 tests/mutants.py            # plants bugs, the tests must find them
bench/run.sh                        # comparison with MongoDB, needs Docker and Go
```

[docs/architecture.md](docs/architecture.md) explains the design, the data format and the known limits.

Contributions are welcome. Decisions, rules and playbooks are in [.okf/](.okf/index.md), readable for people and coding agents;
the skills to maintain them come with the repository in `.claude/skills/`. If you work with an agent, install the
[Blood skill](https://github.com/anomalyco/blood/tree/main/skills/blood) as well.

## License

[MIT](LICENSE)
