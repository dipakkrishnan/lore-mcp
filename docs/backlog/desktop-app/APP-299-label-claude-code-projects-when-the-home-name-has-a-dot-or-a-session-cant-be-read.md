---
id: APP-299
title: Label Claude Code projects when the home folder's name has a dot or underscore, or a session can't be read
priority: P3
effort: XS
component: desktop-app
status: in-review
related: [APP-009, APP-213]
blockers: []
dependencies: []
github_issue: null
created: 2026-12-04
updated: 2026-12-04
---

## Problem

The Library groups memories into Topics by `project_label`
(`app/desktop/src/renderer.js`, the Topic property and the Topic grouping).
For a Claude Code memory, `snapshot.assemble` uses the folder name of a
session's `cwd` when one is found. Otherwise it falls back to the project
slug with the home folder's slug prefix removed. There are two gaps.

1. **The prefix never matches some homes.** `_surroundings` builds the prefix
   by replacing only `/` with `-`. Claude Code replaces every
   non-alphanumeric character. On this Mac, `code_projects` and `.claude` both
   show up as `-` in `~/.claude/projects`. For a home such as `/Users/jane.doe`
   or `/Users/jane_doe`, the prefix is `-Users-jane.doe-` and never matches
   `-Users-jane-doe-code-app`. The Topic then shows the whole slug. The
   fallback is common: memories outlive the session files, which Claude Code
   deletes after its cleanup period. The same project can also land in two
   Topics, one labelled from a session and one from the bare slug.
2. **One unreadable session file ends the walk.** `_claude_project_labels`
   wraps the whole walk over projects and session files in one
   `try/except OSError`. A single session file that can't be opened (for
   example a `PermissionError`) stops the walk. Every project not yet visited
   loses its session label and falls back to gap 1.

## Proposed approach

Build the prefix the way Claude Code builds slugs, with every
non-alphanumeric character in the home path turned into `-`. Catch `OSError`
per session file, so one unreadable file is skipped and the walk goes on.

## Acceptance criteria

- [ ] With the home `/Users/jane.doe`, `/Users/jane_doe`, `/Users/jane doe` or
      `/Users/jane+doe`, a memory from slug `-Users-jane-doe-code-app` with no
      labelling session gets `project_label == "code-app"`.
- [ ] The existing cases keep their labels: `/Users/owner` with
      `-Users-owner-code-app` and the `-tmp-scratch` slug left whole
      (`tests/test_snapshot_assemble.py`, the surroundings fixture and the
      outside-home case).
- [ ] When opening one project's session file raises `OSError` (a test can
      patch `lore.snapshot._session_cwd` for that one slug), that project
      gets no session label, and every other project with a readable session
      is still labelled.

## Notes

The prefix gap was reproduced on `main` at `407cfd2b` with
`HOME=/Users/jane.doe`: the prefix came out as `-Users-jane.doe-`. The
walk-abort gap was read from the code. The demo depends on the order of
`iterdir()`, so the test should patch `_session_cwd` instead of relying on
file permissions.

Not asked for:

- **The project at home itself** (slug `-Users-jane-doe`, with no trailing
  `-`). Every home shows this as the whole slug today, and it needs its own
  wording decision.
- **Very long slugs.** Recent Claude Code versions shorten them with a hash
  suffix, so the fallback cannot recover the folder name. Only a readable
  session can label those.
