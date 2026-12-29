"""Runs a real cluster under load, adds a server, kills another one and splits a partition. Records what happens.

    python3 docs/demo/record.py ./bbank recording.json
"""
import http.client
import json
import multiprocessing
import os
import pathlib
import signal
import subprocess
import sys
import tempfile
import threading
import time

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[2] / "tests"))
from e2e import free_port, request  # noqa: E402

BINARY, OUT = os.path.abspath(sys.argv[1]), sys.argv[2]
LENGTH, PROCESSES, THREADS = 20.0, 6, 24
KEY = {"Authorization": "Bearer demo"}
folder = tempfile.mkdtemp(prefix="bbank-demo-")
ports = [free_port() for _ in range(4)]
peer_ports = [free_port() for _ in range(4)]
peers = ",".join(f"127.0.0.1:{p}" for p in peer_ports[:3])
servers = [None] * 4


def start(i):
    servers[i] = subprocess.Popen(
        [BINARY, "--data", f"{folder}/d{i}", "--port", str(ports[i]), "--peers", peers, "--id", str(i), "--peer-port", str(peer_ports[i]), "--partitions", "6"],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env={**os.environ, "BLOODBANK_KEY": "demo"})


def call(i, *args, timeout=8, **kw):
    conn = http.client.HTTPConnection("127.0.0.1", ports[i], timeout=timeout)
    try:
        return request(conn, *args, headers=KEY, **kw)
    finally:
        conn.close()


def until(check, seconds=60):
    end = time.time() + seconds
    while time.time() < end:
        try:
            if check():
                return
        except (OSError, http.client.HTTPException, KeyError, TypeError):
            pass
        time.sleep(0.1)
    raise SystemExit("the cluster does not get ready")


for i in range(3):
    start(i)
until(lambda: call(0, "POST", "/collections", {"name": "orders", "partition_key": "customer"})[0] in (201, 409))
until(lambda: all(p["leader"] is not None for i in range(3) for p in call(i, "GET", "/status")[1]["partitions"]))

zero = time.time() + 1.5
confirmed, errors, states, events = [], [], [], []
now = lambda: time.time() - zero


def writer(w):
    """Every document is new and sent once, so nothing hides behind a retry."""
    n, target, conn = 0, w % 3, None
    while now() < LENGTH:
        n += 1
        doc = {"id": f"{w}-{n}", "customer": f"c{(w * 7919 + n) % 997}", "n": n}
        try:
            conn = conn or http.client.HTTPConnection("127.0.0.1", ports[target], timeout=8)
            status = request(conn, "POST", "/collections/orders/docs", doc, headers=KEY)[0]
        except (OSError, http.client.HTTPException):
            status, conn, target = 0, None, (target + 1) % 3
        if status == 201:
            confirmed.append((now(), doc["customer"], doc["id"]))
        else:
            errors.append((now(), status))
            time.sleep(0.02)


def watcher():
    while now() < LENGTH:
        t = now()
        for i in range(4):
            if servers[i] and servers[i].poll() is None:
                try:
                    d = call(i, "GET", "/status", timeout=1)[1]
                    states.append((t, i, [(p["id"], p["leader"], p["servers"]) for p in d["partitions"]]))
                except (OSError, http.client.HTTPException, KeyError, TypeError):
                    pass
        time.sleep(0.1)


def at(t, name, action):
    time.sleep(max(0, t - now()))
    action()
    events.append((now(), name))


def client(number, results):
    """One process with many connections. A single one would be the bottleneck."""
    threads = [threading.Thread(target=writer, args=(number * THREADS + k,)) for k in range(THREADS)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    results.put((confirmed, errors))


fork = multiprocessing.get_context("fork")
results = fork.Queue()
clients = [fork.Process(target=client, args=(k, results)) for k in range(PROCESSES)]
for c in clients:
    c.start()
watching = threading.Thread(target=watcher)
watching.start()
def grow():
    until(lambda: call(0, "POST", "/cluster/servers", {"host": "127.0.0.1", "port": peer_ports[3]})[0] == 201)
    start(3)
    until(lambda: call(0, "POST", "/cluster/rebalance")[0] == 202)


at(2.5, "add", grow)
at(6.0, "kill", lambda: (servers[1].send_signal(signal.SIGKILL), servers[1].wait()))
at(10.0, "restart", lambda: start(1))
at(13.0, "split", lambda: until(lambda: call(0, "POST", "/cluster/partitions/0/split")[0] == 202))
for _ in clients:
    done = results.get()
    confirmed += done[0]
    errors += done[1]
for c in clients:
    c.join()
watching.join()
confirmed.sort()

# Every confirmed document has to be there, exactly once.
found, token = [], None
while True:
    status, data, _ = call(0, "POST", "/collections/orders/query", {"limit": 1000, "continuation": token}, timeout=20)
    if status in (503, 504):
        time.sleep(0.2)
        continue
    found += [(d["customer"], d["id"]) for d in data["documents"]]
    token = data["continuation"]
    if token is None:
        break
want = {(c, i) for _, c, i in confirmed}
missing, twice = len(want - set(found)), len(found) - len(set(found))
for s in servers:
    s.terminate()
    s.wait(20)
json.dump({"length": LENGTH, "confirmed": [round(c[0], 3) for c in confirmed], "errors": errors, "states": states, "events": events,
           "missing": missing, "twice": twice, "clients": PROCESSES * THREADS}, open(OUT, "w"))
print(f"{len(confirmed)} confirmed, {len(errors)} errors, {missing} missing, {twice} twice, events {events}")
subprocess.run(["rm", "-rf", folder])
