---
id: APP-300
title: Don't trust a kept store probe dated in the future or in the wrong shape
priority: P3
effort: S
component: desktop-app
status: in-review
related: [XC-105, XC-069, XC-137]
blockers: []
dependencies: []
github_issue: null
created: 2026-12-04
updated: 2026-12-04
---

## Problem

The desktop snapshot keeps its store probe answer in the `node_live` setting
for 60 seconds. `snapshot.fresh_live` treats the answer as fresh whenever
`now - checked_at < LIVE_CACHE_SECONDS`, so an answer dated in the future is
fresh until the clock catches up. That happens when the Mac's clock was ahead
when the answer was kept and is then corrected, or is set back by hand. For
as long as the skew lasts, the app shows a store status that may no longer be
true (online, price, payout, which pieces are live). Pushes still clear it
through `forget_live`, but nothing else does.

The same function raises instead of reading "nothing kept" when the record
has the wrong shape, and `lore desktop-state` then fails as a whole:

- `checked_at` that is `None` or a string that isn't a number raises from
  `float()`.
- a missing `live` raises `KeyError`.
- a `live` that isn't an object raises from `dict()`.
- `ids` holding unhashable members raises from `set()`.

Only Lore writes this setting. An older or newer Lore sharing the same
`LORE_HOME`, such as the CLI and the desktop app's bundled copy, is how a
different shape gets there.

## Proposed approach

In `fresh_live`, serve a kept answer only when:

- `checked_at` is a finite number,
- `checked_at` is not later than `now`,
- `live` is an object, and
- `ids` is a list of strings or `None`.

Otherwise return `None` so the node is asked again.

The desktop edge harness relies on a future timestamp today. In
`app/desktop/support/edge.cjs`, the stand-in deploy (XC-069) writes
`checked_at: time.time() + 3600` so the stand-in node, which answers only
`/agent`, is never probed during the walk. That has to be pinned another way.
Two options:

- an environment override for the cache window that the harness sets, or
- the harness re-writing a current `checked_at` before each refresh it
  drives.

Pick whichever keeps the walk honest.

## Acceptance criteria

- [ ] A kept answer whose `checked_at` is later than `now` is not served, and
      the node is asked again.
- [ ] A kept answer whose `checked_at` is missing, `None`, a string, `inf` or
      `nan`, or whose `live` is missing or not an object, or whose `ids` is
      not a list of strings or `None`, is not served. `fresh_live` raises
      nothing, and `lore desktop-state` exits 0.
- [ ] The existing `FreshLiveTest` cases in
      `tests/test_snapshot_assemble.py` keep passing. A missing `checked_at`
      still counts as the dawn of time, and a cache from before `price_usd`
      still serves.
- [ ] `app/desktop/support/edge.cjs` no longer writes a future `checked_at`,
      and the edge walk still never probes the stand-in node.

## Notes

Reproduced on `main` at `407cfd2b`:

- `fresh_live({..., "checked_at": 1e10}, url, 1001.0)` returned the kept
  answer.
- `checked_at` of `"soon"` and of `None`, and `live` of `"online"` and of
  `None`, each raised (`ValueError` or `TypeError`).

`tests/test_snapshot.py` and `app/desktop/support/edge.sh` write
`checked_at` as plain `time.time()`, so they are unaffected. Only `edge.cjs`
dates it ahead.
