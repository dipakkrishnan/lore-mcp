---
id: MON-049
title: Turn a dropped .rtfd document into one piece named after it
priority: P3
effort: XS
component: monetization
status: completed
related: [MON-044, MON-048, MON-050]
blockers: []
dependencies: []
github_issue: null
created: 2026-10-23
updated: 2026-12-03
---

## Problem

`.rtfd` is in `CONVERTIBLE` (`lore/collection.py`), but on macOS an `.rtfd`
document is a directory bundle. `_files` checks `path.is_dir()` first, so
it walks into the bundle and finds `TXT.rtf`. `_read` then titles the piece
with `path.stem`, so every TextEdit document with an image becomes a piece
named **TXT**. The same happens to an `.rtfd` inside a dropped folder.

Checked on main 1c127ed: dropping `Letter.rtfd/` (holding `TXT.rtf`) gives
`_read(...) == ("TXT", "Hello from rtfd")`.

## Proposed approach

Treat a directory whose suffix is `.rtfd` as one file, both when dropped
directly and during the folder walk. Don't descend into it. Pass the bundle
path itself to `textutil -convert txt`, which reads rtfd input.

## Acceptance criteria

- [x] With `subprocess.run` stubbed, dropping `Letter.rtfd` produces exactly
      one piece titled `Letter`, and textutil's input argument ends in
      `Letter.rtfd`.
- [x] A dropped folder holding `Letter.rtfd/TXT.rtf` produces one `Letter`
      piece; nothing under `Letter.rtfd/` is walked.
- [x] No piece is titled `TXT`.
- [x] Covered by tests in `tests/test_collection_drops.py` that run without macOS.

## Notes

`tests/test_collection_drops.py` (#550) already tests `_files`/`_read`. Open PR #427
reuses `_files`/`_read` for `sell()`, so this fix reaches both paths. Other
bundle formats (`.pages`) are not in `CONVERTIBLE` and are out of scope.

**Prioritization (2026-11-12):** Priority P3. Promoted to ready: unblocked,
criteria checkable, and the premise checked against the code.

**Implementation (2026-12-03):** `Collections._files` treats a directory whose
suffix is `.rtfd` (any case) as one file, whether dropped directly or found in a
dropped folder. The folder walk moved from `rglob` to `os.walk` with in-place
pruning, so Lore no longer lists what sits inside a bundle (or inside a hidden
folder). `_read` is unchanged: `path.stem` gives `Letter`, and textutil gets the
bundle path. A flat `.rtfd` file still reads through the plain-file path. A
hidden bundle, or one under a dot folder, is skipped like any hidden entry.
Symlinked folders are still not followed. A symlinked bundle met during the walk
is not collected, the same as before. A plain folder named `X.rtfd` that is not a
real bundle is refused by textutil ("couldn't read"). That was left as is.
