---
type: Component
title: HTTP interface
description: Reactors accept requests, workers answer them, and reads from memory are answered at once.
resource: https://github.com/danielgtmn/bloodbank/blob/main/src/api.blood
tags: [http, threads, performance]
status: stable
generated: { by: claude-code/claude-opus-5-6, at: 2026-12-28T21:00:00Z }
sources:
  - id: architecture
    resource: https://github.com/danielgtmn/bloodbank/blob/main/docs/architecture.md
    title: Architecture
    last_modified: 2026-12-28
---

# Overview

Reactors accept and parse requests and hand them to worker threads, because a request may have to wait for the disk or
a majority. On a single server, a read of one document that is still in memory is answered on the reactor itself. A
single server on Linux has up to four reactors that share the port.[^architecture]

# Rules

- A reactor never waits, because it serves many connections. Whatever it does itself may only try locks that are held
  during a disk access, must run under `std.sys.Fs.Empty`, which refuses every access to files, and only read what
  `Part.is_in_memory` vouches for, because mapped tables need no such access.
- If the reactor cannot answer, it hands the request over unchanged. Both ways check host and key first and give the same
  answers.
- The port is opened once without sharing before the reactors share it. Otherwise a second server would go unnoticed.
- Runtime traps in a handler end the whole server.

# Related

Reads end up in a [partition](/system/partition.md).

[^architecture]: Architecture
