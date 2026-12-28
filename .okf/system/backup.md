---
type: Component
title: Backup and restore
description: Saves a running database to a JSON Lines file and loads it into any empty one.
resource: https://github.com/danielgtmn/bloodbank/blob/main/src/export.blood
tags: [backup, operations]
status: stable
generated: { by: claude-code/claude-opus-5-6, at: 2026-12-28T20:25:00Z }
sources:
  - id: architecture
    resource: https://github.com/danielgtmn/bloodbank/blob/main/docs/architecture.md
    title: Architecture
    last_modified: 2026-12-28
  - id: backup
    resource: https://github.com/danielgtmn/bloodbank/blob/main/src/backup.blood
    title: Backup program
    last_modified: 2026-12-28
---

# Overview

`bbank backup` and `bbank restore` are HTTP clients. The leader of each [partition](/system/partition.md) pins its state and hands
it out in pieces.[^architecture] The file is independent of partitions, servers and the data folder format.

# File

| Line | Content |
|---|---|
| First | `bloodbank_backup` (version of the file), `created`, `collections` |
| One per document | `collection`, `expires` (only if it expires), `document` |
| Last | `complete`, `documents`, `checksum` (CRC-32C of everything before) |

# Guarantees and limits

- Every partition is saved as of one moment, but not all of them as of the same one.
- Batches are never saved in part, because they never span partition keys.
- Restored documents get new ETags. Their expiry time stays the same.
- The file is not encrypted.

The program is in `src/backup.blood`, the server side in `src/export.blood`.[^backup]

# Related

Use it to [carry data to a new version](/playbooks/change-the-data-format.md).

[^architecture]: Architecture
[^backup]: Backup program
