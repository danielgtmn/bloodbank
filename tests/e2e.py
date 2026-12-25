"""Prüft den gebauten Server über HTTP von Anfang bis Ende, auch nach `kill -9`.

    python3 tests/e2e.py ./bbank
"""
import http.client
import json
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
from urllib.parse import quote

BINARY = sys.argv[1]


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class Server:
    def __init__(self, data, *args):
        self.port = free_port()
        self.process = subprocess.Popen([BINARY, "--data", data, "--port", str(self.port), *args], stderr=subprocess.PIPE, text=True)
        for _ in range(200):
            try:
                if call(self.port, "GET", "/health")[0] == 200:
                    return
            except OSError:
                if self.process.poll() is not None:
                    raise SystemExit("Server startet nicht: " + self.process.stderr.read())
                time.sleep(0.05)
        raise SystemExit("Server antwortet nicht")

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
        raise SystemExit(f"FEHLER {label}: {got!r} statt {expected!r}")


def query_all(port, coll, **q):
    docs, token = [], None
    while True:
        status, data, _ = call(port, "POST", f"/collections/{coll}/query", {**q, "continuation": token})
        want("Abfrage", status, 200)
        docs += data["documents"]
        token = data["continuation"]
        if token is None:
            return docs


def functions():
    folder = tempfile.mkdtemp(prefix="bbank-e2e-")
    s = Server(folder, "--partitions", "4", "--durability", "async")
    p = s.port
    c = lambda *a, **kw: call(p, *a, **kw)

    want("Collection", c("POST", "/collections", {"name": "kunden", "partition_key": "stadt", "exclude": ["notiz"]})[0], 201)
    want("doppelt", c("POST", "/collections", {"name": "kunden", "partition_key": "x"})[0], 409)
    want("Name", c("POST", "/collections", {"name": "a/b", "partition_key": "x"})[0], 400)
    want("ohne Partition Key", c("POST", "/collections", {"name": "b"})[0], 400)
    want("Liste", [x["name"] for x in c("GET", "/collections")[1]["collections"]], ["kunden"])
    want("Angaben", c("GET", "/collections/kunden")[1], {"name": "kunden", "partition_key": "stadt", "exclude": ["notiz"]})
    want("unbekannt", c("GET", "/collections/nix")[0], 404)

    docs = "/collections/kunden/docs"
    status, made, headers = c("POST", docs, {"stadt": "Köln", "name": "Ada"})
    want("erzeugte ID", (status, len(made["id"])), (201, 36))
    want("ETag-Kopf", headers["ETag"], f'"{made["_etag"]}"')
    odd = " !\"$%&'()*+,-.0:;<=>@[]^_`{|}~ü€😀"
    at = f"{docs}/{quote(odd, safe='')}?pk={quote('Bad Köln+1')}"
    status, one, _ = c("PUT", at, {"stadt": "Bad Köln+1", "alter": 30, "tags": ["x", "y"], "notiz": "n"})
    want("Upsert neu", (status, one["id"]), (201, odd))
    status, doc, headers = c("GET", at)
    want("lesen", doc, {"_etag": one["_etag"], "id": odd, "stadt": "Bad Köln+1", "alter": 30, "tags": ["x", "y"], "notiz": "n"})
    want("304", c("GET", at, headers={"If-None-Match": headers["ETag"]})[0], 304)
    want("falscher Partition Key", c("GET", f"{docs}/{quote(odd, safe='')}?pk=x")[0], 404)
    want("ohne pk", c("GET", f"{docs}/x")[0], 400)
    want("409", c("POST", docs, {"id": odd, "stadt": "Bad Köln+1"})[0], 409)
    want("Absent", c("PUT", at, doc, headers={"If-None-Match": "*"})[0], 412)
    doc["alter"] = 31
    status, two, _ = c("PUT", at, doc, headers={"If-Match": headers["ETag"]})
    want("If-Match", status, 200)
    want("veraltet", c("PUT", at, doc, headers={"If-Match": headers["ETag"]})[0], 412)
    want("veraltet löschen", c("DELETE", at, headers={"If-Match": headers["ETag"]})[0], 412)
    want("löschen", c("DELETE", at, headers={"If-Match": f'"{two["_etag"]}"'})[0], 204)
    want("weg", c("GET", at)[0], 404)

    ops = [{"op": "create", "document": {"id": f"d{i:03}", "stadt": "Bonn", "n": i, "notiz": i}} for i in range(500)]
    want("Batch", c("POST", "/collections/kunden/batch", {"partition_key": "Bonn", "operations": ops})[0], 200)
    status, data, _ = c("POST", "/collections/kunden/batch", {"partition_key": "Bonn", "operations": [
        {"op": "delete", "id": "d000"}, {"op": "replace", "document": {"id": "fehlt", "stadt": "Bonn"}}]})
    want("Batch scheitert", (status, data["error"]["operation"]), (404, 1))
    want("nichts gelöscht", c("GET", docs + "/d000?pk=Bonn")[0], 200)
    status, data, _ = c("POST", "/collections/kunden/query", {"partition_key": "Bonn", "filter": [{"path": "n", "op": "=", "value": 7}]})
    want("Index", (data["stats"]["index"], data["stats"]["documents_read"], len(data["documents"])), ("n", 1, 1))
    status, data, _ = c("POST", "/collections/kunden/query", {"filter": [{"path": "notiz", "op": "=", "value": 7}]})
    want("ohne Index", (data["stats"]["index"], len(data["documents"])), (None, 1))
    got = query_all(p, "kunden", filter=[{"path": "n", "op": ">=", "value": 100}], order_by={"path": "n", "direction": "desc"}, limit=33)
    want("sortiert blättern", [d["n"] for d in got], list(range(499, 99, -1)))
    want("alles blättern", len(query_all(p, "kunden", limit=7)), 501)

    for label, args, kw, status in [
        ("kaputtes JSON", ("POST", docs, "{"), {}, 400),
        ("falscher Typ", ("POST", docs, "{}"), {"headers": {"Content-Type": "text/plain"}}, 415),
        ("fremder Host", ("GET", "/collections"), {"headers": {"Host": "evil.example:80"}}, 403),
        ("Route", ("GET", "/nix"), {}, 404),
        ("Methode", ("PATCH", "/collections"), {}, 405),
        ("zu groß", ("POST", docs, {"id": "g", "stadt": "x", "t": "x" * 1_100_000}), {}, 413),
        ("tief", ("POST", docs, "[" * 5000), {}, 400),
        ("Zahl", ("POST", docs, '{"id":"z","stadt":"x","n":1e999}'), {}, 201),
        ("kein UTF-8", ("POST", docs, b'{"id":"\xff","stadt":"x"}'), {}, 400),
        ("Operation", ("POST", "/collections/kunden/batch", {"partition_key": "x", "operations": [1]}), {}, 400),
    ]:
        want(label, c(*args, **kw)[0], status)
    want("lebt noch", c("GET", "/health")[0], 200)
    want("großes Dokument", c("POST", docs, {"id": "g", "stadt": "x", "t": "x" * 1_000_000})[0], 201)
    want("groß lesen", len(c("GET", docs + "/g?pk=x")[1]["t"]), 1_000_000)

    for bad in ["a/b", "a\\b", "a?", "a#", "a.", "a ", "a\n", "", "x" * 256]:
        want(f"ID {bad!r}", c("POST", docs, {"id": bad, "stadt": "x"})[0], 400)
    want("löschen", c("DELETE", "/collections/kunden")[0], 204)
    want("weg", c("POST", "/collections/kunden/query", {})[0], 404)
    want("sauber beendet", s.stop(), 0)
    s = Server(folder)
    want("nach Neustart weg", call(s.port, "GET", "/collections")[1], {"collections": []})
    s.stop()


def crash(durability):
    """Tötet den Server mitten im Schreiben. Alles Bestätigte muss danach da sein, mit passendem Index."""
    data = tempfile.mkdtemp(prefix="bbank-crash-")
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
                    raise SystemExit(f"FEHLER beim Schreiben: {status}")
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
    want("keine Doppelten", len(found), len(docs))
    # Unbestätigte Änderungen dürfen angekommen sein oder nicht, danach gilt der gefundene Stand.
    for key, stamp in list(unsure.items()):
        if found.get(key) not in (stamp, known.get(key)):
            raise SystemExit(f"FEHLER {key}: {found.get(key)} ist weder {stamp} noch {known.get(key)}")
        known[key] = found.get(key)
    unsure.clear()
    want("Bestätigtes ist da", found, {k: v for k, v in known.items() if v is not None})
    indexed = query_all(port, "c", filter=[{"path": "stamp", "op": ">", "value": 0}], limit=1000)
    want("Index passt", sorted((d["pk"], d["id"], d["stamp"]) for d in indexed), sorted((k[0], k[1], v) for k, v in found.items()))


if __name__ == "__main__":
    # Unabhängig voneinander, darum gleichzeitig.
    failed = []

    def guarded(name, job):
        try:
            print(name, "ok", job() or "", flush=True)
        except BaseException as e:
            failed.append(name)
            print(name, "GESCHEITERT:", repr(e), flush=True)

    jobs = [("Funktionen", functions), ("Absturz stable", lambda: crash("stable")), ("Absturz ordered", lambda: crash("ordered"))]
    threads = [threading.Thread(target=guarded, args=j) for j in jobs]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    sys.exit(1 if failed else 0)
