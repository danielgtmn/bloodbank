"""Fasst die CSV von bench/run.sh als Markdown-Tabelle zusammen: Median (kleinster bis größter Lauf), p99 als Median."""
import collections
import statistics
import sys

runs = collections.defaultdict(list)
for line in open(sys.argv[1]):
    target, work, clients, *numbers = line.strip().split(",")
    runs[work, int(clients), target].append([float(n) for n in numbers])
targets = ["blood", "mongo-wildcard", "mongo"]
print("| Arbeitslast | Clients | " + " | ".join(targets) + " |")
print("|---|---|" + "---|" * len(targets))
fmt = lambda n: f"{n:,.0f}".replace(",", ".")
for work, clients in dict.fromkeys((w, c) for w, c, _ in runs):
    cells = []
    for t in targets:
        v = runs[work, clients, t]
        rate = [x[0] for x in v]
        p99 = "" if work == "laden" else f", p99 {statistics.median(x[2] for x in v):.1f} ms".replace(".", ",")
        cells.append(f"{fmt(statistics.median(rate))} ({fmt(min(rate))}–{fmt(max(rate))}){p99}")
    print(f"| {work} | {clients} | " + " | ".join(cells) + " |")
