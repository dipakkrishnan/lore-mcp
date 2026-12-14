from __future__ import annotations

import argparse
import hmac
import json
import math
import os
import pwd
import re
import stat
import sys
import urllib.parse
from dataclasses import dataclass
from itertools import islice
from pathlib import Path
from typing import Annotated, Mapping, Sequence, get_args

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StrictInt,
    TypeAdapter,
    ValidationError,
    field_validator,
)

from . import blueprint as blueprint_module
from . import capture as capture_module
from . import cards as cards_module
from . import deploy as deploy_module
from . import feedback as feedback_module
from . import marketplace as marketplace_module
from . import sources as sources_module
from . import usage
from .agents import Agents
from .collection import Collections, Drop
from .hosted import Hosted
from .inbox import INBOX_SETTINGS, AgentApp, Inbox, InboxError
from .paths import home, store_folder
from .sources import Registry, available_sources
from .store import (
    FREE_COPIES,
    FREE_COPIES_SETTING,
    JOB_FINAL_STATUSES,
    JOB_KINDS,
    JOB_SUMMARIES,
    STATUSES,
    SUPPORT_EMAIL_SETTING,
    AnswerSettings,
    Collection,
    Contributor,
    JobKind,
    Memory,
    Publication,
    PublicationExtras,
    PublicationInput,
    Store,
    Verdict,
)
from .ui import (
    ask,
    ask_lines,
    confirm,
    flag_diff,
    heading,
    logo,
    memory_card,
    muted,
    publication_card,
    success,
    warn,
)

# Card checkout (XC-039): the seller's Stripe connected account, and the
# lowest price a card can be charged. One price everywhere (MON-028), so a
# store takes cards only while its price is at least this.
STRIPE_ACCOUNT_SETTING = "stripe_account"
# An account opened through `lore cards connect` that Stripe hasn't cleared yet,
# and the token proving to Lore's checkout that it is this owner's.
STRIPE_PENDING_SETTING = "stripe_account_pending"
STRIPE_TOKEN_SETTING = "stripe_account_token"
CARD_MINIMUM_USD = 0.5


def _usd(amount: float) -> str:
    """Format dollars as the desktop does (CLI-018): two to six decimals, zeros trimmed."""
    whole, _, cents = f"{amount:.6f}".partition(".")
    return f"${whole}.{cents.rstrip('0').ljust(2, '0')}"


# Reads the app repeats every minute (CLI-016): one failing says the store is out of
# reach, not that a command the owner ran broke, so it is never a `cli.failed`.
POLLED_READS = {("node", "sales"), ("node", "views")}
STRIPE_ACCOUNT_ID = re.compile(r"acct_[A-Za-z0-9]+")

PUBLICATION_CANDIDATES: TypeAdapter[list[PublicationInput]] = TypeAdapter(
    Annotated[list[PublicationInput], Field(min_length=1)]
)

PUBLICATION_EXTRAS: TypeAdapter[list[PublicationExtras]] = TypeAdapter(
    Annotated[list[PublicationExtras], Field(min_length=1)]
)


class PublicationDecision(BaseModel):
    """One approval card answered in the Lore desktop app."""

    model_config = ConfigDict(extra="forbid")

    candidate: PublicationInput
    original: PublicationInput | None = None
    approve: bool


class ExtrasDecision(BaseModel):
    """One card of new free parts for a live piece, answered in the desktop app."""

    model_config = ConfigDict(extra="forbid")

    extras: PublicationExtras
    original: PublicationExtras | None = None
    approve: bool


EXTRAS_DECISIONS: TypeAdapter[ExtrasDecision | list[ExtrasDecision]] = TypeAdapter(
    ExtrasDecision | Annotated[list[ExtrasDecision], Field(min_length=1)]
)


def _new_agent_app(app: str) -> str:
    if app == "muse":
        raise argparse.ArgumentTypeError("Muse can't connect yet.")
    return app


def parser() -> argparse.ArgumentParser:
    """Build the Lore command-line parser."""
    root = argparse.ArgumentParser(
        prog="lore", description="Local memory for personal agents"
    )
    commands = root.add_subparsers(dest="command")

    setup = commands.add_parser("setup", help="guided first-time setup")
    setup.add_argument(
        "--yes", action="store_true", help="enable detected sources without prompting"
    )

    sync = commands.add_parser("sync", help="import new and changed memories")
    sync.add_argument(
        "--source", action="append", choices=[s.name for s in available_sources()]
    )
    # Set by the synthesis schedule's pre-run hook, which is the only place a
    # scheduled run can be observed starting. See `sync()`.
    sync.add_argument(
        "--record-job",
        action="store_true",
        help="open a synthesis job row for the scheduled run about to start",
    )

    connect = commands.add_parser(
        "sources", help="connect and read the places your memories live"
    )
    source_commands = connect.add_subparsers(dest="sources_command", required=True)
    source_list = source_commands.add_parser("list", help="show every source")
    source_list.add_argument("--json", action="store_true")
    source_preview = source_commands.add_parser(
        "preview", help="what a source would import, without importing it"
    )
    _locator_flags(source_preview)
    source_preview.add_argument("--json", action="store_true")
    source_add = source_commands.add_parser("add", help="read a source you choose")
    _locator_flags(source_add)
    source_add.add_argument("--label", help="the name you want to see")
    source_add.add_argument("--connector", help="the app it belongs to, like obsidian")
    source_add.add_argument(
        "--since", help="keep only items dated on or after YYYY-MM-DD"
    )
    source_add.add_argument("--json", action="store_true")
    source_catalog = source_commands.add_parser(
        "catalog", help="the apps Lore can connect"
    )
    source_catalog.add_argument("--json", action="store_true")
    source_connect = source_commands.add_parser(
        "connect", help="connect an app from the catalog"
    )
    source_connect.add_argument("connector", help="the app, like obsidian")
    source_connect.add_argument(
        "locator",
        nargs="?",
        default="",
        help="the vault, file, or address to read; an app you sign in to needs none",
    )
    source_connect.add_argument(
        "--replace", metavar="NAME", help="the connection this one takes over from"
    )
    source_connect.add_argument("--json", action="store_true")
    source_choices = source_commands.add_parser(
        "choices", help="what an app on this Mac offers to connect"
    )
    source_choices.add_argument("connector", help="the app, like obsidian")
    source_choices.add_argument("--json", action="store_true")
    source_read = source_commands.add_parser("read", help="import from sources now")
    source_read.add_argument("name", nargs="*")
    source_read.add_argument("--json", action="store_true")
    for name, words in (("enable", "start"), ("disable", "stop")):
        switch = source_commands.add_parser(
            name, help=f"{words} reading an agent's history on this Mac, like codex"
        )
        switch.add_argument("name")
        switch.add_argument("--json", action="store_true")
    source_remove = source_commands.add_parser("remove", help="stop reading a source")
    source_remove.add_argument("name")
    memories = source_remove.add_mutually_exclusive_group(required=True)
    memories.add_argument(
        "--keep", action="store_true", help="keep what it already imported"
    )
    memories.add_argument(
        "--delete", action="store_true", help="delete what it imported"
    )
    source_remove.add_argument("--json", action="store_true")

    agents = commands.add_parser(
        "agents", help="connect the personal agents that save to your Lore"
    )
    agent_commands = agents.add_subparsers(dest="agents_command", required=True)
    agent_connect = agent_commands.add_parser(
        "connect", help="give a personal agent a key to save with"
    )
    agent_connect.add_argument("name", help="what you call it, like Grok")
    # Muse stays a stored kind for agents already connected, but a new one can't connect (APP-217).
    agent_connect.add_argument(
        "--app",
        required=True,
        type=_new_agent_app,
        choices=[app for app in get_args(AgentApp) if app != "muse"],
    )
    agent_connect.add_argument("--json", action="store_true")
    agent_list = agent_commands.add_parser("list", help="show your connected agents")
    agent_list.add_argument("--json", action="store_true")
    agent_key = agent_commands.add_parser(
        "key", help="give an agent a new key; its old one stops working"
    )
    agent_key.add_argument("source", help="the agent's source, like agent-1a2b")
    agent_key.add_argument("--json", action="store_true")
    agent_revoke = agent_commands.add_parser("revoke", help="disconnect an agent")
    agent_revoke.add_argument("source", help="the agent's source, like agent-1a2b")
    kept = agent_revoke.add_mutually_exclusive_group(required=True)
    kept.add_argument("--keep", action="store_true", help="keep what it saved")
    kept.add_argument("--delete", action="store_true", help="delete what it saved")
    agent_revoke.add_argument("--json", action="store_true")
    agent_waiting = agent_commands.add_parser(
        "waiting",
        help="how many saves are waiting to be brought in, and which apps ask to sign in",
    )
    agent_waiting.add_argument("--json", action="store_true")
    agent_address = agent_commands.add_parser(
        "address", help="the address an app signs in at, with no key in it"
    )
    agent_address.add_argument("--json", action="store_true")
    agent_allow = agent_commands.add_parser(
        "allow", help="let an app that asked to sign in save to your Lore"
    )
    agent_allow.add_argument("sign_in", help="the sign-in's id, from `agents waiting`")
    agent_allow.add_argument("--name", help="what you call it; guessed from the app")
    agent_allow.add_argument(
        "--app",
        type=_new_agent_app,
        choices=[app for app in get_args(AgentApp) if app != "muse"],
    )
    agent_allow.add_argument("--json", action="store_true")
    agent_deny = agent_commands.add_parser(
        "deny", help="refuse an app that asked to sign in"
    )
    agent_deny.add_argument("sign_in")
    agent_deny.add_argument("--json", action="store_true")

    review = commands.add_parser("review", help="keep or discard memories")
    review.add_argument("query", nargs="*", help="words to narrow the review queue")
    review.add_argument("--status", choices=STATUSES, default="private")
    review.add_argument(
        "--limit", type=int, default=0, help="maximum to review; 0 means all"
    )
    review.add_argument(
        "--all",
        choices=STATUSES,
        default=None,
        help="apply this status to every match in one command, non-interactively",
    )

    search = commands.add_parser("search", help="search local memories")
    search.add_argument("query", nargs="*", help="words to search for")
    search.add_argument("--status", choices=STATUSES)
    search.add_argument("--source", help="only memories from this source")
    search.add_argument(
        "--limit", type=int, default=20, help="maximum results; 0 means all"
    )
    search.add_argument("--json", action="store_true")

    memory = commands.add_parser("memory", help="read one memory")
    memory_commands = memory.add_subparsers(dest="memory_command", required=True)
    memory_show = memory_commands.add_parser("show", help="print one memory in full")
    memory_show.add_argument("id", type=int)
    memory_show.add_argument("--json", action="store_true")
    memory_rename = memory_commands.add_parser("rename", help="rename a memory")
    memory_rename.add_argument("id", type=int)
    memory_rename.add_argument("title")
    memory_rename.add_argument("--json", action="store_true")
    memory_edit = memory_commands.add_parser("edit", help="edit a memory's content")
    memory_edit.add_argument("id", type=int)
    memory_edit.add_argument(
        "content",
        nargs="?",
        default=None,
        help="new content; omit and pass --stdin to read from stdin",
    )
    memory_edit.add_argument(
        "--stdin",
        action="store_true",
        help="read content from stdin instead of the positional argument",
    )
    memory_edit.add_argument("--json", action="store_true")
    memory_delete = memory_commands.add_parser("delete", help="delete a memory")
    memory_delete.add_argument("id", type=int)
    memory_delete.add_argument("--json", action="store_true")
    memory_commands.add_parser("rules", help="print what earns a place in memory")
    memory_commands.add_parser(
        "gists", help="print each kept memory's one-line gist by id, as JSON"
    )
    memory_credit = memory_commands.add_parser(
        "credit", help="record who wrote into memories, as JSON on stdin"
    )
    memory_credit.add_argument("file", help="'-' for stdin")
    memory_judge = memory_commands.add_parser(
        "judge", help="record whether memories look worth selling, as JSON on stdin"
    )
    memory_judge.add_argument("file", help="'-' for stdin")

    profile = commands.add_parser(
        "profile", help="save an agent-written synthesis profile"
    )
    profile.add_argument("path", help="JSON profile file; use - for stdin")
    profile.add_argument(
        "--no-schedule",
        action="store_true",
        help="write the profile without installing schedules",
    )

    routines = commands.add_parser(
        "automation", help="the routines the Lore app runs on its own"
    )
    routine_commands = routines.add_subparsers(dest="automation_command", required=True)
    routine_list = routine_commands.add_parser(
        "list", help="show each routine, when it runs next, and what it last found"
    )
    routine_list.add_argument("--json", action="store_true")
    routine_commands.add_parser(
        "noticed", help="record that the owner was told Lore's own routines are on"
    )
    routine_run = routine_commands.add_parser("run", help="run one routine now")
    routine_run.add_argument("id")
    routine_run.add_argument("--json", action="store_true")
    routine_result = routine_commands.add_parser(
        "result", help="say what a run came to, once the app knows"
    )
    routine_result.add_argument("id")
    routine_result.add_argument("text")
    routine_result.add_argument(
        "--mark", type=int, help="the newest item the run's model judged"
    )
    for name, words in (
        ("pause", "stop running"),
        ("resume", "start running again"),
        ("remove", "delete one of your own"),
    ):
        toggle = routine_commands.add_parser(name, help=f"{words} a routine")
        toggle.add_argument("id")
        toggle.add_argument("--json", action="store_true")
    routine_edit = routine_commands.add_parser(
        "edit", help="reword one of your own: what it does and its name"
    )
    routine_edit.add_argument("id")
    routine_edit.add_argument("text", help="what to do, in a sentence")
    routine_edit.add_argument(
        "--title", default="", help="a name; the sentence by default"
    )
    routine_edit.add_argument("--json", action="store_true")
    routine_time = routine_commands.add_parser("time", help="change when one runs")
    routine_time.add_argument("id")
    routine_add = routine_commands.add_parser(
        "add", help="have Lore do something of yours at a set time"
    )
    routine_add.add_argument("text", help="what to do, in a sentence")
    routine_add.add_argument(
        "--title", default="", help="a name; the sentence by default"
    )
    for timed in (routine_time, routine_add):
        timed.add_argument("--hour", type=int, required=True)
        timed.add_argument(
            "--cadence", choices=("daily", "weekdays", "weekly"), required=True
        )
        timed.add_argument("--day", type=int, default=0, help="0 is Monday")
        timed.add_argument("--json", action="store_true")

    capture = commands.add_parser(
        "capture", help="save owner-approved private memories"
    )
    capture_commands = capture.add_subparsers(dest="capture_command", required=True)
    capture_apply = capture_commands.add_parser(
        "apply", help="validate and save structured memory entries as private"
    )
    capture_apply.add_argument(
        "file", help="JSON array written by an agent; use - for stdin"
    )

    # Owner-run history. Machine-first: these are called by the desktop app and
    # by the synthesis LaunchAgent's pre-run hook, never read by a human, so
    # they print compact JSON or nothing at all.
    job = commands.add_parser("job", help="record owner-run history")
    job_commands = job.add_subparsers(dest="job_command", required=True)
    job_start = job_commands.add_parser("start", help="open a running job row")
    job_start.add_argument("kind", choices=JOB_KINDS)
    job_start.add_argument(
        "--pid", type=int, help="the process that owes this row a close"
    )
    job_start.add_argument(
        "--timeout-minutes", type=int, help="concede the row as incomplete after this"
    )
    job_finish = job_commands.add_parser("finish", help="close a job row")
    job_finish.add_argument("id", type=int)
    job_finish.add_argument("status", choices=JOB_FINAL_STATUSES)
    # `choices` is the outermost of three guards on the summary vocabulary: it
    # rejects free text at the process boundary, before any Python runs, so an
    # error message can never be interpolated into owner history from a shell.
    job_finish.add_argument("--summary", choices=tuple(JOB_SUMMARIES), default="")
    job_finish.add_argument("--title", default="")
    job_finish.add_argument("--count", type=int)
    job_finish.add_argument("--cost-usd", type=float)
    job_commands.add_parser("reap", help="concede jobs whose liveness claim expired")
    job_commands.add_parser("list", help="print recent owner jobs as JSON")

    commands.add_parser("status", help="show source and review status")
    commands.add_parser("desktop-state", help="print the desktop app state as JSON")
    bids = commands.add_parser("bids", help="open bids your memories can answer")
    bids_commands = bids.add_subparsers(dest="bids_command", required=True)
    bids_commands.add_parser(
        "match",
        help="read /bids.json on stdin; print the bids your kept memories answer",
    )
    commands.add_parser("help", help="show the Lore workflow manual")
    price = commands.add_parser("price", help="show or set the per-publication price")
    price.add_argument(
        "amount", nargs="?", type=float, help="USD per publication; use 0 for free"
    )
    free_copies = commands.add_parser(
        "free-copies", help="show or set how many copies of each piece are free"
    )
    free_copies.add_argument(
        "count", nargs="?", type=int, help="free copies per piece; use 0 for none"
    )
    support = commands.add_parser(
        "support", help="show or set the email buyers write to for help or a refund"
    )
    support.add_argument(
        "email", nargs="?", help="an email address, or `off` to remove it"
    )
    answer = commands.add_parser(
        "answer", help="enable or disable the paid answer tier"
    )
    answer_commands = answer.add_subparsers(dest="answer_command", required=True)
    answer_on = answer_commands.add_parser(
        "on", help="approve a proxy charter, set a price, and enable"
    )
    answer_on.add_argument("file", help="text file holding the public proxy charter")
    answer_on.add_argument("price", type=float, help="USD per answer; must be positive")
    answer_commands.add_parser("off", help="disable the answer tier")
    telemetry = commands.add_parser(
        "telemetry", help="enable, disable, or show milestone telemetry"
    )
    telemetry_commands = telemetry.add_subparsers(
        dest="telemetry_command", required=True
    )
    telemetry_commands.add_parser("on", help="re-enable milestone telemetry")
    telemetry_commands.add_parser("off", help="disable milestone telemetry")
    telemetry_commands.add_parser("status", help="print whether telemetry is enabled")
    telemetry_commands.add_parser(
        "noticed", help="record that the owner has seen the usage notice"
    )
    telemetry_record = telemetry_commands.add_parser(
        "record", help="send one usage event the desktop app observed"
    )
    telemetry_record.add_argument("name", choices=sorted(usage.EVENTS))
    telemetry_record.add_argument("value", nargs="?", default="")
    serve = commands.add_parser("serve", help="run the Lore MCP server")
    serve.add_argument("--transport", choices=["stdio", "http"], default="stdio")
    serve.add_argument("--host", default="127.0.0.1")
    serve.add_argument("--port", type=int, default=8765)
    serve.add_argument("--token")

    node = commands.add_parser("node", help="deploy and manage your hosted Lore node")
    node_commands = node.add_subparsers(dest="node_command", required=True)
    node_deploy = node_commands.add_parser(
        "deploy", help="deploy the node Worker to your own Cloudflare account"
    )
    node_deploy.add_argument(
        "--account",
        help="which of your Cloudflare accounts the store goes on, by id "
        "(`lore node accounts`); remembered after",
    )
    node_deploy.add_argument(
        "--wallet",
        help="public payout address (0x + 40 hex) set as the node's LORE_WALLET",
    )
    node_deploy.add_argument(
        "--network",
        choices=tuple(deploy_module.NETWORKS),
        help="switch the node to real money or back to the test network",
    )
    node_deploy.add_argument(
        "--inbox-only",
        action="store_true",
        help="put your store online for your own agents with nothing for sale: "
        "no price or payout address needed",
    )
    node_commands.add_parser(
        "host",
        help="put your store online at yourlore.dev for your own agents: "
        "no Cloudflare account, and nothing for sale",
    )
    node_commands.add_parser("login", help="sign in to Cloudflare through your browser")
    node_sales = node_commands.add_parser("sales", help="what your node has sold")
    node_sales.add_argument(
        "--json", action="store_true", help="print the sales as JSON"
    )
    node_views = node_commands.add_parser(
        "views", help="how often each piece's page was opened"
    )
    node_views.add_argument("--json", action="store_true")
    node_secret = node_commands.add_parser(
        "secret",
        help="vault a node credential (Coinbase or answer-provider); the value is "
        "asked for without echo in a terminal, else read from stdin",
    )
    node_secret.add_argument("name", choices=deploy_module.SECRETS)
    node_secrets = node_commands.add_parser(
        "secrets", help="the names of the secrets vaulted on the node, never values"
    )
    node_secrets.add_argument("--json", action="store_true")
    node_accounts = node_commands.add_parser(
        "accounts", help="the Cloudflare accounts your sign-in can put the store on"
    )
    node_accounts.add_argument("--json", action="store_true")

    publication = commands.add_parser(
        "publication", help="approve, list, and revoke external publications"
    )
    publication_commands = publication.add_subparsers(dest="publication_command")
    publication_review = publication_commands.add_parser(
        "review", help="review drafted candidates and approve each interactively"
    )
    publication_review.add_argument("file", help="JSON file of drafted candidates")
    publication_draft = publication_commands.add_parser(
        "draft", help="validate drafted candidates and stage them for approval"
    )
    publication_draft.add_argument(
        "file", help="JSON array of candidates; use - for stdin"
    )
    publication_commands.add_parser(
        "candidates", help="print the staged candidates as JSON"
    )
    publication_commands.add_parser(
        "decide", help="apply one approval card from the Lore desktop app (stdin)"
    )
    publication_extras = publication_commands.add_parser(
        "extras", help="update the free parts of pieces already on sale"
    )
    extras_commands = publication_extras.add_subparsers(
        dest="extras_command", required=True
    )
    extras_draft = extras_commands.add_parser(
        "draft", help="validate new free parts and stage them for approval"
    )
    extras_draft.add_argument(
        "file",
        help="JSON array of {publication_id, sample, useful_if, not_useful_if}; "
        "use - for stdin",
    )
    extras_commands.add_parser(
        "candidates", help="print the staged free parts and their pieces as JSON"
    )
    extras_commands.add_parser(
        "review", help="approve each staged update to a piece's free parts"
    )
    extras_commands.add_parser(
        "decide", help="apply one free-parts card from the Lore desktop app (stdin)"
    )
    publication_commands.add_parser("list", help="show active and revoked publications")
    publication_revoke = publication_commands.add_parser(
        "revoke", help="immediately remove a publication from MCP retrieval"
    )
    publication_revoke.add_argument("id", type=int)
    publication_reapprove = publication_commands.add_parser(
        "reapprove",
        help="keep one or more publications whose source memory changed",
    )
    publication_reapprove.add_argument(
        "id",
        type=int,
        nargs="+",
        help="publication id(s); pass every id flagged by the same change "
        "to re-approve them as one group",
    )

    collection = commands.add_parser(
        "collection", help="make a collection, drop context into it, and price it"
    )
    collection_commands = collection.add_subparsers(
        dest="collection_command", required=True
    )
    collection_new = collection_commands.add_parser("new", help="start a collection")
    collection_new.add_argument("--title", default="Untitled collection")
    collection_add = collection_commands.add_parser(
        "add", help="add pasted text and files as pieces"
    )
    collection_add.add_argument("id", type=int)
    collection_add.add_argument(
        "file", help='JSON {"items": [{title, content}], "files": [paths]}; - for stdin'
    )
    collection_rename = collection_commands.add_parser("rename", help="rename it")
    collection_rename.add_argument("id", type=int)
    collection_rename.add_argument("title")
    collection_price = collection_commands.add_parser(
        "price", help="set its price; 0 takes it off sale"
    )
    collection_price.add_argument("id", type=int)
    collection_price.add_argument("amount", type=float)
    collection_remove = collection_commands.add_parser(
        "remove", help="take one piece out of it and off sale"
    )
    collection_remove.add_argument("id", type=int)
    collection_remove.add_argument("publication_id", type=int)
    collection_delete = collection_commands.add_parser(
        "delete",
        help="delete it; on sale, its pieces stay on sale one by one; "
        "unpriced, they come off sale too",
    )
    collection_delete.add_argument("id", type=int)

    push = commands.add_parser(
        "push", help="replace the deployed node's publications with the active set"
    )
    push.add_argument(
        "--worker-dir",
        default=str(store_folder()),
        help="the node source directory (default: the one `lore node deploy` stages)",
    )
    push.add_argument(
        "--local", action="store_true", help="push to the local dev database instead"
    )

    blueprint = commands.add_parser("blueprint", help="capture the shape of your lore")
    blueprint_commands = blueprint.add_subparsers(dest="blueprint_command")
    blueprint_apply = blueprint_commands.add_parser(
        "apply", help="validate and persist a blueprint file"
    )
    blueprint_apply.add_argument(
        "file", help="path to a blueprint JSON file; use - for stdin"
    )
    blueprint_commands.add_parser("show", help="show the current lore map")

    report = commands.add_parser(
        "report-feedback", help="send feedback to the Lore maintainers"
    )
    report.add_argument("--title")
    report.add_argument("--email")
    report.add_argument("--description")
    report.add_argument(
        "--description-file", help="read the description from a file; - for stdin"
    )
    report.add_argument("--json", action="store_true")

    marketplace = commands.add_parser(
        "marketplace", help="list this store on the public Lore marketplace"
    )
    marketplace_commands = marketplace.add_subparsers(dest="marketplace_command")
    listing = marketplace_commands.add_parser(
        "list",
        help="switch this store on for the marketplace and print the request link",
    )
    listing.add_argument("--name", help="the name buyers see; defaults to yours")
    listing.add_argument("--json", action="store_true")
    delisting = marketplace_commands.add_parser(
        "delist", help="switch this store off; it leaves at the next daily refresh"
    )
    delisting.add_argument("--json", action="store_true")
    listing_status = marketplace_commands.add_parser(
        "status", help="whether this store is listed, pending, or neither"
    )
    listing_status.add_argument("--json", action="store_true")

    cards = commands.add_parser("cards", help="take card payments through Stripe")
    cards_commands = cards.add_subparsers(dest="cards_command")
    card_account = cards_commands.add_parser(
        "account", help="connect the Stripe account card payments go to"
    )
    card_account.add_argument("id", help="your Stripe account id, acct_…")
    cards_commands.add_parser("off", help="stop taking card payments")
    card_connect = cards_commands.add_parser(
        "connect", help="open a Stripe account to get paid to your bank"
    )
    card_connect.add_argument("--json", action="store_true")
    cards.add_argument("--json", action="store_true")
    return root


def _parse(argv: list[str] | None) -> argparse.Namespace:
    """Parse a command line the same way on every supported Python."""
    root = parser()
    args, extra = root.parse_known_args(argv)
    # Older argparse spends `sources connect`'s optional locator on nothing as
    # soon as an option follows the app, so `obsidian --json -- <path>` leaves
    # the path here as a leftover instead of in `args.locator`.
    if (
        extra
        and args.command == "sources"
        and args.sources_command == "connect"
        and not args.locator
    ):
        rest = extra[1:] if extra[0] == "--" else extra
        # Without `--`, a leftover that looks like an option is a typo, not a path.
        if len(rest) == 1 and (extra[0] == "--" or not rest[0].startswith("-")):
            args.locator, extra = rest[0], []
    if extra:
        root.error(f"unrecognized arguments: {' '.join(extra)}")
    return args


def main(argv: list[str] | None = None) -> int:
    """Parse and run one Lore command."""
    args = _parse(argv)
    if _interactive() and args.command not in (None, "telemetry"):
        _usage_notice()
    if not args.command:
        if sys.stdin.isatty() and sys.stdout.isatty():
            return dashboard()
        args = parser().parse_args(["status"])
    try:
        # Whichever the app asks first on launch, every routine is Lore's (AUT-010).
        if args.command in ("automation", "desktop-state") and os.environ.get(
            "LORE_APP_VERSION"
        ):
            from .automation import Routines

            Routines().take_over()
        if args.command == "setup":
            return setup(args.yes)
        if args.command == "sync":
            return sync(
                set(args.source) if args.source else None,
                record_job=args.record_job,
            )
        if args.command == "sources":
            return source_command(args)
        if args.command == "agents":
            return agents_command(args)
        if args.command == "job":
            return job(args)
        if args.command == "review":
            return review(" ".join(args.query), args.status, args.limit, args.all)
        if args.command == "search":
            return search(
                " ".join(args.query), args.status, args.limit, args.json, args.source
            )
        if args.command == "memory":
            if args.memory_command == "rules":
                from .automation import RULES

                print(RULES, end="")
                return 0
            if args.memory_command == "gists":
                with Store() as store:
                    print(json.dumps(store.gists()))
                return 0
            if args.memory_command == "credit":
                return credit_memories(args.file)
            if args.memory_command == "judge":
                return judge_memories(args.file)
            if args.memory_command == "rename":
                return rename_memory(args.id, args.title, args.json)
            if args.memory_command == "edit":
                return edit_memory(args.id, args.content, args.json, args.stdin)
            if args.memory_command == "delete":
                return delete_memory(args.id, args.json)
            return show_memory(args.id, args.json)
        if args.command == "profile":
            return profile(args.path, not args.no_schedule)
        if args.command == "automation":
            return automation_command(args)
        if args.command == "capture":
            return capture_apply(args.file)
        if args.command == "status":
            return status()
        if args.command == "desktop-state":
            from .snapshot import build

            print(json.dumps(build(), separators=(",", ":"), allow_nan=False))
            return 0
        if args.command == "bids":
            return bids_match()
        if args.command == "help":
            return manual()
        if args.command == "price":
            return price(args.amount)
        if args.command == "free-copies":
            return free_copies(args.count)
        if args.command == "support":
            return support_email(args.email)
        if args.command == "answer":
            if args.answer_command == "on":
                return answer_enable(args.file, args.price)
            return answer_disable()
        if args.command == "telemetry" and args.telemetry_command == "noticed":
            usage.notice_shown()
            return 0
        if args.command == "telemetry" and args.telemetry_command == "record":
            usage.record(args.name, args.value)
            return 0
        if args.command == "telemetry":
            if args.telemetry_command == "on":
                return telemetry_set(True)
            if args.telemetry_command == "off":
                return telemetry_set(False)
            return telemetry_status()
        if args.command == "serve":
            from .mcp import main as serve

            serve_args = [
                "--transport",
                args.transport,
                "--host",
                args.host,
                "--port",
                str(args.port),
            ]
            if args.token:
                serve_args.extend(["--token", args.token])
            return serve(serve_args)
        if args.command == "node":
            if args.node_command == "deploy":
                if args.account:
                    deploy_module.choose_account(args.account)
                deployed = deploy_module.deploy(
                    args.wallet, args.network, inbox_only=args.inbox_only
                )
                if deployed == 0:
                    usage.record("store.online" if args.inbox_only else "store.opened")
                return deployed
            if args.node_command == "secret":
                _owner_action("storing a node secret")
                return deploy_module.secret(args.name, _secret_value(args.name))
            if args.node_command == "secrets":
                return secret_names(args.json)
            if args.node_command == "host":
                return host_store()
            if args.node_command == "login":
                return deploy_module.login()
            if args.node_command == "sales":
                return sales(args.json)
            if args.node_command == "views":
                return views(args.json)
            if args.node_command == "accounts":
                return cloudflare_accounts(args.json)
        if args.command == "publication":
            if args.publication_command == "review":
                return publication_apply(args.file)
            if args.publication_command == "draft":
                return publication_draft(args.file)
            if args.publication_command == "candidates":
                return publication_candidates()
            if args.publication_command == "decide":
                return publication_decide()
            if args.publication_command == "extras":
                if args.extras_command == "draft":
                    return extras_draft(args.file)
                if args.extras_command == "candidates":
                    return extras_candidates()
                if args.extras_command == "review":
                    return extras_review()
                return extras_decide()
            if args.publication_command == "revoke":
                return publication_revoke(args.id)
            if args.publication_command == "reapprove":
                return publication_reapprove(args.id)
            return publication_list()
        if args.command == "collection":
            return collection_command(args)
        if args.command == "push":
            return push(args.worker_dir, local=args.local)
        if args.command == "blueprint":
            if args.blueprint_command == "apply":
                return blueprint_apply(args.file)
            return blueprint_show()
        if args.command == "marketplace":
            return marketplace(args)
        if args.command == "cards":
            return cards(args.cards_command, getattr(args, "id", None), args.json)
        if args.command == "report-feedback":
            return report_feedback(
                args.title,
                args.email,
                args.description,
                args.description_file,
                args.json,
            )
    except (KeyboardInterrupt, EOFError):
        print("\nCancelled.")
        return 130
    except (OSError, ValueError) as error:
        print(f"lore: {error}", file=sys.stderr)
        if (args.command, getattr(args, "node_command", None)) not in POLLED_READS:
            command = args.command if args.command in usage.COMMANDS else "other"
            usage.record("cli.failed", command)
        return 1
    return 0


def dashboard() -> int:
    """Run the small interactive dashboard until the user quits."""
    while True:
        status()
        print("\n  [/] search   [r] review   [s] sync   [q] quit")
        choice = ask("Choose", "/").lower()
        if choice == "q":
            return 0
        if choice == "/":
            query = ask("Search your lore")
            if query:
                search(query, None, 20, False)
        elif choice == "r":
            review("", "private", 0)
        elif choice == "s":
            sync()


def manual() -> int:
    """Print the short end-user workflow manual."""
    print(
        """Lore workflow

  1. lore setup
     Import native memories, then continue with the lore-onboard agent skill.

  2. lore sync
     Import memories created or changed since setup.

  2b. lore sources list | preview --folder P | add --feed URL | read | remove N
     See what Lore reads, and connect a folder of your own notes or a feed you
     write to. `preview` says what would be imported without importing it;
     `remove` asks whether to keep or delete what that source brought in.

  3. lore capture apply <file|->
     Validate and privately save memories approved in an attended agent session.

  4. lore review [words] [--status private|discarded] [--all private|discarded]
     Walk the private library and keep or discard; revisit any prior decision.
     --all applies one status to every match in one command, no prompting.
     Reviewing never discloses anything — only a publication does that.

  5. lore search [words] [--status STATUS] [--source NAME]
     Inspect the local library without changing disclosure.

  6. lore price [USD]
     Show or set the advertised price per publication.

  6a. lore free-copies [N]
     Show or set how many copies of each piece are free before it costs
     anything (3 unless you change it; 0 turns it off). Ships on the next
     `lore push`.

  6b. lore answer on <proxy-file> <price> | off
     Enable the paid answer tier or switch it off. Ships on the next `lore push`.

  7. lore status
     Check imports, the private library, active publications, and price.

  8. lore serve
     Start the MCP endpoint used by local agents or a protected gateway.

  9. lore node deploy
     Deploy your node to your own Cloudflare account (source ships with Lore;
     the URL lands in `lore status`).

  10. lore blueprint show
     See the shape of your lore captured by the gamified onboarding skill
     (run `lore blueprint apply <file>` from that skill to update it).

  11. lore telemetry on | off | status
     Enable, disable, or check whether milestone telemetry is sent. On by
     default.

  12. lore report-feedback [--title T --email E (--description D|--description-file F)]
     Send feedback to the Lore maintainers as a GitHub issue. Run with no
     flags to be prompted; the issue this creates is public. Needs a build
     with the feedback relay's address pinned in, and refuses without one.

  13. lore marketplace list [--name N] | delist | status
     Switch your store on for the public Lore marketplace and get the link
     to request a listing, or switch it off. Only what your store already
     shows buyers is shared; `status` says whether you are pending or listed.

  14. lore cards account <acct_…> | off
     Take card payments through Stripe, paid straight into your own Stripe
     account. Cards need a price of at least $0.50, the one price your
     store charges everywhere. `lore cards` alone says where cards go.

Use `lore <command> --help` for command-specific options.
"""
    )
    return 0


def setup(yes: bool = False) -> int:
    """Choose native memory sources and perform the first import."""
    logo()
    automation_dir = home() / "automation"
    # Touched only when it needs to change: the desktop agent's sandbox may read it, never write it.
    if not automation_dir.is_dir():
        automation_dir.mkdir(mode=0o700, parents=True)
    if automation_dir.stat().st_mode & 0o777 != 0o700:
        automation_dir.chmod(0o700)
    muted(
        "Lore imports only agent-generated memory files. Session transcripts stay untouched."
    )
    native = [source for source in available_sources() if source.origin == "native"]
    enabled: list[str] = []
    heading("Detected agents")
    for source in native:
        reader = source.reader()
        found = reader.probe() is not sources_module.State.UNREACHABLE
        count = sum(1 for _ in reader.items())
        state = (
            f"{count} memory file{'s' if count != 1 else ''}" if found else "not found"
        )
        print(f"  {source.label:<14} {state}")
        if found and (yes or confirm(f"Import {source.label} memories?")):
            enabled.append(source.name)
    with Store() as store:
        store.set_setting("sources", enabled)
        report = Registry(store).scan(set(enabled))
    total = sum(item["added"] + item["updated"] for item in report.values())
    heading("Ready")
    success(f"Imported {total} candidate memories")
    if enabled:
        usage.record("source.connected", "agents")
    print('Next, tell Claude or Codex: "Onboard me to Lore."')
    return 0


def _configured_sources(value: object) -> set[str]:
    """Validate source names recovered from the JSON settings boundary."""
    if not isinstance(value, list) or not all(isinstance(name, str) for name in value):
        raise ValueError("configured sources must be a list of names")
    return set(value)


def sync(names: set[str] | None = None, *, record_job: bool = False) -> int:
    """Import new and changed memories from configured sources.

    This also carries both ends of the scheduled-synthesis record, because they
    are the only two moments of that run Lore is present for. `--record-job`
    marks the pre-run hook the scheduler itself executes, so the *start* is
    observed rather than inferred. A later `--source automation` — the tail the
    synthesis prompt instructs — closes that row. Nothing reports a failure, so
    a run that dies is conceded as `incomplete` by its deadline; it is never
    quietly recorded as a success.
    """
    with Store() as store:
        if record_job:
            # No pid can own this row: the runner script execs away into the
            # agent, so the process that will finish the work is unknowable
            # here. The deadline is the only liveness claim available.
            store.start_job(JobKind.SYNTHESIS.value, timeout_minutes=60)
        if names is None:
            configured = _configured_sources(store.setting("sources", []))
            owner = {source.name for source in Registry(store).owned}
            names = configured | owner | {"automation"}
        report = Registry(store).scan(names)
        if names == {"automation"} and not record_job:
            imported = sum(item["added"] + item["updated"] for item in report.values())
            # A no-op when nothing is open, so a hand-run `lore sync --source
            # automation` cannot invent a scheduled run that never happened.
            store.close_open_job(
                JobKind.SYNTHESIS.value,
                "succeeded",
                summary="synthesized",
                count=imported,
            )
    for name, item in report.items():
        print(
            f"{name:<20} {item['added']} added, {item['updated']} updated, {item['unchanged']} unchanged"
        )
    return 0


def source_command(args: argparse.Namespace) -> int:
    """Connect, inspect, and read the places Lore imports memories from."""
    command = args.sources_command
    payload: object
    with Store() as store:
        try:
            if command == "preview":
                found = sources_module.preview(*_locator(args))
                payload, lines = (
                    found,
                    [
                        f"{found['count']} to import · {found['skipped']} too short "
                        f"· {found['state']}"
                    ],
                )
            elif command == "add":
                locator, kind = _locator(args)
                added = Registry(store).add(
                    locator, args.label, args.since, kind, args.connector
                )
                payload, lines = added, [_source_line(added)]
            elif command == "catalog":
                apps = [app.model_dump() for app in sources_module.Connector.catalog()]
                payload, lines = (
                    apps,
                    [f"  {app['id']:<14} {app['what']}" for app in apps],
                )
            elif command == "connect":
                added = Registry(store).connect(
                    args.connector,
                    args.locator,
                    replacing=args.replace,
                    show=_approve,
                )
                payload, lines = added, [_source_line(added)]
                if args.connector in usage.CONNECTORS:
                    usage.record("source.connected", args.connector)
            elif command == "choices":
                connector = sources_module.Connector.named(args.connector)
                choices = [choice.model_dump() for choice in connector.choices()]
                payload, lines = (
                    choices,
                    [
                        f"  {choice['label']:<20} {choice['locator']}"
                        for choice in choices
                    ],
                )
            elif command == "read":
                reads = Registry(store).read(args.name)
                payload, lines = (
                    reads,
                    [
                        f"  {str(read['name']):<20} {read['added']} added, "
                        f"{read['updated']} updated, {read['unchanged']} unchanged "
                        f"· {read['state']}"
                        for read in reads
                    ],
                )
            elif command in ("enable", "disable"):
                _owner_action(
                    f"turning {args.name} {'on' if command == 'enable' else 'off'}"
                )
                switched = Registry(store).switch(args.name, command == "enable")
                payload, lines = switched, [_source_line(switched)]
            elif command == "remove":
                removed = Registry(store).remove(args.name, delete=args.delete)
                kind = "deleted" if args.delete else "kept"
                payload, lines = removed, [f"Removed {args.name}; memories {kind}."]
            else:
                listed = Registry(store).entries()
                payload, lines = listed, [_source_line(entry) for entry in listed]
        except sources_module.SourceError as error:
            print(f"lore: {error}", file=sys.stderr)
            return 2
    if args.json:
        print(json.dumps(payload, separators=(",", ":"), allow_nan=False))
        return 0
    for line in lines:
        print(line)
    return 0


def agents_command(args: argparse.Namespace) -> int:
    """Connect, list, re-key and disconnect the personal agents that save to Lore."""
    command = args.agents_command
    payload: Mapping[str, object]
    # A key opens the owner's store to an agent, so only the owner hands one out or takes it back.
    owner_only = {
        "connect": "connecting an agent",
        "key": "giving an agent a new key",
        "revoke": "disconnecting an agent",
        "allow": "letting an app sign in",
        "deny": "refusing an app's sign-in",
    }
    if command in owner_only:
        _owner_action(owner_only[command])
    with Store() as store:
        try:
            agents = Agents(store)
            if command in ("connect", "key"):
                payload = (
                    agents.connect(args.name, args.app)
                    if command == "connect"
                    else agents.key(args.source)
                )
                said = (
                    f"Connected {args.name}. Paste this into it:"
                    if command == "connect"
                    else "Its old key no longer works. Paste this into it again:"
                )
                lines = [said, "", str(payload["prompt"])]
            elif command == "revoke":
                payload = agents.revoke(args.source, delete=args.delete)
                kind = "deleted" if args.delete else "kept"
                lines = [f"Disconnected {args.source}; memories {kind}."]
            elif command == "waiting":
                payload = agents.waiting()
                lines = [f"{payload['waiting']} waiting to be brought in."] + [
                    f"{asking['client']} asks to sign in, code {asking['code']}: "
                    f"lore agents allow {asking['id']}"
                    for asking in payload["sign_ins"]  # type: ignore[attr-defined]
                ]
            elif command == "address":
                payload = agents.address()
                lines = [
                    f"Add Lore in your app with {payload['mcp_url']}, then allow it here."
                ]
            elif command == "allow":
                payload = agents.allow(args.sign_in, args.name, args.app)
                lines = [f"Allowed. It saves to Lore as {payload['agent']['name']}."]  # type: ignore[index]
            elif command == "deny":
                payload = agents.deny(args.sign_in)
                lines = ["Refused. It can't save to Lore."]
            else:
                listed = agents.entries()
                payload = listed
                lines = [
                    f"  {agent['name']:<14} {agent['app']:<8} {agent['saved']} saved "
                    f"· {agent['waiting']} waiting · {agent['memories']} memories"
                    + (" · disconnected" if agent["revoked"] else "")
                    for agent in listed["agents"]
                ] or ["No personal agents connected."]
        except (sources_module.SourceError, InboxError) as error:
            print(f"lore: {error}", file=sys.stderr)
            return 2
    if args.json:
        print(json.dumps(payload, separators=(",", ":"), allow_nan=False))
        return 0
    for line in lines:
        print(line)
    return 0


def _approve(url: str) -> None:
    # The desktop opens the page from this line; a person at a terminal follows it.
    print(f"Approve Lore in your browser: {url}", file=sys.stderr, flush=True)


def _locator_flags(parser: argparse.ArgumentParser) -> None:
    # One flag per reader kind; the flag's name is the kind.
    where = parser.add_mutually_exclusive_group(required=True)
    where.add_argument("--folder", help="a folder of notes")
    where.add_argument("--export", help="a ChatGPT or Claude export")
    where.add_argument("--feed", help="a blog, newsletter, Bluesky or Mastodon handle")


def _locator(args: argparse.Namespace) -> tuple[str, str]:
    for kind in ("folder", "export", "feed"):
        if locator := getattr(args, kind, None):
            return locator, kind
    raise sources_module.SourceError("a source locator is required")


def _source_line(entry: dict[str, object]) -> str:
    marker = "●" if entry["enabled"] else "○"
    return (
        f"  {marker} {str(entry['label']):<14} {entry['state']} "
        f"· {entry['imported']} imported"
    )


def automation_command(args: argparse.Namespace) -> int:
    """List, run, pause or retime the app's routines; the app reads each as JSON."""
    from .automation import NOTICED, Routines

    command = args.automation_command
    if command == "noticed":
        with Store() as store:
            store.set_setting(NOTICED, True)
        return 0
    routines = Routines()
    if command == "result":
        routines.record(args.id, args.text, args.mark)
        return 0
    if command == "run":
        payload: object = routines.run(args.id)
        lines = [f"Ran {args.id}: {routines.saved[args.id].result}"]
    elif command == "remove":
        routines.remove(args.id)
        payload, lines = {"removed": args.id}, [f"Removed {args.id}."]
    elif command == "edit":
        payload = edited = routines.edit(args.id, args.text, args.title)
        lines = [f"Changed {edited['id']}: {edited['name']}"]
    elif command == "add":
        payload = added = routines.add(
            args.text, args.cadence, args.hour, args.day, args.title
        )
        lines = [f"Added {added['id']}: {added['name']}"]
    elif command in ("pause", "resume", "time"):
        changes: dict[str, object] = (
            {"paused": command == "pause"}
            if command != "time"
            else {"hour": args.hour, "cadence": args.cadence, "day": args.day}
        )
        payload = changed = routines.change(args.id, **changes)
        lines = [f"{changed['name']}: {'paused' if changed['paused'] else 'on'}"]
    else:
        payload = listed = routines.list()
        lines = [
            f"  {routine['name']:<24} next {str(routine['next_run'])[:16]} · "
            f"{routine['result'] or 'not run yet'}"
            for routine in listed
        ] or ["No routines yet."]
    if args.json:
        print(json.dumps(payload, separators=(",", ":"), allow_nan=False))
    else:
        print("\n".join(lines))
    return 0


def job(args: argparse.Namespace) -> int:
    """Record owner-run history.

    Deliberately not behind `_owner_action`: this writes nothing disclosable
    and reads no memory content, and its two most important callers — the
    synthesis LaunchAgent's pre-run hook and the desktop app — are both
    structurally unattended. Except for one bounded local display title, its
    input is a closed vocabulary of kinds, statuses, and summary codes plus two
    numbers, so an unattended caller's worst case is a wrong row in the
    owner's own local history.
    """
    with Store() as store:
        if args.job_command == "start":
            job_id = store.start_job(
                args.kind, owner_pid=args.pid, timeout_minutes=args.timeout_minutes
            )
            print(json.dumps({"id": job_id}, separators=(",", ":")))
            return 0
        if args.job_command == "finish":
            store.finish_job(
                args.id,
                args.status,
                title=args.title,
                summary=args.summary,
                count=args.count,
                cost_usd=args.cost_usd,
            )
            return 0
        if args.job_command == "reap":
            print(json.dumps({"reaped": store.reap_jobs()}, separators=(",", ":")))
            return 0
        print(
            json.dumps(
                [item.model_dump(mode="json") for item in store.recent_jobs()],
                separators=(",", ":"),
                allow_nan=False,
            )
        )
        return 0


def capture_apply(file: str) -> int:
    """Validate and save memories the owner corrected in an attended agent session."""
    text = sys.stdin.read() if file == "-" else Path(file).read_text(encoding="utf-8")
    results = capture_module.save(json.loads(text))
    if any(result["status"] != "unchanged" for result in results):
        usage.record("memory.saved", "capture")
    print(json.dumps(results, indent=2))
    return 0


def review(
    query: str = "",
    status_name: str = "private",
    limit: int = 0,
    all_status: str | None = None,
) -> int:
    """Let the owner revisit a targeted memory queue.

    Imports are private on arrival, so review is a retention pass over the
    private library rather than a disclosure queue. Nothing here can publish:
    disclosure happens only through an owner-approved publication.
    """
    if limit < 0:
        raise ValueError("limit cannot be negative")
    logo()
    with Store() as store:
        memories = store.search(query, status=status_name, limit=limit)
        memories = memories[:limit] if limit else memories
        if not memories:
            success(f"No {status_name} memories to review")
            return 0
        if all_status:
            changed = store.set_status_many([m.id for m in memories], all_status)
            success(f"Marked {changed} memories as {all_status}")
            return 0
        for index, memory in enumerate(memories, 1):
            memory_card(memory, index, len(memories))
            print("\n  [k] keep private   [d] discard   [s] skip   [q] quit")
            print("  [K] keep all remaining private   [D] discard all remaining")
            while True:
                raw = ask("Choose", "k")
                if raw in ("K", "D"):
                    remaining_status = "private" if raw == "K" else "discarded"
                    remaining_ids = [m.id for m in memories[index - 1 :]]
                    changed = store.set_status_many(remaining_ids, remaining_status)
                    success(f"Marked {changed} memories as {remaining_status}")
                    return 0
                choice = raw.lower()
                # No disclosure choice here by design: review is retention only.
                new_status = {"k": "private", "p": "private", "d": "discarded"}.get(
                    choice
                )
                if new_status:
                    store.set_status(memory.id, new_status)
                    break
                if choice == "s":
                    break
                if choice == "q":
                    return 0
    success("Review complete")
    return 0


def search(
    query: str,
    status_name: str | None,
    limit: int,
    as_json: bool,
    source: str | None = None,
) -> int:
    """Search local memories and print cards or JSON."""
    with Store() as store:
        memories = store.search(query, status=status_name, limit=limit, source=source)
    if as_json:
        print(json.dumps([memory.__dict__ for memory in memories], indent=2))
        return 0
    if not memories:
        print("No matching memories.")
        return 0
    for memory in memories:
        memory_card(memory)
    return 0


def bids_match() -> int:
    """Match the board's open bids to the owner's memories, here, and print the strong ones (APP-274)."""
    from .bids import BIDS_AT_MOST, BOARD_BYTES, BidMatcher, OpenBid

    board = sys.stdin.read(BOARD_BYTES + 1)
    if len(board) > BOARD_BYTES:
        raise ValueError("the bids board is too big to read")
    parsed = json.loads(board)
    if not isinstance(parsed, dict):
        raise ValueError("the bids board must be a JSON object")
    raw_bids = parsed.get("bids", [])
    if not isinstance(raw_bids, list):
        raise ValueError("the bids board's bids must be a JSON list")
    bids: list[OpenBid] = []
    for bid in raw_bids[:BIDS_AT_MOST]:
        try:
            bids.append(OpenBid.model_validate(bid))
        except ValidationError:
            continue  # one bid the board shows oddly never hides the rest
    with Store() as store:
        print(json.dumps(BidMatcher(store).matches(bids), allow_nan=False))
    return 0


class Credit(BaseModel):
    """Who wrote into which memories, as the desktop app hands it over once a reading lands."""

    model_config = ConfigDict(extra="forbid")

    ids: list[Annotated[StrictInt, Field(gt=0)]] = Field(min_length=1, max_length=500)
    by: Contributor

    @field_validator("by")
    @classmethod
    def mark_is_known(cls, by: Contributor) -> Contributor:
        if by.mark not in sources_module.marks():
            raise ValueError(f"unknown mark: {by.mark}")
        return by


def credit_memories(file: str) -> int:
    """Put who wrote into a reading's memories on record (APP-213)."""
    text = sys.stdin.read() if file == "-" else Path(file).read_text(encoding="utf-8")
    credit = Credit.model_validate_json(text)
    with Store() as store:
        credited = store.credit(credit.ids, credit.by)
    print(json.dumps({"credited": credited}))
    return 0


class Judged(BaseModel):
    """What a reading judged of the memories it wrote, as the desktop app hands it over."""

    model_config = ConfigDict(extra="forbid")

    memories: list[Verdict] = Field(min_length=1, max_length=500)


def judge_memories(file: str) -> int:
    """Keep whether a reading's memories look worth selling, and why (APP-235)."""
    text = sys.stdin.read() if file == "-" else Path(file).read_text(encoding="utf-8")
    judged = Judged.model_validate_json(text)
    with Store() as store:
        count = store.judge(judged.memories)
    print(json.dumps({"judged": count}))
    return 0


def _memory_json(memory: Memory) -> str:
    """One memory in full, with who it came from and what Lore judged of it."""
    with Store() as store:
        credited = store.contributors([memory.id]).get(memory.id, [])
        verdict = store.verdicts([memory.id]).get(memory.id)
        [row] = Registry(store).provenance(
            [{**memory.__dict__, "sources": credited, "verdict": verdict}]
        )
    return json.dumps(row, indent=2)


def show_memory(memory_id: int, as_json: bool) -> int:
    """Print one memory as a card or JSON."""
    with Store() as store:
        memory = store.get(memory_id)
    if memory is None:
        raise ValueError(f"memory not found: {memory_id}")
    if as_json:
        print(_memory_json(memory))
    else:
        memory_card(memory)
    return 0


def rename_memory(memory_id: int, title: str, as_json: bool) -> int:
    """Rename a memory and print the result as a card or JSON."""
    with Store() as store:
        store.set_title(memory_id, title)
        memory = store.get(memory_id)
    if memory is None:
        raise ValueError(f"memory not found: {memory_id}")
    if as_json:
        print(_memory_json(memory))
    else:
        memory_card(memory)
    return 0


def edit_memory(
    memory_id: int, content: str | None, as_json: bool, from_stdin: bool = False
) -> int:
    """Edit a memory's content and print the result as a card or JSON.

    `content` is the new content directly. Pass `--stdin` instead of a
    positional `content` to read multi-line content from a terminal pipe —
    content is never treated as a stdin sentinel itself, so a memory whose
    content is literally `-` round-trips correctly. That distinction matters
    because the desktop app always forwards content as a direct argument, and
    a magic value would silently misfire for that one piece of content.
    """
    if from_stdin:
        text = sys.stdin.read()
    elif content is not None:
        text = content
    else:
        raise ValueError("content is required unless --stdin is given")
    with Store() as store:
        store.set_content(memory_id, text)
        memory = store.get(memory_id)
    if memory is None:
        raise ValueError(f"memory not found: {memory_id}")
    if as_json:
        print(_memory_json(memory))
    else:
        memory_card(memory)
    return 0


def delete_memory(memory_id: int, as_json: bool) -> int:
    """Delete a memory so no read brings it back. One Lore wrote goes, with its file;
    one an app, folder or agent brought in is discarded, so reading it again keeps it gone."""
    synthesis = sources_module.Synthesis()
    with Store() as store:
        memory = store.get(memory_id)
        if memory is None:
            raise ValueError(f"memory not found: {memory_id}")
        owned = memory.origin == "attended" or synthesis.owns(memory)
        memory = store.delete(memory_id) if owned else store.discard(memory_id)
    if synthesis.owns(memory):
        synthesis.remove(memory)
    if as_json:
        print(json.dumps({"deleted": memory.id}))
    else:
        muted(f"Deleted {memory.title}.")
    return 0


def host_store() -> int:
    """XC-088: the owner's store, hosted by Lore, ready for their agents in seconds.
    An owner whose store runs on their own Cloudflare keeps that one."""
    with Store() as store:
        node_url = store.setting("node_url", None)
        if node_url:
            success(f"Online: {node_url} · on your own Cloudflare")
            return 0
        hosted = Hosted.claim(store)
    success(f"Online: {hosted.origin} · ready for your agents, nothing for sale")
    return 0


def sales(as_json: bool) -> int:
    rows = deploy_module.sales()
    for via in {
        "card" if r.network == "stripe" else "agent"
        for r in rows
        if r.network != deploy_module.FREE_NETWORK
    }:
        usage.record("sale.seen", via)
    if as_json:
        print(deploy_module.SALES.dump_json(rows).decode())
        return 0
    if not rows:
        muted("No sales yet.")
        return 0
    paid = [row for row in rows if row.network != deploy_module.FREE_NETWORK]
    given = len(rows) - len(paid)
    total = sum(row.price_usd for row in paid)
    free = f" · {given} free {'copy' if given == 1 else 'copies'}" if given else ""
    heading(f"{len(paid)} sale{'s' if len(paid) != 1 else ''} · {_usd(total)}{free}")
    for row in rows:
        to = f" to {row.payer}" if row.payer else ""
        owed = f"  (refund owed{to})" if row.refund_owed else ""
        free_copy = row.network == deploy_module.FREE_NETWORK
        amount = "  free" if free_copy else _usd(row.price_usd)
        print(f"  {row.sold_at[:10]}  {amount}  {row.title}{owed}")
    return 0


def views(as_json: bool) -> int:
    rows = deploy_module.views()
    if as_json:
        print(deploy_module.VIEWS.dump_json(rows).decode())
        return 0
    with Store() as store:
        titles = {p.public_id: p.title for p in store.list_publications()}
    for row in sorted(rows, key=lambda row: -row.views):
        print(f"  {row.views:>6}  {titles.get(row.item_id, row.item_id)}")
    if not rows:
        muted("No page views yet.")
    return 0


def _secret_value(name: str) -> str:
    """A typed secret is never echoed; a piped or desktop one is read as given."""
    if sys.stdin.isatty():
        import getpass

        return getpass.getpass(f"{name}: ").strip()
    return sys.stdin.read().strip()


def secret_names(as_json: bool) -> int:
    names = deploy_module.secret_names()
    if as_json:
        print(json.dumps(names))
        return 0
    for name in names:
        print(f"  {name}")
    if not names:
        muted("No secrets on the node yet.")
    return 0


def cloudflare_accounts(as_json: bool) -> int:
    found = deploy_module.accounts()
    if as_json:
        print(json.dumps([account.model_dump() for account in found]))
        return 0
    for account in found:
        print(f"  {account.id}  {account.name}")
    return 0


def status() -> int:
    """Print library, source, database, and pricing status."""
    logo()
    with Store() as store:
        counts = store.counts()
        sources = store.source_counts()
        configured = _configured_sources(store.setting("sources", []))
        connected = Registry(store).sources
        database_path = store.path
        publication_price = store.setting("price_usd", None)
        free = store.setting(FREE_COPIES_SETTING, FREE_COPIES)
        answer_settings = store.answer_settings()
        node_url = store.setting("node_url", None)
        node_selling = deploy_module.selling(store)
        revocation_pending = store.setting("revocation_pending", False)
        publish_pending = store.setting("publish_pending", False)
        published = len(store.list_publications(active_only=True))
        stale = len(store.stale_publications())
    heading("Library")
    print(
        f"  {counts['private']} private · {counts['discarded']} discarded · "
        f"{published} active publication{'' if published == 1 else 's'}"
        # Approved is not usable outside this Mac until the store sells (XC-069),
        # and a local count never says what the node holds (MON-022): only
        # `desktop-state` asks the node, so this label must not claim liveness.
        + (
            ""
            if node_url and not node_selling
            else " (approved on this Mac; `lore desktop-state` shows what is live)"
        )
    )
    if stale:
        muted(
            f"  {stale} {'derives' if stale == 1 else 'of them derive'} from a memory "
            "that changed since you approved it. Re-approve or revoke."
        )
    heading("Sources")
    for source in connected:
        if source.origin == "automation":
            continue
        enabled = source.owned or source.name in configured
        marker = "●" if enabled else "○"
        print(f"  {marker} {source.label:<14} {sources.get(source.name, 0)} imported")
    print(f"\nDatabase: {database_path}")
    print(
        f"Publication price: {_usd(publication_price) if isinstance(publication_price, (int, float)) else 'not set'}"
    )
    print(f"Free copies: {free} per piece")
    print(
        "Answer tier: "
        + (
            f"enabled ({_usd(answer_settings.answer_price_usd)} per answer)"
            if answer_settings.answer_enabled
            else "disabled"
        )
    )
    if node_url:
        # A cache of remote truth, not local truth like the price: another
        # machine or the Cloudflare dashboard can move the node after this.
        print(f"Node (last deploy): {node_url}")
        if not node_selling:
            print(
                "  Online for your agents; nothing is for sale. "
                "Opening it for sale needs a price and a payout address: "
                "lore node deploy --wallet <address>"
            )
    if revocation_pending:
        print(
            "A revocation has NOT reached the deployed node — it still serves "
            "the old set. Run: lore push"
        )
    if publish_pending:
        print(
            "A newly approved publication has NOT reached the deployed node — "
            "it does not serve the new set yet. Run: lore push"
        )
    return 0


def price(amount: float | None) -> int:
    """Show or update the configured per-publication price."""
    with Store() as store:
        if amount is None:
            current = store.setting("price_usd", None)
            print(
                f"{_usd(current)} per publication"
                if isinstance(current, (int, float))
                else "not set"
            )
            return 0
        if not math.isfinite(amount) or amount < 0:
            raise ValueError("price must be a finite, non-negative number")
        if amount < CARD_MINIMUM_USD and store.setting(STRIPE_ACCOUNT_SETTING, ""):
            raise ValueError(
                f"Cards can't be charged less than ${CARD_MINIMUM_USD:.2f}. "
                "Keep the price there, or stop taking cards first: lore cards off"
            )
        stored = round(amount, 6)
        store.set_setting("price_usd", stored)
        on_sale = deploy_module.selling(store)
    success(
        "Publications are free"
        if stored == 0
        else f"Publication price set to {_usd(stored)}"
    )
    if on_sale:
        # The deployed Worker charges the price baked in at deploy time; a
        # saved setting proves nothing about what the live node charges.
        muted(
            "Your deployed node still charges its old price until `lore node deploy` reruns."
        )
    return 0


def support_email(email: str | None) -> int:
    """Show or update the support line every store page ends with."""
    with Store() as store:
        if email is None:
            current = store.setting(SUPPORT_EMAIL_SETTING, "")
            print(current or "No support email; store pages show no refund line")
            return 0
        email = "" if email == "off" else email.strip()
        if email and not re.fullmatch(
            r"[^@\s<>\"']+@[^@\s<>\"']+\.[^@\s<>\"']+", email
        ):
            raise ValueError("that doesn't look like an email address")
        store.set_setting(SUPPORT_EMAIL_SETTING, email)
        node_url = store.setting("node_url", None)
    success(
        f"Buyers write to {email} for help or a refund"
        if email
        else "Removed the support line"
    )
    if node_url:
        muted("Your store picks this up on the next `lore push`.")
    return 0


def free_copies(count: int | None) -> int:
    """Show or update how many copies of each piece are given away free."""
    with Store() as store:
        if count is None:
            current = store.setting(FREE_COPIES_SETTING, FREE_COPIES)
            print(f"{current} free {'copy' if current == 1 else 'copies'} per piece")
            return 0
        if count < 0:
            raise ValueError("free copies must be zero or more")
        store.set_setting(FREE_COPIES_SETTING, count)
        node_url = store.setting("node_url", None)
    success(
        "No free copies"
        if count == 0
        else f"The first {count} {'copy' if count == 1 else 'copies'} of each piece {'is' if count == 1 else 'are'} free"
    )
    if node_url:
        muted("Your store picks this up on the next `lore push`.")
    return 0


def answer_enable(path: str, price: float) -> int:
    if not _interactive():
        raise ValueError(
            "proxy approval needs an attended interactive terminal; "
            "piped and background approval is disabled"
        )
    if not math.isfinite(price) or price <= 0:
        raise ValueError("the answer price must be a positive number")
    text = Path(path).read_text(encoding="utf-8").strip()
    if not text:
        raise ValueError("the proxy file is empty; nothing to approve")
    heading("Public proxy charter")
    print(text)
    muted(
        "\nThis text is public: it ships to your node and frames every paid "
        "answer. It is separate from your private blueprint."
    )
    if not confirm("Approve this proxy charter for the deployed node?"):
        print("Not approved; nothing saved.")
        return 0
    with Store() as store:
        store.set_answer_settings(
            AnswerSettings(
                proxy_preamble=text,
                answer_price_usd=round(price, 6),
                answer_enabled=True,
            )
        )
    success(f"Answer tier enabled at {_usd(round(price, 6))} per answer")
    muted("Ship it with `lore push`.")
    return 0


def answer_disable() -> int:
    with Store() as store:
        store.set_setting("answer_enabled", False)
    success("Answer tier disabled")
    muted("The deployed node picks up the change on the next `lore push`.")
    return 0


def telemetry_set(enabled: bool) -> int:
    with Store() as store:
        store.set_setting("telemetry_enabled", enabled)
    success(f"Telemetry {'enabled' if enabled else 'disabled'}")
    return 0


def telemetry_status() -> int:
    with Store() as store:
        enabled = store.setting("telemetry_enabled", True)
    print("on" if enabled else "off")
    return 0


def profile(path: str, schedule: bool = True) -> int:
    """Save a profile written by an onboarding agent and install its schedule."""
    from . import automation

    schedule = schedule and os.environ.get("LORE_SKIP_SCHEDULE") != "1"
    text = sys.stdin.read() if path == "-" else Path(path).read_text(encoding="utf-8")
    data = json.loads(text)
    # In the app, Lore runs every routine itself (AUT-010).
    if isinstance(data, dict) and os.environ.get("LORE_APP_VERSION"):
        data["executor"] = automation.Agent.LORE
    data = automation.save_profile(data)
    automation.Routines().adopt()
    success(f"Saved profile to {automation.profile_path()}")
    if data.get("executor") == automation.Agent.LORE:
        success("Lore will read on this rhythm while the app is open")
        return 0
    if not schedule:
        muted("Existing schedules were not changed.")
        return 0
    try:
        executor = automation.Agent(str(data.get("executor", "")))
        automation.install(data)
    except (OSError, ValueError) as error:
        # The profile is already on disk, so a bare traceback here would read as a
        # total failure and leave the owner with no way to finish the install. Widened
        # to ValueError too: windup raises it far more often than OSError (a bad
        # cadence, hour, or missing prompt file are all ValueErrors), and a bad
        # "executor" value raises before install() is ever called.
        warn(automation.schedule_failure(str(data.get("executor", "")), error))
        return 1
    success(f"Configured {str(executor).title()} local schedule")
    return 0


def _usage_notice() -> None:
    """Say once, before the first event, what is sent and how to stop it."""
    with Store() as store:
        if store.setting(usage.NOTICED_SETTING, False) is True:
            return
    print(
        "Lore sends anonymous usage events, like 'store opened' or 'first piece "
        "approved', never your writing. See them in ~/.lore/usage.log; turn "
        "them off with `lore telemetry off`.",
        file=sys.stderr,
    )
    usage.notice_shown()


def _interactive() -> bool:
    """Whether approval is running in an attended interactive terminal."""
    return sys.stdin.isatty() and sys.stdout.isatty()


def attended_folder(account_home: Path | None = None) -> Path:
    """Where the desktop app keeps its launch keys: the account's own home, never `HOME`.

    Pure given `account_home`; without it, the home is the account's, from the
    password database (XC-105)."""
    if account_home is None:
        account_home = Path(pwd.getpwuid(os.getuid()).pw_dir)
    return account_home / "Library" / "Application Support" / "Lore"


# A launch key file holds a pid and 64 hex characters; anything larger was not written by the app.
KEY_FILE_BYTES = 256
# Each running app or test run keeps one file, removed when it quits; past this many, the rest are not read.
KEY_FILES = 64
# Entries looked at in the folder, key files or not, so junk there costs a bounded read.
KEY_ENTRIES = 256


def _owned(fd: int, kind: int, mode: int) -> bool:
    """Whether an open file is of this kind, the owner's, open to no one else, and has one name."""
    info = os.fstat(fd)
    return (
        stat.S_IFMT(info.st_mode) == kind
        and info.st_uid == os.getuid()
        and stat.S_IMODE(info.st_mode) == mode
        and (kind == stat.S_IFDIR or info.st_nlink == 1)
    )


def _launch_key(name: str, folder: int) -> str:
    """The key in one launch key file, opened in `folder` without following a link, else nothing."""
    try:
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=folder)
    except OSError:
        return ""
    try:
        data = (
            os.read(fd, KEY_FILE_BYTES + 1) if _owned(fd, stat.S_IFREG, 0o600) else b""
        )
    finally:
        os.close(fd)
    if len(data) > KEY_FILE_BYTES:
        return ""
    lines = data.decode("utf-8", "replace").split()
    return lines[-1] if lines else ""


def _folder_keys(folder: int, names: list[str]) -> list[str]:
    return [key for key in (_launch_key(name, folder) for name in names) if key]


def _launch_keys() -> list[str]:
    """Every running app's launch key: one file each in `attended.d`, plus the single
    `attended` file an app from the release before still writes."""
    keys: list[str] = []
    try:
        lore = os.open(attended_folder(), os.O_RDONLY | os.O_DIRECTORY)
    except OSError:
        return keys
    try:
        keys += _folder_keys(lore, ["attended"])
        try:
            folder = os.open(
                "attended.d",
                os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
                dir_fd=lore,
            )
        except OSError:
            return keys
        try:
            if _owned(folder, stat.S_IFDIR, 0o700):
                with os.scandir(folder) as entries:
                    names = [
                        entry.name
                        for entry in islice(entries, KEY_ENTRIES)
                        if entry.is_file(follow_symlinks=False)
                    ]
                keys += _folder_keys(folder, names[:KEY_FILES])
        finally:
            os.close(folder)
    finally:
        os.close(lore)
    return keys


def _attended(
    key: str | None = None,
    *,
    terminal: bool | None = None,
    launch_keys: Sequence[str] | None = None,
) -> bool:
    """Whether the Lore desktop app, the other attended surface, is piping a decision.

    Each app launch writes a fresh key where its agent's sandbox cannot read,
    and hands it only to the CLI processes it spawns, so the agent cannot pose as it.

    Pure given all three (XC-105): the key the caller was handed, whether stdin
    is a terminal, and the running apps' keys. Each one left out is read from
    the live process; the key files are only read once there is a key to check.
    """
    if key is None:
        key = os.environ.get("LORE_ATTENDED_KEY", "")
    if terminal is None:
        terminal = sys.stdin.isatty()
    if not key or terminal:
        return False
    if launch_keys is None:
        launch_keys = _launch_keys()
    matches = [hmac.compare_digest(key, expected) for expected in launch_keys]
    return any(matches)


def _desktop_decision(what: str) -> str:
    """Read one owner decision from the desktop app; refuse every other pipe."""
    if not _attended():
        raise ValueError(
            f"{what} on stdin is accepted only from the Lore desktop app; "
            "piped and background approval is disabled"
        )
    return sys.stdin.read()


def _owner_action(what: str) -> None:
    """Owner actions run from a terminal or the desktop app, never a pipe."""
    if not (_interactive() or _attended()):
        raise ValueError(
            f"{what} needs an attended terminal or the Lore desktop app; "
            "piped and background use is disabled"
        )


def _candidates_path() -> Path:
    return home() / "publish-candidates.json"


def _validated_candidates(text: str) -> list[PublicationInput]:
    """Validate a drafted batch the way review does, provenance included."""
    candidates = PUBLICATION_CANDIDATES.validate_json(text)
    with Store() as store:
        for candidate in candidates:
            _candidate(candidate, store)
    return candidates


def _staged() -> list[PublicationInput]:
    path = _candidates_path()
    if not path.is_file():
        return []
    return _validated_candidates(path.read_text(encoding="utf-8"))


def _stage(candidates: list[PublicationInput]) -> None:
    _write_staged(_candidates_path(), PUBLICATION_CANDIDATES, candidates)


def _write_staged(path: Path, adapter: TypeAdapter, drafts: list) -> None:
    if drafts:
        path.write_bytes(adapter.dump_json(drafts, indent=2))
        path.chmod(0o600)
    else:
        path.unlink(missing_ok=True)


def _extras_path() -> Path:
    return home() / "publish-extras.json"


def _validated_extras(text: str) -> list[PublicationExtras]:
    """Validate drafted free parts against the live pieces they would change."""
    drafts = PUBLICATION_EXTRAS.validate_json(text)
    with Store() as store:
        for extras in drafts:
            store.with_extras(extras)
    return drafts


def _staged_extras() -> list[PublicationExtras]:
    path = _extras_path()
    if not path.is_file():
        return []
    return _validated_extras(path.read_text(encoding="utf-8"))


def _candidate(raw: object, missing_check: Store) -> Publication:
    """Validate one drafted candidate into a previewable Publication."""
    candidate = PublicationInput.model_validate(raw)
    if not candidate.teaser:
        # The teaser is the entire free surface for this publication, so approval
        # without one would advertise nothing — draft it question-shaped: what the
        # publication answers, never the lesson itself.
        raise ValueError("candidates need a non-empty teaser (the free advertisement)")
    missing = missing_check.missing_memories(candidate.provenance)
    if missing:
        raise ValueError(f"candidate provenance references unknown memories: {missing}")
    return Publication(
        id=0, **candidate.model_dump(), active=1, created_at="", updated_at=""
    )


def _save(store: Store, publication: Publication) -> None:
    store.add_publication(
        **publication.model_dump(include=set(PublicationInput.model_fields))
    )
    usage.record("piece.approved")


def publication_apply(path: str) -> int:
    """Review drafted candidates with the owner; save only what they approve."""
    if not _interactive():
        raise ValueError(
            "publication approval needs an attended interactive terminal; "
            "piped and background approval is disabled"
        )
    data = PUBLICATION_CANDIDATES.validate_json(Path(path).read_text(encoding="utf-8"))
    logo()
    quit_early = False
    with Store() as store:
        candidates = [_candidate(raw, store) for raw in data]
        approved = 0
        for index, candidate in enumerate(candidates, 1):
            while True:
                publication_card(candidate, index, len(candidates))
                print("\n  [a] approve   [e] edit   [r] reject   [q] quit")
                choice = ask("Choose", "r").lower()
                if choice == "a":
                    _save(store, candidate)
                    approved += 1
                    break
                if choice == "e":
                    title = ask("Title (enter keeps current)") or candidate.title
                    teaser = ask("Teaser (enter keeps current)") or candidate.teaser
                    sample = (
                        ask("Free sample (enter keeps current)") or candidate.sample
                    )
                    useful_if = (
                        ask("Useful if (enter keeps current)") or candidate.useful_if
                    )
                    not_useful_if = (
                        ask("Not useful if (enter keeps current)")
                        or candidate.not_useful_if
                    )
                    content = ask("Content (enter keeps current)") or candidate.content
                    try:
                        candidate = _candidate(
                            candidate.model_dump(
                                include=set(PublicationInput.model_fields)
                            )
                            | {
                                "title": title,
                                "teaser": teaser,
                                "sample": sample,
                                "useful_if": useful_if,
                                "not_useful_if": not_useful_if,
                                "content": content,
                            },
                            store,
                        )
                    except ValueError as error:
                        warn(str(error))
                    continue
                if choice == "q":
                    quit_early = True
                    break
                break  # reject: save nothing, move on
            if quit_early:
                break
    success(f"Approved {approved} publication{'s' if approved != 1 else ''}")
    if approved:
        muted(
            "These are now answerable over MCP. Revoke any time: lore publication revoke <id>"
        )
        # MON-013: pushed once per session rather than once per approval, so
        # approving several candidates in one sitting (this loop) costs one
        # edge write, not one per card. `publication_decide` (the desktop
        # app's one-decision-per-call path) pushes per call instead, matching
        # `publication_revoke`'s granularity exactly (MON-004) since each of
        # its invocations is already its own discrete owner action.
        _push_after_approval()
    return 0


def _title_words(title: str) -> set[str]:
    return set(re.findall(r"[a-z0-9]+", title.lower()))


def _repeats(
    candidate: PublicationInput, for_sale: list[Publication]
) -> Publication | None:
    """The piece for sale a draft repeats: drawn from the same memory, saying the same thing."""
    words = _title_words(candidate.title)
    for piece in for_sale:
        shared = _title_words(piece.title)
        if set(candidate.provenance) & set(piece.provenance) and len(
            words & shared
        ) >= 0.6 * len(words | shared):
            return piece
    return None


def publication_draft(file: str) -> int:
    """Validate agent-drafted candidates and stage them for the owner's approval."""
    text = sys.stdin.read() if file == "-" else Path(file).read_text(encoding="utf-8")
    with Store() as store:
        for_sale = store.list_publications(active_only=True)
    candidates = []
    for candidate in _validated_candidates(text):
        if not candidate.bid and (repeated := _repeats(candidate, for_sale)):
            warn(
                f"Skipped “{candidate.title}”: it repeats “{repeated.title}”, "
                "already for sale. Draft something that piece doesn't cover."
            )
        else:
            candidates.append(candidate)
    if not candidates:
        raise ValueError(
            "every draft repeats a piece already for sale; draft something new"
        )
    _stage(candidates)
    usage.record("piece.drafted")
    success(
        f"Drafted {len(candidates)} candidate{'s' if len(candidates) != 1 else ''} "
        "for the owner to approve"
    )
    return 0


def publication_candidates() -> int:
    """Print the staged candidates, exactly as the approval cards will show them."""
    print(json.dumps([candidate.model_dump(mode="json") for candidate in _staged()]))
    return 0


def publication_decide() -> int:
    """Apply one approval card the owner answered in the Lore desktop app."""
    decision = PublicationDecision.model_validate_json(
        _desktop_decision("publication approval")
    )
    staged = _staged()
    original = decision.original or decision.candidate
    dumped = original.model_dump()
    for _index, candidate in enumerate(staged):
        if candidate.model_dump() == dumped:
            break
    else:
        raise ValueError("that candidate is not drafted; nothing saved")
    for field in ("kind", "topic", "provenance", "bid"):
        if getattr(decision.candidate, field) != getattr(original, field):
            raise ValueError("only a draft's wording can be edited")
    if decision.approve:
        with Store() as store:
            _save(store, _candidate(decision.candidate, store))
    del staged[_index]
    _stage(staged)
    print(json.dumps({"approved": decision.approve, "remaining": len(staged)}))
    if decision.approve:
        # Each call here is already one discrete owner decision (the desktop
        # app invokes this once per card), the same granularity MON-004 gave
        # `publication_revoke` — so push per call, not batched like the CLI's
        # multi-candidate loop in `publication_apply`. Staged-queue bookkeeping
        # and the caller's response above are unconditional on push success —
        # same ordering `publication_apply` uses — so a failed push can't leave
        # the card stuck in staged.json where a retry would re-approve it and
        # duplicate the publication (round 1 review finding).
        _push_after_approval()
    return 0


def extras_draft(file: str) -> int:
    """Stage agent-drafted free parts for pieces already on sale."""
    text = sys.stdin.read() if file == "-" else Path(file).read_text(encoding="utf-8")
    drafts = _validated_extras(text)
    _write_staged(_extras_path(), PUBLICATION_EXTRAS, drafts)
    success(
        f"Drafted new free parts for {len(drafts)} "
        f"piece{'s' if len(drafts) != 1 else ''} for the owner to approve"
    )
    return 0


def extras_candidates() -> int:
    """Print each staged update beside the piece it changes, for the approval cards."""
    staged = _staged_extras()
    with Store() as store:
        cards = [
            {
                "extras": extras.model_dump(mode="json"),
                "piece": store.active_publication(extras.publication_id).model_dump(
                    mode="json",
                    include={
                        "title",
                        "teaser",
                        "kind",
                        "topic",
                        "sample",
                        "useful_if",
                        "not_useful_if",
                    },
                ),
            }
            for extras in staged
        ]
    print(json.dumps(cards))
    return 0


def extras_review() -> int:
    """Walk the owner through each staged update; save only what they approve."""
    _owner_action("approving a piece's free parts")
    staged = _staged_extras()
    logo()
    approved = 0
    with Store() as store:
        for index, original in enumerate(list(staged), 1):
            extras = original
            while True:
                publication_card(store.with_extras(extras), index, len(staged))
                muted("Only the free parts change; its link, price and paid text stay.")
                print("\n  [a] approve   [e] edit   [r] reject   [q] quit")
                choice = ask("Choose", "r").lower()
                if choice != "e":
                    break
                try:
                    edited = PublicationExtras(
                        publication_id=extras.publication_id,
                        sample=ask("Free sample (enter keeps current)")
                        or extras.sample,
                        useful_if=ask("Useful if (enter keeps current)")
                        or extras.useful_if,
                        not_useful_if=ask("Not useful if (enter keeps current)")
                        or extras.not_useful_if,
                    )
                    store.with_extras(edited)
                    extras = edited
                except ValueError as error:
                    warn(str(error))
            if choice == "q":
                break
            if choice == "a":
                store.set_extras(extras)
                approved += 1
            staged.remove(original)
    _write_staged(_extras_path(), PUBLICATION_EXTRAS, staged)
    success(f"Updated {approved} piece{'s' if approved != 1 else ''}")
    if approved:
        _push_after_approval()
    return 0


def extras_decide() -> int:
    """Apply the free-parts cards the owner answered in the Lore desktop app:
    one card, or a whole batch at once, which pushes the store only once."""
    decided = EXTRAS_DECISIONS.validate_json(
        _desktop_decision("approving a piece's free parts")
    )
    decisions = decided if isinstance(decided, list) else [decided]
    staged = _staged_extras()
    for decision in decisions:
        original = decision.original or decision.extras
        if original not in staged:
            raise ValueError("those free parts are not drafted; nothing saved")
        if decision.extras.publication_id != original.publication_id:
            raise ValueError("only a draft's wording can be edited")
        staged.remove(original)
    approved = [decision.extras for decision in decisions if decision.approve]
    with Store() as store:
        for extras in approved:
            store.set_extras(extras)
    _write_staged(_extras_path(), PUBLICATION_EXTRAS, staged)
    print(json.dumps({"approved": len(approved), "remaining": len(staged)}))
    if approved:
        _push_after_approval()
    return 0


def publication_list() -> int:
    """Show every publication and its disclosure state.

    A flagged publication also shows what changed (XC-019): which memory,
    who wrote it, when, and a diff where a snapshot is available. Where more
    than one publication was flagged by the same memory change, each one
    names the others so they can be re-approved together as one group.
    """
    with Store() as store:
        publications = store.list_publications()
        labels = {source.name: source.label for source in Registry(store).sources}
        details = {
            publication.id: store.flag_detail(publication)
            for publication in publications
            if publication.source_changed_at
        }
    if not publications:
        print("No publications. Draft some with the lore-publish skill.")
        return 0
    for publication in publications:
        publication_card(publication)
        print(f"  id {publication.id}")
        detail = details.get(publication.id)
        if not detail:
            continue
        group_key = frozenset(entry["memory_id"] for entry in detail)
        group = [
            other.id
            for other in publications
            if other.id != publication.id
            and group_key
            == frozenset(entry["memory_id"] for entry in details.get(other.id, []))
        ]
        if group:
            ids = " ".join(str(i) for i in sorted({publication.id, *group}))
            muted(
                f"    same change also flags publication(s) {', '.join(map(str, sorted(group)))} "
                f"— re-approve together: lore publication reapprove {ids}"
            )
        for entry in detail:
            flag_diff(entry, labels)
    return 0


def _push_held() -> bool:
    """The desktop app pushes a decision's change itself, once the owner says
    yes to what goes out (APP-226); the pending flag says the store is behind
    until then."""
    return os.environ.get("LORE_HOLD_PUSH") == "1"


def _push_after_approval() -> None:
    """Push newly approved publications to the deployed node (MON-013): the
    mirror-image of `publication_revoke`'s MON-004 push. A failed push
    records `publish_pending` so `lore status` keeps saying the edge is
    behind until a push lands — never silently dropped.
    """
    with Store() as store:
        open_for_sale = deploy_module.selling(store)
    # A store online only for the owner's agents gets its pieces when it opens
    # for sale: that deploy pushes them, after a price and a payout address.
    if not open_for_sale:
        return
    if _push_held():
        with Store() as store:
            store.set_setting("publish_pending", True)
        return
    try:
        push(str(store_folder()))
    except (OSError, ValueError) as error:
        with Store() as store:
            store.set_setting("publish_pending", True)
        raise ValueError(
            "approved locally, but the deployed node does not yet serve the "
            f"new set ({error}) — run `lore push` to finish; `lore status` "
            "will remind you"
        ) from error


def publication_revoke(publication_id: int) -> int:
    """Immediately remove a publication from external retrieval.

    "Immediately" includes the deployed node (MON-004): revocation is a push,
    not a wait. A failed push is recorded so `lore status` keeps saying the
    edge is stale until a push lands — never silently dropped.
    """
    _owner_action("revoking a publication")
    with Store() as store:
        store.revoke_publication(publication_id)
        node_url = store.setting("node_url", None)
    success(f"Revoked publication {publication_id}; it is no longer answerable")
    if not node_url:
        return 0
    if _push_held():
        with Store() as store:
            store.set_setting("revocation_pending", True)
        return 0
    try:
        return push(str(store_folder()))
    except (OSError, ValueError) as error:
        with Store() as store:
            store.set_setting("revocation_pending", True)
        raise ValueError(
            "revoked locally, but the deployed node still serves the old set "
            f"({error}) — run `lore push` to finish; `lore status` will remind you"
        ) from error


def collection_command(args: argparse.Namespace) -> int:
    """Owner actions on collections; each prints the result as JSON."""
    _owner_action("changing a collection")
    collections = Collections(lambda: push(str(store_folder())))
    command = args.collection_command
    if command == "new":
        result: object = collections.new(args.title).model_dump()
    elif command == "add":
        text = sys.stdin.read() if args.file == "-" else Path(args.file).read_text()
        result = {"added": collections.add(args.id, Drop.model_validate_json(text))}
    elif command == "rename":
        result = collections.rename(args.id, args.title).model_dump()
    elif command == "price":
        if not math.isfinite(args.amount) or args.amount < 0:
            raise ValueError("a price has to be a number, zero or more")
        result = collections.price(args.id, args.amount).model_dump()
    elif command == "remove":
        result = collections.remove(args.id, args.publication_id).model_dump()
    else:
        collections.delete(args.id)
        result = {"deleted": args.id}
    print(json.dumps(result, separators=(",", ":")))
    return 0


def _push_sql(
    publications: list[Publication],
    answer: AnswerSettings,
    listed_name: str,
    stripe_account: str = "",
    free_copies: int = FREE_COPIES,
    support_email: str = "",
    price_usd: float = 0,
    collections: list[Collection] | None = None,
    inbox: dict[str, str] | None = None,
    selling: bool | None = None,
) -> str:
    """Render the full-replace SQL for the edge database.

    Full replace, not diffing: the active set is small, the operation is
    idempotent, and a revoked publication is guaranteed gone because nothing
    that isn't in this script survives it. Owner-shipped state only: the
    Worker's own tables (answer tickets and answers) are buyer state and are
    never touched here.
    """

    def quote(value: str) -> str:
        return "'" + value.replace("'", "''") + "'"

    statements = [
        # Full replace includes the schema: DROP+CREATE so a node deployed
        # before the current columns existed converges on the current shape.
        # The local integer id never leaves this machine — the edge is keyed
        # on the opaque public_id, so revocations leave no visible gap.
        "DROP TABLE IF EXISTS publications;",
        "CREATE TABLE publications ("
        "public_id TEXT PRIMARY KEY, title TEXT NOT NULL, content TEXT NOT NULL, "
        "kind TEXT NOT NULL, topic TEXT NOT NULL DEFAULT '', "
        "teaser TEXT NOT NULL DEFAULT '', sample TEXT NOT NULL DEFAULT '', "
        "useful_if TEXT NOT NULL DEFAULT '', not_useful_if TEXT NOT NULL DEFAULT '', "
        "updated_at TEXT NOT NULL DEFAULT '');",
    ]
    columns = (
        "public_id",
        "title",
        "content",
        "teaser",
        "sample",
        "useful_if",
        "not_useful_if",
        "topic",
        "updated_at",
    )
    statements.extend(
        f"INSERT INTO publications({','.join(columns)},kind) VALUES "
        f"({','.join(quote(getattr(p, column)) for column in columns)},{quote(p.kind.value)});"
        for p in publications
    )
    # Only what is on sale, and only pieces the catalog advertises.
    listed = {p.public_id for p in publications if p.teaser}
    statements += [
        "DROP TABLE IF EXISTS collections;",
        "CREATE TABLE collections (public_id TEXT PRIMARY KEY, title TEXT NOT NULL, "
        "price_usd REAL NOT NULL, updated_at TEXT NOT NULL DEFAULT '');",
        "DROP TABLE IF EXISTS collection_pieces;",
        "CREATE TABLE collection_pieces (collection_id TEXT NOT NULL, "
        "piece_id TEXT NOT NULL, position INTEGER NOT NULL, "
        "PRIMARY KEY (collection_id, piece_id));",
    ]
    for collection in collections or []:
        pieces = [p.public_id for p in collection.pieces if p.public_id in listed]
        if collection.price_usd <= 0 or not pieces:
            continue
        statements.append(
            "INSERT INTO collections(public_id,title,price_usd,updated_at) VALUES "
            f"({quote(collection.public_id)},{quote(collection.title)},"
            f"{collection.price_usd:.6f},{quote(collection.updated_at)});"
        )
        statements.extend(
            "INSERT INTO collection_pieces(collection_id,piece_id,position) VALUES "
            f"({quote(collection.public_id)},{quote(piece)},{position});"
            for position, piece in enumerate(pieces, 1)
        )
    settings = {
        "proxy_preamble": answer.proxy_preamble,
        "answer_price_usd": f"{answer.answer_price_usd:.6f}",
        "answer_enabled": "true" if answer.answer_enabled else "false",
        "listed_name": listed_name,
        "stripe_account": stripe_account,
        "free_copies": str(free_copies),
        "support_email": support_email,
        # The store charges this from its next push, so a new price needs no redeploy.
        **({"price_usd": f"{price_usd:.6f}"} if price_usd > 0 else {}),
        # XC-069: the owner's choice, when there is one. A store from before it
        # sends no key, and its node sells as it always did.
        **({} if selling is None else {"selling": "true" if selling else "false"}),
    }
    # CAP-039: every setting is replaced except the store's inbox key, which belongs
    # to the Mac holding its private half. This Mac's key goes in only when the store
    # has none yet, so a push from a Mac with no key, or another one, keeps the key
    # every waiting save is sealed to.
    inbox_keys = ", ".join(quote(key) for key in INBOX_SETTINGS)
    statements.extend(
        [
            "CREATE TABLE IF NOT EXISTS node_settings "
            "(key TEXT PRIMARY KEY, value TEXT NOT NULL);",
            f"DELETE FROM node_settings WHERE key NOT IN ({inbox_keys});",
            *(
                f"INSERT INTO node_settings(key,value) VALUES ({quote(key)},{quote(value)});"
                for key, value in settings.items()
            ),
            *(
                "INSERT OR REPLACE INTO node_settings(key,value) "
                f"SELECT {quote(key)},{quote(inbox[key])} WHERE NOT EXISTS (SELECT 1 "
                "FROM node_settings WHERE key = 'inbox_public_key');"
                for key in INBOX_SETTINGS
                if inbox and key in inbox
            ),
        ]
    )
    return "\n".join(statements) + "\n"


def push(worker_dir: str, local: bool = False) -> int:
    """Replace the deployed node's publications with the local active set."""
    _owner_action("pushing publications")
    return push_job(_worker(worker_dir), local)


def _worker(worker_dir: str) -> Path:
    worker = Path(worker_dir)
    if worker == store_folder() and not (worker / "wrangler.jsonc").is_file():
        # A store set up inside Lore's home is rebuilt in its own folder first.
        deploy_module.tools()
    if not (worker / "wrangler.jsonc").is_file():
        raise ValueError(
            f"no node source at {worker}/ — run `lore node deploy` first, "
            "or pass --worker-dir (contributors: --worker-dir lore/node)"
        )
    return worker


def push_job(worker: Path, local: bool, *, opening: bool = False) -> int:
    """One push, recorded as its own run. The deploy sequence carries one too:
    the deploy is already the owner's action, so its push skips the gate."""
    with Store() as store:
        job_id = store.start_job(
            JobKind.PUSH.value, owner_pid=os.getpid(), timeout_minutes=60
        )
    try:
        return _push(worker, local, job_id, opening)
    except BaseException:
        with Store() as store:
            store.finish_job(job_id, "failed", summary="failed")
        raise


@dataclass(frozen=True)
class PushState:
    """What one push reads from the store and the inbox, as plain data (XC-105)."""

    # Every active publication; the planner drops the ones still waiting on a price.
    publications: list[Publication]
    unpriced: set[int]
    answer: AnswerSettings
    listed_name: str
    stripe_account: str
    free_copies: int
    support_email: str
    # As stored: a number, or anything else an older store left there.
    price_usd: object
    collections: list[Collection]
    # The owner's choice to sell (deploy.SELLING_SETTING): true, false, or unset.
    choice: bool | None
    inbox: dict[str, str]


@dataclass(frozen=True)
class PushPlan:
    """Everything a push decides before it touches the world: what SQL goes to
    the edge, whether the store sells, and how the run is reported."""

    script: str
    selling: bool | None
    # Pieces the script carries; the job record's count and the success line's.
    count: int
    local: bool

    def command(self, script_path: str) -> tuple[str, ...]:
        """The wrangler call that writes `script_path` to the edge database."""
        target = "--local" if self.local else "--remote"
        return (
            "npx",
            "wrangler",
            "d1",
            "execute",
            "lore-publications",
            target,
            "--file",
            script_path,
            "-y",
        )

    @property
    def remote(self) -> bool:
        """Whether this push settles the deployed node: only then are pending
        revocations and approvals reflected, the live probe stale, and the card
        store bound."""
        return not self.local

    @property
    def said(self) -> str:
        where = "local dev database" if self.local else "deployed node"
        plural = "s" if self.count != 1 else ""
        return f"Pushed {self.count} active publication{plural} to the {where}"


def _push_state(store: Store, inbox: dict[str, str]) -> PushState:
    """Read what a push needs from the store, deciding nothing."""
    price_usd = store.setting("price_usd", 0)
    return PushState(
        publications=store.list_publications(active_only=True),
        unpriced=store.unpriced_pieces(),
        answer=store.answer_settings(),
        listed_name=str(store.setting(marketplace_module.NAME_SETTING, "")),
        stripe_account=str(store.setting(STRIPE_ACCOUNT_SETTING, "")),
        free_copies=int(str(store.setting(FREE_COPIES_SETTING, FREE_COPIES))),
        support_email=str(store.setting(SUPPORT_EMAIL_SETTING, "")),
        price_usd=price_usd,
        collections=store.collections(),
        choice=deploy_module.choice(store),
        inbox=inbox,
    )


def plan_push(state: PushState, *, local: bool, opening: bool = False) -> PushPlan:
    """Decide one push from plain data: no store, no network, no process."""
    active = [p for p in state.publications if p.id not in state.unpriced]
    collections = state.collections
    # A local push fills the dev database a contributor runs `wrangler dev` on,
    # never a store buyers reach, so it always sells there; a full deploy's
    # push is the one that opens the store for sale.
    selling = True if local or opening else state.choice
    if selling is False:
        # No piece text leaves this Mac while the store sells nothing (XC-069):
        # the push carries settings and the agents' inbox keys only.
        active = []
        collections = []
    price = state.price_usd
    script = _push_sql(
        active,
        state.answer,
        state.listed_name,
        state.stripe_account,
        state.free_copies,
        state.support_email,
        float(price) if isinstance(price, (int, float)) else 0,
        collections,
        state.inbox,
        selling,
    )
    return PushPlan(script=script, selling=selling, count=len(active), local=local)


def _push(worker: Path, local: bool, job_id: int, opening: bool = False) -> int:
    """Write the active publication set to the node's edge database: read the
    state, let `plan_push` decide, then carry the plan out."""
    import tempfile

    inbox = Inbox().settings()
    with Store() as store:
        state = _push_state(store, inbox)
    plan = plan_push(state, local=local, opening=opening)
    with tempfile.NamedTemporaryFile("w", suffix=".sql", delete=False) as handle:
        handle.write(plan.script)
        script_path = handle.name
    try:
        # A remote write is transactional, so a failed one leaves the edge as it
        # was and can be retried. Cloudflare has answered 401 to the first write
        # after wrangler refreshed its sign-in and accepted the same write moments
        # later, so one retry covers that without the owner seeing it. Routed
        # through deploy_module._run so this D1 write is bounded the same way
        # every other deploy-chain subprocess is: a wedged wrangler process must
        # not hang this call, and therefore the owner's turn, forever (MON-023).
        result = deploy_module._run(plan.command(script_path), worker, retry=True)
    except OSError as error:
        os.unlink(script_path)
        with Store() as store:
            store.finish_job(job_id, "failed", summary="edge_write_failed")
        raise ValueError(
            f"wrangler could not write the edge database:\n{error}"
        ) from error
    os.unlink(script_path)
    if result.returncode != 0:
        # The cause names commands and a database, which owner history must not
        # carry — it goes to the terminal, while the row keeps only the code.
        with Store() as store:
            store.finish_job(job_id, "failed", summary="edge_write_failed")
        # MON-012: a fixed guess ("check login and that the database exists")
        # has previously misattributed an unrelated Node crash (a corrupted
        # NODE_OPTIONS) to a wrangler/D1 problem, burying the real cause. The
        # subprocess's own detail goes first so the actual failure is never
        # hidden behind the guess.
        raise ValueError(
            f"wrangler could not write the edge database:\n{deploy_module._detail(result)}\n"
            "If that's a login or database problem, check `npx wrangler login` "
            "and that `lore-publications` exists (npx wrangler d1 create lore-publications)"
        )
    if plan.remote:
        # A remote push is a full replace, so whatever revocation or approval
        # was pending is now guaranteed reflected at the edge (MON-004, MON-013).
        with Store() as store:
            store.set_setting("revocation_pending", False)
            store.set_setting("publish_pending", False)
        from .snapshot import forget_live  # local import, as desktop-state does

        forget_live()
        _bind_card_store()
    with Store() as store:
        store.finish_job(job_id, "succeeded", summary="pushed", count=plan.count)
    success(plan.said)
    if not plan.count:
        muted("The node now serves nothing. That is a valid state, not an error.")
    return 0


def publication_reapprove(publication_ids: list[int]) -> int:
    """Keep one or more publications as-is after their source memory changed.

    Accepts more than one id so every publication flagged by the same memory
    change can be re-approved in a single decision, per XC-019.
    """
    _owner_action("re-approving a publication")
    with Store() as store:
        for publication_id in publication_ids:
            store.clear_publication_flag(publication_id)
    ids = ", ".join(str(i) for i in publication_ids)
    noun = "publication" if len(publication_ids) == 1 else "publications"
    success(f"Re-approved {noun} {ids} as published")
    return 0


def blueprint_apply(file: str) -> int:
    """Validate and persist a blueprint file written by the onboarding skill."""
    blueprint_module.apply(Path(file))
    success("Lore blueprint captured")
    print(
        f"Run `lore blueprint show` to see your lore map, at {blueprint_module.lore_map_path()}"
    )
    return 0


def blueprint_show() -> int:
    """Print the current lore map, or the raw blueprint, or a first-run nudge."""
    map_path = blueprint_module.lore_map_path()
    if map_path.exists():
        print(map_path.read_text(encoding="utf-8"))
        return 0
    current = blueprint_module.load_blueprint()
    if current is not None:
        print(json.dumps(current, indent=2))
        return 0
    print("No blueprint yet. Run the lore-onboard skill inside Claude or Codex.")
    return 0


def report_feedback(
    title: str | None,
    email: str | None,
    description: str | None,
    description_file: str | None,
    as_json: bool,
) -> int:
    """Send one piece of feedback to the Lore maintainers as a GitHub issue.

    Interactive with no flags. Any of --title/--email/--description/
    --description-file selects non-interactive mode, which then requires
    --title and exactly one description source.
    """
    _owner_action("sending feedback")
    # Before prompting, not after: an owner who types a whole report should
    # never then be told there is nowhere to send it. Calling relay_url()
    # rather than available() keeps the real reason (unset vs. malformed
    # override) in the message they see.
    feedback_module.relay_url()
    non_interactive = any(
        value is not None for value in (title, email, description, description_file)
    )
    if non_interactive:
        if not title:
            raise ValueError("non-interactive feedback needs --title")
        if (description is None) == (description_file is None):
            raise ValueError(
                "non-interactive feedback needs exactly one of "
                "--description or --description-file"
            )
        text = (
            description
            if description is not None
            else _read_description_source(description_file)  # type: ignore[arg-type]
        )
    else:
        heading("Report feedback")
        muted("This becomes a public GitHub issue; anything you type is visible there.")
        title = ask("Title")
        email = ask("Email (optional)") or None
        text = ask_lines("Description (end with Ctrl-D)")

    # `_attended()` is exactly the Desktop app's signature (state.cjs pipes
    # the description over stdin with its LORE_ATTENDED_KEY set), so
    # the report's metadata says which surface it actually came from.
    source: feedback_module.Source = "desktop" if _attended() else "cli"
    receipt = feedback_module.report_feedback(
        title=title, email=email, description=text, source=source
    )
    if as_json:
        print(json.dumps({"url": receipt.issue_url, "number": receipt.issue_number}))
    else:
        success(f"Filed as {receipt.issue_url}")
    return 0


def marketplace(args: argparse.Namespace) -> int:
    """List, delist, or check this store on the public marketplace."""
    command = args.marketplace_command or "status"
    market = marketplace_module.Marketplace(
        lambda: push_job(_worker(str(store_folder())), False)
    )
    if command == "status":
        listing = market.status()
    else:
        _owner_action("changing your marketplace listing")
        listing = market.delist() if command == "delist" else market.list(args.name)
        if command == "list":
            usage.record("store.listed")
    if args.json:
        print(listing.model_dump_json(exclude_none=True))
    elif listing.state == "listed":
        success("Listed on the marketplace.")
    elif listing.action == "list":
        success(f"Almost listed. Send the request: {listing.url}")
    elif listing.action == "delist":
        success("Leaving the marketplace at the next daily refresh.")
    else:
        print("Not listed.")
    return 0


def cards(command: str | None, account: str | None, as_json: bool = False) -> int:
    """Connect, disconnect, or show the Stripe account card payments go to."""
    with Store() as store:
        current = str(store.setting(STRIPE_ACCOUNT_SETTING, ""))
        pending = str(store.setting(STRIPE_PENDING_SETTING, ""))
        token = str(store.setting(STRIPE_TOKEN_SETTING, ""))
        if command is None:
            if not as_json:
                print(
                    f"Taking cards into {current}"
                    if current
                    else f"Waiting on Stripe for {pending}"
                    if pending
                    else "Not taking cards."
                )
                return 0
            ready: bool | None = True if current else None
            checking = False
            if pending and token:
                try:
                    ready, checking = cards_module.status(pending, token)
                except OSError:
                    ready = None
            print(
                json.dumps(
                    {
                        "account": current,
                        "pending": pending,
                        "ready": ready,
                        "checking": checking,
                        "minimum_usd": CARD_MINIMUM_USD,
                    }
                )
            )
            return 0
        _owner_action("changing card payments")
        if command == "connect":
            if not (pending and token):
                pending, token = cards_module.open_account()
                store.set_setting(STRIPE_PENDING_SETTING, pending)
                store.set_setting(STRIPE_TOKEN_SETTING, token)
            url = cards_module.onboarding_url(pending, token)
            if as_json:
                print(json.dumps({"account": pending, "url": url}))
            else:
                success(f"Finish with Stripe in your browser: {url}")
            return 0
        if command == "off":
            store.set_setting(STRIPE_ACCOUNT_SETTING, "")
            # Kept as pending, so turning cards back on needs no new account.
            if current and token:
                store.set_setting(STRIPE_PENDING_SETTING, current)
            success("Card payments are off.")
        else:
            if not STRIPE_ACCOUNT_ID.fullmatch(account or ""):
                raise ValueError(
                    "a Stripe account id looks like acct_ followed by letters and numbers"
                )
            price_usd = store.setting("price_usd", None)
            if not isinstance(price_usd, (int, float)) or price_usd < CARD_MINIMUM_USD:
                raise ValueError(
                    f"Cards can't be charged less than ${CARD_MINIMUM_USD:.2f}. "
                    f"Set a price of at least that first: lore price {CARD_MINIMUM_USD:.2f}"
                )
            store.set_setting(STRIPE_ACCOUNT_SETTING, account)
            if account == pending:
                store.set_setting(STRIPE_PENDING_SETTING, "")
            success(f"Card payments go to {account}.")
    muted("Your store shows the change after its next push: lore push")
    return 0


def _bind_card_store() -> None:
    """Card checkout charges an account only for the store its seller tied it to."""
    with Store() as store:
        account = str(store.setting(STRIPE_ACCOUNT_SETTING, ""))
        token = str(store.setting(STRIPE_TOKEN_SETTING, ""))
        node_url = str(store.setting("node_url", "") or "")
    if not (account and token and node_url):
        return
    parts = urllib.parse.urlsplit(node_url)
    try:
        cards_module.bind(account, token, f"{parts.scheme}://{parts.netloc}")
    except OSError as error:
        warn(f"Buyers can't pay by card until the next push: {error}")


def _read_description_source(path: str) -> str:
    return sys.stdin.read() if path == "-" else Path(path).read_text(encoding="utf-8")
