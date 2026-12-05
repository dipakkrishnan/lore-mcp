---
id: XC-139
title: Say plainly when the feedback service filed a report but its answer was unreadable
priority: P3
effort: S
component: cross-cutting
status: in-review
related: [XC-065, XC-063, XC-112, XC-028, CLI-003]
blockers: []
dependencies: []
github_issue: null
created: 2026-12-05
updated: 2026-12-05
---

## Problem

`lore/feedback.py`'s `submit` reads and parses the relay's answer inside a
`try` that only rewrites `HTTPError`, `URLError` and `TimeoutError`
(feedback.py:381-390). Once the relay has sent a 2xx status line, two
failures get past it:

- **Answer cut short of its `Content-Length`.** `response.read()` raises
  `http.client.IncompleteRead`, an `HTTPException`. That is neither
  `OSError` nor `ValueError`, so it escapes `report_feedback`
  (feedback.py:405-415) without spooling an `error`, and escapes the CLI's
  `except (OSError, ValueError)`. `lore report-feedback` ends in a raw
  traceback (`http.client.IncompleteRead: IncompleteRead(11 bytes read, 489
  more expected)`). The Desktop sheet shows the traceback's last line under
  "Lore could not send that.", because `state.cjs` (around line 179) shows
  the last line of stderr.
- **Answer that is not JSON or not UTF-8** (HTML, an empty body, stray bytes).
  `json.loads` or `.decode()` raises, and the owner sees the parser's own
  words, `lore: Expecting value: line 1 column 1 (char 0)`. Nothing says the
  report was saved or where.

The relay only answers 2xx after GitHub has answered 201 (see XC-065), and
`RELAY_URL` is https, so nothing in between can inject a page. In both cases
the issue was almost certainly **filed**. Today's output reads as a failure,
and an owner who sends the report again files a duplicate public issue.

Reproduced on 407cfd2b. A local socket "relay" was set with
`LORE_FEEDBACK_URL=http://127.0.0.1:<port>/report`, and `cli.main(["report-feedback", ...])`
was driven with `_owner_action` patched out. Answering `201` +
`Content-Length: 500` + 11 bytes gave the traceback and exit 1, with the
spool file holding the report and no `error`. Answering `201` +
`<html>proxy</html>` gave `lore: Expecting value: ...`, exit 1, with the
spool `error` set to that text.

## Proposed approach

Inside `submit`, after the status is 2xx, handle every way the body can't be
read the same way. That covers `http.client.HTTPException` during
`read()`, `UnicodeDecodeError` and `json.JSONDecodeError`. Raise one
distinct error, for example a `FiledUnreadable(OSError)` subclass, so it
still reaches the CLI's handler. Its message says the report was most likely
filed but its answer could not be read, and that the owner should check
Lore's `feedback`-labelled issues before sending it again. `report_feedback`
appends "Your report is saved at <path>" and spools it with a marker such as
`"filed": "unconfirmed"` rather than a plain `error`. This mirrors XC-065,
where a filed report keeps no `error` in the spool.

Where it fits, reuse XC-065's filed-without-link wording, so the two paths
read alike. JSON that parses but has the wrong shape already becomes
"unreadable response" through `Receipt`'s `ValidationError`. Fold that case
in only if XC-065 has not already changed it.

## Acceptance criteria

- [ ] A 2xx answer whose body is cut short of its `Content-Length`, is HTML,
      is empty, or is not UTF-8 makes `lore report-feedback` exit 1 with
      exactly one `lore:` line on stderr and no traceback. The line says the
      report was most likely filed, points at where to check, includes "Your
      report is saved at <path>", and does not say "try again".
- [ ] With `--json`, the same cases print nothing on stdout and the same
      single `lore:` line on stderr, with exit 1.
- [ ] In each case the spool file holds the report and the unconfirmed-filed
      marker, and no plain `error`.
- [ ] The Desktop feedback sheet shows that one-line message, not a
      traceback line. Test it with `state.cjs`'s fake CLI. `npm run check` in
      `app/desktop` passes.
- [ ] Tests in `tests/test_feedback.py` cover each body case, using a local
      server or a patched `urlopen` whose `read()` raises `IncompleteRead`.
      Existing feedback tests still pass, including the
      HTTPError, URLError and timeout ones.

## Notes

Out of scope: a connection dropped before any status line
(`RemoteDisconnected`, `ConnectionResetError`). Those are `OSError`s that
already get "Your report is saved at", and they don't imply the report was
filed. The client's own 10 s timeout, which XC-065's Notes mention as the
likelier duplicate source, is also left out.

Same class of bug as XC-063 (card checkout) and XC-137 (store probe), where
an `HTTPException` escapes the `OSError` handlers.

Found by the lore-worker ideation run on 2026-12-05.
