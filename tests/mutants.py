"""Baut absichtlich Fehler ein und prüft, dass die Tests sie finden. Arbeitet nur in Kopien.

    python3 tests/mutants.py [Namensteil]
"""
import concurrent.futures
import pathlib
import shutil
import subprocess
import sys
import tempfile

ROOT = pathlib.Path(__file__).resolve().parent.parent
RAFT, HARNESS = "raft/raft.blood", "raft/cluster_tests.blood"
SIM = ["src/raft", "-k", "Simulation"]
# Name, Datei, alt, neu, Tests
MUTANTS = [
    ("raft: Mehrheit zu klein", RAFT, "r.size / 2 + 1", "r.size / 2", SIM),
    ("raft: Stimme trotz älterem Protokoll", RAFT, "!old && complete && free", "!old && free", SIM),
    ("raft: zwei Stimmen je Amtszeit", RAFT, "!old && complete && free", "!old && complete", SIM),
    ("raft: Stimme nach Absturz vergessen", HARNESS, "old.term, old.voted_for, old.log", "old.term, .None, old.log", ["src/raft", "-k", "zwei Wahlen und ein Absturz"]),
    ("raft: letzter Eintrag nach Absturz weg", HARNESS, "c.nodes[i] = Raft.new", "old.log.truncate(old.log.len() * 3 / 4)\n            c.nodes[i] = Raft.new", SIM),
    ("raft: alte Amtszeit direkt festgelegt", RAFT, "index > r.commit && r.term_at(index) == r.term", "index > r.commit", ["src/raft", "-k", "aus alter Amtszeit"]),
    ("raft: alte Nachricht kürzt Protokoll", RAFT, "if r.term_at(at) == entries[i].term { continue }", "", SIM),
    ("raft: Widerspruch bleibt stehen", RAFT, "r.log.truncate(at - 1)", "continue", SIM),
    ("raft: vorheriger Eintrag ungeprüft", RAFT, "|| r.term_at(prev_index) != prev_term", "", SIM),
    ("raft: mehr festgelegt als geprüft", RAFT, "std.num.min(commit, end)", "std.num.min(commit, r.last_index())", SIM),
    ("raft: Lesen ohne Mehrheit", RAFT, "for read in r.reads { if read.id <= seen {", "for read in r.reads { if true {", SIM),
    ("raft: Lesen vor erstem eigenen Eintrag", RAFT, "|| r.term_at(r.commit) != r.term", "", SIM),
    ("raft: keine Zufallswartezeit", "raft/pace.blood", "ELECTION_TICKS + roll % ELECTION_TICKS", "ELECTION_TICKS", SIM),
    ("abfrage: doppelte Treffer aus Arrays", "query.blood", "if in_range && std.bytes.cmp(other, key) is .Less { return false }", "", []),
    ("abfrage: Grenze gekürzter Texte", "query.blood", "t.len() < INDEX_TEXT_BYTES", "t.len() <= INDEX_TEXT_BYTES", []),
    ("abfrage: Grenzen in Arrays verbunden", "query.blood", "if !f.path.has_items() {", "if true {", []),
    ("partition: Reste im Index", "partition.blood", ".Less => { batch.delete(old[i]); i += 1 }", ".Less => { i += 1 }", []),
    ("partition: fremde Partition Keys", "partition.blood", "if std.bytes.starts_with(key[tail..], plan.tail)", "if true", []),
    ("partition: Batch nicht zurückgerollt", "partition.blood", ".Some(doc) => pending.docs.insert(key, doc)", ".Some(_) => {}", []),
    ("partition: Gruppe sieht sich nicht", "partition.blood", "pending.docs.insert(key, next)", "", []),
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
            return name, f"UNGÜLTIG: Stelle {text.count(old)}-mal gefunden"
        if old:
            path.write_text(text.replace(old, new))
        # Die großen Modelle bleiben außen vor, sie würden jeden Durchlauf verlängern.
        run = subprocess.run(["blood", "test", *(tests or ["src/query_tests.blood", "src/engine_tests.blood"])], cwd=folder, capture_output=True, text=True, timeout=300)
        out = run.stdout + run.stderr
        if "refused=0" not in out:
            return name, "UNGÜLTIG: baut nicht\n" + out[-1500:]
        return name, "gefunden" if run.returncode else "NICHT GEFUNDEN"


if __name__ == "__main__":
    chosen = [m for m in MUTANTS if len(sys.argv) < 2 or sys.argv[1] in m[0]]
    # Scheitern die Tests schon ohne Fehler, sagt „gefunden“ nichts.
    plain = {tuple(m[4]): ("ohne Fehler: " + " ".join(m[4] or ["Schritt 1"]), RAFT, "", "", m[4]) for m in chosen}
    with concurrent.futures.ThreadPoolExecutor(8) as pool:
        baseline = list(pool.map(check, plain.values()))
        for name, verdict in baseline:
            print(f"{name}: {'bestanden' if verdict == 'NICHT GEFUNDEN' else 'GESCHEITERT ' + verdict}")
        if any(verdict != "NICHT GEFUNDEN" for _, verdict in baseline):
            sys.exit(1)
        results = list(pool.map(check, chosen))
    for name, verdict in results:
        print(f"{name}: {verdict}")
    sys.exit(any(v != "gefunden" for _, v in results))
