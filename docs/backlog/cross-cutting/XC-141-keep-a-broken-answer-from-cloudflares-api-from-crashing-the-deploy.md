---
id: XC-141
title: Keep a broken answer from Cloudflare's API from crashing the deploy or `lore node accounts`
priority: P2
effort: S
component: cross-cutting
status: in-review
related: [XC-087, XC-085, XC-112, XC-063, MON-058, XC-110, APP-180]
blockers: []
dependencies: []
github_issue: null
created: 2026-12-06
updated: 2026-12-06
---

## Problem

`lore/cloudflare.py` is the small Cloudflare API client from XC-087. Every
request goes through `Cloudflare._call`, which only handles the answers
Cloudflare normally sends: JSON with `success`, or an `HTTPError` whose body
is JSON or plainly not JSON. Anything else gets out as an error the callers
don't expect, or as a wrong answer:

- **HTTP that `http.client` can't read.** A body shorter than its
  `Content-Length` raises `http.client.IncompleteRead`. That happens on a
  200, where `json.load(response)` reads it, and on an error status, where
  `json.load(error)` reads it and only `ValueError` is caught. A garbage
  status line raises `BadStatusLine`. All of these are
  `http.client.HTTPException`, which is not an `OSError`. A proxy, a captive
  portal or a dropped connection can cause any of them.
  - In `lore node deploy`, the account check `_ready_account` says it is
    best-effort: "if the check itself can't run, the deploy goes on". It
    catches `(OSError, ValueError, KeyError, TypeError)`, so this error gets
    past it. It also gets past `_recorded_deploy`'s
    `except (OSError, ValueError)` and `cli.main`'s. The owner sees a Python
    traceback before wrangler has deployed anything. Nothing goes to
    `store.log` and no `store.failed` reason is recorded, which is exactly
    what XC-085 set out to prevent. In the desktop app, `deployStore` reports
    the traceback's last line, so the owner reads "The deploy did not
    finish: http.client.IncompleteRead: IncompleteRead(22 bytes read, 178
    more expected)."
  - `lore node accounts` prints the same traceback. The desktop runs it from
    `deployAsked` after a deploy says "more than one account".
- **A success answer with no `result`.**
  - `Cloudflare.accounts()` reads `answer["result"]`, so `lore node accounts`
    dies with a `KeyError` traceback.
  - `Cloudflare.subdomain()` reads it defensively, but it turns a success
    answer with no usable `result` into `None`, which means "this account
    has never had an address". `_ready_account` then calls `register()`,
    which PUTs a new workers.dev subdomain on an account that may already
    have one. Only Cloudflare's code `10007` should mean "none yet".
- **A 2xx answer that isn't JSON**, such as an HTML page from a proxy. Also
  an `accounts()` result whose entries aren't accounts, such as
  `[{"id": "a", "name": null}]`. `lore node accounts` exits 1 with the
  parser's or pydantic's words, for example `lore: Expecting value: line 1
  column 1 (char 0)`. That doesn't say Cloudflare was the problem, and it is
  recorded as `cli.failed`.

## Proposed approach

In `_call`, turn every answer Lore can't read into a `CloudflareError`, which
is already an `OSError`, so every caller handles it. That covers
`http.client.HTTPException` from the request, the success body or the error
body, and a 2xx body that is not JSON. A non-JSON error status is already a
`CloudflareError`, so that case doesn't change. `CloudflareError`'s message
today is "Cloudflare refused the request (N): …", which is wrong for an
answer that couldn't be read, and `BadStatusLine` has no status. So it needs
a second way to be built, with plain words such as "Cloudflare's API sent an
answer Lore couldn't read", the status when there is one, and no codes, so
`unverified` stays false.

In `accounts()`, treat a `result` that is missing or isn't a list of accounts
as that same unreadable-answer `CloudflareError`, not a `KeyError` or a
pydantic `ValidationError`. In `subdomain()`, do the same for a success
answer whose `result` is not an object. A `result` object with an empty or
missing `subdomain` keeps meaning "none", as it does today.

Nothing in `deploy.py` or the desktop needs to change, because
`_ready_account` already logs a `CloudflareError` and goes on.

## Acceptance criteria

- [ ] Each of these answers to a `Cloudflare` call raises `CloudflareError`,
      and `error.unverified` is `False`:
      - a 200 body shorter than its `Content-Length`;
      - a non-2xx answer whose body is shorter than its `Content-Length`;
      - a garbage status line;
      - a 200 that is not JSON;
      - for `accounts()`, a 200 `{"success": true}` with no `result`, and
        one whose `result` is `[{"id": "a", "name": null}]`;
      - for `subdomain()`, a 200 `{"success": true}` with no `result`.

      Use a real local socket for the broken-HTTP cases, or a fake response
      whose read raises `http.client.IncompleteRead` or `BadStatusLine`.
- [ ] `lore node accounts` and `lore node accounts --json` get each of the
      `accounts()` answers above and exit 1. Each prints one `lore: ` line
      on stderr that names Cloudflare and has no `Traceback`,
      `IncompleteRead`, `Expecting value` or `validation error`, and nothing
      on stdout.
- [ ] `deploy._ready_account` gets an `IncompleteRead` or `BadStatusLine`
      answer from Cloudflare's API and returns `False` without raising. It
      writes one `checking the Cloudflare account:` line to the store log.
- [ ] `deploy._ready_account` gets a 200 `{"success": true}` from the
      subdomain read and never calls `register()` (no PUT is sent).
- [ ] Answers Lore already handles behave as before. The existing
      `tests/test_cloudflare.py` and `tests/test_deploy.py` cases pass
      unchanged. That includes:
      - code `10007` meaning "no address yet", which is then registered;
      - a `result` with an empty `subdomain` being `None`;
      - the unverified-email refusal (`10034`) still raising
        `StoreFailed("email_unverified", ...)` from the deploy.
- [ ] `lore/cloudflare.py` stays at or above the per-file 90/90 floor in
      `tests/gate.py`.

## Notes

Reproduced on `main` at `407cfd2b` with a throwaway `LORE_HOME`, `_staged`
and `_token` patched, and `lore.cloudflare.API` pointed at a local socket:

- A 200 with `Content-Length: 200` and a 22-byte body gave
  `http.client.IncompleteRead`, raised out of both
  `cli.main(["node", "accounts", "--json"])` and
  `deploy._ready_account(...)`. The plan review got the same result from a
  403 with a short body.
- An answer whose first line was `garbage-not-http` gave
  `http.client.BadStatusLine` from both.
- A patched `urlopen` answering `{"success": true}` gave `KeyError: 'result'`
  out of `cli.main`, and `None` from `subdomain()`. An HTML body gave
  `lore: Expecting value: line 1 column 1 (char 0)` and exit 1.

The crash through `lore node deploy` was traced in the code, not run end to
end. `_deploy` calls `_ready_account` right after the `whoami` check, and
`_recorded_deploy` catches only `(OSError, ValueError)`. The job record is
still closed as failed by its `finally`.

XC-137 (open PR #770, not on `main` yet) fixes the same class of error for
the store probes in `snapshot.py` and in `deploy.py`'s post-deploy probe. This
item is the Cloudflare API client, a different call site, and the two don't
overlap. Add XC-137 to `related` once it merges. MON-058 was the same kind of
crash for `wrangler d1 list`. APP-180 is about the desktop showing a failed
preflight `lore node accounts`. It complements this item and doesn't overlap.

Out of scope:

- A plain network failure (`URLError` or a timeout). It is already an
  `OSError` and the deploy handles it, though `lore node accounts` shows it
  as `<urlopen error ...>`. Fixing that wording would be a separate,
  cosmetic item.
- A 2xx body nested deeply enough to raise `RecursionError` from
  `json.load`. That's contrived; catch it only if it comes for free.
