"""Plants bugs on purpose and checks that the tests find them. Only works on copies.

    python3 tests/mutants.py [part of a name]
"""
import concurrent.futures
import os
import pathlib
import shutil
import signal
import subprocess
import sys
import tempfile

ROOT = pathlib.Path(__file__).resolve().parent.parent
RAFT, HARNESS = "raft/raft.blood", "raft/cluster_tests.blood"
SIM = ["src/raft", "-k", "simulation"]
SPLIT = ["src/split_tests.blood"]
BACKUP = ["src/export_tests.blood"]
LOG = ["src/ledger_tests.blood", "src/journal_tests.blood", "src/engine_tests.blood"]
RULES = ["src/raft/raft_tests.blood"]
CONFIRM = ["src/confirm_tests.blood"]
GROUPS = ["src/aggregate_tests.blood", "src/query_tests.blood"]
ENGINE = ["src/engine_tests.blood", "-k", "every answer is true"]
FAULTS = ["src/fault_tests.blood"]
# name, file, old, new, tests
MUTANTS = [
    ("raft: majority too small", RAFT, "count_bits(c.voters) / 2 + 1", "count_bits(c.voters) / 2", SIM),
    ("raft: read-only copies count as votes", RAFT, "majority(r.matched, r.config)", "majority(r.matched, Config { voters: r.config.voters | r.config.learners })", RULES),
    ("raft: two voters change at once", RAFT, "|| count_bits(to.voters ^ r.config.voters) > 1", "", RULES),
    ("raft: next change before the last is final", RAFT, "r.config_at > r.commit || ", "", RULES),
    ("raft: change before the first own entry", RAFT, "|| r.term_at(r.commit) != r.term { return .None }\n    if to", "{ return .None }\n    if to", RULES),
    ("raft: replaced change stays in force", RAFT, "r.log.truncate(at - r.base - 1)\n            r.find_config()", "r.log.truncate(at - r.base - 1)", RULES),
    ("raft: removed server may campaign", RAFT, "|| !r.config.is_voter(r.id) || r.last_index() == 0 { return }", "{ return }", RULES),
    ("raft: removed server disturbs elections", RAFT, "        if r.leader is .Some(_) && !r.config.is_voter(m.from) { return }\n", "", RULES),
    ("raft: leader keeps its role after a transfer", RAFT, "if term > r.term { r.follow(term, .None) }", "if term > r.term { r.term = term }", ["src/raft", "-k", "joins two others"]),
    ("raft: wiped server votes", RAFT, "        if r.last_index() == 0 { return }\n        // A removed", "        // A removed", RULES),
    ("raft: wiped server vouches for old data", RAFT, " && stay == r.stays[m.from] {", " {", RULES),
    ("raft: vote despite an older log", RAFT, "!old && complete && free", "!old && free", SIM),
    ("raft: two votes per term", RAFT, "!old && complete && free", "!old && complete", SIM),
    ("raft: vote forgotten after a crash", HARNESS, "voted_for: old.voted_for, base", "voted_for: .None, base", ["src/raft", "-k", "two elections and a crash"]),
    ("raft: last entry lost after a crash", HARNESS, "c.crashes += 1\n            let old = c.nodes[i].clone()\n", "c.crashes += 1\n            let old = c.nodes[i].clone()\n            old.log.truncate(old.log.len() * 3 / 4)\n", SIM),
    ("raft: old term committed directly", RAFT, "index > r.commit && r.term_at(index) == r.term", "index > r.commit", ["src/raft", "-k", "from an old term"]),
    ("raft: old message truncates the log", RAFT, "if r.term_at(at) == entries[i].term { continue }", "", SIM),
    ("raft: contradiction stays", RAFT, "r.log.truncate(at - r.base - 1)", "continue", SIM),
    ("raft: previous entry unchecked", RAFT, "|| (prev_index > r.base && r.term_at(prev_index) != prev_term)", "", SIM),
    ("raft: more committed than checked", RAFT, "std.num.min(commit, end)", "std.num.min(commit, r.last_index())", RULES),
    ("raft: read without a majority", RAFT, "for read in r.reads { if read.id <= seen {", "for read in r.reads { if true {", RULES),
    ("raft: read before the first own entry", RAFT, "    if r.role != .Leader || r.term_at(r.commit) != r.term { return .None }", "    if r.role != .Leader { return .None }", SIM),
    ("raft: agreement of a minority is enough", "raft/lead.blood", "Config { voters: l.voters }.quorum()", "Config { voters: l.voters }.quorum() - 1", SIM),
    ("raft: answers before the first own entry", "raft/lead.blood", " && r.term_at(r.commit) == r.term", "", SIM),
    ("raft: vote leaves before its term shows", "group.blood", "    e.lanes[partition].set_term(r.term)\n", "    defer e.lanes[partition].set_term(r.term)\n", CONFIRM),
    ("raft: messages from a term that does not show yet", "group.blood", "    if m.term > e.lanes[partition].term_now() { return }\n", "", CONFIRM),
    ("raft: leader of an outdated term answers", "confirm.blood", "if l.term == e.vouch(partition) { return lead }", "return lead", CONFIRM),
    ("raft: successor is called before it has everything", RAFT, "if r.heir == .Some(to) && r.matched[to] == r.last_index() {", "if r.heir == .Some(to) {", RULES),
    ("raft: new entries while handing over", RAFT, "|| r.heir is .Some(_) || data.is_empty()", "|| data.is_empty()", RULES),
    ("raft: anybody can start an election", RAFT, "if !old && r.leader == .Some(m.from) { r.campaign() }", "if !old { r.campaign() }", RULES),
    ("raft: leader waits for its successor forever", RAFT, "        r.patience -= 1\n        if r.patience == 0 { r.heir = .None }\n", "", RULES),
    ("raft: removed server never hears about it", RAFT, "if gone >> i & 1 == 1 && i != r.id { r.send_append(i) }", "", RULES),
    ("raft: a server that is behind ignores new voters", RAFT, "if r.leader is .Some(_) && !r.config.is_voter(m.from)", "if !r.config.is_voter(m.from)", RULES),
    ("raft: transfer replaces newer data", RAFT, "if index <= r.commit { return false }", "", RULES),
    ("raft: transfer keeps a contradicting log", RAFT, "if index <= r.last_index() && r.term_at(index) == term {", "if index <= r.last_index() {", RULES),
    ("raft: wrong position after compaction", RAFT, "if i >= drop { kept.push(e) }", "if i > drop { kept.push(e) }", SIM),
    ("raft: missing data goes unnoticed", RAFT, "r.needs_snapshot[from] = r.next[from] <= r.base", "", SIM),
    ("raft: gap in the stream goes unnoticed", RAFT, "r.next[from] = std.num.max(r.matched[from] + 1, std.num.min(prev, index + 1))", "", SIM),
    ("raft: entries for a server that needs all the data", RAFT, "while !r.needs_snapshot[to] && at <", "while at <", RULES),
    ("raft: no random waiting time", "raft/pace.blood", "ELECTION_TICKS + roll % ELECTION_TICKS", "ELECTION_TICKS", SIM),
    ("query: duplicate matches from arrays", "query.blood", "if in_range && std.bytes.cmp(other, key) is .Less { return false }", "", []),
    ("query: cut-off length of texts", "query.blood", "t.len() < INDEX_TEXT_BYTES", "t.len() <= INDEX_TEXT_BYTES", []),
    ("query: bounds in arrays combined", "query.blood", "if !f.path.has_items() {", "if true {", []),
    ("query: empty copy passes for no data", "engine.blood", "if e.clustered() && p.applied().index == 0 { fail moved() }", "", GROUPS),
    ("query: pages do not fit into one message", "engine.blood", "wanted[i] && bytes < SCAN_BYTES &&", "wanted[i] &&", CONFIRM),
    ("groups: fields missing with an exact index", "partition.blood", "|| q.order is .Some(_) || grouped {", "|| q.order is .Some(_) {", GROUPS),
    ("groups: sums lose what does not fit", "aggregate.blood", "            parts[kept] = rest\n            kept += 1\n", "", GROUPS),
    ("groups: exact halves rounded wrongly", "aggregate.blood", "if twice == next - sum { sum = next }", "", GROUPS),
    ("groups: merging forgets the other sum", "aggregate.blood", "    for part in other.parts { add_exactly(mut t.parts, part) }\n", "", GROUPS),
    ("groups: null counts as the smallest value", "aggregate.blood", ".Min | .Max => if value != .Null {", ".Min | .Max => if true {", GROUPS),
    ("groups: average over everything", "aggregate.blood", ".Sum | .Avg => if value is .Num(x) {\n            t.count", ".Sum | .Avg => if value is .Num(x) {\n            t.count = t.count.wrapping_add(1)\n            t.count", GROUPS),
    ("groups: no group over nothing", "aggregate.blood", "if q.by.is_empty() { let _ = g.place(b\"\", q.aggregates.len()) }", "", GROUPS),
    ("groups: long texts are lumped together", "aggregate.blood", "        k.push_bytes(std.crypto.sha256(g.key))\n", "", GROUPS),
    ("groups: last group of a page repeated", "aggregate.blood", "if !(q.cmp(last, rank) is .Less) { continue }", "if q.cmp(last, rank) is .Greater { continue }", GROUPS),
    ("groups: continuation fits other groups", "query.blood", "\"filter\", \"group_by\", \"aggregate\", \"order_by\"] {", "\"filter\", \"order_by\"] {", GROUPS),
    ("groups: partition stops after the first piece", "engine.blood", "if !done { all.next = .Some(at) }", "", GROUPS),
    ("groups: empty copy passes for no data", "engine.blood", "            if p.applied().index < applied { fail moved() }\n", "", GROUPS),
    ("query: ranges in arrays count as exact", "query.blood", "    if path.has_items() { return false }\n    // `=`", "    // `=`", []),
    ("query: filters next to an exact one go unnoticed", "query.blood", "    if q.filters.len() > 1 { for f in q.filters { if f.op == .Eq { return false } } }\n", "", []),
    ("query: long texts count as exact", "query.blood", "|| !exact(f.value) || f.op is", "|| f.op is", []),
    ("query: filters on other fields go unnoticed", "query.blood", "f.path.text != path.text || !exact", "!exact", []),
    ("split: copy of replaced data is used", "group.blood", "    if applied == b.applied { return .Some(state) }", "    if true { return .Some(state) }", SPLIT),
    ("split: a copy without room leaves its remains", "group.blood", "        // Others need the room.\n        std.sys.Fs.remove_tree(path) ?? ()\n", "", SPLIT),
    ("split: leftovers stay visible", "partition.blood", "match read_text_key(doc_tail, 0) { .Some(pk) => own.contains(pk_hash(pk)), .None => false }", "true", SPLIT),
    ("split: outdated map goes unnoticed", "partition.blood", "    if !p.range.covers(expected) { fail moved() }\n    let own", "    let own", SPLIT),
    ("split: leftovers count while expiring", "partition.blood", "if is_own(own, key[13..]) { keys.push(key.to_vec()) }", "keys.push(key.to_vec())", SPLIT),
    ("split: new partition counts from zero", "partition.blood", "    p.counter = counter\n    let batch", "    let batch", SPLIT),
    ("split: position forgets the other half", "engine.blood", "        for m in c.marks { marks.push(m.clone()) }\n", "", SPLIT),
    ("split: old tokens skip the new partition", "session.blood", "if found { s.floor(from) } else { 0 }", "0", SPLIT),
    ("log: damaged record goes unnoticed", "ledger.blood", "if !newest || record_end(data, next, number) is .Some(_) { fail kv.Error.Corrupt }", "", LOG),
    ("log: checksum unchecked", "ledger.blood", "    if u32_of(data[at..]) != std.hash.crc32c(data[at + 4..end]) { return .None }\n", "", LOG),
    ("log: old records of a reused segment count", "ledger.blood", " || u64_of(data[at + 8..]) != number { return .None }", " { return .None }", LOG),
    ("log: needed segment is freed", "ledger.blood", "if number >= oldest { kept.push(number); continue }", "if number >= f.number { kept.push(number); continue }", LOG),
    ("log: new segment without heads", "ledger.blood", "    for p in 0..f.tracks.len() {\n        heads.push_byte", "    for p in 0..1 {\n        heads.push_byte", LOG),
    ("log: replaced entries come back", "ledger.blood", "if old >= first { shorten(mut logs[p], old - (first - 1)) } else if", "if", LOG),
    ("log: nothing caught up after a crash", "engine.blood", "for i in applied + 1..=last {", "for i in last + 1..=last {", LOG),
    ("log: let go before the data is stored", "engine.blood", "    e.lanes[partition].part.with { mut p => p.sync()? }\n    e.ledger", "    e.ledger", LOG),
    ("log: lets go of more than the tables contain", "partition.blood", "        p.stored = p.applied.index\n", "        p.stored = p.applied.index + 1\n", LOG),
    ("log: lets go of what is not in tables", "engine.blood", "        s.base = stored\n", "        s.base = last\n", LOG),
    ("log: quiet partition holds a segment forever", "engine.blood", "        if !e.clustered() && e.ledger.is_crowded_by(i) { e.let_go(i) ?? () }\n", "", LOG),
    ("log: start of a batch counts twice", "partition.blood", "p.flush_group(mut pending, so_far, before)?", "p.flush_group(mut pending, .None, before)?", LOG),
    ("reads: reactor waits for a mapped page", "engine.blood", "if !p.is_in_memory(c, pk, id) {", "if false {", []),
    ("reads: flushed documents count as in memory", "partition.blood", "        p.fresh = Set.new()\n", "", []),
    ("backup: split goes unnoticed", "partition.blood", "    if !p.range.contains(first) { fail moved() }\n", "", BACKUP),
    ("backup: leftovers of a split included", "partition.blood", "if doc.is_expired(now) || !is_own(range, e.key.view_of()[5..]) { continue }", "if doc.is_expired(now) { continue }", BACKUP),
    ("backup: reads the current state", "partition.blood", "for e in p.db.scan_at(.Some(at.view_of()), .Some(end.view_of()), snap)? {", "let _ = snap.seq()\n        for e in p.db.scan(.Some(at.view_of()), .Some(end.view_of()))? {", BACKUP),
    ("backup: large pieces are cut off", "partition.blood", "if sent >= PAGE_BYTES { return (out, .Some(after_key(e.key))) }", "if sent >= PAGE_BYTES { break }", BACKUP),
    ("backup: later collections included", "partition.blood", "if at[0] != TAG_DOC || id > known", "if at[0] != TAG_DOC || id > known + 1", BACKUP),
    ("backup: expiry starts over", "export.blood", "(expires - now - 1) / 1000 + 1", "(expires - now - 1) / 1000 + 100", BACKUP),
    ("backup: pins are never released", "export.blood", ".Some(last) => !is_old(last)", ".Some(_) => true", BACKUP),
    ("partition: leftovers in the index", "partition.blood", ".Less => { batch.delete(old[i]); i += 1 }", ".Less => { i += 1 }", []),
    ("partition: other partition keys", "partition.blood", "if std.bytes.starts_with(key[tail..], plan.tail)", "if true", []),
    ("partition: batch not rolled back", "partition.blood", ".Some(doc) => pending.docs.insert(key, doc)", ".Some(_) => {}", []),
    ("fault: disk error becomes a result", "partition.blood", "if last is .Some(_) { if out[i] is", "if false { if out[i] is", FAULTS),
    ("fault: changes stay in the log although nobody could apply them", "engine.blood", ".Err(err) => fail e.withdraw(partition, mut s, err) }", ".Err(_) => { s.stuck = true; fail unknown_outcome() } }", ENGINE),
    ("fault: withdrawn changes stay in the log", "engine.blood", "first: 0, last: reached, entries: []", "first: 0, last: s.last + 1, entries: []", ENGINE),
    ("log: unfinished segment stays on a full disk", "ledger.blood", "    if made is .Err(e) {\n        std.sys.Fs.remove(path) ?? ()\n", "    if made is .Err(e) {\n", LOG),
    ("fault: written changes count as failed", "partition.blood", "while end < commands.len() && shares_sync(commands[end]) { end += 1 }", "end = commands.len()", FAULTS),
    ("fault: unclear outcome counts as failed", "fault.blood", ".CommitUnknown => Fault { cause: .Some(e), ..unknown_outcome() }", ".CommitUnknown => Fault { cause: .Some(e), ..damaged_data() }", FAULTS),
    ("partition: a restart forgets what to clean up", "partition.blood", "dead_bytes: dead, dead_stored: dead", "dead_bytes: 0, dead_stored: 0", FAULTS),
    ("raft: busy leader without a sign of life", RAFT, "    if r.role != .Leader { return out }", "    return out", RULES),
    ("partition: group does not see itself", "partition.blood", "pending.docs.insert(key, next)", "", []),
]


# The compiler keeps about 100 MB for every copy it has seen. With a cache of its own, that is gone afterwards.
CACHE = tempfile.TemporaryDirectory(prefix="bbank-mutants-cache-")
ENV = {**os.environ, "BLOOD_CACHE_DIR": os.path.realpath(CACHE.name)}


def check(mutant):
    name, file, old, new, tests = mutant
    with tempfile.TemporaryDirectory(prefix="bbank-mutant-") as folder:
        folder = pathlib.Path(folder)
        for item in ("package.blood", "package.lock"):
            shutil.copy(ROOT / item, folder)
        shutil.copytree(ROOT / "src", folder / "src")
        path = folder / "src" / file
        text = path.read_text()
        if old and text.count(old) != 1:
            return name, f"INVALID: place found {text.count(old)} times"
        if old:
            path.write_text(text.replace(old, new))
        # The large models are left out, they would slow down every run.
        code, out = run_tests(["blood", "test", *(tests or ["src/query_tests.blood", "src/engine_tests.blood"])], folder)
        if code is None:
            # Without a bug, every run ends.
            return name, "found"
        if "refused=0" not in out:
            return name, "INVALID: does not build\n" + out[-1500:]
        return name, "found" if code else "NOT FOUND"


running = set()


def run_tests(command, folder):
    """Exit code and output. The code is `None` if the run does not end. The compiler starts the tests as separate
    programs, and those would go on forever if only the compiler was stopped."""
    p = subprocess.Popen(command, cwd=folder, env=ENV, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, start_new_session=True)
    running.add(p.pid)
    try:
        out = p.communicate(timeout=1500)[0]
        return p.returncode, out
    except subprocess.TimeoutExpired:
        return None, ""
    finally:
        stop(p.pid)
        running.discard(p.pid)


def stop(group):
    try:
        os.killpg(group, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass


def stop_all(*_):
    for group in list(running):
        stop(group)
    shutil.rmtree(CACHE.name, ignore_errors=True)
    os._exit(1)


if __name__ == "__main__":
    signal.signal(signal.SIGTERM, stop_all)
    signal.signal(signal.SIGINT, stop_all)
    subprocess.run(["blood", "pkg", "fetch"], cwd=ROOT, env=ENV, check=True, capture_output=True)
    chosen = [m for m in MUTANTS if len(sys.argv) < 2 or sys.argv[1] in m[0]]
    if not chosen:
        sys.exit(f"No bug has \"{sys.argv[1]}\" in its name.")
    # If the tests already fail without a bug, "found" means nothing.
    plain = {tuple(m[4]): ("without a bug: " + " ".join(m[4] or ["engine"]), RAFT, "", "", m[4]) for m in chosen}
    with concurrent.futures.ThreadPoolExecutor(8) as pool:
        baseline = list(pool.map(check, plain.values()))
        for name, verdict in baseline:
            print(f"{name}: {'passed' if verdict == 'NOT FOUND' else 'FAILED ' + verdict}")
        if any(verdict != "NOT FOUND" for _, verdict in baseline):
            sys.exit(1)
        results = []
        for name, verdict in pool.map(check, chosen):
            print(f"{name}: {verdict}", flush=True)
            results.append((name, verdict))
    sys.exit(any(v != "found" for _, v in results))
