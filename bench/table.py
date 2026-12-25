"""Summarises the CSV of bench/run.sh as a Markdown table: median (slowest to fastest run), median p99.

    python3 bench/table.py result.csv [targets…]
"""
import collections
import statistics
import sys

runs = collections.defaultdict(list)
for line in open(sys.argv[1]):
    target, work, clients, *numbers = line.strip().split(",")
    runs[work, int(clients), target].append([float(n) for n in numbers])
targets = sys.argv[2:] or list(dict.fromkeys(t for _, _, t in runs))
print("| Workload | Clients | " + " | ".join(targets) + " |")
print("|---|---|" + "---|" * len(targets))
fmt = lambda n: f"{n:,.0f}"
for work, clients in dict.fromkeys((w, c) for w, c, _ in runs):
    cells = []
    for t in targets:
        v = runs[work, clients, t]
        rate = [x[0] for x in v]
        p99 = "" if work == "load" else f", p99 {statistics.median(x[2] for x in v):.1f} ms"
        cells.append(f"{fmt(statistics.median(rate))} ({fmt(min(rate))}–{fmt(max(rate))}){p99}")
    print(f"| {work} | {clients} | " + " | ".join(cells) + " |")
