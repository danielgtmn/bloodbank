"""Tests the built server over HTTP from start to finish, also after `kill -9`.

    python3 tests/e2e.py ./bbank
"""
import atexit
import http.client
import json
import math
import os
import random
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
from urllib.parse import quote

BINARY = sys.argv[1]


folders = []


def new_folder(prefix):
    folders.append(tempfile.mkdtemp(prefix=prefix))
    return folders[-1]


def tidy(failed):
    """The folders quickly add up to many gigabytes. Only those of a failed run are worth keeping."""
    if failed:
        print("The data is still in", " ".join(folders))
        return
    for folder in folders:
        shutil.rmtree(folder, ignore_errors=True)


given_out = set()


def free_port():
    """A port below the ones the system gives to outgoing connections. Those could take it before the server does."""
    while True:
        port = random.randrange(12000, 32000)
        with socket.socket() as s:
            try:
                s.bind(("127.0.0.1", port))
            except OSError:
                continue
        if port not in given_out:
            given_out.add(port)
            return port


class Server:
    def __init__(self, data, *args, key=None):
        self.port = free_port()
        env = {**os.environ, "BLOODBANK_KEY": key} if key else None
        self.process = subprocess.Popen([BINARY, "--data", data, "--port", str(self.port), *args], stderr=subprocess.PIPE, text=True, env=env)
        # A failed test must not leave its servers behind.
        atexit.register(self.process.kill)
        # The first start creates every partition with several syncs, which takes a while on a busy disk.
        for _ in range(1200):
            try:
                if call(self.port, "GET", "/health")[0] == 200:
                    return
            except OSError:
                if self.process.poll() is not None:
                    raise SystemExit("server does not start: " + self.process.stderr.read())
                time.sleep(0.05)
        raise SystemExit("server does not respond")

    def stop(self, sig=signal.SIGTERM):
        self.process.send_signal(sig)
        return self.process.wait(20)


def request(conn, method, path, body=None, headers=None):
    headers = dict(headers or {})
    if body is not None:
        body = body if isinstance(body, (bytes, str)) else json.dumps(body)
        headers.setdefault("Content-Type", "application/json")
    conn.request(method, path, body, headers)
    r = conn.getresponse()
    raw = r.read()
    try:
        data = json.loads(raw) if raw else None
    except ValueError:
        data = raw
    return r.status, data, r.headers


def call(port, *args, **kw):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=20)
    try:
        return request(conn, *args, **kw)
    finally:
        conn.close()


def want(label, got, expected):
    if got != expected:
        raise SystemExit(f"ERROR {label}: {got!r} instead of {expected!r}")


def query_all(port, coll, kind="documents", **q):
    docs, token = [], None
    while True:
        status, data, _ = call(port, "POST", f"/collections/{coll}/query", {**q, "continuation": token})
        want("query", status, 200)
        docs += data[kind]
        token = data["continuation"]
        if token is None:
            return docs


def aggregates():
    """Groups over many documents, compared with the same computation here."""
    s = Server(new_folder("bbank-groups-"), "--partitions", "3", "--durability", "async")
    p = s.port
    path = "/collections/orders/query"
    call(p, "POST", "/collections", {"name": "orders", "partition_key": "customer"})
    orders = []
    for k in range(12):
        ops = [{"id": f"{i}", "customer": f"c{k}", "address": {"city": f"city{(i + k) % 5}"}, "total": (i * 37 + k) % 100, "price": i / 10, "tags": ["a", "b"][:i % 3]} for i in range(500)]
        want("fill", call(p, "POST", "/collections/orders/batch", {"partition_key": f"c{k}", "operations": [{"op": "create", "document": d} for d in ops]})[0], 200)
        orders += ops

    status, data, _ = call(p, "POST", path, {"aggregate": [{"name": "orders", "op": "count"}, {"name": "revenue", "op": "sum", "path": "total"}, {"name": "tags", "op": "count", "path": "tags[]"}]})
    want("total", (status, data["groups"], data["continuation"]), (200, [{"group": {}, "values": {"orders": 6000, "revenue": sum(d["total"] for d in orders), "tags": sum(len(d["tags"]) for d in orders)}}], None))
    want("everything read", (data["stats"]["documents_read"], "documents" in data), (6000, False))

    # Top customers by revenue, page by page.
    expected = {}
    for d in orders:
        if d["total"] >= 20:
            expected.setdefault((d["customer"], d["address"]["city"]), []).append(d)
    rows = [{"group": {"customer": c, "address.city": a}, "values": {"n": len(g), "revenue": sum(d["total"] for d in g), "mean": sum(d["total"] for d in g) / len(g), "low": min(d["price"] for d in g), "price": math.fsum(d["price"] for d in g)}}
            for (c, a), g in expected.items()]
    rows.sort(key=lambda r: (r["values"]["revenue"], r["group"]["customer"], r["group"]["address.city"]), reverse=True)
    got = query_all(p, "orders", "groups", filter=[{"path": "total", "op": ">=", "value": 20}], group_by=["customer", "address.city"], limit=7, order_by={"path": "revenue", "direction": "desc"},
                    aggregate=[{"name": "n", "op": "count"}, {"name": "revenue", "op": "sum", "path": "total"}, {"name": "mean", "op": "avg", "path": "total"}, {"name": "low", "op": "min", "path": "price"}, {"name": "price", "op": "sum", "path": "price"}])
    want("top customers", got, rows)
    want("distinct", query_all(p, "orders", "groups", group_by=["address.city"], limit=2), [{"group": {"address.city": f"city{i}"}, "values": {}} for i in range(5)])
    status, data, _ = call(p, "POST", path, {"partition_key": "c3", "filter": [{"path": "total", "op": "=", "value": 7}], "aggregate": [{"name": "n", "op": "count"}]})
    want("with an index", (data["stats"]["index"], data["groups"][0]["values"]["n"]), ("total", 5))
    conn = http.client.HTTPConnection("127.0.0.1", p)
    conn.request("POST", path, json.dumps({"aggregate": [{"name": "s", "op": "sum", "path": "total"}]}), {"Content-Type": "application/json"})
    want("whole numbers", f'"s":{sum(d["total"] for d in orders)}}}'.encode() in conn.getresponse().read(), True)
    conn.close()
    for bad in [{"group_by": []}, {"group_by": ["tags[]"]}, {"aggregate": [{"name": "x", "op": "sum"}]}, {"aggregate": [{"name": "x", "op": "count"}] * 2}, {"group_by": ["a"], "order_by": {"path": "b"}}]:
        want(f"{bad}", call(p, "POST", path, bad)[0], 400)

    # More different values than fit into memory.
    call(p, "POST", "/collections", {"name": "wide", "partition_key": "pk", "exclude": ["t"]})
    for i in range(45):
        want("wide", call(p, "POST", "/collections/wide/docs", {"id": f"{i}", "pk": f"p{i}", "t": f"{i}" + "x" * 1_000_000})[0], 201)
    status, data, _ = call(p, "POST", "/collections/wide/query", {"group_by": ["t"]})
    want("too many groups", (status, "too much memory" in data["error"]["message"]), (400, True))
    want("longest text", len(call(p, "POST", "/collections/wide/query", {"aggregate": [{"name": "m", "op": "max", "path": "t"}]})[1]["groups"][0]["values"]["m"]), 1_000_001)

    # A page ends early if its groups are large, here because of the name of the field.
    field = "f" * 900_000
    call(p, "POST", "/collections", {"name": "names", "partition_key": "pk"})
    for i in range(15):
        want("names", call(p, "POST", "/collections/names/docs", {"id": f"{i}", "pk": f"p{i}", field: i})[0], 201)
    status, data, _ = call(p, "POST", "/collections/names/query", {"group_by": [field], "limit": 1000})
    want("large page", (status, len(data["groups"]), data["continuation"] is None), (200, 10, False))
    want("large groups", [g["group"][field] for g in query_all(p, "names", "groups", group_by=[field])], list(range(15)))
    want("clean exit", s.stop(), 0)


def functions():
    folder = new_folder("bbank-e2e-")
    s = Server(folder, "--partitions", "4", "--durability", "async")
    p = s.port
    c = lambda *a, **kw: call(p, *a, **kw)

    want("Collection", c("POST", "/collections", {"name": "customers", "partition_key": "city", "exclude": ["note"]})[0], 201)
    want("duplicate", c("POST", "/collections", {"name": "customers", "partition_key": "x"})[0], 409)
    want("Name", c("POST", "/collections", {"name": "a/b", "partition_key": "x"})[0], 400)
    want("no partition key", c("POST", "/collections", {"name": "b"})[0], 400)
    want("list", [x["name"] for x in c("GET", "/collections")[1]["collections"]], ["customers"])
    want("definition", c("GET", "/collections/customers")[1], {"name": "customers", "partition_key": "city", "exclude": ["note"], "ttl": 0})
    want("unknown", c("GET", "/collections/nothing")[0], 404)

    docs = "/collections/customers/docs"
    status, made, headers = c("POST", docs, {"city": "Zürich", "name": "Ada"})
    want("generated id", (status, len(made["id"])), (201, 36))
    want("ETag header", headers["ETag"], f'"{made["_etag"]}"')
    odd = " !\"$%&'()*+,-.0:;<=>@[]^_`{|}~ü€😀"
    at = f"{docs}/{quote(odd, safe='')}?pk={quote('Bad Zürich+1')}"
    status, one, _ = c("PUT", at, {"city": "Bad Zürich+1", "age": 30, "tags": ["x", "y"], "note": "n"})
    want("upsert new", (status, one["id"]), (201, odd))
    status, doc, headers = c("GET", at)
    want("read", doc, {"_etag": one["_etag"], "id": odd, "city": "Bad Zürich+1", "age": 30, "tags": ["x", "y"], "note": "n"})
    want("304", c("GET", at, headers={"If-None-Match": headers["ETag"]})[0], 304)
    want("wrong partition key", c("GET", f"{docs}/{quote(odd, safe='')}?pk=x")[0], 404)
    want("read, foreign host", c("GET", at, headers={"Host": "evil.example:80"})[0], 403)
    want("read, wrong consistency", c("GET", at, headers={"Consistency": "maybe"})[0], 400)
    want("read, session", c("GET", at, headers={"Consistency": "session", "Session-Token": headers["Session-Token"]})[0], 200)
    want("read, broken token", c("GET", at, headers={"Consistency": "session", "Session-Token": "x"})[0], 400)
    want("read, unknown collection", c("GET", "/collections/nothing/docs/x?pk=x")[0], 404)
    want("no pk", c("GET", f"{docs}/x")[0], 400)
    want("409", c("POST", docs, {"id": odd, "city": "Bad Zürich+1"})[0], 409)
    want("Absent", c("PUT", at, doc, headers={"If-None-Match": "*"})[0], 412)
    doc["age"] = 31
    status, two, _ = c("PUT", at, doc, headers={"If-Match": headers["ETag"]})
    want("If-Match", status, 200)
    want("stale", c("PUT", at, doc, headers={"If-Match": headers["ETag"]})[0], 412)
    want("stale delete", c("DELETE", at, headers={"If-Match": headers["ETag"]})[0], 412)
    want("delete", c("DELETE", at, headers={"If-Match": f'"{two["_etag"]}"'})[0], 204)
    want("gone", c("GET", at)[0], 404)

    ops = [{"op": "create", "document": {"id": f"d{i:03}", "city": "Bonn", "n": i, "note": i}} for i in range(500)]
    want("Batch", c("POST", "/collections/customers/batch", {"partition_key": "Bonn", "operations": ops})[0], 200)
    status, data, _ = c("POST", "/collections/customers/batch", {"partition_key": "Bonn", "operations": [
        {"op": "delete", "id": "d000"}, {"op": "replace", "document": {"id": "missing", "city": "Bonn"}}]})
    want("batch fails", (status, data["error"]["operation"]), (404, 1))
    want("nothing deleted", c("GET", docs + "/d000?pk=Bonn")[0], 200)
    status, data, _ = c("POST", "/collections/customers/query", {"partition_key": "Bonn", "filter": [{"path": "n", "op": "=", "value": 7}]})
    want("Index", (data["stats"]["index"], data["stats"]["documents_read"], len(data["documents"])), ("n", 1, 1))
    status, data, _ = c("POST", "/collections/customers/query", {"filter": [{"path": "note", "op": "=", "value": 7}]})
    want("no index", (data["stats"]["index"], len(data["documents"])), (None, 1))
    got = query_all(p, "customers", filter=[{"path": "n", "op": ">=", "value": 100}], order_by={"path": "n", "direction": "desc"}, limit=33)
    want("sorted paging", [d["n"] for d in got], list(range(499, 99, -1)))
    want("page through everything", len(query_all(p, "customers", limit=7)), 501)

    for label, args, kw, status in [
        ("broken JSON", ("POST", docs, "{"), {}, 400),
        ("wrong type", ("POST", docs, "{}"), {"headers": {"Content-Type": "text/plain"}}, 415),
        ("foreign host", ("GET", "/collections"), {"headers": {"Host": "evil.example:80"}}, 403),
        ("Route", ("GET", "/nothing"), {}, 404),
        ("method", ("PATCH", "/collections"), {}, 405),
        ("too large", ("POST", docs, {"id": "g", "city": "x", "t": "x" * 1_100_000}), {}, 413),
        ("deep", ("POST", docs, "[" * 5000), {}, 400),
        ("number", ("POST", docs, '{"id":"z","city":"x","n":1e999}'), {}, 201),
        ("not UTF-8", ("POST", docs, b'{"id":"\xff","city":"x"}'), {}, 400),
        ("Operation", ("POST", "/collections/customers/batch", {"partition_key": "x", "operations": [1]}), {}, 400),
    ]:
        want(label, c(*args, **kw)[0], status)
    want("still alive", c("GET", "/health")[0], 200)
    want("large document", c("POST", docs, {"id": "g", "city": "x", "t": "x" * 1_000_000})[0], 201)
    want("read large", len(c("GET", docs + "/g?pk=x")[1]["t"]), 1_000_000)

    for bad in ["a/b", "a\\b", "a?", "a#", "a.", "a ", "a\n", "", "x" * 256]:
        want(f"id {bad!r}", c("POST", docs, {"id": bad, "city": "x"})[0], 400)
    want("delete", c("DELETE", "/collections/customers")[0], 204)
    want("gone", c("POST", "/collections/customers/query", {})[0], 404)
    want("clean exit", s.stop(), 0)
    s = Server(folder)
    want("gone after restart", call(s.port, "GET", "/collections")[1], {"collections": []})
    s.stop()


def many_readers():
    """Reads while others write. Nobody may see an older version than one that was confirmed before."""
    folder, auth = new_folder("bbank-readers-"), {"Authorization": "Bearer secret"}
    s = Server(folder, "--durability", "async", key="secret")
    want("collection", call(s.port, "POST", "/collections", {"name": "c", "partition_key": "pk"}, auth)[0], 201)
    path = "/collections/c/docs/{0}?pk=p{0}"
    for key in (None, "", "Bearer ", "Bearer secre", "Bearer secret2", "secret"):
        want(f"key {key!r}", call(s.port, "GET", path.format(0), headers={"Authorization": key} if key is not None else {})[0], 401)
    # A second server must not end up on the same port.
    other = subprocess.run([BINARY, "--data", folder + "/other", "--port", str(s.port)], capture_output=True, text=True, timeout=60)
    want("port in use", (other.returncode, "Cannot open port" in other.stderr), (2, True))

    confirmed, stop, errors, reads = [0] * 8, threading.Event(), [], []

    def guarded(job, *args):
        try:
            job(http.client.HTTPConnection("127.0.0.1", s.port, timeout=20), *args)
        except BaseException as e:
            errors.append(repr(e))

    def write(conn, k):
        n = 0
        while not stop.is_set():
            n += 1
            # Sometimes large, so that some documents have to be read from disk.
            want("write", request(conn, "PUT", path.format(k), {"id": str(k), "pk": f"p{k}", "n": n, "fill": "f" * (n % 7 * 9000)}, auth)[0] in (200, 201), True)
            confirmed[k] = n

    def read(conn, r):
        count = 0
        while not stop.is_set():
            k = (r + count) % len(confirmed)
            least = confirmed[k]
            status, doc, _ = request(conn, "GET", path.format(k), headers=auth)
            if least:
                want("read", (status, status == 200 and doc["n"] >= least and len(doc["fill"]) == doc["n"] % 7 * 9000), (200, True))
            count += 1
        reads.append(count)

    threads = [threading.Thread(target=guarded, args=(write, k), daemon=True) for k in range(len(confirmed))]
    threads += [threading.Thread(target=guarded, args=(read, r), daemon=True) for r in range(24)]
    for t in threads:
        t.start()
    time.sleep(4)
    stop.set()
    for t in threads:
        t.join()
    want("errors", errors, [])
    want("clean exit", s.stop(), 0)
    return f"({sum(reads)} reads, {sum(confirmed)} writes)"


def crash(durability):
    """Kills the server in the middle of writing. Everything confirmed must be there afterwards, with a matching index."""
    data = new_folder("bbank-crash-")
    known, unsure, lock = {}, {}, threading.Lock()
    for round_no in range(3):
        s = Server(data, "--durability", durability)
        if round_no == 0:
            call(s.port, "POST", "/collections", {"name": "c", "partition_key": "pk"})
        check_state(s.port, known, unsure)

        def writer(w):
            conn = http.client.HTTPConnection("127.0.0.1", s.port, timeout=10)
            n = 0
            while True:
                n += 1
                key = (f"p{w}", f"{n % 40}")
                stamp = round_no * 1_000_000 + n
                delete = n % 7 == 0
                path = f"/collections/c/docs/{key[1]}?pk={key[0]}"
                with lock:
                    unsure[key] = None if delete else stamp
                try:
                    if delete:
                        status = request(conn, "DELETE", path)[0]
                    else:
                        status = request(conn, "PUT", path, {"id": key[1], "pk": key[0], "stamp": stamp, "fill": "f" * (n % 3000)})[0]
                except (OSError, http.client.HTTPException):
                    return
                if status not in (200, 201, 204, 404):
                    raise SystemExit(f"ERROR while writing: {status}")
                with lock:
                    known[key] = unsure.pop(key)

        threads = [threading.Thread(target=writer, args=(w,)) for w in range(24)]
        for t in threads:
            t.start()
        time.sleep(2)
        s.stop(signal.SIGKILL)
        for t in threads:
            t.join()
    s = Server(data)
    check_state(s.port, known, unsure)
    s.stop()
    return len(known)


def check_state(port, known, unsure):
    docs = query_all(port, "c", limit=1000)
    found = {(d["pk"], d["id"]): d["stamp"] for d in docs}
    want("no duplicates", len(found), len(docs))
    # Unconfirmed changes may or may not have arrived; from then on the state found counts.
    for key, stamp in list(unsure.items()):
        if found.get(key) not in (stamp, known.get(key)):
            raise SystemExit(f"ERROR {key}: {found.get(key)} is neither {stamp} nor {known.get(key)}")
        known[key] = found.get(key)
    unsure.clear()
    want("confirmed data is there", found, {k: v for k, v in known.items() if v is not None})
    indexed = query_all(port, "c", filter=[{"path": "stamp", "op": ">", "value": 0}], limit=1000)
    want("index matches", sorted((d["pk"], d["id"], d["stamp"]) for d in indexed), sorted((k[0], k[1], v) for k, v in found.items()))


def tool(port, *args, key=None):
    """Runs `bbank backup` or `bbank restore`. Returns exit code and message."""
    env = {**os.environ, "BLOODBANK_KEY": key} if key else None
    r = subprocess.run([BINARY, *args, "--server", f"127.0.0.1:{port}"], capture_output=True, text=True, timeout=120, env=env)
    return r.returncode, r.stderr.strip()


def backup():
    """Saves a database while clients write to it and loads the file into another one."""
    folder = new_folder("bbank-backup-")
    file = f"{folder}/db.backup"
    s = Server(f"{folder}/a", "--partitions", "8", "--durability", "async")
    p = s.port
    want("empty backup", tool(p, "backup", f"{folder}/empty")[0], 0)
    call(p, "POST", "/collections", {"name": "c", "partition_key": "pk", "exclude": ["fill"]})
    call(p, "POST", "/collections", {"name": "t", "partition_key": "pk", "ttl": 3600})
    odd = ' {"id": "ü 😀", "pk": "\\u0000/", "big": 12345678901234567890, "n": 1.0, "e": 1e999, "l": [], "o": {}}'
    want("odd document", call(p, "POST", "/collections/c/docs", odd.encode())[0], 201)
    for k in range(40):
        ops = [{"op": "create", "document": {"id": f"{i}", "pk": f"k{k}", "n": i, "fill": "f" * (i * 37 % 3000)}} for i in range(500)]
        want("fill", call(p, "POST", "/collections/c/batch", {"partition_key": f"k{k}", "operations": ops})[0], 200)
    want("fill t", call(p, "POST", "/collections/t/docs", {"id": "1", "pk": "x"})[0], 201)

    # Every batch sets both documents to the same number. They must not differ in the backup.
    stop, rounds = threading.Event(), []

    def writer(w):
        conn, n = http.client.HTTPConnection("127.0.0.1", p, timeout=10), 0
        while not stop.is_set():
            n += 1
            ops = [{"op": "upsert", "document": {"id": i, "pk": f"w{w}", "n": n}} for i in ("0", "zz")]
            want("write", request(conn, "POST", "/collections/c/batch", {"partition_key": f"w{w}", "operations": ops})[0], 200)
        rounds.append(n)

    threads = [threading.Thread(target=writer, args=(w,), daemon=True) for w in range(8)]
    for t in threads:
        t.start()
    time.sleep(0.3)
    result = tool(p, "backup", file)
    stop.set()
    for t in threads:
        t.join()
    want("backup", result[0], 0)
    want("rights", os.stat(file).st_mode & 0o777, 0o600)
    want("nothing left over", sorted(os.listdir(folder)), ["a", "db.backup", "empty"])
    want("existing file", (tool(p, "backup", file)[0], "already exists" in tool(p, "backup", file)[1]), (2, True))
    want("into the same database", "already has" in tool(p, "restore", file)[1], True)

    b = Server(f"{folder}/b", "--partitions", "3", "--durability", "async")
    raw = open(file, "rb").read()
    middle = len(raw) // 2
    for name, bad in [("cut", raw[:middle]), ("cut line", raw[:raw.rindex(b"{")]), ("flipped", raw[:middle] + bytes([raw[middle] ^ 1]) + raw[middle + 1:]), ("other", b"{}\n"), ("none", b"")]:
        with open(f"{folder}/bad", "wb") as f:
            f.write(bad)
        want(f"damaged ({name})", tool(b.port, "restore", f"{folder}/bad")[0], 2)
    want("nothing happened", call(b.port, "GET", "/collections")[1], {"collections": []})
    code, message = tool(b.port, "restore", file)
    want("restore", (code, message), (0, f"bloodbank: Restored {result[1].split()[2]} documents."))
    want("collections", call(b.port, "GET", "/collections")[1], call(p, "GET", "/collections")[1])

    def documents(port, coll):
        return {(d["pk"], d["id"]): {k: v for k, v in d.items() if k != "_etag"} for d in query_all(port, coll, limit=1000)}

    old, new = documents(p, "c"), documents(b.port, "c")
    for w in range(8):
        pair = [new.pop((f"w{w}", i), {"n": 0})["n"] for i in ("0", "zz")]
        want("batches are whole", pair[0], pair[1])
        old.pop((f"w{w}", "0")), old.pop((f"w{w}", "zz"))
    want("same documents", new == old and len(new), 20001)
    for port in (p, b.port):
        conn = http.client.HTTPConnection("127.0.0.1", port)
        conn.request("GET", f"/collections/c/docs/{quote(json.loads(odd)['id'])}?pk=%00/")
        body = conn.getresponse().read()
        want("numbers stay as they are", b"12345678901234567890" in body and b"1e999" in body, True)
        conn.close()
    want("index", len(query_all(b.port, "c", filter=[{"path": "n", "op": "=", "value": 7}])), 40)
    want("expiry", len(query_all(b.port, "t")), 1)
    want("wrong task", tool(p, "backup")[0], 2)
    s.stop()
    b.stop()
    return f"({len(raw) // 1_000_000} MB, {sum(rounds)} batches written meanwhile)"


if __name__ == "__main__":
    # Independent of each other, hence at the same time.
    failed = []

    def guarded(name, job):
        try:
            print(name, "ok", job() or "", flush=True)
        except BaseException as e:
            failed.append(name)
            print(name, "FAILED:", repr(e), flush=True)

    jobs = [("features", functions), ("readers", many_readers), ("aggregates", aggregates), ("backup", backup), ("crash stable", lambda: crash("stable")), ("crash ordered", lambda: crash("ordered"))]
    threads = [threading.Thread(target=guarded, args=j) for j in jobs]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    tidy(failed)
    sys.exit(1 if failed else 0)
