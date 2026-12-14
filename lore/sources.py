from __future__ import annotations

import csv
import hashlib
import io
import json
import os
import re
import sys
import urllib.request
import zipfile
from abc import ABC, abstractmethod
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import date, datetime, timezone
from email.utils import parsedate_to_datetime
from enum import Enum
from functools import cached_property
from html.parser import HTMLParser
from http.client import HTTPException
from pathlib import Path, PurePosixPath
from typing import (
    TYPE_CHECKING,
    AsyncIterator,
    Awaitable,
    Callable,
    ClassVar,
    Iterator,
    Literal,
    TypeVar,
    get_args,
)
from urllib.error import HTTPError
from urllib.parse import parse_qs, quote, urlencode, urljoin, urlsplit, urlunsplit
from xml.etree.ElementTree import Element, ParseError

import anyio
import httpx2
from defusedxml.ElementTree import fromstring
from pydantic import (
    AliasChoices,
    AliasPath,
    AnyUrl,
    BaseModel,
    Field,
    TypeAdapter,
    ValidationError,
    field_validator,
)
from pydantic.dataclasses import dataclass

from . import __version__, usage
from .inbox import PAGE, AgentApp, Forget, Inbox, InboxError, Opened
from .paths import claude_home, codex_home, home, obsidian_home
from .signin import Keychain, Loopback
from .store import Contributor, Memory, Store

# STO-006: the MCP SDK is about two thirds of `import lore.cli` (220 of 325 ms), and only
# the hosted readers use it, so it is imported where it is called. These names appear in
# annotations only; with `from __future__ import annotations` they never evaluate.
if TYPE_CHECKING:
    from mcp import Client
    from mcp.client.auth import AuthorizationCodeResult, OAuthClientProvider

Kind = Literal["folder", "export", "feed", "mcp", "agent"]


class State(Enum):
    # The only green: a locator that merely resolves has not been read.
    CONNECTED = "connected"
    NOTHING_FOUND = "nothing_found"
    NEEDS_PERMISSION = "needs_permission"
    UNREACHABLE = "unreachable"
    OFF = "off"


class SourceError(ValueError):
    pass


@dataclass(frozen=True)
class Item:
    title: str
    content: str
    source_path: str
    dated: str | None
    excluded: bool = False
    key: str | None = None
    # The place took it back, so the memory made from it goes too.
    forgotten: bool = False


@dataclass(frozen=True)
class Source:
    name: str
    label: str
    locator: str
    pattern: str = "**/*.md"
    origin: Literal["native", "automation"] = "native"
    kind: Kind = "folder"
    owned: bool = False
    since: str | None = None
    connector: str | None = None
    # Which personal agent writes to it, vouched for by its inbox key.
    app: AgentApp | None = None

    def contributor(self) -> Contributor:
        """Who this source is, as a memory it brought in names it: an agent by its name and
        app, any other app by the app's name."""
        if self.kind == "agent":
            return Contributor(
                kind="agent", id=self.name, label=self.label, mark=self.app or "other"
            )
        if self.connector:
            connector = Connector.named(self.connector)
            return Contributor(
                kind="app", id=self.name, label=connector.name, mark=connector.id
            )
        # Claude Code and Codex have marks of their own; an owner's plain folder has none.
        mark = self.name if self.name in BUILT_IN_MARKS else ""
        return Contributor(kind="app", id=self.name, label=self.label, mark=mark)

    def reader(self) -> Reader:
        if self.connector:
            return Connector.named(self.connector).reader(self)
        # Every subclass is concrete; mypy cannot see that through __subclasses__.
        reader: type[Reader] = next(  # type: ignore[type-abstract]
            r for r in Reader.__subclasses__() if r.kind == self.kind
        )
        return reader(self)

    @classmethod
    def owner(
        cls,
        locator: str,
        label: str | None = None,
        since: str | None = None,
        kind: str = "folder",
        connector: str | None = None,
        app: str | None = None,
    ) -> Source:
        named = Connector.named(connector) if connector is not None else None
        if named is not None and named.reader.kind != kind:
            raise SourceError(f"{connector} reads a {named.reader.kind}, not a {kind}")
        try:
            source = cls(
                "",
                label or "",
                locator,
                kind=TypeAdapter(Kind).validate_python(kind),
                owned=True,
                since=_day(since),
                connector=connector,
                app=TypeAdapter(AgentApp | None).validate_python(app),
            )
        except ValidationError as error:
            raise SourceError(str(error)) from None
        locator, default = source.reader().locate(locator)
        return replace(source, label=label or default, locator=locator)


BUILT_IN_MARKS = ("claude", "codex")
# Lore's own writing, with nobody else on record.
LORE: dict[str, object] = {
    "kind": "lore",
    "id": "lore",
    "label": "Lore",
    "mark": "lore",
}


def marks() -> set[str]:
    """Every mark a contributor may name: an app's, an agent's, a built-in agent
    history's, the routine's clock, the owner's pen or file, and Lore's own."""
    return (
        {app.id for app in Connector.catalog()}
        | set(get_args(AgentApp))
        | set(BUILT_IN_MARKS)
        | {"clock", "pen", "file", "lore", ""}
    )


class Reader(ABC):
    kind: ClassVar[Kind]
    # A place that keeps changing is read again on schedule; a file is read once.
    refresh: ClassVar[bool] = True
    # An owner's folder is arbitrary notes, not agent-written memory files: a
    # line shorter than a sentence is a heading or a stub, never a lesson.
    sentence = 40

    def __init__(self, source: Source) -> None:
        self.source = source
        self.label = source.label
        self.errors = 0
        self.failure: State | None = None
        # Keys already kept from this source; a reader that pays a request per item skips them.
        self.known: set[str] = set()

    @classmethod
    @abstractmethod
    def locate(cls, locator: str) -> tuple[str, str]:
        """Normalise what the owner typed into the source's identity and a default label."""

    def sign_in(self, show: Callable[[str], None]) -> bool:
        """Ask the owner to let Lore in, showing them where, and say whether anything was
        asked; most places need nothing."""
        return False

    def sign_out(self) -> None:
        """Forget whatever let Lore in; most places kept nothing."""
        return None

    @abstractmethod
    def probe(self) -> State:
        """Read the source and distinguish empty, inaccessible, and connected."""

    @abstractmethod
    def items(self) -> Iterator[Item]:
        """Yield source items, counting unreadable records in errors."""

    def settle(self) -> None:
        """Tell the place what it handed over is safely kept; most places need nothing."""
        return None

    @property
    def trouble(self) -> str:
        """What the owner is told when the place can't be read."""
        return f"can't reach {self.label or self.source.locator}"

    def name(self) -> str:
        """Every spelling of one place is one source, so the name digests the locator."""
        digest = hashlib.sha256(self.source.locator.encode()).hexdigest()[:8]
        return f"{self.source.connector or self.kind}-{digest}"

    def keeps(self, item: Item) -> bool:
        source = self.source
        if item.excluded:
            return False
        if not source.owned:
            return bool(item.content)
        return len(item.content) >= self.sentence and (
            source.since is None or item.dated is None or item.dated >= source.since
        )


class FolderReader(Reader):
    kind = "folder"
    # Vault plumbing and blank templates, which read as memories but are not.
    skipped = {".obsidian", ".trash", "templates"}
    frontmatter = re.compile(r"\A---\n(.*?)\n---", re.DOTALL)

    @classmethod
    def locate(cls, locator: str) -> tuple[str, str]:
        # Two spellings of one folder are one source, so the identity is the
        # resolved path rather than what the owner typed.
        root = Path(locator).expanduser().resolve()
        return str(root), root.name

    @cached_property
    def files(self) -> list[Path]:
        return sorted(
            path
            for path in Path(self.source.locator).glob(self.source.pattern)
            if path.is_file() and not path.is_symlink() and self._included(path)
        )

    def probe(self) -> State:
        root = Path(self.source.locator)
        if not root.is_dir():
            return State.UNREACHABLE
        try:
            # `glob` swallows a denied directory and returns nothing, so the
            # only way to tell "no permission" from "nothing there" is to ask.
            next(root.iterdir(), None)
        except PermissionError:
            return State.NEEDS_PERMISSION
        except OSError:
            return State.UNREACHABLE
        return State.CONNECTED if self.files else State.NOTHING_FOUND

    def items(self) -> Iterator[Item]:
        for path in self.files:
            try:
                content = path.read_text(encoding="utf-8").strip()
                item = Item(
                    _title(path, content),
                    content,
                    str(path),
                    self._dated(path, content),
                )
            except PermissionError:
                self.errors += 1
                self.failure = State.NEEDS_PERMISSION
                continue
            except (OSError, UnicodeError):
                self.errors += 1
                if self.failure is None:
                    self.failure = State.UNREACHABLE
                continue
            yield item

    def _included(self, path: Path) -> bool:
        if not self.source.owned:
            # Indexes only point at the memories beside them.
            index = {"automation": "INDEX.md", "claude": "MEMORY.md"}.get(
                self.source.name
            )
            return path.name != index
        parts = path.relative_to(Path(self.source.locator)).parts[:-1]
        return not any(part.lower() in self.skipped for part in parts)

    def _dated(self, path: Path, content: str) -> str | None:
        front = self.frontmatter.match(content)
        if front:
            for field in ("date", "created"):
                match = re.search(
                    rf"^{field}:\s*['\"]?(\d{{4}}-\d{{2}}-\d{{2}})",
                    front.group(1),
                    re.MULTILINE,
                )
                if match:
                    return match.group(1)
        return date.fromtimestamp(path.stat().st_mtime).isoformat()


class Choice(BaseModel):
    label: str
    locator: str
    open: bool = False


class App(BaseModel):
    """An app as the catalog offers it: enough for any surface to draw the row and the sheet."""

    id: str
    name: str
    what: str
    unit: str
    item: str
    kind: Kind
    refresh: bool
    placeholder: str = ""
    guide: str = ""


class Connector:
    """An app the owner recognises, over the reader that does the work. Defining
    a subclass is the whole registration: it appears in the catalog, the CLI,
    and the desktop with no further wiring."""

    id: ClassVar[str]
    name: ClassVar[str]
    what: ClassVar[str]
    unit: ClassVar[str]
    item: ClassVar[str]
    reader: ClassVar[type[Reader]]
    placeholder: ClassVar[str] = ""
    guide: ClassVar[str] = ""

    @classmethod
    def named(cls, app: str) -> Connector:
        for connector in cls._apps():
            if connector.id == app:
                return connector()
        raise SourceError(f"unknown app: {app}")

    @classmethod
    def catalog(cls) -> list[App]:
        return [connector().app() for connector in cls._apps()]

    @classmethod
    def _apps(cls) -> Iterator[type[Connector]]:
        # A subclass without an id is a family of apps, like Hosted, not an app.
        for connector in cls.__subclasses__():
            if "id" in vars(connector):
                yield connector
            yield from connector._apps()

    def app(self) -> App:
        return App(
            id=self.id,
            name=self.name,
            what=self.what,
            unit=self.unit,
            item=self.item,
            kind=self.reader.kind,
            refresh=self.reader.refresh,
            placeholder=self.placeholder,
            guide=self.guide,
        )

    def choices(self) -> list[Choice]:
        """What the owner picks among, found without asking them."""
        return []

    def address(self, typed: str) -> str:
        """Where to read, from what the owner typed; an app with one home needs nothing."""
        return typed


class Vault(BaseModel):
    path: str
    open: bool = False


class Obsidian(Connector):
    """A vault is a plain folder; Obsidian keeps every vault's path in one file."""

    id = "obsidian"
    name = "Obsidian"
    what = "Your vaults and notes"
    unit = "vault"
    item = "note"
    reader = FolderReader

    class Vaults(BaseModel):
        vaults: dict[str, Vault] = {}

    def choices(self) -> list[Choice]:
        try:
            known = self.Vaults.model_validate_json(
                (obsidian_home() / "obsidian.json").read_bytes()
            )
        except (OSError, ValidationError):
            return []
        vaults = sorted(known.vaults.values(), key=lambda v: (not v.open, v.path))
        return [
            Choice(label=Path(v.path).name, locator=self._located(v.path), open=v.open)
            for v in vaults
        ]

    def _located(self, path: str) -> str:
        """Under the path a connected vault's source keeps, so one already read is known by
        it; a path that can't be resolved (a link that loops) is offered as Obsidian names it."""
        try:
            located = self.reader.locate(path)[0]
        except (OSError, RuntimeError):
            # Python 3.12 and older raise on a link that loops.
            return path
        # Python 3.13 and newer resolve as far as they can and stop on the link
        # itself, so a located path that is still a link is one that loops.
        return path if Path(located).is_symlink() else located


class Role(Enum):
    OWNER = "owner"
    ASSISTANT = "assistant"
    OTHER = "other"


class Turn(BaseModel):
    role: Role = Field(
        default=Role.OTHER,
        validation_alias=AliasChoices("sender", AliasPath("author", "role")),
    )
    text: str = Field(
        default="", validation_alias=AliasChoices("text", AliasPath("content", "parts"))
    )
    at: str | float | None = Field(
        default=None, validation_alias=AliasChoices("created_at", "create_time")
    )

    @field_validator("role", mode="before")
    @classmethod
    def parse_role(cls, value: object) -> Role:
        if value in ("human", "user"):
            return Role.OWNER
        return Role.ASSISTANT if value == "assistant" else Role.OTHER

    @field_validator("text", mode="before")
    @classmethod
    def parse_text(cls, value: object) -> str:
        if isinstance(value, list):
            return "\n".join(part for part in value if isinstance(part, str)).strip()
        return value.strip() if isinstance(value, str) else ""


class Node(BaseModel):
    parent: str | None = None
    message: Turn | None = None


class Conversation(BaseModel):
    id: str = Field(default="", validation_alias=AliasChoices("uuid", "id"))
    title: str = Field(default="", validation_alias=AliasChoices("title", "name"))
    at: str | float | None = Field(
        default=None, validation_alias=AliasChoices("create_time", "created_at")
    )
    mapping: dict[str, Node] | None = None
    current_node: str | None = None
    chat_messages: list[Turn] = Field(default_factory=list)

    def turns(self) -> list[Turn]:
        if self.mapping is None:
            return self.chat_messages
        # Only the selected branch was read; regenerated siblings are excluded.
        turns: list[Turn] = []
        visited: set[str] = set()
        node = self.current_node
        while node in self.mapping and node not in visited:
            visited.add(node)
            current = self.mapping[node]
            if (
                current.message
                and current.message.role is not Role.OTHER
                and current.message.text
            ):
                turns.append(current.message)
            node = current.parent
        return list(reversed(turns))

    def item(self, locator: str, index: int, sentence: int) -> Item:
        turns = self.turns()
        blocks: list[str] = []
        for position, turn in enumerate(turns):
            if turn.role is not Role.OWNER or len(turn.text) < sentence:
                continue
            blocks.append(turn.text)
            answer = turns[position + 1] if position + 1 < len(turns) else None
            if answer and answer.role is Role.ASSISTANT:
                blocks.append(f"Reply: {answer.text[:600]}")
        spoken = next((turn.text for turn in turns if turn.role is Role.OWNER), "")
        when = next((turn.at for turn in turns if turn.at), self.at)
        try:
            dated = (
                datetime.fromtimestamp(when, timezone.utc).date().isoformat()
                if isinstance(when, (int, float))
                else date.fromisoformat(when[:10]).isoformat()
                if when
                else None
            )
        except (ValueError, OSError, OverflowError):
            dated = None
        return Item(
            self.title.strip() or spoken.split("\n")[0][:60],
            "\n\n".join(blocks),
            f"{locator}#{self.id or index}",
            dated,
        )


class ExportReader(Reader):
    kind = "export"
    refresh = False
    products = {"chatgpt": "ChatGPT", "claude": "Claude"}
    # One product's exports only, when an app rather than a file was connected.
    product: ClassVar[str] = ""

    @classmethod
    def locate(cls, locator: str) -> tuple[str, str]:
        # Which product it came from is only known once read, so no label yet.
        path = Path(locator).expanduser().resolve()
        return str(path), ""

    @cached_property
    def conversations(self) -> list[Conversation] | None:
        path = Path(self.source.locator)
        try:
            if zipfile.is_zipfile(path):
                with zipfile.ZipFile(path) as archive:
                    name = next(
                        (
                            name
                            for name in archive.namelist()
                            if Path(name).name == "conversations.json"
                        ),
                        "",
                    )
                    with archive.open(name) as member:
                        loaded = json.load(member)
            else:
                loaded = json.loads(path.read_bytes())
            if not isinstance(loaded, list):
                return None
            return [
                Conversation.model_validate(entry)
                for entry in loaded
                if isinstance(entry, dict)
            ]
        except (OSError, ValueError, KeyError, zipfile.BadZipFile):
            return None

    @cached_property
    def provider(self) -> str | None:
        if not self.conversations:
            return None
        return "chatgpt" if self.conversations[0].mapping is not None else "claude"

    def probe(self) -> State:
        self.label = self.products.get(self.provider or "", "Export")
        if self.conversations is None:
            return State.UNREACHABLE
        if self.product and self.provider and self.provider != self.product:
            raise SourceError(
                f"That's a {self.label} export, not {self.products[self.product]}."
            )
        return State.CONNECTED if self.conversations else State.NOTHING_FOUND

    @property
    def trouble(self) -> str:
        product = self.products.get(self.product, "ChatGPT or Claude")
        return f"That file isn't a {product} export."

    def name(self) -> str:
        # A newer download of the same history is the same source, whatever it
        # was saved as, so the name is the product rather than the file.
        if self.source.connector:
            return f"{self.source.connector}-export"
        return f"{self.kind}-{self.provider or 'empty'}"

    def items(self) -> Iterator[Item]:
        for index, conversation in enumerate(self.conversations or []):
            item = conversation.item(self.source.locator, index, self.sentence)
            yield replace(item, key=conversation.id or None)


class ChatGPTExport(ExportReader):
    product = "chatgpt"


class ClaudeExport(ExportReader):
    product = "claude"


class ChatGPT(Connector):
    id = "chatgpt"
    name = "ChatGPT"
    what = "Your conversations, from an export file"
    unit = "export"
    item = "conversation"
    reader = ChatGPTExport
    guide = (
        "In ChatGPT, open Settings → Data controls → Export data. "
        "A download link arrives by email, sometimes days later. "
        "It's a .zip file; choose it as it is."
    )


class Claude(Connector):
    id = "claude"
    name = "Claude"
    what = "Your conversations, from an export file"
    unit = "export"
    item = "conversation"
    reader = ClaudeExport
    guide = (
        "In Claude, open Settings → Privacy → Export data. "
        "A download link arrives by email. "
        "It's a .zip file; choose it as it is."
    )


class MapsPlace(BaseModel):
    """One GeoJSON feature from Maps (your places), in either spelling Google has used."""

    name: str = Field(
        default="",
        validation_alias=AliasChoices(
            AliasPath("properties", "location", "name"),
            AliasPath("properties", "Location", "Business Name"),
            AliasPath("properties", "Title"),
        ),
    )
    address: str = Field(
        default="",
        validation_alias=AliasChoices(
            AliasPath("properties", "location", "address"),
            AliasPath("properties", "Location", "Address"),
        ),
    )
    url: str = Field(
        default="",
        validation_alias=AliasChoices(
            AliasPath("properties", "google_maps_url"),
            AliasPath("properties", "Google Maps URL"),
        ),
    )
    at: str = Field(
        default="",
        validation_alias=AliasChoices(
            AliasPath("properties", "date"), AliasPath("properties", "Published")
        ),
    )
    rating: int = Field(
        default=0,
        validation_alias=AliasChoices(
            AliasPath("properties", "five_star_rating_published"),
            AliasPath("properties", "Star Rating"),
        ),
    )
    review: str = Field(
        default="",
        validation_alias=AliasChoices(
            AliasPath("properties", "review_text_published"),
            AliasPath("properties", "Review Comment"),
        ),
    )

    @property
    def place(self) -> str:
        return ", ".join(filter(None, [self.name, self.address])) or self.url


class MapsPlaces(BaseModel):
    features: list[MapsPlace]


class TakeoutExport(ExportReader):
    """Google Maps from a Takeout archive or its unzipped folder: each saved list,
    the starred places, and each review. Every other product in it is ignored."""

    product = "google-maps"
    # A saved list can be one place's name; each entry is something the owner chose.
    sentence = 1
    reviews = "Reviews.json"
    starred = "Saved Places.json"

    @cached_property
    def files(self) -> dict[PurePosixPath, bytes] | None:
        path = Path(self.source.locator)
        try:
            if zipfile.is_zipfile(path):
                with zipfile.ZipFile(path) as archive:
                    return {
                        member: archive.read(name)
                        for name in archive.namelist()
                        if self._maps(member := PurePosixPath(name))
                    }
            return {
                PurePosixPath(found.relative_to(path)): found.read_bytes()
                for found in sorted(path.rglob("*"))
                if found.is_file()
                and self._maps(PurePosixPath(found.relative_to(path)))
            }
        except (OSError, zipfile.BadZipFile):
            return None

    def _maps(self, path: PurePosixPath) -> bool:
        return path.name in (self.reviews, self.starred) or (
            path.suffix == ".csv" and path.parent.name == "Saved"
        )

    def probe(self) -> State:
        self.label = "Google Maps"
        return State.CONNECTED if self.files else State.UNREACHABLE

    @property
    def trouble(self) -> str:
        return "That file isn't a Google Takeout export with Google Maps in it."

    def items(self) -> Iterator[Item]:
        for path, body in (self.files or {}).items():
            try:
                if path.suffix == ".csv":
                    yield self._list(path, body.decode("utf-8-sig"))
                elif path.name == self.starred:
                    yield self._starred(MapsPlaces.model_validate_json(body))
                else:
                    yield from map(
                        self._review, MapsPlaces.model_validate_json(body).features
                    )
            except (ValueError, UnicodeError):
                self.errors += 1

    def _list(self, path: PurePosixPath, text: str) -> Item:
        places = [
            " — ".join(
                filter(None, (row.get(f) or "" for f in ("Title", "Note", "Comment")))
            )
            for row in csv.DictReader(io.StringIO(text))
            if row.get("Title")
        ]
        return Item(
            path.stem,
            "\n".join(f"- {place}" for place in places),
            f"{self.source.locator}#{path.stem}",
            None,
            key=f"list:{path.stem}",
        )

    def _starred(self, starred: MapsPlaces) -> Item:
        return Item(
            "Starred places",
            "\n".join(f"- {place.place}" for place in starred.features),
            f"{self.source.locator}#starred",
            None,
            key="starred",
        )

    def _review(self, review: MapsPlace) -> Item:
        dated = _date(review.at)
        said = f"Reviewed {review.place}" + (f" on {dated}" if dated else "") + "."
        if review.rating:
            said += f" Rated it {review.rating} out of 5."
        return Item(
            review.name or review.place,
            "\n\n".join(filter(None, [said, review.review.strip()])),
            review.url or f"{self.source.locator}#{review.place}",
            dated,
            excluded=not (review.rating or review.review.strip()),
            key=f"review:{review.url or review.place}",
        )


class GoogleMaps(Connector):
    id = "google-maps"
    name = "Google Maps"
    what = "Your saved lists, starred places and reviews, from an export file"
    unit = "export"
    item = "entry"
    reader = TakeoutExport
    guide = (
        "At takeout.google.com, choose Deselect all, then tick only "
        '"Saved" and "Maps (your places)". '
        "A download link arrives by email. "
        "It's a .zip file; choose it as it is."
    )


class FeedPost(BaseModel):
    """The text, URL, and date shared by JSON Feed and Mastodon posts."""

    id: str = ""
    title: str = ""
    html: str = Field(
        default="", validation_alias=AliasChoices("content_html", "content")
    )
    text: str = Field(default="", validation_alias="content_text")
    url: str = Field(default="", validation_alias=AliasChoices("url", "uri"))
    at: str = Field(
        default="", validation_alias=AliasChoices("date_published", "created_at")
    )
    reblog: dict[str, object] | None = None
    in_reply_to_id: str | None = None

    @field_validator("id", "title", "html", "text", "url", "at", mode="before")
    @classmethod
    def null_is_empty(cls, value: object) -> object:
        # CAP-041: a field sent as null is a field not sent.
        return "" if value is None else value

    @field_validator("id", mode="before")
    @classmethod
    def id_as_text(cls, value: object) -> object:
        # JSON Feed 1.1: a reader coerces an id that is a number to a string.
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            return str(value)
        return value


class JsonFeed(BaseModel):
    """Only the shape of a JSON Feed: its items are read one at a time."""

    title: object = None
    items: list[object]


class BlueskyPost(BaseModel):
    uri: str = Field(validation_alias=AliasPath("post", "uri"))
    text: str = Field(default="", validation_alias=AliasPath("post", "record", "text"))
    at: str = Field(
        default="", validation_alias=AliasPath("post", "record", "createdAt")
    )
    handle: str = Field(
        default="", validation_alias=AliasPath("post", "author", "handle")
    )
    author: str = Field(
        default="", validation_alias=AliasPath("post", "author", "displayName")
    )
    reply: dict[str, object] | None = Field(
        default=None, validation_alias=AliasPath("post", "record", "reply")
    )
    reason: dict[str, object] | None = None


class BlueskyPage(BaseModel):
    feed: list[BlueskyPost]
    cursor: str | None = None


class MastodonAccount(BaseModel):
    id: str
    display_name: str = ""


class FeedReader(Reader):
    kind = "feed"
    agent = f"Lore/{__version__} (+https://yourlore.dev)"
    timeout = 20
    # A feed is a recent window, not an archive: five pages of Bluesky or
    # Mastodon is the whole of what this importer promises.
    pages = 5
    limit = 40
    guesses: tuple[str, ...] = ("/feed", "/rss/", "/atom.xml", "/feed.json")
    # The app that writes the feed, for a reader that reads only that app's.
    generator: ClassVar[str] = ""
    # What a paid post arrives as: the free opening, then the prompt Substack
    # cuts it off with. A fully paid post is under the sentence floor anyway.
    paywall = re.compile(
        r"\nread more$"
        r"|this (?:post|episode) is for (?:paid|pledging|founding)"
        r"|subscribe to (?:read|listen|watch|keep reading)"
        r"|paid subscribers only",
        re.IGNORECASE,
    )

    def __init__(self, source: Source) -> None:
        super().__init__(source)
        self.reached = False
        # The address answered, whether or not a feed was found there.
        self.answered = False
        # It answered 429: too many requests (CAP-023).
        self.busy = False
        self.landed = ""

    @classmethod
    def locate(cls, locator: str) -> tuple[str, str]:
        handle = cls._handle(locator)
        if handle:
            return f"@{handle}", f"@{handle}"
        typed = locator.strip()
        url = typed if "://" in typed else f"https://{typed}"
        parts = urlsplit(url)
        host = parts.hostname or ""
        if not re.fullmatch(r"[\w-]+(\.[\w-]+)+|localhost", host):
            raise SourceError("That doesn't look like a web address.")
        # CAP-020: one place, one spelling. The host is lower-case, the scheme's
        # own port and a trailing slash are dropped; a path or query still counts.
        scheme = parts.scheme.lower()
        default = {"https": 443, "http": 80}.get(scheme)
        netloc = host if parts.port in (None, default) else f"{host}:{parts.port}"
        path = parts.path.rstrip("/")
        return urlunsplit((scheme, netloc, path, parts.query, "")), netloc

    @cached_property
    def posts(self) -> list[Item]:
        # One read, however many fetches resolving it took: `probe` and `items`
        # are two questions about the same answer.
        try:
            found = self._read()
        except HTTPError as error:
            self.answered = True
            self.busy = error.code == 429
            return []
        except (OSError, ValueError, ParseError, LookupError, TypeError, HTTPException):
            return []
        self.reached = True
        return found

    def probe(self) -> State:
        if self.posts:
            return State.CONNECTED
        return State.NOTHING_FOUND if self.reached else State.UNREACHABLE

    def items(self) -> Iterator[Item]:
        for post in self.posts:
            yield post

    @property
    def trouble(self) -> str:
        if self.busy:
            return f"{self.source.label or self.source.locator} is busy. Try again in a few minutes."
        if not self.answered:
            return super().trouble
        connector = self.source.connector
        item = Connector.named(connector).item if connector else "post"
        return f"Couldn't find {re.sub('y$', 'ie', item)}s at that address."

    def fetch(self, url: str) -> bytes:
        request = urllib.request.Request(url, headers={"User-Agent": self.agent})
        with urllib.request.urlopen(request, timeout=self.timeout) as response:
            # Where a redirect landed, so a relative link on the page resolves
            # against the page and not the address typed (CAP-023).
            self.landed = str(response.geturl() or url)
            return bytes(response.read())

    @classmethod
    def _handle(cls, locator: str) -> str:
        typed = locator.strip()
        name = typed.lstrip("@")
        if "://" in typed or "/" in name:
            return ""
        return name if typed.startswith("@") or name.endswith(".bsky.social") else ""

    def _read(self) -> list[Item]:
        handle = self._handle(self.source.locator)
        if "@" in handle:
            return self._mastodon(handle)
        if handle:
            return self._bluesky(handle)
        return self._site(self.source.locator)

    def _site(self, url: str) -> list[Item]:
        self.landed = url
        body = self.fetch(url)
        self.answered = True
        posts = self._feed(body)
        if posts is not None:
            return posts
        page = self.landed
        for candidate in [
            urljoin(page, link)
            for link in _Html(body.decode("utf-8", "replace")).links
            if link
        ] + [urljoin(url, guess) for guess in self.guesses]:
            try:
                posts = self._feed(self.fetch(candidate))
            except (OSError, HTTPException):
                continue
            if posts is not None:
                return posts
        raise OSError(f"no feed at {url}")

    def _feed(self, body: bytes) -> list[Item] | None:
        try:
            root = fromstring(body)
        except ParseError:
            return self._json_feed(body)
        if root.tag.rpartition("}")[2] not in ("rss", "feed"):
            return None
        channel = next((e for e in root if e.tag.rpartition("}")[2] == "channel"), root)
        if self.generator and _field(channel, "generator") != self.generator:
            return None
        self.label = _field(channel, "title") or self.label
        posts = []
        for index, e in enumerate(channel):
            if e.tag.rpartition("}")[2] not in ("item", "entry"):
                continue
            try:
                posts.append(self._item(e, index))
            except ValueError:
                self.errors += 1
        return posts

    def _json_feed(self, body: bytes) -> list[Item] | None:
        try:
            payload = JsonFeed.model_validate_json(body)
        except ValueError:
            return None
        if isinstance(payload.title, str) and payload.title:
            self.label = payload.title
        posts = []
        for raw in payload.items:
            # CAP-041: one item that can't be read is counted, as an RSS or
            # Atom entry is, and the rest of the feed still imports.
            try:
                post = FeedPost.model_validate(raw)
            except ValidationError:
                self.errors += 1
                continue
            posts.append(
                self._post(
                    post.title,
                    _Html(post.html).text() or post.text,
                    post.url or post.id,
                    post.at,
                )
            )
        return posts

    def _item(self, entry: Element, index: int) -> Item:
        # `content:encoded` is the whole post where a feed carries both.
        body = next(
            (
                value
                for field in ("encoded", "content", "description", "summary")
                if (value := _field(entry, field))
            ),
            "",
        )
        # CAP-040: the key stays the entry's first link, as it always was, so a feed read
        # before this keeps its memories; the link the owner follows is the post itself.
        link = _field(entry, "link")
        identity = link or _field(entry, "id", "guid") or f"entry-{index}"
        post = self._post(
            _field(entry, "title"),
            _Html(body).text(),
            _alternate(entry) or f"{self.source.locator}#{identity}",
            # When it was written, whatever order the feed lists its dates in.
            _first(entry, "published", "pubDate", "date", "updated"),
        )
        # ponytail: anonymous entries use their position; prefer a publisher ID
        # if one appears, since reordering those entries changes their keys.
        return replace(post, key=identity)

    def _bluesky(self, handle: str) -> list[Item]:
        url = (
            "https://public.api.bsky.app/xrpc/app.bsky.feed.getAuthorFeed"
            f"?actor={quote(handle)}&filter=posts_no_replies&limit={self.limit}"
        )
        posts: list[Item] = []
        cursor = ""
        for _ in range(self.pages):
            page = BlueskyPage.model_validate_json(self.fetch(url + cursor))
            for post in page.feed:
                if not post.reason and post.author:
                    self.label = post.author
                posts.append(
                    self._post(
                        "",
                        post.text,
                        f"https://bsky.app/profile/{post.handle or handle}/post/{post.uri.rsplit('/', 1)[-1]}",
                        post.at,
                        drop=bool(post.reason or post.reply),
                    )
                )
            if not page.cursor:
                break
            cursor = f"&cursor={quote(page.cursor)}"
        return posts

    def _mastodon(self, address: str) -> list[Item]:
        user, _, instance = address.partition("@")
        account = MastodonAccount.model_validate_json(
            self.fetch(f"https://{instance}/api/v1/accounts/lookup?acct={quote(user)}")
        )
        self.label = account.display_name or self.label
        url = (
            f"https://{instance}/api/v1/accounts/{account.id}/statuses"
            f"?exclude_replies=true&exclude_reblogs=true&limit={self.limit}"
        )
        posts: list[Item] = []
        page = url
        for _ in range(self.pages):
            statuses = TypeAdapter(list[FeedPost]).validate_json(self.fetch(page))
            for post in statuses:
                posts.append(
                    self._post(
                        "",
                        _Html(post.html).text(),
                        post.url or post.id,
                        post.at,
                        drop=bool(post.reblog or post.in_reply_to_id),
                    )
                )
            if len(statuses) < self.limit:
                break
            page = f"{url}&max_id={quote(statuses[-1].id)}"
        return posts

    def _post(
        self, title: str, text: str, link: str, when: str, drop: bool = False
    ) -> Item:
        headline = text.strip().split("\n", 1)[0]
        if len(headline) > 80:
            headline = headline[:79].rstrip() + "…"
        return Item(
            title or headline,
            text,
            link,
            _date(when),
            excluded=drop or bool(self.paywall.search(text)),
            key=link,
        )


class SiteFeed(FeedReader):
    @classmethod
    def locate(cls, locator: str) -> tuple[str, str]:
        if cls._handle(locator):
            raise SourceError("Enter the site's address, as your browser shows it")
        return super().locate(locator)


class MediumFeed(FeedReader):
    generator = "Medium"

    @classmethod
    def locate(cls, locator: str) -> tuple[str, str]:
        typed = locator.strip()
        # you.medium.com and custom domains keep their feed at /feed; their
        # pages turn away anything that is not a browser.
        if "@" not in typed and "." in typed:
            return super().locate(typed.rstrip("/").removesuffix("/feed") + "/feed")
        user = typed.rpartition("@")[2].split("/")[0]
        return f"https://medium.com/feed/@{user}", f"@{user}"


class BlueskyFeed(FeedReader):
    @classmethod
    def locate(cls, locator: str) -> tuple[str, str]:
        typed = re.sub(r"^(https?://)?bsky\.app/profile/", "", locator.strip())
        # A handle is a domain name, so its case is not part of it (CAP-020).
        handle = typed.strip("/@").lower()
        if not handle or any(c in handle for c in "/:@ "):
            raise SourceError("Enter your Bluesky handle, like you.bsky.social")
        if "." not in handle:
            handle += ".bsky.social"
        return super().locate(f"@{handle}")


class TasteFeed(FeedReader):
    """A diary of things rated and reviewed: an entry with neither is empty."""

    # The feed lives at one fixed address, so there is nowhere else to guess.
    guesses = ()

    def _taste(
        self, entry: Element, title: str, done: str, rating: str, review: str
    ) -> Item:
        score = float(rating or 0)
        said = f"{done}." + (f" Rated it {score:g} out of 5." if score else "")
        link = _field(entry, "link")
        return Item(
            title,
            "\n\n".join(filter(None, [said, review])),
            link,
            _date(_field(entry, "pubDate")),
            excluded=not (score or review),
            key=_field(entry, "guid") or link,
        )


class LetterboxdFeed(TasteFeed):
    watched = re.compile(r"^Watched on \w+ \w+ \d+, \d{4}\.$", re.MULTILINE)
    # Letterboxd's own pages, which sit where a username would.
    reserved = frozenset(
        "about activity actor apps cinematography composer contact director editor "
        "festivals film films journal legal list lists members patron people pro "
        "producer reviews search settings showdown studio tag writer".split()
    )

    @classmethod
    def locate(cls, locator: str) -> tuple[str, str]:
        typed = re.sub(r"^(https?://)?(www\.)?letterboxd\.com/", "", locator.strip())
        user = typed.strip("@/").split("/")[0].lower()
        if not re.fullmatch(r"\w+", user):
            raise SourceError("Enter your Letterboxd username, like yourname")
        if user in cls.reserved:
            raise SourceError(
                "That's a Letterboxd page, not a profile. "
                "Paste your profile link, like letterboxd.com/yourname"
            )
        return f"https://letterboxd.com/{user}/rss/", user

    def _item(self, entry: Element, index: int) -> Item:
        film = _field(entry, "filmTitle")
        # A list the owner made has no film of its own, and reads as a post.
        if not film:
            return super()._item(entry, index)
        title = f"{film} ({_field(entry, 'filmYear')})"
        watched = _field(entry, "watchedDate")
        rewatch = _field(entry, "rewatch") == "Yes"
        item = self._taste(
            entry,
            title,
            f"{'Rewatched' if rewatch else 'Watched'} {title} on {watched}",
            _field(entry, "memberRating"),
            self.watched.sub("", _Html(_field(entry, "description")).text()).strip(),
        )
        return replace(item, dated=watched or item.dated)


class GoodreadsFeed(TasteFeed):
    profile = re.compile(
        r"(\d+)|(?:https?://)?(?:www\.|m\.)?goodreads\.com/"
        r"(?:user/show|review/list(?:_rss)?)/(\d+)(?:-[^/?#]*)?/?(?:\?(.*))?"
    )

    @classmethod
    def locate(cls, locator: str) -> tuple[str, str]:
        found = cls.profile.fullmatch(locator.strip())
        if not found:
            raise SourceError("Paste the link to your Goodreads profile")
        # A private profile's feed only opens with the key Goodreads put in its link.
        key = parse_qs(found.group(3) or "").get("key")
        query = urlencode({"shelf": "read"} | ({"key": key[0]} if key else {}))
        user = found.group(1) or found.group(2)
        return f"https://www.goodreads.com/review/list_rss/{user}?{query}", ""

    def name(self) -> str:
        # The key only opens the feed; with or without it, the user is one place.
        user = urlsplit(self.source.locator).path.rsplit("/", 1)[-1]
        return f"{self.source.connector}-{user}"

    def _item(self, entry: Element, index: int) -> Item:
        self.label = _field(entry, "user_name") or self.label
        book = _field(entry, "title")
        read = _date(_field(entry, "user_read_at"))
        item = self._taste(
            entry,
            book,
            f"Read {book} by {_field(entry, 'author_name')}"
            + (f", finished {read}" if read else ""),
            _field(entry, "user_rating"),
            _Html(_field(entry, "user_review")).text(),
        )
        return replace(item, dated=read or item.dated)


class Substack(Connector):
    id = "substack"
    name = "Substack"
    what = "Your published posts"
    unit = "newsletter"
    item = "post"
    reader = SiteFeed
    placeholder = "https://you.substack.com"


class Medium(Connector):
    """Medium's feed holds only the ten most recent stories."""

    id = "medium"
    name = "Medium"
    what = "Your published stories"
    unit = "profile"
    item = "story"
    reader = MediumFeed
    placeholder = "@yourname"


class Bluesky(Connector):
    id = "bluesky"
    name = "Bluesky"
    what = "Your posts"
    unit = "account"
    item = "post"
    reader = BlueskyFeed
    placeholder = "you.bsky.social"


class Blog(Connector):
    """Ghost, WordPress, Beehiiv, or any site that publishes a feed."""

    id = "blog"
    name = "Blog or newsletter"
    what = "Your published posts"
    unit = "site"
    item = "post"
    reader = SiteFeed
    placeholder = "https://yourblog.com"


class Letterboxd(Connector):
    """Letterboxd's feed holds the fifty most recent diary entries, and the lists."""

    id = "letterboxd"
    name = "Letterboxd"
    what = "Your films, with your ratings and reviews"
    unit = "profile"
    item = "film"
    reader = LetterboxdFeed
    placeholder = "yourname"


class Goodreads(Connector):
    """The read shelf's feed holds the hundred books most recently shelved."""

    id = "goodreads"
    name = "Goodreads"
    what = "Your books, with your ratings and reviews"
    unit = "profile"
    item = "book"
    reader = GoodreadsFeed
    placeholder = "https://www.goodreads.com/user/show/12345-you"


@dataclass(frozen=True)
class Entry:
    """One thing an app lists: enough to decide whether to read it."""

    key: str
    title: str
    dated: str | None


Result = TypeVar("Result")


class HostedReader(Reader):
    """An app's own server. Signing in is attended and happens once; every read after it
    uses the saved sign-in and fails, rather than waits on a browser, once that runs out."""

    kind = "mcp"
    # A recent window, like a feed's: an app's whole history is not a sync's job.
    pages = 10

    def __init__(self, source: Source) -> None:
        super().__init__(source)
        app = Connector.named(source.connector or "")
        if not isinstance(app, Hosted):
            raise SourceError(f"{app.name} has no server to sign in to")
        self.app = app
        self.label = self.label or app.name
        self.unregistered = False

    @classmethod
    def locate(cls, locator: str) -> tuple[str, str]:
        return locator.strip(), ""

    def sign_out(self) -> None:
        Keychain(self.source.locator).forget()

    def sign_in(self, show: Callable[[str], None]) -> bool:
        self.sign_out()

        async def redirect(url: str) -> None:
            show(url)

        name = self.app.name
        with Loopback() as landing:
            auth = self._auth(landing.redirect, redirect, landing.callback)
            try:
                listed = self._run(auth, lambda client: client.list_tools())
            except Exception as error:
                # CAP-025: a wait nobody answered is not a refusal, and when the app
                # gave a reason the owner sees it, not "try again".
                if _says(error, "no answer from the browser"):
                    raise SourceError(
                        f"{name} didn't hear back from your browser. "
                        "Try again and approve Lore on the page it opens."
                    ) from None
                if _refused(error):
                    raise SourceError(
                        f"{name} didn't let Lore in. Try again."
                    ) from None
                reason = _vendor_reason(error)
                if reason:
                    raise SourceError(
                        f"Lore couldn't reach {name}. {name} says: {reason}"
                    ) from None
                raise SourceError(f"Lore couldn't reach {name}. Try again.") from None
        offered = {tool.name for tool in listed.tools}
        if not {self.app.lister, self.app.fetcher} <= offered:
            raise SourceError(f"{name} changed how it shares. Lore needs an update.")
        return True

    @cached_property
    def listed(self) -> list[Entry] | None:
        try:
            return self._run(self._auth(), self._list)
        except Exception as error:
            self.failure = (
                State.NEEDS_PERMISSION if _refused(error) else State.UNREACHABLE
            )
            self.unregistered = _says(error, self.app.unregistered)
            return None

    @property
    def trouble(self) -> str:
        if self.unregistered:
            return f"You don't have a {self.app.name} account yet. Sign up, then sign in again."
        return super().trouble

    def probe(self) -> State:
        if self.listed is None:
            return self.failure or State.UNREACHABLE
        return State.CONNECTED if self.listed else State.NOTHING_FOUND

    def items(self) -> Iterator[Item]:
        fresh = [entry for entry in self.listed or [] if entry.key not in self.known]
        read: list[Item] = []
        try:
            if fresh:
                self._run(self._auth(), lambda client: self._read(client, fresh, read))
        except Exception as error:
            self.errors += len(fresh) - len(read)
            self.failure = (
                State.NEEDS_PERMISSION if _refused(error) else State.UNREACHABLE
            )
        if fresh and not read and self.failure is None:
            self.failure = State.UNREACHABLE
        yield from read

    @asynccontextmanager
    async def connect(self, auth: OAuthClientProvider) -> AsyncIterator[Client]:
        from mcp import Client
        from mcp.client.streamable_http import streamable_http_client

        async with (
            httpx2.AsyncClient(auth=auth) as http,
            Client(
                streamable_http_client(self.source.locator, http_client=http)
            ) as client,
        ):
            yield client

    def _auth(
        self,
        redirect_uri: str = "http://127.0.0.1/callback",
        redirect: Callable[[str], Awaitable[None]] | None = None,
        callback: Callable[[], Awaitable[AuthorizationCodeResult]] | None = None,
    ) -> OAuthClientProvider:
        from mcp.client.auth import OAuthClientProvider
        from mcp.shared.auth import OAuthClientMetadata

        # Without a redirect handler an expired sign-in raises instead of opening a browser.
        return OAuthClientProvider(
            self.source.locator,
            OAuthClientMetadata(
                client_name="Lore",
                redirect_uris=[AnyUrl(redirect_uri)],
                token_endpoint_auth_method="none",
            ),
            Keychain(self.source.locator),
            redirect_handler=redirect,
            callback_handler=callback,
        )

    def _run(
        self,
        auth: OAuthClientProvider,
        work: Callable[[Client], Awaitable[Result]],
    ) -> Result:
        async def session() -> Result:
            async with self.connect(auth) as client:
                return await work(client)

        return anyio.run(session)

    async def _list(self, client: Client) -> list[Entry]:
        entries: list[Entry] = []
        cursor: str | None = None
        for page in range(self.pages):
            if page:
                await anyio.sleep(self.app.pause)
            answer = await self._call(client, self.app.lister, self.app.listing(cursor))
            found, cursor = self.app.entries(answer)
            entries += found
            if not cursor:
                break
        return entries

    async def _read(
        self, client: Client, entries: list[Entry], into: list[Item]
    ) -> None:
        for entry in entries:
            try:
                answer = await self._call(
                    client, self.app.fetcher, self.app.reading(entry.key)
                )
            except LookupError:
                # One page the owner can't share (Notion's restricted pages) skips, not stops, the read.
                self.errors += 1
                continue
            text = self.app.text(answer).strip()
            if not text:
                # Nothing of the owner's own writing, like a Notion database's view list.
                continue
            into.append(
                Item(
                    entry.title,
                    text,
                    f"{self.source.locator}#{entry.key}",
                    entry.dated,
                    key=entry.key,
                )
            )

    @staticmethod
    async def _call(client: Client, tool: str, arguments: dict[str, object]) -> str:
        from mcp.types import TextContent

        answer = await client.call_tool(tool, arguments)
        text = "\n".join(
            block.text for block in answer.content if isinstance(block, TextContent)
        )
        # A renamed or missing tool answers with an error, not an exception.
        if answer.is_error:
            raise LookupError(f"{tool}: {text[:200]}")
        return text


def _says(error: BaseException, phrase: str) -> bool:
    """Whether a failure, however deep in the SDK's task groups, says `phrase`."""
    if phrase and phrase in str(error):
        return True
    return any(_says(inner, phrase) for inner in getattr(error, "exceptions", ()))


def _vendor_reason(error: BaseException) -> str:
    """The first line of an app's own refusal, however deep in the SDK's task groups or
    causes, trimmed to 120 characters with anything like an address or a token taken
    out (CAP-025); empty when the app said nothing in words."""
    seen: set[int] = set()
    pending: list[BaseException] = [error]
    while pending:
        current = pending.pop(0)
        if id(current) in seen:
            continue
        seen.add(id(current))
        if isinstance(current, httpx2.HTTPStatusError):
            try:
                text = current.response.text
            except Exception:  # an unread streamed body says nothing
                text = ""
            line = next((ln.strip() for ln in text.splitlines() if ln.strip()), "")
            line = re.sub(r"\S+@\S+", "", line)
            line = re.sub(r"\b[\w-]*\d[\w-]{15,}|\b[\w-]{20,}\b", "", line)
            line = re.sub(r"\s+", " ", line).strip()[:120].strip()
            if line:
                return line
        pending += list(getattr(current, "exceptions", ()))
        pending += [
            e for e in (current.__cause__, current.__context__) if e is not None
        ]
    return ""


def _refused(error: BaseException) -> bool:
    """Whether a failure, however deep in the SDK's task groups, was the sign-in's."""
    from mcp.client.auth import OAuthFlowError

    if isinstance(error, OAuthFlowError):
        return True
    return any(_refused(inner) for inner in getattr(error, "exceptions", ()))


class Hosted(Connector, ABC):
    """An app that runs its own server, which the owner signs in to. A subclass names the
    server, the tool that lists what the owner has and the tool that reads one, and says
    how to ask them and read their answers."""

    reader = HostedReader
    unit = "account"
    server: ClassVar[str]
    lister: ClassVar[str]
    fetcher: ClassVar[str]
    # Seconds between list calls, for an app that limits how often it is searched.
    pause: ClassVar[float] = 0.0
    # What the app answers to someone who signed in without an account there.
    unregistered: ClassVar[str] = ""

    def address(self, typed: str) -> str:
        return typed or os.environ.get(f"LORE_{self.id.upper()}_SERVER", self.server)

    @abstractmethod
    def listing(self, cursor: str | None) -> dict[str, object]:
        """The list tool's arguments, for the first page or the one after `cursor`."""

    @abstractmethod
    def entries(self, answer: str) -> tuple[list[Entry], str | None]:
        """What one page of the list says, and the cursor to the next page."""

    @abstractmethod
    def reading(self, key: str) -> dict[str, object]:
        """The read tool's arguments for one listed item."""

    @abstractmethod
    def text(self, answer: str) -> str:
        """The owner's words in what the read tool answered."""


class Granola(Hosted):
    """Granola answers in loosely escaped XML, so it is read with patterns, not a parser.
    Its free plan shows the last 30 days."""

    id = "granola"
    name = "Granola"
    what = "Your meeting notes"
    item = "meeting"
    server = "https://mcp.granola.ai/mcp"
    lister = "list_meetings"
    fetcher = "get_meetings"
    unregistered = "has not created a Granola account"
    meeting = re.compile(r'<meeting\s((?:"[^"]*"|[^>"])*)>(.*?)</meeting>', re.DOTALL)
    attribute = re.compile(r'(\w+)="([^"]*)"')
    sections = ("private_notes", "summary", "notes")

    def listing(self, cursor: str | None) -> dict[str, object]:
        return {"time_range": "last_30_days"}

    def entries(self, answer: str) -> tuple[list[Entry], str | None]:
        entries = []
        for found in self.meeting.finditer(answer):
            fields = dict(self.attribute.findall(found.group(1)))
            if fields.get("id"):
                entries.append(
                    Entry(
                        fields["id"],
                        fields.get("title", ""),
                        self._day(fields.get("date", "")),
                    )
                )
        return entries, None

    def reading(self, key: str) -> dict[str, object]:
        return {"meeting_ids": [key]}

    @staticmethod
    def _day(value: str) -> str | None:
        try:
            return datetime.strptime(value, "%b %d, %Y %I:%M %p").date().isoformat()
        except ValueError:
            return _date(value)

    def text(self, answer: str) -> str:
        return "\n\n".join(
            found.group(1).strip()
            for section in self.sections
            if (found := re.search(rf"<{section}>(.*?)</{section}>", answer, re.DOTALL))
        )


class NotionFound(BaseModel):
    id: str
    title: str = ""
    timestamp: str = ""


class NotionResults(BaseModel):
    results: list[NotionFound] = []
    next_cursor: str | None = None


class NotionPage(BaseModel):
    text: str = ""


class ReaderDocument(BaseModel):
    id: str
    title: str = ""
    saved_at: str = ""


class ReaderDocuments(BaseModel):
    results: list[ReaderDocument] = []
    cursor: str | None = Field(default=None, validation_alias="nextPageCursor")


class ReaderHighlight(BaseModel):
    text: str = Field(default="", validation_alias=AliasChoices("content", "text"))
    note: str | None = None


class ReaderHighlights(BaseModel):
    results: list[ReaderHighlight] = []


NOTION_METADATA = re.compile(
    r"<(ancestor-path|properties|iconMetadata|discussions)\b[^>]*>.*?</\1>", re.DOTALL
)


def notion_writing(page: str) -> str:
    """A Notion page's own writing, without the fetch tool's preamble or the page's metadata.

    Also cleans a page read before this existed, whose tags were stripped but
    whose preamble and metadata JSON were kept.
    """
    found = re.search(r"<content>(.*?)</content>", page, re.DOTALL)
    body = found.group(1) if found else NOTION_METADATA.sub("", page)
    body = re.sub(r"</?[a-z-]+(?:\s[^>]*)?/?>", "", body)
    lines = body.strip().splitlines()
    if lines and lines[0].startswith('Here is the result of "fetch"'):
        lines = lines[1:]
    while lines and re.fullmatch(r"\s*(\{.*\}\s*(null)?|null)?\s*", lines[0]):
        lines = lines[1:]
    return re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()


class Notion(Hosted):
    id = "notion"
    name = "Notion"
    what = "Your pages"
    item = "page"
    server = "https://mcp.notion.com/mcp"
    lister = "notion-search"
    fetcher = "notion-fetch"
    # Notion allows 30 searches a minute.
    pause = 2.0

    def listing(self, cursor: str | None) -> dict[str, object]:
        # An empty query lists rather than searches, and only under an exact filter.
        return {
            "query": "",
            "filters": {"created_date_range": {"start_date": "2000-01-01"}},
            "page_size": 25,
            **({"cursor": cursor} if cursor else {}),
        }

    def entries(self, answer: str) -> tuple[list[Entry], str | None]:
        page = NotionResults.model_validate_json(answer)
        return [
            Entry(found.id, found.title, _date(found.timestamp))
            for found in page.results
        ], page.next_cursor

    def reading(self, key: str) -> dict[str, object]:
        return {"id": key}

    def text(self, answer: str) -> str:
        page = NotionPage.model_validate_json(answer).text
        # A database answers with its views and data sources, not writing.
        return (
            ""
            if page.startswith("The title of this Database is")
            else notion_writing(page)
        )


class Readwise(Hosted):
    """A Reader document is kept for what the owner highlighted and noted in it."""

    id = "readwise"
    name = "Readwise"
    what = "Your highlights and notes"
    item = "document"
    server = "https://mcp2.readwise.io/mcp"
    lister = "reader_list_documents"
    fetcher = "reader_get_document_highlights"

    def listing(self, cursor: str | None) -> dict[str, object]:
        return {
            "limit": 100,
            "response_fields": ["title", "saved_at"],
            **({"page_cursor": cursor} if cursor else {}),
        }

    def entries(self, answer: str) -> tuple[list[Entry], str | None]:
        page = ReaderDocuments.model_validate_json(answer)
        return [
            Entry(found.id, found.title, _date(found.saved_at))
            for found in page.results
        ], page.cursor

    def reading(self, key: str) -> dict[str, object]:
        return {"document_id": key}

    def text(self, answer: str) -> str:
        return "\n\n".join(
            "\n".join(filter(None, (f"> {found.text}", found.note)))
            for found in ReaderHighlights.model_validate_json(answer).results
            if found.text
        )


class AgentReader(Reader):
    """What one of the owner's personal agents saved to Lore's inbox, sealed to this Mac.
    Each save is kept under the key the agent gave it, so saving again updates it."""

    kind = "agent"
    # An agent saves only what it judged worth keeping: one line can be a preference.
    sentence = 1

    def __init__(self, source: Source) -> None:
        super().__init__(source)
        self.inbox = Inbox()
        self.collected: list[Opened] = []

    @classmethod
    def locate(cls, locator: str) -> tuple[str, str]:
        return locator.strip(), ""

    def name(self) -> str:
        return f"agent-{self.source.locator}"

    def sign_out(self) -> None:
        # Disconnecting stops the agent's key at once, not at the next read.
        self.inbox.revoke(self.source.locator)

    @property
    def trouble(self) -> str:
        return "can't reach your store"

    # Cap pages so a misbehaving store can't spin forever (the node caps waiting at 2,000).
    max_pages = 20

    @cached_property
    def waiting(self) -> list[Opened] | None:
        sealed = []
        after: tuple[str, str] | None = None
        try:
            for _ in range(self.max_pages):
                page = self.inbox.items(self.source.locator, after=after)
                sealed.extend(page)
                if len(page) < PAGE:
                    break
                after = (page[-1].saved_at, page[-1].id)
        except InboxError:
            self.failure = State.UNREACHABLE
            return None
        opened = []
        for item in sealed:
            try:
                opened.append(self.inbox.open(item))
            except InboxError:
                self.errors += 1
        return opened

    def probe(self) -> State:
        # The store answering is the read: an agent with nothing new is still connected.
        return State.UNREACHABLE if self.waiting is None else State.CONNECTED

    def items(self) -> Iterator[Item]:
        for opened in self.waiting or []:
            self.collected.append(opened)
            save = opened.payload
            where = f"{self.name()}#{opened.key}"
            if isinstance(save, Forget):
                yield Item("", "", where, None, key=opened.key, forgotten=True)
                continue
            yield Item(
                save.title,
                save.content,
                where,
                _date(save.occurred_at or opened.saved_at),
                key=opened.key,
            )

    def settle(self) -> None:
        if not self.collected:
            return
        try:
            self.inbox.received(self.collected)
        except InboxError:
            # What isn't confirmed comes again, and its key makes that a no-op.
            pass


class PersonalAgent(Connector):
    """Grok, ChatGPT or Claude, saving to the owner's inbox. Each agent the owner
    connects is its own source, so every memory says which one saved it."""

    id = "agent"
    name = "Personal agent"
    what = "What your agents save for you"
    unit = "agent"
    item = "save"
    reader = AgentReader

    def address(self, typed: str) -> str:
        raise SourceError(
            "Connect a personal agent with: lore agents connect <name> --app <app>"
        )


class _Html(HTMLParser):
    # The two things a feed importer wants out of HTML: a post's text with its
    # paragraphs intact, and the feeds a site page advertises.
    blocks = {
        "p",
        "div",
        "li",
        "h1",
        "h2",
        "h3",
        "h4",
        "h5",
        "h6",
        "blockquote",
        "pre",
        "tr",
    }
    feeds = {"application/rss+xml", "application/atom+xml", "application/feed+json"}
    silent = ("script", "style")

    def __init__(self, markup: str) -> None:
        super().__init__()
        self.parts: list[str] = []
        self.links: list[str] = []
        self.quiet = 0
        self.feed(markup)
        self.close()

    def text(self) -> str:
        joined = re.sub(r"[^\S\n]+", " ", "".join(self.parts))
        return re.sub(r"\n{3,}", "\n\n", re.sub(r" ?\n ?", "\n", joined)).strip()

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        values = {key: value or "" for key, value in attrs}
        if (
            tag == "link"
            and "alternate" in values.get("rel", "").split()
            and values.get("type") in self.feeds
        ):
            self.links.append(values.get("href", ""))
        elif tag in self.silent:
            self.quiet += 1
        elif tag == "br":
            self.parts.append("\n")
        elif tag in self.blocks:
            self.parts.append("\n\n")

    def handle_endtag(self, tag: str) -> None:
        if tag in self.silent:
            self.quiet = max(self.quiet - 1, 0)
        elif tag in self.blocks:
            self.parts.append("\n\n")

    def handle_data(self, data: str) -> None:
        if not self.quiet:
            self.parts.append(data)


class LastRead(BaseModel):
    at: str
    state: State


class Registry:
    """Source configuration and imports, sharing one store and one read snapshot."""

    source_records = TypeAdapter(list[Source])
    read_records = TypeAdapter(dict[str, LastRead])

    def __init__(self, store: Store) -> None:
        self.store = store
        try:
            self.owned = self.source_records.validate_python(
                store.setting("owner_sources", [])
            )
            self.reads = self.read_records.validate_python(
                store.setting("source_reads", {})
            )
        except ValidationError as error:
            raise SourceError(f"invalid saved sources: {error}") from None
        configured = store.setting("sources", [])
        self.enabled = set(configured) if isinstance(configured, list) else set()
        self.sources = available_sources() + self.owned
        # The keys each source's last import added or changed, by source name.
        self.brought: dict[str, list[str]] = {}

    def entries(self) -> list[dict[str, object]]:
        counts = self.store.source_counts()
        entries: list[dict[str, object]] = []
        for source in self.sources:
            if source.origin == "automation":
                continue
            enabled = source.owned or source.name in self.enabled
            # An agent that is not on this Mac is not offered.
            if not enabled and source.reader().probe() is State.UNREACHABLE:
                continue
            last = self.reads.get(source.name)
            state = (
                (last.state if last else source.reader().probe())
                if enabled
                else State.OFF
            )
            entries.append(
                {
                    "name": source.name,
                    "label": source.label,
                    "kind": source.kind,
                    "locator": source.locator,
                    "owned": source.owned,
                    "connector": source.connector,
                    "app": source.app,
                    "refresh": source.reader().refresh,
                    "enabled": enabled,
                    "imported": counts.get(source.name, 0),
                    "state": state.value,
                    "last_read_at": last.at if last else None,
                }
            )
        return entries

    def add(
        self,
        locator: str,
        label: str | None = None,
        since: str | None = None,
        kind: str = "folder",
        connector: str | None = None,
        *,
        app: str | None = None,
        replacing: str | None = None,
        show: Callable[[str], None] | None = None,
    ) -> dict[str, object]:
        """Read a new source, and only then retire the one it replaces. With `show`, the
        owner is there to let Lore in wherever the place asks them to."""
        source = Source.owner(locator, label, since, kind, connector, app)
        reader = source.reader()
        asked = show is not None and reader.sign_in(show)
        state = reader.probe()
        source = replace(source, name=reader.name(), label=source.label or reader.label)
        if state is State.UNREACHABLE:
            raise SourceError(reader.trouble)
        current = next((r for r in self.owned if r.name == source.name), None)
        # Signing in again to the same place is a read, not a no-op.
        if current is not None and current.locator == source.locator and not asked:
            entry = next(e for e in self.entries() if e["name"] == source.name)
            return {**entry, "added": 0}
        if replacing is not None and replacing != source.name:
            old = next((r for r in self.owned if r.name == replacing), None)
            if old is None or old.connector != source.connector:
                raise SourceError(
                    f"{replacing} is not a {connector or kind} to replace"
                )
            self.remove(replacing, delete=False)
        self.owned = [r for r in self.owned if r.name != source.name] + [source]
        self.sources = [r for r in self.sources if r.name != source.name] + [source]
        self.store.set_setting(
            "owner_sources", self.source_records.dump_python(self.owned, mode="json")
        )
        added = self._import(source, reader)["added"]
        self._save_reads()
        entry = next(entry for entry in self.entries() if entry["name"] == source.name)
        return {**entry, "added": added}

    def connect(
        self,
        app: str,
        locator: str = "",
        *,
        replacing: str | None = None,
        show: Callable[[str], None] | None = None,
    ) -> dict[str, object]:
        connector = Connector.named(app)
        return self.add(
            connector.address(locator),
            kind=connector.reader.kind,
            connector=app,
            replacing=replacing,
            show=show,
        )

    def read(self, names: list[str] | None = None) -> list[dict[str, object]]:
        known = {s.name: s for s in self.sources if s.origin != "automation"}
        if names:
            unknown = set(names) - known.keys()
            if unknown:
                raise SourceError(f"unknown source: {sorted(unknown)[0]}")
            chosen = names
        else:
            chosen = [
                s.name for s in known.values() if s.owned or s.name in self.enabled
            ]
        report = self.scan(set(chosen))
        return [
            {
                "name": name,
                "label": known[name].label,
                "connector": known[name].connector,
                "app": known[name].app,
                **{key: value for key, value in report[name].items() if key != "found"},
                "state": self.reads[name].state.value,
                # An agent's saves are memories already, so the app can show them at once.
                **(
                    {"memories": self.store.kept(self.brought[name])}
                    if known[name].kind == "agent"
                    else {}
                ),
            }
            for name in chosen
        ]

    def switch(self, name: str, on: bool) -> dict[str, object]:
        """Turn one of the agents' own histories on this Mac on or off; what it
        already brought in stays."""
        if name not in {source.name for source in available_sources()}:
            raise SourceError(f"unknown source: {name}")
        self.enabled = self.enabled | {name} if on else self.enabled - {name}
        self.store.set_setting("sources", sorted(self.enabled))
        # Off and not on this Mac, it isn't listed at all.
        listed = (entry for entry in self.entries() if entry["name"] == name)
        return next(listed, {"name": name, "enabled": on})

    def remove(self, name: str, *, delete: bool) -> dict[str, object]:
        if name in {source.name for source in available_sources()}:
            raise SourceError(f"{name} is built in and cannot be removed")
        gone = next((source for source in self.owned if source.name == name), None)
        if gone is None:
            raise SourceError(f"unknown source: {name}")
        gone.reader().sign_out()
        self.owned = [source for source in self.owned if source.name != name]
        self.sources = [source for source in self.sources if source.name != name]
        self.reads.pop(name, None)
        self.store.set_setting(
            "owner_sources", self.source_records.dump_python(self.owned, mode="json")
        )
        self._save_reads()
        memories = (
            self.store.delete_source_memories(name)
            if delete
            else {"kept": self.store.source_counts().get(name, 0)}
        )
        return {"name": name, "removed": True, "memories": memories}

    def scan(self, names: set[str] | None = None) -> dict[str, dict[str, int]]:
        """Import changed items privately, preserving stable keys and review status."""
        report = {
            source.name: self._import(source, source.reader())
            for source in self.sources
            if names is None or source.name in names
        }
        self._save_reads()
        return report

    def _import(self, source: Source, reader: Reader) -> dict[str, int]:
        stats = {
            "found": 0,
            "added": 0,
            "updated": 0,
            "unchanged": 0,
            "removed": 0,
            "errors": 0,
        }
        reader.known = self.store.source_keys(source.name)
        self.brought[source.name] = brought = []
        state = reader.probe()
        for item in reader.items():
            stats["found"] += 1
            path = Path(item.source_path)
            key = f"{source.name}:{item.key or path.resolve()}"
            if item.forgotten:
                stats["removed"] += self.store.forget(key)
                continue
            if not reader.keeps(item):
                continue
            result = self.store.put(
                source=source.name,
                origin=source.origin,
                source_path=item.source_path,
                source_key=key,
                fingerprint=hashlib.sha256(item.content.encode()).hexdigest(),
                title=item.title,
                content=item.content,
                project=_project(source, path),
                dated=item.dated,
            )
            stats[result] += 1
            if result != "unchanged":
                brought.append(key)
        reader.settle()
        if brought:
            self._saved(source)
        if source.origin != "automation":
            try:
                self.store.credit_source(source.name, source.contributor())
            except Exception as error:
                # Who brought it in is a nicety: a source whose name can't be kept on
                # record still imports, and never stops the sources after it.
                print(
                    f"lore: could not record {source.name} as the source: {error}",
                    file=sys.stderr,
                )
        stats["found"] += reader.errors
        stats["errors"] = reader.errors
        self.reads[source.name] = LastRead(
            at=datetime.now(timezone.utc).isoformat(), state=reader.failure or state
        )
        return stats

    @staticmethod
    def _saved(source: Source) -> None:
        """Count the day something came in, by which way; an agent's first save also
        says that agent is connected."""
        if source.kind == "agent":
            usage.record("memory.saved", "agent")
            usage.record("agent.connected", source.app or "other")
        else:
            automated = source.origin == "automation"
            usage.record("memory.saved", "synthesis" if automated else "connector")

    def provenance(self, rows: list[dict[str, object]]) -> list[dict[str, object]]:
        """Fill in `sources` for each memory with nobody on record: who its source says
        brought it in. Lore's own writing with nobody on record says it was Lore's."""
        named = {source.name: source for source in self.sources}
        for row in rows:
            if row["sources"]:
                continue
            try:
                brought = self._brought(row, named)
            except Exception:
                # Whatever a memory holds, one that can't be named says Lore's and never
                # keeps the rest of the library from loading.
                brought = LORE
            row["sources"] = [{**brought, "at": None}]
        return rows

    def _brought(
        self, row: dict[str, object], named: dict[str, Source]
    ) -> dict[str, object]:
        source, project = str(row["source"]), str(row["project"])
        if source == "automation":
            return LORE
        if source == "capture":
            return self._captured(str(row["source_path"])).model_dump()
        if source in named:
            return named[source].contributor().model_dump()
        # A source since removed: its name says which app, and an agent's memories
        # carry the agent's name as their project.
        app = source.rpartition("-")[0]
        if app == "agent":
            return Contributor(
                kind="agent", id=source, label=project or "Your agent", mark="other"
            ).model_dump()
        try:
            connector = Connector.named(app)
        except SourceError:
            return Contributor(
                kind="app", id=source, label=project or source
            ).model_dump()
        return Contributor(
            kind="app", id=source, label=connector.name, mark=connector.id
        ).model_dump()

    def _captured(self, path: str) -> Contributor:
        """What the owner wrote in Lore is theirs; a file they brought is its app's when
        it sits in a folder one of their apps keeps, and the file's own otherwise."""
        if not path.startswith(("/", "~/")):
            return Contributor(kind="capture", id="you", label="you", mark="pen")
        file = _home(path)
        for source in self.owned:
            if source.kind == "folder" and file.is_relative_to(_home(source.locator)):
                return source.contributor()
        # A path may be far longer than an id: the file is named by a digest of it.
        digest = hashlib.sha256(path.encode()).hexdigest()[:16]
        return Contributor(
            kind="capture", id=f"file-{digest}", label=file.name, mark="file"
        )

    def _save_reads(self) -> None:
        self.store.set_setting(
            "source_reads", self.read_records.dump_python(self.reads, mode="json")
        )


def _home(path: str) -> Path:
    """A path, with only a leading `~/` meaning home: `~standup` is just a name."""
    return Path.home() / path[2:] if path.startswith("~/") else Path(path)


class Synthesis:
    """Lore's own memories folder: topic files the synthesis agent writes, and INDEX.md over them."""

    def __init__(self) -> None:
        self.folder = (home() / "memories").resolve()

    def owns(self, memory: Memory) -> bool:
        """Whether Lore wrote this memory to a topic file of its own. A file outside the
        folder, or the index itself, is not Lore's to delete."""
        path = Path(memory.source_path).resolve()
        return (
            memory.origin == "automation"
            and path.is_relative_to(self.folder)
            and path.name != "INDEX.md"
        )

    def remove(self, memory: Memory) -> None:
        """Delete one topic file Lore owns and its INDEX.md lines, so the next sync does
        not bring it back."""
        path = Path(memory.source_path).resolve()
        path.unlink(missing_ok=True)
        index = self.folder / "INDEX.md"
        if index.is_file():
            named = re.compile(
                rf"(?<![\w./-]){re.escape(path.relative_to(self.folder).as_posix())}(?![\w/-])"
            )
            lines = index.read_text(encoding="utf-8").splitlines(keepends=True)
            kept = [line for line in lines if not named.search(line)]
            if kept != lines:
                index.write_text("".join(kept), encoding="utf-8")


def available_sources() -> list[Source]:
    """Return native and synthesized memory sources for the current user."""
    return [
        Source("codex", "Codex", str(codex_home() / "memories"), "MEMORY.md"),
        Source(
            "claude", "Claude Code", str(claude_home() / "projects"), "*/memory/*.md"
        ),
        Source(
            "automation", "Synthesis", str(home() / "memories"), origin="automation"
        ),
    ]


def preview(locator: str, kind: str = "folder") -> dict[str, object]:
    """Report what a source would import, writing nothing."""
    reader = Source.owner(locator, kind=kind).reader()
    state = reader.probe()
    kept: list[Item] = []
    skipped = 0
    for item in reader.items():
        if reader.keeps(item):
            kept.append(item)
        else:
            skipped += 1
    dates = sorted(item.dated for item in kept if item.dated)
    return {
        "label": reader.label,
        "count": len(kept),
        "from": dates[0] if dates else None,
        "to": dates[-1] if dates else None,
        "skipped": skipped,
        "state": (reader.failure or state).value,
    }


def _day(value: str | None) -> str | None:
    if value is None:
        return None
    try:
        return date.fromisoformat(value).isoformat()
    except ValueError:
        raise SourceError(f"not a date: {value}") from None


def _title(path: Path, content: str) -> str:
    match = re.search(r"^#\s+(.+)$", content, re.MULTILINE)
    return (
        match.group(1).strip()
        if match
        else path.stem.replace("_", " ").replace("-", " ").title()
    )


def _project(source: Source, path: Path) -> str:
    if source.name == "claude":
        return path.parents[1].name
    if source.name == "codex":
        relative = path.relative_to(Path(source.locator))
        return relative.parts[0] if len(relative.parts) > 1 else ""
    if source.kind == "agent":
        # Each agent is its own source, so what it saved says which agent, by name.
        return source.label
    if source.connector:
        return Connector.named(source.connector).name
    if (
        source.origin == "automation"
        and path.relative_to(source.locator).parts[0] == "work"
    ):
        return "work"
    return "personal"


def _first(element: Element, *names: str) -> str:
    """The first of `names`, in that order of preference, that the element has."""
    return next((value for name in names if (value := _field(element, name))), "")


def _alternate(entry: Element) -> str:
    """An entry's link to the post itself: Atom's `rel="alternate"`, which a link
    with no `rel` is (RFC 4287), else its first link (CAP-040)."""
    for child in entry:
        if child.tag.rpartition("}")[2] != "link":
            continue
        value = "".join(child.itertext()).strip() or child.get("href", "").strip()
        if value and child.get("rel", "alternate") == "alternate":
            return value
    return _field(entry, "link")


def _field(element: Element, *names: str) -> str:
    for child in element:
        if child.tag.rpartition("}")[2] in names:
            value = "".join(child.itertext()).strip() or child.get("href", "").strip()
            if value:
                return value
    return ""


def _date(value: str) -> str | None:
    iso = re.match(r"\s*(\d{4}-\d{2}-\d{2})", value)
    if iso:
        return iso.group(1)
    try:
        return parsedate_to_datetime(value).date().isoformat()
    except (TypeError, ValueError):
        return None
