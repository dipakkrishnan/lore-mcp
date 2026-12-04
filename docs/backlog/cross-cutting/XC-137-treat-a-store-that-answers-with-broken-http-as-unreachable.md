---
id: XC-137
title: Treat a store that answers with broken HTTP as unreachable, not a crash
priority: P2
effort: S
component: cross-cutting
status: in-review
related: [XC-112, XC-062, XC-063, MON-011, MON-022, CLI-016, XC-105]
blockers: []
dependencies: []
github_issue: null
created: 2026-12-04
updated: 2026-12-04
---

## Problem

Two places ask the owner's store what it holds through
`snapshot.remote_manifest`: the desktop snapshot (`_live_state` in
`lore/snapshot.py`, behind `lore desktop-state`) and the check `lore deploy`
runs after a deploy (`lore/deploy.py`, the probe loop near the end). Both
catch `(OSError, ValueError, KeyError, IndexError, TypeError)`. A store that
answers with HTTP that `http.client` can't read raises an
`http.client.HTTPException` that is not an `OSError`. Two examples are a
garbage status line (`BadStatusLine`) and a body shorter than its
`Content-Length` (`IncompleteRead`). That error gets past both, and past
`cli.main`, which only catches `OSError` and `ValueError`.

- **`lore desktop-state`** prints a traceback and exits non-zero. The desktop
  app's whole refresh fails (`readState` in `app/desktop/src/state.cjs`
  parses that output), not just the store status. Nothing is cached, because
  the error escapes before the probe answer is saved, so every refresh pays
  for the full three-round-trip probe again.
- **`lore deploy`** has already pushed and recorded the store as selling by
  the time it probes. Its retry loop for a fresh workers.dev address still
  stops at the first such answer instead of retrying, and the owner sees a
  traceback instead of the "did not answer discover" message.

## Proposed approach

Catch `http.client.HTTPException` wherever the probe's other failures are
caught. One shared tuple (for example `PROBE_ERRORS` in `snapshot.py`,
imported by `deploy.py`) keeps the two sites from drifting again. Lore already
catches this error in `lore/hosted.py`, `lore/cards.py`, `lore/usage.py` and
`lore/sources.py`.

## Acceptance criteria

- [ ] A store that answers `initialize` or `discover` with a bad status line,
      or with a body shorter than its `Content-Length`, gives
      `node.live.state == "unreachable"` from `lore desktop-state`, which
      exits 0.
- [ ] That unreachable answer is kept like any other: a second
      `lore desktop-state` within `LIVE_CACHE_SECONDS` does not call
      `remote_manifest` again.
- [ ] `lore deploy`'s post-deploy probe treats the same answers as "not
      answering yet". On a fresh address it retries. When the last try gets
      one, it exits through the existing
      "deployed, but <url> did not answer discover" `OSError`, with no
      traceback.
- [ ] Tests cover both callers, using a real local socket or a patched
      `urlopen` that raises `http.client.BadStatusLine` and
      `http.client.IncompleteRead`.

## Notes

Reproduced on `main` at `407cfd2b` with a throwaway `LORE_HOME`: a local
socket answered once with `NOT-HTTP garbage` and once with a 200 whose
`Content-Length` was longer than its body. In both cases `_live_state`
raised (`BadStatusLine` and `IncompleteRead`) instead of returning
`unreachable`. `RemoteDisconnected` is an `OSError` and is already caught.

The deploy path was read from the code, not run. The only callers of
`remote_manifest` are `snapshot._live_state` and the deploy probe.

Not asked for: a `discover` answer nested deeply enough to raise
`RecursionError` from `json.loads`, which escapes the same way.
`CLI-016` (background polls flooding `cli.failed`) is next to this but
separate: it is about how often a failure is reported, not whether one
escapes as a crash.
