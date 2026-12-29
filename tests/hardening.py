"""Tests what happens when something runs out: disk space, memory, or patience.

    python3 tests/hardening.py [job …] [--minutes N] [--gigabytes N]

Needs Docker. Everything runs in containers of its own, with volumes of a fixed size, so the disk of this
machine is never filled up. Without a job, all of them run one after the other. `soak` lasts --minutes
(1 by default); `large` and `large-cluster` store --gigabytes (2 by default) in servers with 512 MB of memory.
"""
import argparse
import http.client
import json
import os
import random
import resource
import shutil
import signal
import subprocess
import sys
import threading
import time

sys.dont_write_bytecode = True
sys.argv, ARGS = sys.argv[:1] + ["/bbank"], sys.argv[1:]
from e2e import free_port, request  # noqa: E402

BINARY = "/bbank"
IMAGE = "bbank-hardening"
MB = 1_000_000
TEXT = "".join(random.Random(1).choices("abcdefghijklmnopqrstuvwxyz", k=100_000))


def fail(text):
    raise SystemExit(f"ERROR: {text}")


# Inside the container: servers on small volumes

def free(volume):
    s = os.statvfs(volume)
    return s.f_bavail * s.f_frsize


def fill(volume, leave):
    """Occupies the volume except for `leave` bytes."""
    make_room(volume)
    # A server soon creates a spare segment for its log. Not every one gets that far.
    end = time.time() + 3
    while os.path.exists(f"{volume}/data/log") and not os.path.exists(f"{volume}/data/log/spare") and time.time() < end:
        time.sleep(0.02)
    while True:
        size = free(volume) - leave
        if size <= 0:
            return
        try:
            with open(f"{volume}/ballast", "wb") as f:
                os.posix_fallocate(f.fileno(), 0, size)
            return
        except OSError:
            # A server was writing at the same time.
            make_room(volume)
            time.sleep(0.05)


def make_room(volume):
    if os.path.exists(f"{volume}/ballast"):
        os.remove(f"{volume}/ballast")


class Servers:
    """One server, or a cluster, each with its data on a volume of its own."""

    def __init__(self, volumes, cluster=False, args=(), limits=None):
        self.volumes, self.args, self.limits = volumes, args, limits
        self.ports = [free_port() for _ in volumes]
        self.inner = [free_port() for _ in volumes]
        self.cluster = cluster
        self.peers = ",".join(f"127.0.0.1:{p}" for p in self.inner)
        self.running = [None] * len(volumes)
        self.logs = [f"/tmp/server-{p}.log" for p in self.ports]

    def start(self, i, limits=None):
        command = [BINARY, "--data", f"{self.volumes[i]}/data", "--port", str(self.ports[i]), *self.args]
        if self.cluster:
            command += ["--peers", self.peers, "--id", str(i)]
        limits = limits or self.limits
        with open(self.logs[i], "a") as log:
            self.running[i] = subprocess.Popen(command, stderr=log, preexec_fn=limits)

    def start_all(self):
        for i in range(len(self.volumes)):
            if not self.alive(i):
                self.start(i)

    def alive(self, i):
        return self.running[i] is not None and self.running[i].poll() is None

    def stop(self, i, sig=signal.SIGTERM, seconds=30):
        if not self.alive(i):
            return self.running[i].returncode if self.running[i] else 0
        self.running[i].send_signal(sig)
        try:
            return self.running[i].wait(seconds)
        except subprocess.TimeoutExpired:
            self.running[i].kill()
            self.running[i].wait()
            fail(f"server {i} does not stop within {seconds} s")

    def stop_all(self, sig=signal.SIGTERM):
        for i in range(len(self.volumes)):
            self.stop(i, sig)

    def log(self, i):
        with open(self.logs[i]) as f:
            return f.read()

    def call(self, i, *args, timeout=15, **kw):
        conn = http.client.HTTPConnection("127.0.0.1", self.ports[i], timeout=timeout)
        try:
            return request(conn, *args, **kw)
        finally:
            conn.close()

    def until(self, what, check, seconds=30):
        end, last = time.time() + seconds, None
        while time.time() < end:
            try:
                last = check()
                if last is True:
                    return
            except (OSError, http.client.HTTPException) as e:
                last = repr(e)
            time.sleep(0.05)
        fail(f"{what} not reached after {seconds} s: {last}\n{[self.log(i)[-600:] for i in range(len(self.volumes))]}")

    def ready(self, i=0, seconds=30):
        """Whether everything can be read strongly."""
        self.until(f"server {i} ready", lambda: isinstance(self.everything(i, "c"), dict), seconds)

    def everything(self, i, coll, level="strong", **query):
        docs, token = {}, None
        while True:
            status, data, _ = self.call(i, "POST", f"/collections/{coll}/query", {"limit": 1000, "continuation": token, **query}, headers={"Consistency": level})
            if status != 200:
                return status, data
            for d in data["documents"]:
                if (d["pk"], d["id"]) in docs:
                    fail(f"document {d['id']} appears twice")
                docs[d["pk"], d["id"]] = d
            token = data["continuation"]
            if token is None:
                return docs

    def cpu(self, i, seconds=3):
        """Share of one core that the server uses."""
        def ticks():
            with open(f"/proc/{self.running[i].pid}/stat") as f:
                parts = f.read().rsplit(")", 1)[1].split()
            return int(parts[11]) + int(parts[12])
        before = ticks()
        time.sleep(seconds)
        return (ticks() - before) / os.sysconf("SC_CLK_TCK") / seconds


class Load:
    """Clients that remember what was confirmed.

    Every key has one writer with increasing numbers. Inserts are never repeated, so a marker that shows up
    twice was applied twice, and one that was refused must not show up at all.
    """

    def __init__(self, servers, size=2000):
        self.s, self.size = servers, size
        self.lock = threading.Lock()
        self.acked, self.tried = {}, {}
        self.inserted, self.refused, self.unclear = set(), set(), set()
        self.errors, self.problems = {}, []
        self.first_error = None
        self.slowest = 0
        self.round = 0
        self.last_ok = 0

    def note(self, status, data):
        """Whether the request took effect: yes, no, or `None` if that is unclear."""
        if status in (200, 201):
            self.last_ok = time.time()
            return True
        self.first_error = self.first_error or time.time()
        error = data["error"] if isinstance(data, dict) else {"code": "no answer", "message": ""}
        self.errors[(status, error["code"], error["message"])] = self.errors.get((status, error["code"], error["message"]), 0) + 1
        if status == 504:
            return None
        if status in (500, 503, 507):
            return False
        self.problems.append(f"status {status}: {data}")

    def send(self, i, *args):
        start = time.time()
        try:
            status, data, _ = self.s.call(i, *args)
        except (OSError, http.client.HTTPException):
            status, data = 504, None
            time.sleep(0.05)
        self.slowest = max(self.slowest, time.time() - start)
        return self.note(status, data)

    def run(self, enough, targets=None, writers=6):
        """Writes until `enough()` says so."""
        self.round += 1
        self.first_error = None
        targets = targets or list(range(len(self.s.volumes)))
        stop = threading.Event()
        body = "".join(random.choices("abcdefghij", k=self.size))

        def updater(w):
            n = self.round * 1_000_000
            while not stop.is_set():
                n += 1
                key = (f"u{w}", str(n % 20))
                with self.lock:
                    self.tried.setdefault(key, []).append(n)
                done = self.send(random.choice(targets), "PUT", f"/collections/c/docs/{key[1]}?pk={key[0]}", {"id": key[1], "pk": key[0], "n": n, "t": body[:n * 37 % self.size]})
                with self.lock:
                    if done:
                        self.acked[key] = n
                        self.tried[key] = []
                    elif done is False:
                        self.tried[key].remove(n)

        def inserter(w):
            n = 0
            while not stop.is_set():
                n += 1
                marker = f"{self.round}-{w}-{n}"
                done = self.send(random.choice(targets), "POST", "/collections/once/docs", {"pk": f"i{n % 50}", "marker": marker, "t": body})
                with self.lock:
                    (self.inserted if done else self.refused if done is False else self.unclear).add(marker)

        threads = [threading.Thread(target=f, args=(w,), daemon=True) for w in range(writers) for f in (updater, inserter)]
        for t in threads:
            t.start()
        try:
            while not enough() and not self.problems:
                time.sleep(0.05)
        finally:
            stop.set()
            for t in threads:
                t.join(40)
        if any(t.is_alive() for t in threads):
            fail("a request hangs")
        if self.problems:
            fail(self.problems[:3])

    def failing(self, seconds=2):
        """Enough once writing has failed for a while."""
        return lambda: self.first_error is not None and time.time() - self.first_error > seconds and time.time() - self.last_ok > seconds

    def verify(self, i=0, level="strong"):
        docs, once = self.s.everything(i, "c", level), self.s.everything(i, "once", level)
        if not isinstance(docs, dict) or not isinstance(once, dict):
            fail(f"cannot read: {docs if not isinstance(docs, dict) else once}")
        for key, n in self.acked.items():
            seen = docs.get(key, {"n": 0})["n"]
            if seen != n and seen not in self.tried[key]:
                fail(f"{key} is {seen}, confirmed was {n}, unclear are {self.tried[key]}")
        for key, d in docs.items():
            if d["n"] != self.acked.get(key) and d["n"] not in self.tried.get(key, []):
                fail(f"{key} is {d['n']}, which was refused")
            self.acked[key], self.tried[key] = d["n"], []
        markers = [d["marker"] for d in once.values()]
        found = set(markers)
        if len(markers) != len(found):
            fail(f"{len(markers) - len(found)} inserts were applied twice")
        if self.inserted - found:
            fail(f"{len(self.inserted - found)} of {len(self.inserted)} confirmed inserts are missing")
        if self.refused & found:
            fail(f"{len(self.refused & found)} inserts took effect although they were refused")
        by_index = self.s.everything(i, "c", level, filter=[{"path": "n", "op": ">=", "value": -1}])
        if by_index != docs:
            fail(f"the index has {len(by_index)} of {len(docs)} documents")
        # What was unclear is settled now.
        self.inserted, self.refused, self.unclear = found, self.refused | (self.unclear - found), set()


def prepare(s):
    s.start_all()
    for name in ("c", "once"):
        s.until("start", lambda: s.call(0, "POST", "/collections", {"name": name, "partition_key": "pk"})[0] in (201, 409))
    return Load(s)


def show(load):
    return {f"{k[0]} {k[1]}": n for k, n in load.errors.items()}


def full_disk():
    """A single server whose disk fills up again and again, each time at a different point."""
    v = "/v0"
    s = Servers([v], args=["--partitions", "4"])
    load = prepare(s)
    rounds, busiest, inserts, errors, unable = 6, 0, 0, {}, 0
    for n in range(rounds):
        fill(v, random.randrange(1 * MB, 40 * MB))
        load.run(load.failing())
        for level in ("before the restart", "after the restart"):
            if s.call(0, "GET", "/health")[0] != 200:
                fail("no longer healthy")
            load.verify()
            busiest = max(busiest, s.cpu(0, 1))
            if level == "before the restart":
                # Nothing prevents a start while the disk is still full.
                s.stop(0, random.choice((signal.SIGTERM, signal.SIGKILL)))
                s.start(0)
                # Killed between logging and applying a change, it has to repeat that first, and there is no room.
                s.until("start or a reason", lambda: not s.alive(0) or s.call(0, "GET", "/health")[0] == 200)
                if not s.alive(0):
                    if s.running[0].returncode != 2 or "Cannot open partition" not in s.log(0).splitlines()[-1]:
                        fail(f"does not start: {s.log(0)[-300:]}")
                    unable += 1
                    break
                s.ready()
        make_room(v)
        s.stop(0, random.choice((signal.SIGTERM, signal.SIGKILL)))
        s.start(0)
        s.ready()
        load.verify()
        before = len(load.inserted)
        load.run(lambda: len(load.inserted) >= before + 50)
        load.verify()
        check_errors(load)
        if free(v) < 60 * MB:
            # Start over, otherwise there is less and less to fill.
            inserts += len(load.inserted)
            errors.update(show(load))
            s.stop_all()
            subprocess.run(["rm", "-rf", f"{v}/data"], check=True)
            load = prepare(s)
    s.stop_all()
    if busiest > 0.5:
        fail(f"an idle server with a full disk uses {busiest:.0%} of a core")
    errors.update(show(load))
    return f"{rounds} times full, {unable} times not started before there was room, {inserts + len(load.inserted)} inserts, idle CPU at most {busiest:.0%}, kinds of errors: {sorted(errors)}"


def check_errors(load):
    for status, code, message in load.errors:
        if code == "storage_error" and "disk" not in message:
            fail(f"nobody understands this error: {status} {code}: {message}")


def cluster_one_full():
    """Only the disk of one server is full. The other two carry on."""
    s = Servers(["/v0", "/v1", "/v2"], cluster=True, args=["--partitions", "4"])
    load = prepare(s)
    rounds, pauses, stops = 4, [], []
    for n in range(rounds):
        victim = n % 3
        others = [i for i in range(3) if i != victim]
        fill(f"/v{victim}", random.randrange(1 * MB, 20 * MB))
        end = time.time() + 60
        load.run(lambda: not s.alive(victim) or time.time() > end)
        if s.alive(victim):
            fail(f"server {victim} with a full disk is still running after 60 s: {s.log(victim)[-500:]}")
        if s.running[victim].returncode != 2 or "disk" not in s.log(victim):
            fail(f"server {victim} ends with {s.running[victim].returncode}: {s.log(victim)[-500:]}")
        # The others may need a moment to elect new leaders.
        start = time.time()
        for i in others:
            s.ready(i)
        s.until("writing with two servers", lambda: s.call(others[0], "PUT", "/collections/c/docs/0?pk=u0", {"id": "0", "pk": "u0", "n": 0})[0] in (200, 201))
        load.acked["u0", "0"], load.tried["u0", "0"] = 0, []
        pauses.append(time.time() - start)
        before = len(load.inserted)
        load.run(lambda: len(load.inserted) >= before + 200, targets=others)
        for i in others:
            load.verify(i)
        # Started again with a full disk, it stops again instead of doing harm.
        s.start(victim)
        time.sleep(3)
        for i in others:
            s.ready(i)
        make_room(f"/v{victim}")
        s.start_all()
        s.ready(victim)
        load.verify(victim)
        s.until("caught up", lambda: s.everything(victim, "once", "eventual") == s.everything(others[0], "once"), 60)
        s.until("caught up", lambda: s.everything(victim, "c", "eventual") == s.everything(others[0], "c"), 60)
    check_errors(load)
    s.stop_all()
    return f"{rounds} times, {len(load.inserted)} inserts, others ready after at most {max(pauses):.1f} s, slowest request {load.slowest:.1f} s, {show(load)}"


def cluster_all_full():
    """The disks of all servers fill up at about the same time."""
    s = Servers(["/v0", "/v1", "/v2"], cluster=True, args=["--partitions", "4"])
    load = prepare(s)
    rounds, longest, late = 3, 0, 0
    for n in range(rounds):
        seen = [len(s.log(i)) for i in range(3)]
        for i in range(3):
            fill(f"/v{i}", random.randrange(5 * MB, 15 * MB))
        end = time.time() + 90
        load.run(lambda: sum(s.alive(i) for i in range(3)) < 2 or time.time() > end)
        if sum(s.alive(i) for i in range(3)) >= 2:
            fail("still a majority after 90 s")
        for i in range(3):
            if not s.alive(i):
                continue
            # The last one has no majority. It must not confirm anything, but can still read.
            load.tried["u0", "none"] = [-1]
            try:
                status = s.call(i, "PUT", "/collections/c/docs/none?pk=u0", {"id": "none", "pk": "u0", "n": -1}, timeout=20)[0]
                if status not in (500, 503, 504):
                    fail(f"write without a majority returns {status}")
                if s.call(i, "POST", "/collections/c/query", {}, headers={"Consistency": "eventual"})[0] != 200:
                    fail("no eventual reads without a majority")
            except (OSError, http.client.HTTPException) as e:
                # Its disk is full as well, so it may stop at any moment. Nothing else excuses a missing answer.
                try:
                    s.running[i].wait(10)
                except subprocess.TimeoutExpired:
                    fail(f"server {i} runs but does not answer ({e!r}): {s.log(i)[-500:]}")
                late += 1
        for i in range(3):
            make_room(f"/v{i}")
        start = time.time()

        def back(i):
            # A server may have been about to stop when there was room again, so this looks again and again.
            for k in range(3):
                if not s.alive(k):
                    if s.running[k].returncode != 2 or "The disk may be full" not in s.log(k)[seen[k]:]:
                        fail(f"server {k} ends with {s.running[k].returncode}: {s.log(k)[seen[k]:][-500:]}")
                    seen[k] = len(s.log(k))
                    s.start(k)
            return isinstance(s.everything(i, "c"), dict)

        for i in range(3):
            s.until(f"server {i} ready", lambda: back(i), 60)
        longest = max(longest, time.time() - start)
        # An older request may still take effect after an election.
        load.verify(0)
        before = len(load.inserted)
        load.run(lambda: len(load.inserted) >= before + 200)
        load.verify(1)
    check_errors(load)
    s.stop_all()
    return f"{rounds} times, {len(load.inserted)} inserts, ready {longest:.1f} s after making room, {late} stopped while being asked, {show(load)}"


def fill_documents(s, i, megabytes, coll="big", size=20_000, start=0, keys=500):
    text = "".join(random.choices("abcdefghij", k=size))
    # Right after a server was killed, there may be nobody in charge for a moment.
    s.until("collection", lambda: s.call(i, "POST", "/collections", {"name": coll, "partition_key": "pk", "exclude": ["t"]})[0] in (201, 409))
    per_batch = 50
    for b in range(start, start + megabytes * MB // (size * per_batch)):
        pk = f"b{b % keys}"
        ops = [{"op": "upsert", "document": {"id": f"{b}-{k}", "pk": pk, "n": b, "t": text}} for k in range(per_batch)]

        def write():
            status, data, _ = s.call(i, "POST", f"/collections/{coll}/batch", {"partition_key": pk, "operations": ops}, timeout=30)
            return True if status == 200 else (status, data, s.call(i, "GET", "/status")[1] if s.cluster else None)
        s.until("fill", write)


def used(volume):
    return int(subprocess.run(["du", "-sk", f"{volume}/data"], capture_output=True, text=True).stdout.split()[0]) * 1024


def received(name="lo"):
    with open("/proc/net/dev") as f:
        return next(int(line.split(":")[1].split()[0]) for line in f if line.strip().startswith(name))


def transfer_to_full_disk():
    """A server that needs all the data has no room for it."""
    s = Servers(["/v0", "/v1", "/v2"], cluster=True, args=["--partitions", "2"])
    load = prepare(s)
    s.stop(2, signal.SIGKILL)
    fill_documents(s, 0, 200)
    load.run(lambda: len(load.inserted) >= 200, targets=[0, 1])
    fill("/v2", 40 * MB)
    s.start(2)
    time.sleep(5)
    lowest, bytes_before, start = free("/v2"), received(), time.time()
    while time.time() < start + 10:
        lowest = min(lowest, free("/v2"))
        time.sleep(0.1)
    rate = (received() - bytes_before) / (time.time() - start)
    alive = s.alive(2)
    busy = [s.cpu(i, 2) for i in (0, 1)]
    before = len(load.inserted)
    load.run(lambda: len(load.inserted) >= before + 200, targets=[0, 1])
    load.verify(0)
    make_room("/v2")
    started = time.time()
    s.start_all()
    expected = s.everything(0, "big", limit=100)
    s.until("complete copy", lambda: s.everything(2, "big", "eventual", limit=100) == expected, 90)
    took = time.time() - started
    s.stop(0, signal.SIGKILL)
    s.ready(2)
    load.verify(2)
    s.start(0)
    s.ready(0)
    s.stop_all()
    if rate > 20 * MB:
        fail(f"{rate / MB:.0f} MB/s are sent to a server that cannot store them, CPU of the senders {busy}")
    return f"server without room {'keeps running' if alive else 'stops'}, {rate / MB:.1f} MB/s sent in vain, senders use {max(busy):.0%} of a core, copy complete {took:.0f} s after making room"


def split_on_full_disk():
    """Splitting needs room for half a partition. Without it, servers wait at the split and go on once there is room."""
    out = []
    for name, size, short in (("alone", 1, [0]), ("one of three", 3, [2]), ("all three", 3, [0, 1, 2])):
        volumes = [f"/v{i}" for i in range(size)]
        s = Servers(volumes, cluster=True, args=["--partitions", "1"])
        load = prepare(s)
        load.run(lambda: len(load.inserted) >= 200)
        fill_documents(s, 0, 120)
        expected = s.everything(0, "big", limit=100)
        for i in range(size):
            s.until("everybody has everything", lambda: s.everything(i, "big", "eventual", limit=100) == expected, 60)
        for i in short:
            fill(volumes[i], 30 * MB)
        s.until("split accepted", lambda: s.call(0, "POST", "/cluster/partitions/0/split")[0] == 202)
        s.until("a word about it", lambda: all("cannot be split yet" in s.log(i) for i in short), 60)

        def is_split(i):
            placed = s.call(i, "GET", "/status")[1]["partitions"]
            return len(placed) == 2 and not any(p["splitting"] for p in placed)
        enough = [i for i in range(size) if i not in short]
        start = time.time()
        if len(enough) >= 2:
            s.until("split without the one", lambda: is_split(enough[0]), 60)
            waited = f"the others split within {time.time() - start:.0f} s, "
            before = len(load.inserted)
            load.run(lambda: len(load.inserted) >= before + 500, targets=enough)
            load.verify(enough[0])
        else:
            # Nobody can say what becomes of a change, so nobody accepts one. What was there can still be read.
            status, data, _ = s.call(0, "PUT", "/collections/c/docs/none?pk=u0", {"id": "none", "pk": "u0", "n": -1}, timeout=20)
            if status != 503 or "Nothing has happened" not in data["error"]["message"]:
                fail(f"{name}: a change returns {status} {data}")
            if s.everything(0, "big", "eventual", limit=100) != expected:
                fail(f"{name}: eventual reads are wrong")
            time.sleep(8)
            waited = ""
        for i in range(size):
            if not s.alive(i):
                fail(f"{name}: server {i} has stopped: {s.log(i)[-400:]}")
        busiest = max(s.cpu(i, 2) for i in range(size))
        for v in volumes:
            make_room(v)
        start = time.time()
        s.until("split everywhere", lambda: all(is_split(i) for i in range(size)), 120)
        for i in range(size):
            s.until(f"server {i} complete", lambda: s.everything(i, "big", "eventual", limit=100) == expected, 120)
        took = time.time() - start
        before = len(load.inserted)
        load.run(lambda: len(load.inserted) >= before + 100)
        load.verify(size - 1)
        s.stop_all(signal.SIGKILL)
        s.start_all()
        for i in range(size):
            s.ready(i, 60)
            load.verify(i)
        s.stop_all()
        for v in volumes:
            make_room(v)
            subprocess.run(["rm", "-rf", f"{v}/data"], check=True)
        out.append(f"{name}: all keep running, {waited}complete {took:.0f} s after making room, at most {busiest:.0%} of a core")
    return "; ".join(out)


def tool(s, i, *args):
    start = time.time()
    r = subprocess.run([BINARY, *args, "--server", f"127.0.0.1:{s.ports[i]}"], capture_output=True, text=True, timeout=120)
    return r.returncode, r.stderr.strip(), time.time() - start


def backup_and_restore():
    """Restoring into a database without enough room, and saving to a full disk."""
    a = Servers(["/v0"], args=["--partitions", "4"])
    a.start(0)
    a.until("start", lambda: a.call(0, "GET", "/health")[0] == 200)
    fill_documents(a, 0, 60, keys=30)
    expected = {k: d["n"] for k, d in a.everything(0, "big", limit=100).items()}
    fill("/v1", 20 * MB)
    code, message, took = tool(a, 0, "backup", "/v1/x.backup")
    if code != 2 or sorted(os.listdir("/v1")) != ["ballast"]:
        fail(f"backup to a full disk: {code} {message}, left over: {os.listdir('/v1')}")
    out = [f"backup: {message} ({took:.1f} s)"]
    make_room("/v1")
    if tool(a, 0, "backup", "/v1/x.backup")[0] != 0:
        fail("backup after making room")
    a.stop_all()
    for cluster in (False, True):
        b = Servers(["/v2"] + ["/v3", "/v4"] * cluster, cluster=cluster, args=["--partitions", "4"])
        b.start_all()
        b.until("start", lambda: b.call(0, "GET", "/collections")[0] == 200)
        for v in b.volumes:
            fill(v, 30 * MB)
        code, message, took = tool(b, 0, "restore", "/v1/x.backup")
        if code != 2 or "incomplete" not in message:
            fail(f"restoring without room: {code} {message}")
        out.append(f"restore: {message} ({took:.1f} s)")
        for v in b.volumes:
            make_room(v)
        b.stop_all()
        b.start_all()
        b.until("start", lambda: b.call(0, "GET", "/collections")[0] == 200)
        b.until("drop", lambda: b.call(0, "DELETE", "/collections/big")[0] in (204, 404))
        code, message, _ = tool(b, 0, "restore", "/v1/x.backup")
        if code != 0:
            fail(f"restoring after making room: {message}")
        if {k: d["n"] for k, d in b.everything(0, "big", limit=100).items()} != expected:
            fail("documents differ after restoring")
        b.stop_all()
        subprocess.run(["rm", "-rf", "/v2/data"], check=True)
    return "; ".join(out)


def file_size_limit():
    """Writing fails although the disk has room: no file may grow beyond 6 MB."""
    def limit():
        # Without this, the system would end the server at once.
        signal.signal(signal.SIGXFSZ, signal.SIG_IGN)
        resource.setrlimit(resource.RLIMIT_FSIZE, (6 * MB, 6 * MB))
    out = []
    for cluster in (False, True):
        s = Servers(["/v0"] + ["/v1", "/v2"] * cluster, cluster=cluster, args=["--partitions", "4"])
        load = prepare(s)
        load.run(lambda: len(load.inserted) >= 50)
        last = len(s.volumes) - 1
        s.stop(last)
        s.start(last, limits=limit)
        s.ready(last)
        if cluster:
            load.run(lambda: not s.alive(last))
        else:
            load.run(load.failing())
            load.verify()
            s.stop(0, signal.SIGKILL)
        s.start_all()
        for i in range(len(s.volumes)):
            s.ready(i)
            load.verify(i)
        before = len(load.inserted)
        load.run(lambda: len(load.inserted) >= before + 50)
        load.verify()
        check_errors(load)
        s.stop_all()
        subprocess.run(["rm", "-rf", "/v0/data"], check=True)
        out.append(f"{len(load.inserted)} inserts, {show(load)}")
    return "; ".join(out)


def open_files():
    """The system allows only few open files until a program asks for more. Every data file stays open."""
    def limit():
        resource.setrlimit(resource.RLIMIT_NOFILE, (256, 4096))
    out = []
    for cluster in (False, True):
        # With little memory, the files are small and there are many of them.
        s = Servers(["/v0"] + ["/v1", "/v2"] * cluster, cluster=cluster, args=["--partitions", "8", "--memory", "64"], limits=limit)
        s.start_all()
        s.until("start", lambda: s.call(0, "GET", "/collections")[0] == 200)
        s.until("collection", lambda: s.call(0, "POST", "/collections", {"name": "big", "partition_key": "pk", "exclude": ["t"]})[0] in (201, 409))
        files = lambda i: len(os.listdir(f"/proc/{s.running[i].pid}/fd"))
        n = 0
        while files(0) < 300 and n < 500:
            text, n = TEXT[n % 1000:][:20_000], n + 1
            ops = [{"op": "upsert", "document": {"id": str(k), "pk": f"k{n}", "n": n, "t": text}} for k in range(50)]
            status, data, _ = s.call(0, "POST", "/collections/big/batch", {"partition_key": f"k{n}", "operations": ops}, timeout=30)
            if status != 200:
                fail(f"batch {n} returns {status} {data} with {files(0)} open files: {s.log(0)[-300:]}")
        s.stop_all(signal.SIGKILL)
        s.start_all()
        s.until("start", lambda: s.call(0, "GET", "/collections")[0] == 200)
        if len(s.everything(0, "big", limit=100)) != n * 50:
            fail("documents are missing")
        out.append(f"{files(0)} files for {n} MB")
        s.stop_all()
        subprocess.run(["rm", "-rf", "/v0/data"], check=True)
    return ", ".join(out)


def damaged_table():
    """A part of a table cannot be read any more. The server says so when it ends, and when it cannot start."""
    s = Servers(["/v0"], args=["--partitions", "1", "--memory", "8"])
    s.start_all()
    s.until("start", lambda: s.call(0, "GET", "/collections")[0] == 200)
    fill_documents(s, 0, 40)
    s.stop_all()
    s.start_all()
    s.until("start", lambda: s.call(0, "GET", "/collections")[0] == 200)
    folder = "/v0/data/p0/state-0"
    cut = [f for f in os.listdir(folder) if f.endswith((".b2b", ".sst"))]
    for f in cut:
        os.truncate(f"{folder}/{f}", 4096)
    for _ in range(20):
        try:
            s.everything(0, "big", limit=100)
        except (OSError, http.client.HTTPException):
            pass
        if not s.alive(0):
            break
    if s.alive(0) or s.running[0].returncode != -signal.SIGBUS or "does not deliver" not in s.log(0):
        fail(f"ends with {s.running[0].poll()}: {s.log(0)}")
    s.start(0)
    if s.running[0].wait(20) != 2 or "Cannot open partition 0" not in s.log(0):
        fail(f"second start ends with {s.running[0].returncode}: {s.log(0)}")
    return f"{len(cut)} files cut, log: {s.log(0).splitlines()[-2:]}"


class Soak:
    """A steady load of everything at once, with known contents at any time.

    The amount of data stays the same, so nothing else may grow either. Server 0 of a cluster is never
    restarted: only there would a slow leak show.
    """
    KEYS, WINDOW, TTL = 1500, 1500, 8

    def __init__(self, name, servers, stop, restart_every):
        self.name, self.s, self.stop, self.restart_every = name, servers, stop, restart_every
        self.lock, self.problems = threading.Lock(), []
        self.acked, self.tried = {}, {}
        self.feed, self.samples, self.times = {}, [], {}
        self.inserted, self.unclear, self.counts = {}, set(), {}
        self.size = len(servers.volumes)

    def count(self, what, n=1):
        with self.lock:
            self.counts[what] = self.counts.get(what, 0) + n

    def ask(self, kind, *args, ok=(200, 201, 204), **kw):
        """Returns status and answer. An unclear outcome is 504."""
        start = time.time()
        try:
            status, data, headers = self.s.call(random.randrange(self.size), *args, **kw)
        except (OSError, http.client.HTTPException):
            time.sleep(0.1)
            status, data = 504, None
        if status in ok:
            self.count(kind)
            with self.lock:
                self.times.setdefault(kind, []).append(time.time() - start)
        elif status in (503, 504):
            self.count("unavailable")
            time.sleep(0.02)
        else:
            self.problems.append(f"{kind} returns {status} {str(data)[:300]}")
        return status, data

    def pace(self, job, per_second):
        """Repeats `job` at a steady rate until the end."""
        def go():
            due = time.time()
            n = 0
            while not self.stop.is_set() and not self.problems:
                n += 1
                try:
                    job(n)
                except Exception as e:
                    self.problems.append(f"{job.__name__}: {e!r}")
                due = max(due + 1 / per_second, time.time() - 1)
                self.stop.wait(max(0, due - time.time()))
        return threading.Thread(target=go, daemon=True)

    def updater(self, w, of):
        def update(n):
            k = (n * of + w) % self.KEYS
            with self.lock:
                self.tried[k] = n
            status, _ = self.ask("update", "PUT", f"/collections/c/docs/{k}?pk=p{k % 50}", {"id": str(k), "pk": f"p{k % 50}", "n": n, "kind": n % 10, "t": TEXT[:(n * 101 + k) % 6000]})
            if status in (200, 201):
                with self.lock:
                    self.acked[k] = n
        return update

    def reader(self, _):
        k = random.randrange(self.KEYS)
        with self.lock:
            low = self.acked.get(k, 0)
        status, d = self.ask("read", "GET", f"/collections/c/docs/{k}?pk=p{k % 50}", ok=(200, 404))
        if status in (200, 404):
            seen = d["n"] if status == 200 else 0
            with self.lock:
                if not low <= seen <= self.tried.get(k, 0):
                    self.problems.append(f"{k}: read {seen}, confirmed was {low}, attempted {self.tried.get(k, 0)}")

    def querier(self, n):
        q = [{"filter": [{"path": "kind", "op": "=", "value": n % 10}], "limit": 50}, {"partition_key": f"p{n % 50}", "order_by": {"path": "n", "direction": "desc"}, "limit": 20}, {"limit": 100}][n % 3]
        self.ask(("indexed query", "sorted query", "scan")[n % 3], "POST", "/collections/c/query", q)

    def follower(self, _):
        status, d = self.ask("changes", "POST", "/collections/c/changes", {"continuation": self.token, "limit": 200})
        if status == 200:
            self.token = d["continuation"]
            for one in d["documents"]:
                k = int(one["id"])
                if one["n"] < self.feed.get(k, 0):
                    self.problems.append(f"the change feed goes back for {k}")
                self.feed[k] = one["n"]
            return len(d["documents"])

    def turner(self, w):
        """Inserts documents and deletes the oldest ones."""
        mine, room = [], self.WINDOW // 2

        def turn(n):
            marker = f"{w}-{n}"
            status, _ = self.ask("insert", "POST", "/collections/once/docs", {"id": marker, "pk": f"q{n % 40}", "t": TEXT[:n * 53 % 3000]})
            with self.lock:
                (self.inserted.__setitem__(marker, n) if status == 201 else self.unclear.add(marker))
            mine.append((marker, n))
            if len(mine) > room:
                old, m = mine.pop(0)
                with self.lock:
                    self.inserted.pop(old, None)
                    self.unclear.add(old)
                if self.ask("delete", "DELETE", f"/collections/once/docs/{old}?pk=q{m % 40}", ok=(204, 404))[0] in (204, 404):
                    with self.lock:
                        self.unclear.discard(old)
        return turn

    def expirer(self, n):
        self.ask("expiring", "POST", "/collections/short/docs", {"pk": f"e{n % 30}", "born": time.time(), "t": TEXT[:n * 31 % 2000]})
        if n % 40 == 0:
            now = time.time()
            status, d = self.ask("oldest", "POST", "/collections/short/query", {"order_by": {"path": "born"}, "limit": 1})
            # Both sides cut to whole seconds, and writing takes a moment.
            if status == 200 and d["documents"] and now - d["documents"][0]["born"] > self.TTL + 2:
                self.problems.append(f"a document is visible {now - d['documents'][0]['born']:.1f} s after its creation")

    def dropper(self, n):
        """Creates a collection, fills it and drops it again."""
        name = f"temp{n}"
        if self.ask("create", "POST", "/collections", {"name": name, "partition_key": "pk"}, ok=(201, 409))[0] not in (201, 409):
            return
        for pk in range(8):
            ops = [{"op": "upsert", "document": {"id": str(i), "pk": f"x{pk}", "n": i, "t": TEXT[:1500]}} for i in range(100)]
            self.ask("batch", "POST", f"/collections/{name}/batch", {"partition_key": f"x{pk}", "operations": ops})
        while not self.stop.is_set() and self.ask("drop", "DELETE", f"/collections/{name}", ok=(204, 404))[0] not in (204, 404):
            pass

    def restarter(self):
        n = 0
        while not self.stop.wait(self.restart_every):
            victim = 1 + n % 2 if self.size > 1 else 0
            code = self.s.stop(victim, (signal.SIGKILL, signal.SIGTERM)[n % 2])
            if code not in (0, -9):
                self.problems.append(f"server {victim} ends with {code}: {self.s.log(victim)[-300:]}")
            self.s.start(victim)
            self.count("restart")
            n += 1

    def measure(self):
        i = 0
        try:
            pid = self.s.running[i].pid
            with open(f"/proc/{pid}/status") as f:
                found = dict(line.split(":", 1) for line in f)
            if int(found["Threads"]) < 10:
                # Just being restarted.
                return
            volume = self.s.volumes[i]
            size = lambda path: int(subprocess.run(["du", "-sk", path], capture_output=True, text=True).stdout.split()[0]) // 1000
            with self.lock:
                times, self.times = self.times, {}
            p99 = {k: sorted(v)[len(v) * 99 // 100] * 1000 for k, v in times.items() if v}
            self.samples.append({"minute": round((time.time() - self.began) / 60, 1), "memory MB": int(found["RssAnon"].split()[0]) // 1000, "disk MB": size(f"{volume}/data"),
                                 "log MB": size(f"{volume}/data/log"), "files": len(os.listdir(f"/proc/{pid}/fd")), "threads": int(found["Threads"]),
                                 **{f"{k} p99 ms": round(p99.get(k, 0), 1) for k in ("update", "read", "indexed query", "sorted query", "changes")}})
            print(f"  {self.name} {self.samples[-1]}", file=sys.stderr, flush=True)
        except (OSError, KeyError, IndexError):
            pass

    def run(self, sample_every):
        s = self.s
        s.start_all()
        for info in ({"name": "c"}, {"name": "once"}, {"name": "short", "ttl": self.TTL}):
            s.until("start", lambda: s.call(0, "POST", "/collections", {"partition_key": "pk", "exclude": ["t"], **info})[0] in (201, 409))
        self.token, self.began = None, time.time()
        threads = [self.pace(self.updater(w, 4), 40) for w in range(4)] + [self.pace(self.turner(w), 25) for w in range(2)]
        threads += [self.pace(self.reader, 60) for _ in range(2)] + [self.pace(self.querier, 20), self.pace(self.follower, 5), self.pace(self.expirer, 40), self.pace(self.dropper, 0.1)]
        threads.append(threading.Thread(target=self.restarter, daemon=True))
        for t in threads:
            t.start()
        while not self.stop.wait(sample_every) and not self.problems:
            self.measure()
        self.stop.set()
        for t in threads:
            t.join(60)
        if self.problems:
            fail(f"{self.name}: {self.problems[:3]}")
        if any(t.is_alive() for t in threads):
            fail(f"{self.name}: a request hangs")
        self.finish()

    def finish(self):
        s = self.s
        s.start_all()
        for i in range(self.size):
            s.ready(i, 60)
        docs = s.everything(0, "c")
        seen = {int(k[1]): d["n"] for k, d in docs.items()}
        for k, n in self.acked.items():
            if not n <= seen.get(k, 0) <= self.tried[k]:
                fail(f"{self.name}: {k} ends with {seen.get(k)}, confirmed was {n}")
        while self.follower(0) != 0:
            if self.problems:
                fail(f"{self.name}: {self.problems[:3]}")
        if self.feed != seen:
            fail(f"{self.name}: the change feed ends with {len(set(self.feed.items()) ^ set(seen.items()))} differences")
        markers = {k[1] for k in s.everything(0, "once")}
        if set(self.inserted) - markers or markers - set(self.inserted) - self.unclear:
            fail(f"{self.name}: {len(set(self.inserted) - markers)} inserts are missing, {len(markers - set(self.inserted) - self.unclear)} deleted ones are back")
        time.sleep(self.TTL + 1)
        s.until("everything expired", lambda: s.everything(0, "short") == {})
        names = [c["name"] for c in s.call(0, "GET", "/collections")[1]["collections"] if not c["name"].startswith("temp")]
        if sorted(names) != ["c", "once", "short"]:
            fail(f"{self.name}: collections are {names}")
        for i in range(1, self.size):
            s.until(f"server {i} in the same state", lambda: s.everything(i, "c", "eventual") == docs)
        s.stop_all()

    def trend(self):
        """Averages per quarter. The first one is still warming up."""
        n = len(self.samples) // 4
        if n == 0:
            return "too short for a trend"
        mean = lambda part, key: round(sum(x[key] for x in part) / len(part))
        out = {key: [mean(self.samples[i * n:(i + 1) * n], key) for i in range(4)] for key in self.samples[0] if key != "minute"}
        if self.samples[-1]["minute"] > 9:
            for key, room in {"memory MB": 60, "disk MB": 150, "log MB": 100, "files": 60, "threads": 3}.items():
                if out[key][3] > out[key][1] * 1.4 + room:
                    fail(f"{self.name}: {key} grows: {out[key]}")
        return ", ".join(f"{k} {' '.join(map(str, v))}" for k, v in out.items())


def soak():
    """A single server and a cluster at the same time, for as long as asked."""
    seconds = OPTIONS.minutes * 60
    stop = threading.Event()
    # Often enough to happen a few times in a short run.
    every = min(max(seconds / 8, 6), 90)
    args = ["--partitions", "4", "--memory", str(OPTIONS.megabytes)]
    all_of_them = [Soak("single", Servers(["/v0"], args=args), stop, every * 2), Soak("cluster", Servers(["/v1", "/v2", "/v3"], cluster=True, args=args), stop, every)]
    errors = []

    def go(one):
        try:
            one.run(max(seconds / 40, 5))
        except BaseException as e:
            errors.append(e)
            stop.set()
    threads = [threading.Thread(target=go, args=(one,)) for one in all_of_them]
    for t in threads:
        t.start()
    end = time.time() + seconds
    while time.time() < end and not stop.wait(1):
        pass
    stop.set()
    for t in threads:
        t.join()
    if errors:
        raise errors[0]
    return f"{OPTIONS.minutes:g} minutes" + "".join(f"\n  {one.name}: {one.counts}\n    per quarter: {one.trend()}" for one in all_of_them)


# On this machine: containers

def docker(*args, check=True, **kw):
    r = subprocess.run(["docker", *args], capture_output=True, text=True, **kw)
    if check and r.returncode:
        fail(f"docker {args[0]} ends with {r.returncode}: {r.stderr.strip()[-1500:]} {r.stdout.strip()[-500:]}")
    return r.stdout.strip()


def inside(job, volumes, *options):
    """Runs a job of this script in a container. Its volumes have a fixed size in MB and are in memory, or are
    on the real disk if there is no size."""
    name = f"bbank-hardening-{job}-{os.getpid()}"
    mounts = [x for i, size in enumerate(volumes) for x in (("--tmpfs", f"/v{i}:size={size}m") if size else ("-v", f"{name}-{i}:/v{i}"))]
    try:
        r = subprocess.run(["docker", "run", "--name", name, "--memory", "10g", "-v", f"{os.path.dirname(os.path.abspath(__file__))}:/tests:ro", *mounts, *options,
                            IMAGE, "python3", "-B", "/tests/hardening.py", "--inside", job, "--minutes", str(OPTIONS.minutes), "--megabytes", str(OPTIONS.megabytes)], stdout=subprocess.PIPE, text=True)
    finally:
        docker("rm", "-f", name, check=False)
        for i, size in enumerate(volumes):
            if not size:
                docker("volume", "rm", f"{name}-{i}", check=False)
    if r.returncode:
        fail("see above")
    return r.stdout.strip()


class Machines:
    """Servers in containers of their own with little memory and a port on this machine."""

    def __init__(self, job, size, memory, *args):
        self.name = f"bbank-hardening-{job}-{os.getpid()}"
        self.size, self.memory, self.args = size, memory, args
        self.ports = [None] * size
        self.peak, self.anon, self.phase = {}, {}, "start"
        self.done = threading.Event()
        docker("network", "create", self.name)
        for i in range(size):
            docker("volume", "create", self.node(i))
            self.start(i)
        self.watcher = threading.Thread(target=self.watch, daemon=True)
        self.watcher.start()

    def node(self, i):
        return f"{self.name}-{i}"

    def start(self, i):
        peers = ",".join(f"{self.node(k)}:7071" for k in range(self.size))
        cluster = ["--peers", peers, "--id", str(i)] if self.size > 1 else []
        docker("rm", "-f", self.node(i), check=False)
        docker("run", "-d", "--name", self.node(i), "--network", self.name, "--memory", self.memory, "--memory-swap", self.memory, "-p", "127.0.0.1::7070",
               "-e", "BLOODBANK_KEY=secret", "-v", f"{self.node(i)}:/data", IMAGE, BINARY, "--data", "/data", "--public", *cluster, *self.args)
        self.ports[i] = int(docker("port", self.node(i), "7070/tcp").split(":")[-1])

    def restart(self, i, sig="TERM"):
        """Returns how long it takes until the server answers a strong read."""
        docker("kill", "-s", sig, self.node(i), check=False)
        docker("wait", self.node(i))
        start = time.time()
        self.start(i)
        self.until("ready again", lambda: self.call(i, "POST", "/collections/big/query", {"limit": 1})[0] == 200, 180)
        return time.time() - start

    def watch(self):
        while not self.done.is_set():
            for i in range(self.size):
                text = docker("exec", self.node(i), "sh", "-c", "cat /sys/fs/cgroup/memory.stat; echo hwm $(grep VmHWM /proc/1/status | tr -dc 0-9)", check=False)
                found = dict(line.split()[:2] for line in text.splitlines() if line.startswith(("anon ", "hwm ")) and len(line.split()) > 1)
                if "anon" in found:
                    self.anon[self.phase] = max(self.anon.get(self.phase, 0), int(found["anon"]))
            self.done.wait(0.5)

    def check(self):
        for i in range(self.size):
            state = json.loads(docker("inspect", "-f", "{{json .State}}", self.node(i)))
            if not state["Running"]:
                why = "ran out of memory" if state["OOMKilled"] else f"ended with {state['ExitCode']}"
                fail(f"server {i} {why} during {self.phase}, {self.memories()}, log: {docker('logs', '--tail', '5', self.node(i), check=False)}")

    def memories(self):
        return "memory in MB: " + ", ".join(f"{k} {v // MB}" for k, v in self.anon.items())

    def disk(self, i=0):
        return int(docker("exec", self.node(i), "du", "-sm", "/data").split()[0])

    def call(self, i, *args, timeout=60, headers=None, **kw):
        conn = http.client.HTTPConnection("127.0.0.1", self.ports[i], timeout=timeout)
        try:
            return request(conn, *args, headers={"Authorization": "Bearer secret", **(headers or {})}, **kw)
        finally:
            conn.close()

    def until(self, what, check, seconds=60):
        end, last = time.time() + seconds, None
        while time.time() < end:
            try:
                last = check()
                if last is True:
                    return
            except (OSError, http.client.HTTPException) as e:
                last = repr(e)
                self.check()
            time.sleep(0.05)
        self.check()
        fail(f"{what} not reached after {seconds} s: {last}")

    def close(self):
        self.done.set()
        self.watcher.join(20)
        for i in range(self.size):
            docker("rm", "-f", self.node(i), check=False)
            docker("volume", "rm", self.node(i), check=False)
        docker("network", "rm", self.name, check=False)


SIZES = (300, 2_000, 30_000)


def text_of(i, version=0):
    at = (i * 37 + version * 11) % 60_000
    return TEXT[at:at + SIZES[i % 3]]


def big_document(i, version=0):
    return f'{{"id":"{i}","pk":"k{i // 50}","n":{i},"group":{i % 997},"v":{version},"t":"{text_of(i, version)}"}}'


def together(count, job, threads=8):
    """Runs `job(i)` for all numbers below `count` on several threads."""
    todo, errors = iter(range(count)), []
    lock = threading.Lock()

    def work():
        while not errors:
            with lock:
                i = next(todo, None)
            if i is None:
                return
            try:
                job(i)
            except BaseException as e:
                errors.append(e)
    all_threads = [threading.Thread(target=work, daemon=True) for _ in range(threads)]
    for t in all_threads:
        t.start()
    for t in all_threads:
        t.join()
    if errors:
        raise errors[0]


def large(size):
    """More documents than memory. Everything has to work, only slower."""
    needed = OPTIONS.gigabytes * size * 2 + 8
    if shutil.disk_usage("/").free < needed * 1000 * MB:
        fail(f"needs {needed:.0f} GB of free disk space, to be on the safe side")
    m = Machines("large" if size == 1 else "large-cluster", size, "512m", "--partitions", "8" if size == 1 else "4")
    times = {}
    try:
        def phase(name, job):
            m.phase = name
            start = time.time()
            try:
                out = job()
            except (OSError, http.client.HTTPException):
                time.sleep(1)
                m.check()
                raise
            times[name] = time.time() - start
            m.check()
            print(f"  {name}: {times[name]:.1f} s, {m.anon.get(name, 0) // MB} MB, {m.disk()} MB on disk", file=sys.stderr, flush=True)
            return out

        # Batches of 50 belong to one partition key.
        blocks = int(OPTIONS.gigabytes * 1000 * MB / (sum(SIZES) / 3 * 50))
        total = blocks * 50
        m.until("start", lambda: m.call(0, "POST", "/collections", {"name": "big", "partition_key": "pk", "exclude": ["t"]})[0] in (201, 409))
        versions = {}

        def write(b, version=0):
            ops = ",".join(f'{{"op":"upsert","document":{big_document(i, version)}}}' for i in range(b * 50, b * 50 + 50))
            body = f'{{"partition_key":"k{b}","operations":[{ops}]}}'
            m.until("write", lambda: m.call(b % size, "POST", "/collections/big/batch", body)[0] == 200, 120)
            versions[b] = version

        def right(d):
            i = int(d["id"])
            if d["n"] != i or d["v"] != versions[i // 50] or d["t"] != text_of(i, d["v"]):
                fail(f"document {i} is wrong: {str(d)[:200]}")

        def read(k):
            i = k * 7919 % total
            status, d, _ = m.call(k % size, "GET", f"/collections/big/docs/{i}?pk=k{i // 50}")
            if status != 200:
                fail(f"read returns {status} {d}")
            right(d)

        def pages(path, query, coll="big"):
            """Every document exactly once."""
            seen, token = set(), None
            while True:
                status, data, _ = m.call(0, "POST", f"/collections/{coll}/{path}", {"limit": 1000, "continuation": token, **query})
                if status != 200:
                    fail(f"{path} returns {status} {data}")
                for d in data["documents"]:
                    right(d)
                    if d["id"] in seen:
                        fail(f"{path} returns {d['id']} twice")
                    seen.add(d["id"])
                token = data["continuation"]
                if token is None or (path == "changes" and not data["documents"]):
                    return len(seen)

        def expect(count, wanted):
            if count != wanted:
                fail(f"{count} instead of {wanted} documents")

        def query(k):
            status, data, _ = m.call(k % size, "POST", "/collections/big/query", {"filter": [{"path": "group", "op": "=", "value": k % 997}], "limit": 1000})
            if status != 200 or len(data["documents"]) != len(range(k % 997, total, 997)):
                fail(f"query returns {status}, {len(data.get('documents', []))} documents, {data.get('error')}")

        def sort(k):
            status, data, _ = m.call(k % size, "POST", "/collections/big/query", {"order_by": {"path": "n", "direction": "desc"}, "limit": 100})
            if status != 200 or [d["n"] for d in data["documents"]] != list(range(total - 1, total - 101, -1)):
                fail(f"sorted query returns {status} {str(data)[:300]}")

        phase("load", lambda: together(blocks, write))
        phase("read", lambda: together(3000, read))
        phase("query", lambda: together(200, query))
        phase("sort", lambda: together(8, sort))
        phase("scan", lambda: expect(pages("query", {}), total))
        phase("change feed", lambda: expect(pages("changes", {}), total))
        phase("overwrite", lambda: together(blocks // 4, lambda b: write(b * 4 % blocks, 1)))
        seconds = [phase(f"restart {sig}", lambda: m.restart(size - 1, sig)) for sig in ("TERM", "KILL")]
        phase("read again", lambda: together(3000, read))
        if size > 1:
            def split():
                m.until("split", lambda: m.call(0, "POST", "/cluster/partitions/0/split")[0] == 202)
                m.until("split done", lambda: (lambda p: len(p) == 5 and not any(x["splitting"] for x in p))(m.call(0, "GET", "/status")[1]["partitions"]), 180)
                m.until("readable", lambda: m.call(0, "POST", "/collections/big/query", {"limit": 1000, "filter": [{"path": "group", "op": "=", "value": 1}]})[0] == 200, 60)
            phase("split", split)
        saved = phase("backup", lambda: docker("run", "--rm", "--network", m.name, "--memory", "256m", "--memory-swap", "256m", "-e", "BLOODBANK_KEY=secret", IMAGE, "sh", "-c",
                                               f"{BINARY} backup /tmp/x --server http://{m.node(0)}:7070 2>&1 && ls -l /tmp/x"))
        if f"Saved {total} documents" not in saved:
            fail(f"backup: {saved}")
        phase("scan at the end", lambda: expect(pages("query", {}), total))
        return f"{total} documents, {m.disk()} MB on disk, {m.memories()}, seconds: " + ", ".join(f"{k} {v:.1f}" for k, v in times.items()) + f", ready after {seconds[0]:.1f} and {seconds[1]:.1f} s"
    finally:
        m.close()


def burst():
    """Many large requests at the same time. A small server may refuse some of them, but has to survive."""
    m = Machines("burst", 1, "512m", "--partitions", "8")
    out = []
    try:
        m.until("start", lambda: m.call(0, "POST", "/collections", {"name": "big", "partition_key": "pk", "exclude": ["t"]})[0] in (201, 409))

        def fill_one(b):
            ops = ",".join(f'{{"op":"upsert","document":{big_document(i)}}}' for i in range(b * 50, b * 50 + 50))
            m.until("fill", lambda: m.call(0, "POST", "/collections/big/batch", f'{{"partition_key":"k{b}","operations":[{ops}]}}')[0] == 200)

        together(1000, fill_one)
        large = ",".join(f'{{"op":"upsert","document":{{"id":"{i}","pk":"PK","t":"{TEXT[:70_000]}"}}}}' for i in range(100))
        for name, count, path, body in [("scans", 64, "query", lambda k: {"limit": 1000}), ("sorted queries", 64, "query", lambda k: {"limit": 1000, "order_by": {"path": "n"}}),
                                        ("batches of 7 MB", 32, "batch", lambda k: f'{{"partition_key":"z{k}","operations":[{large.replace("PK", f"z{k}")}]}}')]:
            m.phase, seen = name, {200: 0, 503: 0}

            def one(k):
                status, data, _ = m.call(0, "POST", f"/collections/big/{path}", body(k))
                if status not in seen:
                    fail(f"{name}: {status} {str(data)[:200]}")
                seen[status] += 1
            try:
                together(count, one, count)
            except (OSError, http.client.HTTPException):
                time.sleep(1)
                m.check()
                raise
            time.sleep(0.6)
            m.check()
            if seen[200] == 0:
                fail(f"none of the {name} worked")
            out.append(f"{count} {name}: {seen[503]} refused, {m.anon.get(name, 0) // MB} MB")
        return ", ".join(out)
    finally:
        m.close()


INSIDE = {
    "full-disk": (full_disk, [400]),
    "cluster-one-full": (cluster_one_full, [700] * 3),
    "cluster-all-full": (cluster_all_full, [700] * 3),
    "transfer": (transfer_to_full_disk, [900] * 3),
    "split": (split_on_full_disk, [900] * 3),
    "backup": (backup_and_restore, [400, 160, 600, 600, 600]),
    "file-size": (file_size_limit, [600] * 3),
    "damaged": (damaged_table, [400]),
    "open-files": (open_files, [1200] * 3),
    "soak": (soak, [None] * 4),
}
JOBS = {name: (lambda name=name, volumes=volumes: inside(name, volumes)) for name, (_, volumes) in INSIDE.items()}

JOBS["burst"] = burst
JOBS["large"] = lambda: large(1)
JOBS["large-cluster"] = lambda: large(3)
OPTIONS = argparse.Namespace()


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("job", nargs="*", help=", ".join(JOBS))
    parser.add_argument("--minutes", type=float, default=1)
    parser.add_argument("--gigabytes", type=float, default=2)
    parser.add_argument("--megabytes", type=int, default=0, help="what each server of the soak test may use, 0 for everything")
    parser.add_argument("--inside", help=argparse.SUPPRESS)
    args = parser.parse_args(ARGS, OPTIONS)
    if args.inside:
        print(INSIDE[args.inside][0]() or "")
        return 0
    unknown = [j for j in args.job if j not in JOBS]
    if unknown:
        parser.error(f"unknown job {unknown[0]}, there are: {', '.join(JOBS)}")
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    docker("build", "-t", IMAGE, "-f", "tests/hardening.Dockerfile", ".", cwd=root)
    failed = []
    for name in args.job or JOBS:
        start = time.time()
        try:
            print(name, "ok", JOBS[name](), f"({time.time() - start:.0f} s)", flush=True)
        except (SystemExit, Exception) as e:
            failed.append(name)
            print(name, "FAILED:", e, f"({time.time() - start:.0f} s)", flush=True)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
