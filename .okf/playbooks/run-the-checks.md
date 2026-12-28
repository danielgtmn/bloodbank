---
type: Playbook
title: Run the checks
description: What to run before a change is done, and what each check proves.
tags: [testing, contributing]
status: stable
generated: { by: claude-code/claude-opus-5-6, at: 2026-12-28T20:25:00Z }
sources:
  - id: architecture
    resource: https://github.com/danielgtmn/bloodbank/blob/main/docs/architecture.md
    title: Architecture
    last_modified: 2026-12-28
  - id: agents
    resource: https://github.com/danielgtmn/bloodbank/blob/main/AGENTS.md
    title: Instructions for contributors
    last_modified: 2026-12-28
---

# Steps

```sh
export PATH="$HOME/.blood/bin:$PATH"
blood test                       # while working
blood check && blood lint && blood build -o ./bbank
python3 tests/e2e.py ./bbank
python3 tests/chaos.py ./bbank   # add a duration and the name of a job to run only that one
python3 tests/mutants.py         # after changes to Raft, queries, splits or backups
python3 tests/hardening.py       # after changes to storage, memory or the log; needs Docker
```

The order comes from `AGENTS.md`.[^agents]

# What each one covers

| Check | Covers |
|---|---|
| `blood test` | Units, Raft model checking and simulation, random queries against a full scan |
| `tests/e2e.py` | HTTP interface, backup files, `kill -9` while writing |
| `tests/chaos.py` | Real clusters with killed, frozen and cut off servers |
| `tests/mutants.py` | Whether the tests notice planted bugs |
| `tests/hardening.py` | Full disks, little memory, few open files, damaged tables, long runs |

The section on tests in the architecture document lists what is not covered.[^architecture]

[^architecture]: Architecture
[^agents]: Instructions for contributors
