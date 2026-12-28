---
type: Playbook
title: Change the data format
description: How to change stored keys or values without stranding existing data.
tags: [storage, upgrade]
status: stable
generated: { by: claude-code/claude-opus-5-6, at: 2026-12-28T20:25:00Z }
sources:
  - id: architecture
    resource: https://github.com/danielgtmn/bloodbank/blob/main/docs/architecture.md
    title: Architecture
    last_modified: 2026-12-28
  - id: engine
    resource: https://github.com/danielgtmn/bloodbank/blob/main/src/engine.blood
    title: Data folder
    last_modified: 2026-12-28
---

# When

The layout of keys, stored values, the log or the messages between servers changes.

# Steps

1. Raise `FORMAT` in `src/engine.blood`. Older data folders are then refused instead of misread.[^engine]
2. Leave the [backup file](/system/backup.md) alone, or raise its version and keep reading the old one. It is the way across.
3. Update the tables in the architecture document.[^architecture]
4. Test the way a user would go: back up with the old version, restore with the new one.
5. Say in the release notes that a backup is needed before updating.

Servers with different message formats cannot form a cluster, so rolling updates are not possible.

[^architecture]: Architecture
[^engine]: Data folder
