---
type: Decision
title: Blood as the language
description: The project is an experiment with Blood, not a database for production.
tags: [language, scope]
status: stable
generated: { by: claude-code/claude-opus-5-6, at: 2026-12-28T20:25:00Z }
sources:
  - id: architecture
    resource: https://github.com/danielgtmn/bloodbank/blob/main/docs/architecture.md
    title: Architecture
    last_modified: 2026-12-28
---

# Decision

Bloodbank is written in Blood, because it is an experiment with that language. For real data, Rust would have been the
recommendation.[^architecture]

# Consequences

- Blood has no backwards compatibility before 1.0. The version is pinned in `AGENTS.md` and `package.lock`.
- A runtime trap ends the whole server. Request data may only go through operations with recoverable errors.
- The README warns against storing data that cannot be lost. That warning stays until the reasons are gone.

[^architecture]: Architecture
