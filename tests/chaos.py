"""Tests a cluster of three real processes while servers are killed, frozen and cut off.

    python3 tests/chaos.py ./bbank [seconds [job]]

Every key has exactly one writer with increasing numbers. For every strong read this determines the lowest
and highest value it may see, no matter which server answers.
"""
import atexit
import base64
import concurrent.futures
import http.client
import http.server
import json
import os
import random
import select
import signal
import socket
import struct
import subprocess
import sys
import threading
import time

from e2e import free_port, new_folder, request, tidy

BINARY = os.path.abspath(sys.argv[1])
SECONDS = float(sys.argv[2]) if len(sys.argv) > 2 else 30

# Seconds. A machine that does a lot of other things at the same time has to manage it as well.
LONGEST_WAIT = 3


class Network:
    """Relays between the servers and can cut one off from the others without breaking a connection."""

    def __init__(self, size):
        self.cut = None
        self.listeners = [socket.create_server(("127.0.0.1", 0)) for _ in range(size)]
        self.ports = [s.getsockname()[1] for s in self.listeners]
        self.real = [free_port() for _ in range(size)]
        for to in range(size):
            threading.Thread(target=self.accept, args=(to,), daemon=True).start()

    def accept(self, to):
        while True:
            conn, _ = self.listeners[to].accept()
            threading.Thread(target=self.forward, args=(conn, to), daemon=True).start()

    def forward(self, conn, to):
        try:
            with conn, socket.create_connection(("127.0.0.1", self.real[to]), timeout=2) as out:
                # The first frame names the sender: length, checksum, kind, key, number.
                head = b""
                while len(head) < 13 or len(head) < 21 + int.from_bytes(head[9:13], "big"):
                    part = conn.recv(4096)
                    if not part:
                        return
                    head += part
                at = 13 + int.from_bytes(head[9:13], "big")
                sender = int.from_bytes(head[at:at + 8], "big")
                pending = head
                while True:
                    while self.cut in (sender, to):
                        if self.gone(conn):
                            return
                        time.sleep(0.02)
                    out.sendall(pending)
                    pending = conn.recv(262144)
                    if not pending:
                        return
        except OSError:
            pass

    def gone(self, conn):
        ready, _, _ = select.select([conn], [], [], 0)
        return bool(ready) and conn.recv(1, socket.MSG_PEEK) == b""


class Cluster:
    def __init__(self, partitions=4, size=3, read_only=0, later=0):
        self.folder = new_folder("bbank-chaos-")
        self.ports = [free_port() for _ in range(size + later)]
        self.network = Network(size + later)
        self.peers = ",".join(f"127.0.0.1:{p}" + ("/read" if i >= size - read_only else "") for i, p in enumerate(self.network.ports[:size]))
        self.partitions = partitions
        self.running = [None] * (size + later)
        self.log = open(os.path.join(self.folder, "log"), "a")
        # A failed test must not leave its servers behind.
        atexit.register(lambda: [p.kill() for p in self.running if p and p.poll() is None])
        for i in range(size):
            self.start(i)

    def start(self, i):
        self.running[i] = subprocess.Popen(
            [BINARY, "--data", f"{self.folder}/d{i}", "--port", str(self.ports[i]), "--peers", self.peers, "--id", str(i), "--peer-port", str(self.network.real[i]), "--partitions", str(self.partitions)],
            stdout=subprocess.DEVNULL, stderr=self.log, env={**os.environ, "BLOODBANK_KEY": "secret"})

    def status(self, i):
        return self.call(i, "GET", "/status")[1]

    def leaders(self, i):
        d = self.status(i)
        return [p["leader"] for p in d["partitions"] + [d["collections"]]]

    def signal(self, i, sig):
        self.running[i].send_signal(sig)

    def call(self, i, *args, timeout=12, headers=None, **kw):
        conn = http.client.HTTPConnection("127.0.0.1", self.ports[i], timeout=timeout)
        try:
            conn.connect()
            # Close without TIME_WAIT. Otherwise the system runs out of ports after some 16,000 requests, and from
            # then on hardly any request would reach a server.
            conn.sock.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
            return request(conn, *args, headers={"Authorization": "Bearer secret", **(headers or {})}, **kw)
        finally:
            conn.close()

    def until(self, what, check, seconds=30):
        end = time.time() + seconds
        last = None
        while time.time() < end:
            try:
                last = check()
                if last is True:
                    return
            except (OSError, http.client.HTTPException) as e:
                last = repr(e)
            time.sleep(0.1)
        self.log.flush()
        state = [p.poll() if p else "none" for p in self.running]
        said = open(self.log.name).read()[-1500:]
        raise SystemExit(f"ERROR: {what} not reached after {seconds} s: {last}\nservers (None means running): {state}\n{said}")

    def close(self):
        for p in self.running:
            if p and p.poll() is None:
                p.send_signal(signal.SIGCONT)
                p.terminate()
        codes = [p.wait(20) for p in self.running if p]
        if any(codes):
            raise SystemExit(f"ERROR: servers exit with {codes}, see {self.folder}/log")


def everything(cluster, i, level, coll="c"):
    docs, token = {}, None
    while True:
        status, data, _ = cluster.call(i, "POST", f"/collections/{coll}/query", {"limit": 1000, "continuation": token}, headers={"Consistency": level})
        if status != 200:
            return status, data
        for d in data["documents"]:
            docs[d["pk"], d["id"]] = d
        token = data["continuation"]
        if token is None:
            return docs


def failures():
    """Kill, freeze and cut off servers in turn, never two at once."""
    c = Cluster()
    c.until("start", lambda: c.call(0, "POST", "/collections", {"name": "c", "partition_key": "pk"})[0] in (201, 409), seconds=120)
    stop = time.time() + SECONDS
    lock = threading.Lock()
    acked, tried, problems = {}, {}, []
    counts = {"written": 0, "read": 0, "unknown": 0, "refused": 0}
    keys = [(f"p{w}", str(k)) for w in range(12) for k in range(3)]

    def writer(w):
        n = 0
        while time.time() < stop and not problems:
            n += 1
            key = (f"p{w}", str(n % 3))
            with lock:
                tried[key] = n
            try:
                # Writers avoid a cut off server, otherwise they would all soon be stuck there.
                status = c.call(random.choice([i for i in range(3) if i != c.network.cut]), "PUT", f"/collections/c/docs/{key[1]}?pk={key[0]}", {"id": key[1], "pk": key[0], "n": n})[0]
            except (OSError, http.client.HTTPException):
                status = 504
            with lock:
                if status in (200, 201):
                    acked[key] = n
                    counts["written"] += 1
                elif status == 504:
                    counts["unknown"] += 1
                elif status == 503:
                    counts["refused"] += 1
                else:
                    problems.append(f"write returns {status}")

    def reader():
        while time.time() < stop and not problems:
            key = random.choice(keys)
            with lock:
                low = acked.get(key, 0)
            try:
                status, data, _ = c.call(random.randrange(3), "GET", f"/collections/c/docs/{key[1]}?pk={key[0]}")
            except (OSError, http.client.HTTPException):
                continue
            if status not in (200, 404):
                continue
            seen = data["n"] if status == 200 else 0
            with lock:
                counts["read"] += 1
                if not low <= seen <= tried.get(key, 0):
                    problems.append(f"{key}: read {seen}, confirmed was {low}, attempted {tried.get(key, 0)}")

    confirmed = []

    def inserter(w):
        """Never repeats a request. If a marker shows up twice, the servers have applied a change twice."""
        n = 0
        while time.time() < stop and not problems:
            n += 1
            marker = f"{w}-{n}"
            try:
                status = c.call(random.randrange(3), "POST", "/collections/once/docs", {"pk": f"q{n % 9}", "marker": marker})[0]
            except (OSError, http.client.HTTPException):
                continue
            if status == 201:
                with lock:
                    confirmed.append(marker)

    c.until("second collection", lambda: c.call(0, "POST", "/collections", {"name": "once", "partition_key": "pk"})[0] in (201, 409))
    threads = [threading.Thread(target=writer, args=(w,)) for w in range(12)] + [threading.Thread(target=reader) for _ in range(8)]
    threads += [threading.Thread(target=inserter, args=(w,)) for w in range(6)]
    for t in threads:
        t.start()
    rounds = 0
    while time.time() < stop - 4 and not problems:
        victim = random.randrange(3)
        if rounds % 3 == 0:
            c.signal(victim, signal.SIGKILL)
            c.running[victim].wait()
            time.sleep(random.uniform(0.2, 2.5))
            c.start(victim)
        elif rounds % 3 == 1:
            c.signal(victim, signal.SIGSTOP)
            time.sleep(random.uniform(1, 4))
            c.signal(victim, signal.SIGCONT)
        else:
            # Clients still reach it, and it may still believe it is in charge.
            c.network.cut = victim
            time.sleep(random.uniform(4, 5))
            c.network.cut = None
        rounds += 1
        time.sleep(random.uniform(0.5, 2))
    for t in threads:
        t.join()
    if problems:
        raise SystemExit(f"ERROR: {problems[:3]}")

    c.until("strong reads after the end", lambda: isinstance(everything(c, 0, "strong"), dict))
    final = everything(c, 0, "strong")
    for key, n in acked.items():
        seen = final.get(key, {"n": 0})["n"]
        if not n <= seen <= tried[key]:
            raise SystemExit(f"ERROR: {key} ends with {seen}, confirmed was {n}")
    markers = [d["marker"] for d in everything(c, 0, "strong", "once").values()]
    if len(markers) != len(set(markers)):
        raise SystemExit(f"ERROR: {len(markers) - len(set(markers))} inserts were applied twice")
    if not set(confirmed) <= set(markers) or len(confirmed) < 50:
        raise SystemExit(f"ERROR: {len(set(confirmed) - set(markers))} of {len(confirmed)} confirmed inserts are missing")
    counts["inserted once"] = len(confirmed)
    for i in range(3):
        c.until(f"server {i} in the same state", lambda: everything(c, i, "eventual") == final)
    c.close()
    if counts["written"] < 100 or counts["read"] < 100 or rounds < 4:
        raise SystemExit(f"ERROR: too little happened: {counts}, {rounds} failures")
    return f"{rounds} failures, {counts}"


def left_behind():
    """A server is missing for so long that the log has been compacted. It needs all the data."""
    c = Cluster(partitions=2)
    c.until("start", lambda: c.call(0, "POST", "/collections", {"name": "c", "partition_key": "pk"})[0] in (201, 409), seconds=120)
    c.call(0, "PUT", "/collections/c/docs/old?pk=p", {"id": "old", "pk": "p"})
    c.until("all have the beginning", lambda: ("p", "old") in everything(c, 2, "eventual"))
    c.signal(2, signal.SIGKILL)
    c.running[2].wait()
    fill = "x" * 1_000_000
    for i in range(90):
        c.until("writing with two servers", lambda: c.call(i % 2, "PUT", f"/collections/c/docs/d{i % 30}?pk=p", {"id": f"d{i % 30}", "pk": "p", "n": i, "t": fill})[0] in (200, 201))
    c.call(0, "DELETE", "/collections/c/docs/old?pk=p")
    c.start(2)
    final = everything(c, 0, "strong")
    if len(final) != 30:
        raise SystemExit(f"ERROR: {len(final)} instead of 30 documents")
    c.until("straggler in the same state", lambda: everything(c, 2, "eventual") == final)
    states = [f for p in range(2) for f in os.listdir(f"{c.folder}/d2/p{p}") if f.startswith("state-")]
    if all(s == "state-0" for s in states):
        raise SystemExit("ERROR: no data was transferred, the test checks nothing")
    # Afterwards it can also lead and write.
    c.signal(0, signal.SIGKILL)
    c.running[0].wait()
    c.until("writing after the change", lambda: c.call(2, "PUT", "/collections/c/docs/new?pk=p", {"id": "new", "pk": "p"})[0] in (200, 201))
    c.start(0)
    c.until("complete again", lambda: ("p", "new") in everything(c, 0, "eventual"))
    c.close()


def sessions_and_minority():
    """Read levels, and no confirmation without a majority."""
    c = Cluster(partitions=3)
    c.until("start", lambda: c.call(1, "POST", "/collections", {"name": "c", "partition_key": "pk"})[0] in (201, 409), seconds=120)
    token = ""
    for n in range(300):
        i = n % 3
        status, _, headers = c.call(i, "PUT", f"/collections/c/docs/a?pk=p{n % 7}", {"id": "a", "pk": f"p{n % 7}", "n": n}, headers={"Session-Token": token})
        if status not in (200, 201):
            raise SystemExit(f"ERROR: write returns {status}")
        token = headers["Session-Token"]
        status, doc, headers = c.call((n + 1) % 3, "GET", f"/collections/c/docs/a?pk=p{n % 7}", headers={"Consistency": "session", "Session-Token": token})
        if status != 200 or doc["n"] != n:
            raise SystemExit(f"ERROR: session sees {doc} instead of {n}")
        token = headers["Session-Token"]
    if c.call(0, "GET", "/collections", headers={"Authorization": "Bearer wrong"})[0] != 401:
        raise SystemExit("ERROR: wrong key accepted")
    # Collections are valid everywhere at once.
    for n in range(10):
        if c.call(n % 3, "POST", "/collections", {"name": f"x{n}", "partition_key": "pk"})[0] != 201:
            raise SystemExit("ERROR: creating a collection")
        if c.call((n + 1) % 3, "POST", f"/collections/x{n}/docs", {"id": "1", "pk": "p"})[0] != 201:
            raise SystemExit("ERROR: collection unknown on another server")
        if c.call((n + 2) % 3, "DELETE", f"/collections/x{n}")[0] != 204:
            raise SystemExit("ERROR: dropping a collection")
    for i in (0, 1):
        c.signal(i, signal.SIGKILL)
        c.running[i].wait()
    status, doc, _ = c.call(2, "GET", "/collections/c/docs/a?pk=p1", headers={"Consistency": "eventual"})
    if status != 200:
        raise SystemExit(f"ERROR: an eventual read without a majority returns {status}")
    results = [c.call(2, "PUT", "/collections/c/docs/b?pk=p1", {"id": "b", "pk": "p1"}, timeout=20)[0], c.call(2, "GET", "/collections/c/docs/a?pk=p1", timeout=20)[0]]
    if any(s not in (503, 504) for s in results):
        raise SystemExit(f"ERROR: confirmed without a majority: {results}")
    c.start(0)
    c.until("majority again", lambda: c.call(2, "PUT", "/collections/c/docs/b?pk=p1", {"id": "b", "pk": "p1"})[0] in (200, 201))
    c.start(1)
    c.until("all ready", lambda: c.call(1, "GET", "/health")[0] == 200)
    c.close()


def many_servers():
    """Five servers with a vote, each partition on three of them, plus a read-only copy of everything."""
    c = Cluster(partitions=5, size=6, read_only=1)
    c.until("start", lambda: c.call(5, "POST", "/collections", {"name": "c", "partition_key": "pk"})[0] in (201, 409), seconds=120)
    for n in range(120):
        status = c.call(n % 6, "PUT", f"/collections/c/docs/{n}?pk=p{n % 40}", {"id": str(n), "pk": f"p{n % 40}", "n": n})[0]
        if status != 201:
            raise SystemExit(f"ERROR: write returns {status}, {c.status(0)}")
    for i in range(6):
        if len(everything(c, i, "strong")) != 120:
            raise SystemExit(f"ERROR: server {i} does not see everything")
    c.signal(0, signal.SIGKILL)
    c.running[0].wait()
    c.until("all partitions after a failure", lambda: len(everything(c, 3, "strong")) == 120)
    # The read-only server answers from its own copy, even when it is cut off.
    c.until("copy complete", lambda: len(everything(c, 5, "eventual")) == 120)
    c.network.cut = 5
    if len(everything(c, 5, "eventual")) != 120:
        raise SystemExit("ERROR: read-only server needs the others")
    c.until("writes without the copy", lambda: c.call(2, "PUT", "/collections/c/docs/x?pk=p1", {"id": "x", "pk": "p1"})[0] in (200, 201))
    c.network.cut = None
    c.until("copy catches up", lambda: ("p1", "x") in everything(c, 5, "eventual"))
    leaders = c.leaders(5)
    if 5 in leaders:
        raise SystemExit(f"ERROR: a read-only server leads: {leaders}")
    c.start(0)
    c.until("all ready", lambda: c.call(0, "GET", "/health")[0] == 200)
    c.close()


def is_settled(status):
    # A server without a copy of a partition does not know its leader.
    return all(sorted(p["servers"]) == sorted(p["target"]) and not p["splitting"] and (p["leader"] is not None or status["server"] not in p["servers"])
               for p in status["partitions"] + [status["collections"]])


def growing_and_shrinking():
    """Starts with one server, then servers join and leave and partitions split and move, all under load."""
    c = Cluster(partitions=2, size=1, later=4)
    c.until("start", lambda: c.call(0, "POST", "/collections", {"name": "c", "partition_key": "pk"})[0] in (201, 409), seconds=120)
    c.call(0, "POST", "/collections", {"name": "fixed", "partition_key": "pk"})
    total = 400
    for n in range(total):
        if c.call(0, "PUT", f"/collections/fixed/docs/{n}?pk=k{n % 97}", {"id": str(n), "pk": f"k{n % 97}", "n": n})[0] != 201:
            raise SystemExit("ERROR: filling")
    done, lock, problems = threading.Event(), threading.Lock(), []
    alive, acked, tried = [0], {}, {}
    counts = {"written": 0, "read": 0, "scans": 0, "aggregates": 0, "feeds": 0, "unknown": 0, "refused": 0, "unclear splits": 0}
    feed = {}
    written = threading.Event()

    def attempt(*args, **kw):
        try:
            return c.call(random.choice(alive), *args, **kw)
        except (OSError, http.client.HTTPException):
            return 504, None, None

    def writer(w):
        n = 0
        while not done.is_set() and not problems:
            n += 1
            key = (f"p{w}-{n % 5}", "x")
            with lock:
                tried[key] = n
            status = attempt("PUT", f"/collections/c/docs/x?pk={key[0]}", {"id": "x", "pk": key[0], "n": n})[0]
            with lock:
                if status in (200, 201):
                    acked[key] = n
                    counts["written"] += 1
                elif status == 503:
                    counts["refused"] += 1
                elif status == 504:
                    counts["unknown"] += 1
                else:
                    problems.append(f"write returns {status}")

    def reader():
        while not done.is_set() and not problems:
            with lock:
                if not acked:
                    continue
                key = random.choice(list(acked))
                low = acked[key]
            status, data, _ = attempt("GET", f"/collections/c/docs/x?pk={key[0]}")
            if status == 200 or status == 404:
                seen = data["n"] if status == 200 else 0
                with lock:
                    counts["read"] += 1
                    if not low <= seen <= tried[key]:
                        problems.append(f"{key}: read {seen}, confirmed was {low}, attempted {tried[key]}")

    def scanner(order):
        """These documents never change, so every scan must return each of them exactly once."""
        while not done.is_set() and not problems:
            found, token = [], None
            while True:
                query = {"limit": 23, "continuation": token}
                if order:
                    query["order_by"] = {"path": "n"}
                status, data, _ = attempt("POST", "/collections/fixed/query", query)
                if status in (503, 504):
                    if done.is_set():
                        return
                    continue
                if status != 200:
                    problems.append(f"query returns {status} {data}")
                    return
                found += [d["n"] for d in data["documents"]]
                token = data["continuation"]
                if token is None:
                    break
            if (found if order else sorted(found)) != list(range(total)):
                problems.append(f"scan with order {order} returns {len(found)} documents, {len(set(found))} different ones")
            counts["scans"] += 1

    def counter():
        """Groups over the same documents. No partition may be missing or count twice, whatever happens to it."""
        members = {}
        for n in range(total):
            members.setdefault(f"k{n % 97}", []).append(n)
        groups = [{"group": {"pk": pk}, "values": {"docs": len(ns), "sum": sum(ns), "min": min(ns), "max": max(ns)}} for pk, ns in members.items()]
        groups.sort(key=lambda g: (g["values"]["sum"], g["group"]["pk"]), reverse=True)
        everyone = [{"group": {}, "values": {"docs": total, "sum": sum(range(total)), "min": 0, "max": total - 1}}]
        ask = {"aggregate": [{"name": "docs", "op": "count"}] + [{"name": op, "op": op, "path": "n"} for op in ("sum", "min", "max")]}
        by_pk = {**ask, "group_by": ["pk"], "order_by": {"path": "sum", "direction": "desc"}, "limit": 40}
        while not done.is_set() and not problems:
            for query, expected in ((ask, everyone), (by_pk, groups)):
                found, token = [], None
                while True:
                    status, data, _ = attempt("POST", "/collections/fixed/query", {**query, "continuation": token})
                    if status in (503, 504):
                        if done.is_set():
                            return
                        continue
                    if status != 200:
                        problems.append(f"aggregate returns {status} {data}")
                        return
                    found += data["groups"]
                    token = data["continuation"]
                    if token is None:
                        break
                if found != expected:
                    problems.append(f"wrong aggregates: {[g for g in found if g not in expected][:3]}, {len(found)} instead of {len(expected)} groups")
                counts["aggregates"] += 1

    def follower():
        token = None
        while not problems:
            # Only once nobody writes any more, an empty answer means the end.
            last_round = written.is_set()
            status, data, _ = attempt("POST", "/collections/c/changes", {"continuation": token, "limit": 50})
            if status == 200:
                token = data["continuation"]
                for d in data["documents"]:
                    if d["n"] < feed.get(d["pk"], 0):
                        problems.append(f"change feed goes back for {d['pk']}: {d['n']} after {feed[d['pk']]}")
                    feed[d["pk"]] = d["n"]
                counts["feeds"] += 1
                if last_round and not data["documents"]:
                    return
            elif status not in (503, 504):
                problems.append(f"changes return {status} {data}")

    threads = [threading.Thread(target=writer, args=(w,)) for w in range(8)] + [threading.Thread(target=reader) for _ in range(5)]
    threads += [threading.Thread(target=scanner, args=(o,)) for o in (False, True)] + [threading.Thread(target=counter)]
    reading = threading.Thread(target=follower)
    for t in threads + [reading]:
        t.start()

    def goal(what, *args, ok=(200, 201, 202)):
        def go():
            status = attempt(*args)[0]
            return True if status in ok else status
        c.until(what, go)

    def split(partition):
        """An unclear answer must not be repeated blindly, that could split twice."""
        def count():
            placed = c.status(alive[-1])["partitions"]
            return len(placed) + sum(p["splitting"] for p in placed)
        before = count()

        def go():
            status = attempt("POST", f"/cluster/partitions/{partition}/split")[0]
            if status == 504:
                counts["unclear splits"] += 1
                time.sleep(3)
                return count() > before
            return status == 202 or status
        c.until(f"split {partition}", go)

    def is_split(count):
        # Nobody finds the other half before the map is up to date, so this must not take long.
        begin = time.time()
        c.until(f"{count} partitions", lambda: len(c.status(alive[-1])["partitions"]) >= count, seconds=9)
        counts["slowest split"] = round(max(counts.get("slowest split", 0), time.time() - begin), 1)

    def settle(what):
        c.until(what, lambda: is_settled(c.status(alive[-1])) or c.status(alive[-1]), seconds=60)
        if problems:
            raise SystemExit(f"ERROR: {what}: {problems[:3]}")

    try:
        for i in (1, 2):
            goal("add server", "POST", "/cluster/servers", {"host": "127.0.0.1", "port": c.network.ports[i]})
            c.start(i)
            c.until("joined", lambda: len(c.status(i)["servers"]) == i + 1)
            alive.append(i)
        goal("rebalance", "POST", "/cluster/rebalance")
        settle("three servers")
        split(0)
        split(1)
        # A failure in the middle of splitting.
        victim = random.choice((0, 1, 2))
        alive.remove(victim)
        c.signal(victim, signal.SIGKILL)
        c.running[victim].wait()
        time.sleep(2)
        c.start(victim)
        c.until("back", lambda: c.call(victim, "GET", "/health")[0] == 200)
        alive.append(victim)
        settle("split")
        for i in (3, 4):
            goal("add server", "POST", "/cluster/servers", {"host": "127.0.0.1", "port": c.network.ports[i]})
            c.start(i)
            c.until("joined", lambda: len(c.status(i)["servers"]) == i + 1)
            alive.append(i)
        goal("rebalance", "POST", "/cluster/rebalance")
        # A partition of the network in the middle of moving.
        c.network.cut = random.choice((1, 2, 3))
        time.sleep(4)
        c.network.cut = None
        settle("five servers")
        for child in (2, 3):
            split(child)
            is_split(child + 3)
        settle("split again")
        # The server everything began with leaves for good.
        alive.remove(0)
        goal("remove server", "DELETE", "/cluster/servers/0")
        c.until("server 0 is empty", lambda: all(s["id"] != 0 for s in c.status(1)["servers"]) or c.status(1), seconds=60)
        settle("four servers")
        c.signal(0, signal.SIGTERM)
        c.running[0].wait()
        c.running[0] = None
        time.sleep(1)
    finally:
        done.set()
        for t in threads:
            t.join()
        written.set()
        reading.join()
    if problems:
        raise SystemExit(f"ERROR: {problems[:3]}")
    if counts["aggregates"] < 20:
        raise SystemExit(f"ERROR: too few aggregates: {counts}")
    final = everything(c, 1, "strong")
    for key, n in acked.items():
        if not n <= final[key]["n"] <= tried[key]:
            raise SystemExit(f"ERROR: {key} ends with {final[key]['n']}, confirmed was {n}")
        if feed.get(key[0]) != final[key]["n"]:
            raise SystemExit(f"ERROR: change feed ends with {feed.get(key[0])} for {key[0]} instead of {final[key]['n']}")
    status = c.status(1)
    if len(status["partitions"]) != 6 or any(0 in p["servers"] + p["copies"] for p in status["partitions"]):
        raise SystemExit(f"ERROR: unexpected layout {status}")
    c.close()
    return counts


def smooth_changes():
    """Partitions move to a new server, one splits and a server leaves, all under load and without any failure.
    Nobody may have to wait long for a write, no matter which server gets it."""
    c = Cluster(partitions=6, size=3, later=1)
    c.until("start", lambda: c.call(0, "POST", "/collections", {"name": "c", "partition_key": "pk"})[0] in (201, 409), seconds=120)
    c.until("leaders", lambda: None not in c.leaders(0) + c.leaders(1) + c.leaders(2))
    done, lock, waits, problems = threading.Event(), threading.Lock(), [], []
    alive = [0, 1, 2]
    now = ["before"]

    def writer(w):
        n = 0
        while not done.is_set() and not problems:
            n += 1
            doc = {"id": f"{w}-{n}", "pk": f"p{(w * 7919 + n) % 499}"}
            begin, phase = time.time(), now[0]
            while not problems:
                # Repeated until it is confirmed, on the same server: it has to find the way itself.
                at = alive[w % len(alive)]
                try:
                    status = c.call(at, "PUT", f"/collections/c/docs/{doc['id']}?pk={doc['pk']}", doc)[0]
                except (OSError, http.client.HTTPException):
                    status = 504
                if status in (200, 201):
                    break
                if status not in (503, 504):
                    problems.append(f"write returns {status}")
                time.sleep(0.02)
            with lock:
                waits.append((time.time() - begin, phase, doc["pk"]))

    def goal(what, *args):
        c.until(what, lambda: c.call(alive[-1], *args)[0] in (200, 201, 202))

    def settle(what):
        c.until(what, lambda: is_settled(c.status(alive[-1])) or c.status(alive[-1]), seconds=60)
        # Whoever was removed still has its copy for a few seconds and must not get in the way with it.
        time.sleep(3)

    threads = [threading.Thread(target=writer, args=(w,)) for w in range(24)]
    for t in threads:
        t.start()
    try:
        time.sleep(2)
        now[0] = "moving"
        goal("add server", "POST", "/cluster/servers", {"host": "127.0.0.1", "port": c.network.ports[3]})
        c.start(3)
        goal("rebalance", "POST", "/cluster/rebalance")
        c.until("joined", lambda: len(c.status(3)["servers"]) == 4)
        settle("moved")
        now[0] = "splitting"
        goal("split", "POST", "/cluster/partitions/0/split")
        c.until("7 partitions", lambda: len(c.status(0)["partitions"]) == 7)
        settle("split")
        now[0] = "removing"
        alive[:] = [1, 2, 3]
        goal("remove server", "DELETE", "/cluster/servers/0")
        c.until("server 0 is empty", lambda: all(s["id"] != 0 for s in c.status(1)["servers"]) or c.status(1), seconds=60)
        settle("removed")
    finally:
        done.set()
        for t in threads:
            t.join()
    if problems:
        raise SystemExit(f"ERROR: {problems[:3]}")
    longest = {phase: round(max(w[0] for w in waits if w[1] == phase), 2) for phase in ("before", "moving", "splitting", "removing")}
    # Usually well below a second. Without handing over and asking around it was five to eight.
    if max(longest.values()) > LONGEST_WAIT:
        raise SystemExit(f"ERROR: a write took too long: {longest}, {sorted(waits)[-3:]}")
    if len(everything(c, 1, "strong")) != len(waits):
        raise SystemExit(f"ERROR: {len(waits)} documents were confirmed, {len(everything(c, 1, 'strong'))} are there")
    c.close()
    return {"writes": len(waits), "longest wait": longest}


def backups():
    """Saves and restores while servers are killed, partitions split and clients write."""
    c = Cluster(partitions=5)
    c.until("start", lambda: c.call(0, "POST", "/collections", {"name": "c", "partition_key": "pk"})[0] in (201, 409), seconds=120)
    c.until("second collection", lambda: c.call(0, "POST", "/collections", {"name": "fixed", "partition_key": "pk", "exclude": ["fill"]})[0] in (201, 409))
    fill, total = "x" * 300_000, 120
    for n in range(total):
        c.until("fill", lambda: c.call(0, "PUT", f"/collections/fixed/docs/{n}?pk=k{n}", {"id": str(n), "pk": f"k{n}", "n": n, "fill": fill})[0] in (200, 201))
    done, lock, problems = threading.Event(), threading.Lock(), []
    acked, tried = {}, {}

    def writer(w):
        n = 0
        while not done.is_set():
            n += 1
            with lock:
                tried[f"w{w}"] = n
            ops = [{"op": "upsert", "document": {"id": i, "pk": f"w{w}", "n": n}} for i in ("a", "b")]
            try:
                status = c.call(0, "POST", "/collections/c/batch", {"partition_key": f"w{w}", "operations": ops})[0]
            except (OSError, http.client.HTTPException) as e:
                problems.append(repr(e))
                return
            if status == 200:
                with lock:
                    acked[f"w{w}"] = n
            elif status not in (503, 504):
                problems.append(f"write returns {status}")

    def killer(cluster, stop):
        """Server 0 stays, because the program talks to it."""
        while not stop.is_set():
            victim = random.choice((1, 2))
            cluster.signal(victim, signal.SIGKILL)
            cluster.running[victim].wait()
            time.sleep(random.uniform(0.1, 1))
            cluster.start(victim)
            stop.wait(random.uniform(1, 3))
        cluster.until("all ready", lambda: all(cluster.call(i, "GET", "/health")[0] == 200 for i in range(3)))

    armed = threading.Event()

    class Relay(http.server.BaseHTTPRequestHandler):
        """Sits between the program and server 0. Kills the server that holds the pinned state in the middle of a partition."""

        def do_POST(self):
            body = self.rfile.read(int(self.headers["Content-Length"]))
            conn = http.client.HTTPConnection("127.0.0.1", c.ports[0], timeout=20)
            conn.request("POST", self.path, body, {k: v for k, v in self.headers.items() if k in ("Content-Type", "Authorization")})
            reply = conn.getresponse()
            data = reply.read()
            conn.close()
            token = reply.headers.get("Backup-Position")
            if token and armed.is_set() and reply.headers["Backup-Partition-Done"] == "false":
                holder = int.from_bytes(base64.urlsafe_b64decode(token + "=" * (-len(token) % 4))[13:21], "big")
                if holder != 0:
                    armed.clear()
                    c.signal(holder, signal.SIGKILL)
                    c.running[holder].wait()
                    c.start(holder)
            self.send_response(reply.status)
            for k in ("Content-Type", "Backup-Position", "Backup-Partition-Done", "Backup-Documents"):
                if reply.headers.get(k):
                    self.send_header(k, reply.headers[k])
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, *args):
            pass

    relay = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Relay)
    threading.Thread(target=relay.serve_forever, daemon=True).start()

    def tool(port, *args):
        r = subprocess.run([BINARY, *args, "--server", f"127.0.0.1:{port}"], capture_output=True, text=True, timeout=120, env={**os.environ, "BLOODBANK_KEY": "secret"})
        if r.returncode:
            raise SystemExit(f"ERROR: {args[0]} fails: {r.stderr}")
        return r.stderr

    def read(file):
        docs = [json.loads(line) for line in open(file, encoding="utf-8").readlines()[1:-1]]
        found = {(d["collection"], d["document"]["pk"], d["document"]["id"]): d["document"] for d in docs}
        if len(found) != len(docs):
            raise SystemExit(f"ERROR: {len(docs) - len(found)} documents are in the backup twice")
        return found

    threads = [threading.Thread(target=writer, args=(w,), daemon=True) for w in range(10)]
    for t in threads:
        t.start()
    c.until("everybody has written", lambda: len(acked) == 10)
    end, rounds, repeated = time.time() + SECONDS, 0, 0
    try:
        while time.time() < end or rounds < 4 or not repeated:
            if time.time() > end + 90:
                raise SystemExit("ERROR: no backup was ever interrupted, the test checks nothing")
            if rounds in (1, 2):
                c.call(0, "POST", f"/cluster/partitions/{rounds}/split")
            with lock:
                low = dict(acked)
            file = f"{c.folder}/backup-{rounds}"
            if rounds % 2:
                armed.set()
            repeated += "read again" in tool(relay.server_port, "backup", file)
            armed.clear()
            with lock:
                high = dict(tried)
            docs = read(file)
            if [docs.get(("fixed", f"k{n}", str(n)), {}).get("n") for n in range(total)] != list(range(total)):
                raise SystemExit("ERROR: documents that never change are missing in the backup")
            for w, n in low.items():
                a, b = (docs.get(("c", w, i), {"n": 0})["n"] for i in ("a", "b"))
                if a != b or not n <= a <= high[w]:
                    raise SystemExit(f"ERROR: backup has {a} and {b} for {w}, confirmed was {n}, attempted {high[w]}")
            rounds += 1
            if problems:
                raise SystemExit(f"ERROR: {problems[:3]}")
    finally:
        done.set()
        for t in threads:
            t.join()
    relay.shutdown()
    c.until("all ready", lambda: all(c.call(i, "GET", "/health")[0] == 200 for i in range(3)))
    if len(c.status(0)["partitions"]) < 6:
        raise SystemExit("ERROR: nothing was split")
    c.close()

    # Into another cluster that has failures as well.
    other = Cluster(partitions=3)
    other.until("start", lambda: other.call(0, "GET", "/collections")[0] == 200, seconds=120)
    stop = threading.Event()
    k = threading.Thread(target=killer, args=(other, stop), daemon=True)
    k.start()
    try:
        tool(other.ports[0], "restore", file)
    finally:
        stop.set()
        k.join()
    for coll in ("c", "fixed"):
        got = {}
        other.until("readable", lambda: isinstance(got.update(r=everything(other, 1, "strong", coll)) or got["r"], dict))
        want = {k[1:]: v for k, v in docs.items() if k[0] == coll}
        if {k: {f: x for f, x in v.items() if f != "_etag"} for k, v in got["r"].items()} != want:
            raise SystemExit(f"ERROR: \"{coll}\" differs after restoring")
    other.close()
    return f"{rounds} backups, {repeated} of them interrupted"


if __name__ == "__main__":
    failed = []

    def guarded(name, job):
        try:
            print(name, "ok", job() or "", flush=True)
        except BaseException as e:
            failed.append(name)
            print(name, "FAILED:", e, flush=True)

    jobs = [("failures", failures), ("straggler", left_behind), ("sessions and majority", sessions_and_minority), ("many servers", many_servers), ("growing and shrinking", growing_and_shrinking), ("smooth changes", smooth_changes), ("backups", backups)]
    if len(sys.argv) > 3:
        jobs = [j for j in jobs if j[0] == sys.argv[3]]
    # Two at a time: together they would start 19 servers at once, and the first start is hard on the disk.
    with concurrent.futures.ThreadPoolExecutor(2) as pool:
        list(pool.map(lambda j: guarded(*j), jobs))
    tidy(failed)
    sys.exit(1 if failed else 0)
