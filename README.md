# Bloodbank

A distributed document database written in [Blood](https://github.com/anomalyco/blood), modelled after Azure Cosmos DB.

> [!WARNING]
> **This is an experiment. Do not store data in it that you cannot lose.** Blood is pre-alpha, and this database has
> never run in production. See [what is not tested](docs/architecture.md#tests).

- **JSON documents** with a mandatory partition key and atomic batches within one key
- **Automatic index** on every field, including nested ones and array elements
- **Queries** with filters, sorting and paging
- **Three replicas per partition** with Raft: automatic failover, and no confirmed write is lost when a server fails
- **Consistency per request**: strong, session or eventual
- **Read-only copies**, for example in another region
- **ETags** for optimistic locking, **expiring documents** (TTL) and a **change feed**
- One binary, plain HTTP and JSON

## Quick start

You need [Blood 0.0.23](https://github.com/anomalyco/blood/releases) and Clang 16 or newer, on macOS (arm64) or Linux.

```sh
git clone https://github.com/danielgtmn/bloodbank && cd bloodbank
blood pkg fetch
blood build -o ./bbank
./bbank --data data        # http://127.0.0.1:7070
```

In a second terminal:

```sh
json='Content-Type: application/json'
db=http://localhost:7070/collections

# A collection needs to know which field is the partition key
curl $db -H "$json" -d '{"name":"orders","partition_key":"customer"}'

curl $db/orders/docs -H "$json" -d '{"id":"1","customer":"ada","total":42,"tags":["new"]}'
curl "$db/orders/docs/1?pk=ada"
curl $db/orders/query -H "$json" -d '{"filter":[{"path":"total","op":">","value":10}]}'
```

With Docker, on arm64:

```sh
docker build -t bloodbank -f bench/Dockerfile .
docker run -p 7070:7070 -v bloodbank:/data -e BLOODBANK_KEY=choose-a-key bloodbank
curl localhost:7070/collections -H 'Authorization: Bearer choose-a-key'
```

## Running a cluster

Start at least three servers with the same list. `--id` says which entry a server is.

```sh
peers=127.0.0.1:7071,127.0.0.1:7072,127.0.0.1:7073
./bbank --data d0 --port 7080 --peers $peers --id 0 &
./bbank --data d1 --port 7081 --peers $peers --id 1 &
./bbank --data d2 --port 7082 --peers $peers --id 2 &

curl localhost:7081/status   # which server leads which partition
```

Every server accepts every request. If one fails, the other two take over, usually within one to two seconds.

- Across machines, set the same `BLOODBANK_KEY` on every server and start with `--public`.
- With more than three servers, each partition lives on three of them.
- Add `/read` to an entry (`host:7074/read`) for a server that holds a copy of everything but has no vote.
- Traffic is **not encrypted**. Keep the servers in a trusted network and put a TLS proxy in front of the HTTP port.
- The number of partitions and the list of servers are fixed once the cluster exists.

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
| `POST /collections/{c}/query` | Filter, sort, page |
| `POST /collections/{c}/changes` | Documents changed since a position |
| `GET /health`, `GET /status` | Health check, cluster state |

Errors look like `{"error":{"code":"document_exists","message":"…"}}`. The code is stable, the message is for people.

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
| `--partitions` | `16` | Only when the data folder is created |
| `--durability` | `stable` | Without a cluster: `stable` syncs before confirming, `ordered` syncs less strictly, `async` does not wait |
| `--workers` | up to 64 | Requests handled at the same time |
| `--public` | off | Accept connections from other machines; needs `BLOODBANK_KEY` |
| `--peers`, `--id`, `--peer-port` | | Cluster, see above |

If `BLOODBANK_KEY` is set, every request except `/health` needs `Authorization: Bearer <key>`.

## Performance

MongoDB is faster in most cases. Operations per second with 64 clients, both databases in containers on the same machine,
MongoDB with an index on all fields, writes confirmed after syncing to disk:

| | Bloodbank | MongoDB | Bloodbank, 3 servers | MongoDB, 3 servers |
|---|---|---|---|---|
| Read one document | 151,456 | 171,342 | 80,305 | 85,362 |
| Query within a partition key | 90,658 | 84,476 | 49,210 | 67,906 |
| Query across all partitions | 57,986 | 83,652 | 11,366 | 65,445 |
| Update | 19,666 | 37,338 | 4,978 | 18,166 |
| Insert | 16,044 | 42,074 | 5,026 | 20,662 |

In the cluster, Bloodbank confirms every read with a majority; MongoDB reads from its primary without doing so.
[Setup, ranges and latencies](docs/architecture.md#comparison-with-mongodb)

## Is it correct?

That is what most of the work went into:

- The Raft code is **model-checked**: about 2 million states with elections, crashes and message loss, explored
  exhaustively for small cases with three servers.
- **`tests/chaos.py`** kills, freezes and cuts off real servers while clients read and write, and checks every answer.
- Random queries are compared with a full scan.
- **26 bugs are planted on purpose** to prove that the tests notice them.

None of this covers power loss, failing disks or months of operation. [Details](docs/architecture.md#tests).

## Development

```sh
blood test                          # unit tests, model checking, simulation
python3 tests/e2e.py ./bbank        # HTTP from start to finish, with kill -9
python3 tests/chaos.py ./bbank      # cluster under failures
python3 tests/mutants.py            # plants bugs, the tests must find them
bench/run.sh                        # comparison with MongoDB, needs Docker and Go
```

[docs/architecture.md](docs/architecture.md) explains the design, the data format and the known limits.

## License

No license has been chosen yet, so all rights are reserved for now.
