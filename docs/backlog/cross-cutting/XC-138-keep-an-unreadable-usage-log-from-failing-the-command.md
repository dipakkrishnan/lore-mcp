---
id: XC-138
title: Keep an unreadable usage.log from failing the command that recorded an event
priority: P3
effort: XS
component: cross-cutting
status: in-review
related: [APP-058, XC-060, XC-061, XC-062]
blockers: []
dependencies: []
github_issue: null
created: 2026-12-05
updated: 2026-12-05
---

## Problem

`lore/usage.py` promises that sending usage events "never blocks or fails a
command", but a `~/.lore/usage.log` holding bytes that aren't UTF-8 breaks
that promise. `_log` reads the file strictly as UTF-8 and catches only
`OSError`. `record` catches only `(OSError, sqlite3.Error)`. The
`UnicodeDecodeError`, which is a `ValueError`, therefore escapes to whichever
command recorded the event. The log is only rewritten after a successful
read, so once the file is bad, every due event fails the same way until
someone fixes the file by hand.

Lore writes the log with `json.dumps`, which is ASCII, so Lore never produces
these bytes itself. An outside edit does, for example the owner re-saving the
log after the desktop app opens it in the OS's default app (`ipc.cjs`
`shell.openPath`). XC-062 (completed) broke the same contract with a
different cause: something escaped `record` and the CLI's error handler
crashed.

Reproduced on main 407cfd2b with telemetry on, the notice shown, and
usage.log set to `b"\xff\xfe garbage\n"`:

- `usage.record("piece.drafted")` raises `UnicodeDecodeError`.
- `lore capture apply /nonexistent-file` ends in a Python traceback.
  `main`'s `except (OSError, ValueError)` prints `lore: ...`, then calls
  `usage.record("cli.failed", ...)` inside the handler. That call raises
  again and nothing catches it.

Callers whose command fails after its work is already done:

- `capture_apply` (cli.py:1381) saves the memories but never prints its
  results JSON.
- Sync (`sources.py:2231-2235`) stores memories; a raise in `_saved` also
  skips `credit_source`.
- Approve and draft (cli.py:2165, cli.py:2280).
- The deploy command exits non-zero after a successful deploy (cli.py:856).
- Listing (cli.py:2998), connecting (cli.py:1054, cli.py:1141) and sale
  checks (cli.py:1629).
- `lore telemetry record` (cli.py:826), which the desktop app runs for its
  `usage:record` IPC, so that IPC rejects.

In deploy:

- `store.attempted` (deploy.py:1118) is recorded before `_deploy`, so the
  deploy never starts.
- `store.failed` (deploy.py:1126) is recorded inside the `except` block, so
  the decode error replaces the real `StoreFailed` the owner should see.

## Proposed approach

Treat a usage.log that can't be read the same way as one that can't be
opened: `_log` catches `ValueError` alongside `OSError` when reading, or
reads with `errors="replace"` and drops lines that don't parse as JSON, so
earlier valid lines survive. `record` also swallows a `ValueError` raised
from `_log`/`_record`. The deliberate `ValueError` for a value outside an
event's list (raised before the `try`) must keep raising.

## Acceptance criteria

Each criterion assumes telemetry is on, the notice has been shown, and
usage.log holds a valid JSON line followed by bytes that aren't UTF-8.

- [ ] `usage.record("piece.drafted")` returns a bool and does not raise.
- [ ] `lore capture apply <missing file>` exits 1, prints `lore: ...` on
      stderr, and prints no traceback.
- [ ] `capture_apply` on valid input saves the memories, prints its results
      JSON, and exits 0.
- [ ] A deploy that fails with `StoreFailed` still shows the owner that
      failure's message, not a decode error.
- [ ] After the call, usage.log decodes as UTF-8, the earlier valid JSON
      line is still in it, and its last line is the new event's JSON.
- [ ] `usage.record("source.connected", "not-a-connector")` still raises
      `ValueError`.

## Notes

- Deliberately out of scope: the mark-before-send ordering, under which a
  failed log write or send uses up a `once` milestone. That is XC-060's.
- Nothing on the node or desktop side parses usage.log (`ipc.cjs` only
  appends `""` to create it and opens it), so the fix is Python only.
- Filed by the lore-worker ideation run on 2026-12-05.
