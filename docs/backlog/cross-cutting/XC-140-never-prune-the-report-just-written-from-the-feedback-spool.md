---
id: XC-140
title: Never prune the report just written from the feedback spool
priority: P3
effort: XS
component: cross-cutting
status: in-review
related: [XC-028, CLI-003, XC-139]
blockers: []
dependencies: []
github_issue: null
created: 2026-12-05
updated: 2026-12-05
---

## Problem

`lore/feedback.py`'s `_prune_spool` (around line 315) sorts the spool's
`*.json` names lexicographically. It then deletes the first
`len - SPOOL_KEEP` (50) of them, assuming the name's leading `submitted_at`
stamp orders files oldest-first (the `allocate_spool_path` docstring,
around lines 267-268, says so). Sometimes 50 spool files carry a later stamp
than now, for example after a clock that ran ahead is corrected, or when
files are copied in from another machine. Then the report just written sorts
first and is the one deleted.

`spool()` prunes right after the pre-send write, so the owner's copy is gone
before the network call. If the send fails, the update rewrites the file and
prunes it again. The CLI still says "Your report is saved at <path>", and
that path does not exist. This breaks `PRIVACY.md:22` ("A copy of everything
sent is kept at `~/.lore/feedback/`") and `spool`'s own docstring, which
calls the spool the owner's only copy when the relay is unreachable.

Reproduced on 407cfd2b. The spool held 50 files named
`2027-01-01T0000NNZ-000.json`, `LORE_FEEDBACK_URL` pointed at a closed local
port, and `report-feedback` was driven through `cli.main`. The run printed
"could not reach the feedback service; check your connection. Your report is
saved at .../2026-12-05T140217Z-000.json". The folder still held exactly
the 50 future-dated files, and the named file was missing.

## Proposed approach

Have `spool()` tell `_prune_spool` which file it just wrote, through an
optional `keep` argument, and never delete that file. Prune the oldest of the
others so that at most `SPOOL_KEEP` remain in total. Ordering by mtime
instead of by name is optional. The acceptance criteria are behavioural.
Update the `allocate_spool_path` docstring if the ordering assumption
changes.

## Acceptance criteria

- [ ] With `SPOOL_KEEP` spool files stamped later than now, a report whose
      send fails leaves its file at the path the error message names. The
      file holds the report and the `error`.
- [ ] The same setup with a successful send leaves the file holding the
      report and the receipt.
- [ ] After either run the folder holds at most `SPOOL_KEEP` files.
- [ ] The existing `test_pruning_keeps_only_the_newest_files` and
      `test_pruning_is_a_no_op_under_the_cap` (`tests/test_feedback.py`, around
      line 327) still pass unchanged, so `_prune_spool()` stays callable with
      no arguments.

## Notes

Narrow trigger. It needs `SPOOL_KEEP` later-stamped files. When it fires,
though, it silently loses the one copy the CLI has just pointed the owner to.

Found by the lore-worker ideation run on 2026-12-05.
