"""Plants bugs on purpose and checks that the tests find them. Only works on copies.

    python3 tests/mutants.py [part of a name]
"""
import concurrent.futures
import pathlib
import shutil
import subprocess
import sys
import tempfile

ROOT = pathlib.Path(__file__).resolve().parent.parent
RAFT, HARNESS = "raft/raft.blood", "raft/cluster_tests.blood"
SIM = ["src/raft", "-k", "simulation"]
RULES = ["src/raft/raft_tests.blood"]
# name, file, old, new, tests
MUTANTS = [
    ("raft: majority too small", RAFT, "r.voters / 2 + 1", "r.voters / 2", SIM),
    ("raft: read-only copies count as votes", RAFT, "majority(r.matched.view_of()[..r.voters], r.quorum())", "majority(r.matched, r.quorum())", RULES),
    ("raft: vote despite an older log", RAFT, "!old && complete && free", "!old && free", SIM),
    ("raft: two votes per term", RAFT, "!old && complete && free", "!old && complete", SIM),
    ("raft: vote forgotten after a crash", HARNESS, "voted_for: old.voted_for", "voted_for: .None", ["src/raft", "-k", "two elections and a crash"]),
    ("raft: last entry lost after a crash", HARNESS, "c.nodes[i] = Raft.new", "old.log.truncate(old.log.len() * 3 / 4)\n            c.nodes[i] = Raft.new", SIM),
    ("raft: old term committed directly", RAFT, "index > r.commit && r.term_at(index) == r.term", "index > r.commit", ["src/raft", "-k", "from an old term"]),
    ("raft: old message truncates the log", RAFT, "if r.term_at(at) == entries[i].term { continue }", "", SIM),
    ("raft: contradiction stays", RAFT, "r.log.truncate(at - r.base - 1)", "continue", SIM),
    ("raft: previous entry unchecked", RAFT, "|| (prev_index > r.base && r.term_at(prev_index) != prev_term)", "", SIM),
    ("raft: more committed than checked", RAFT, "std.num.min(commit, end)", "std.num.min(commit, r.last_index())", RULES),
    ("raft: read without a majority", RAFT, "for read in r.reads { if read.id <= seen {", "for read in r.reads { if true {", SIM),
    ("raft: read before the first own entry", RAFT, "|| r.term_at(r.commit) != r.term", "", SIM),
    ("raft: transfer replaces newer data", RAFT, "if index <= r.commit { return false }", "", RULES),
    ("raft: transfer keeps a contradicting log", RAFT, "if index <= r.last_index() && r.term_at(index) == term {", "if index <= r.last_index() {", RULES),
    ("raft: wrong position after compaction", RAFT, "if i >= drop { kept.push(e) }", "if i > drop { kept.push(e) }", SIM),
    ("raft: missing data goes unnoticed", RAFT, "r.needs_snapshot[from] = r.next[from] <= r.base", "", SIM),
    ("raft: gap in the stream goes unnoticed", RAFT, "r.next[from] = std.num.max(r.matched[from] + 1, std.num.min(prev, index + 1))", "", SIM),
    ("raft: no random waiting time", "raft/pace.blood", "ELECTION_TICKS + roll % ELECTION_TICKS", "ELECTION_TICKS", SIM),
    ("query: duplicate matches from arrays", "query.blood", "if in_range && std.bytes.cmp(other, key) is .Less { return false }", "", []),
    ("query: cut-off length of texts", "query.blood", "t.len() < INDEX_TEXT_BYTES", "t.len() <= INDEX_TEXT_BYTES", []),
    ("query: bounds in arrays combined", "query.blood", "if !f.path.has_items() {", "if true {", []),
    ("partition: leftovers in the index", "partition.blood", ".Less => { batch.delete(old[i]); i += 1 }", ".Less => { i += 1 }", []),
    ("partition: other partition keys", "partition.blood", "if std.bytes.starts_with(key[tail..], plan.tail)", "if true", []),
    ("partition: batch not rolled back", "partition.blood", ".Some(doc) => pending.docs.insert(key, doc)", ".Some(_) => {}", []),
    ("partition: group does not see itself", "partition.blood", "pending.docs.insert(key, next)", "", []),
]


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
        run = subprocess.run(["blood", "test", *(tests or ["src/query_tests.blood", "src/engine_tests.blood"])], cwd=folder, capture_output=True, text=True, timeout=300)
        out = run.stdout + run.stderr
        if "refused=0" not in out:
            return name, "INVALID: does not build\n" + out[-1500:]
        return name, "found" if run.returncode else "NOT FOUND"


if __name__ == "__main__":
    chosen = [m for m in MUTANTS if len(sys.argv) < 2 or sys.argv[1] in m[0]]
    # If the tests already fail without a bug, "found" means nothing.
    plain = {tuple(m[4]): ("without a bug: " + " ".join(m[4] or ["engine"]), RAFT, "", "", m[4]) for m in chosen}
    with concurrent.futures.ThreadPoolExecutor(8) as pool:
        baseline = list(pool.map(check, plain.values()))
        for name, verdict in baseline:
            print(f"{name}: {'passed' if verdict == 'NOT FOUND' else 'FAILED ' + verdict}")
        if any(verdict != "NOT FOUND" for _, verdict in baseline):
            sys.exit(1)
        results = list(pool.map(check, chosen))
    for name, verdict in results:
        print(f"{name}: {verdict}")
    sys.exit(any(v != "found" for _, v in results))
