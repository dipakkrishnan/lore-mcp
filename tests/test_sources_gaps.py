"""Edges of `lore.sources` no other test reached: a folder that fails partway, a
Takeout archive that lies about itself, an app's server that stops answering mid-read,
and Lore's own memories folder when INDEX.md is missing or silent.

Every app server is an in-process stub (see `test_hosted.serving`); nothing here
touches the network, the owner's Keychain or a real browser.
"""

from __future__ import annotations

import errno
import json
import os
import zipfile
from contextlib import asynccontextmanager
from pathlib import Path
from typing import AsyncIterator
from unittest.mock import patch

import httpx2
from helpers import LoreTestCase
from mcp import Client
from mcp.client.auth import OAuthFlowError
from mcp.server.mcpserver import MCPServer
from test_hosted import failing, serving

from lore import sources as sources_module
from lore.sources import (
    Connector,
    Entry,
    FolderReader,
    HostedReader,
    Obsidian,
    Readwise,
    Source,
    SourceError,
    State,
    Synthesis,
)
from lore.store import Memory, Status

TAKEOUT = Path(__file__).parent / "fixtures/exports/takeout"
REVIEWS = "Takeout/Maps (your places)/Reviews.json"


class FolderEdgesTest(LoreTestCase):
    def folder(self, **files: bytes) -> FolderReader:
        root = Path(self.tmp.name) / "notes"
        root.mkdir()
        for name, body in files.items():
            (root / name).write_bytes(body)
        reader = Source.owner(str(root)).reader()
        assert isinstance(reader, FolderReader)
        return reader

    def test_a_folder_asks_nothing_to_sign_in(self) -> None:
        shown: list[str] = []
        self.assertFalse(self.folder().sign_in(shown.append))
        self.assertEqual(shown, [])

    def test_a_folder_that_fails_to_list_for_another_reason_is_unreachable(
        self,
    ) -> None:
        reader = self.folder(**{"a.md": b"# A\nbody"})
        with patch.object(Path, "iterdir", side_effect=OSError(errno.EIO, "I/O")):
            self.assertEqual(reader.probe(), State.UNREACHABLE)

    def test_a_denied_file_stays_the_reason_after_a_later_unreadable_one(
        self,
    ) -> None:
        reader = self.folder(
            **{
                "a.md": b"# A\nbody",
                "b.md": b"\xff\xfe not utf-8",
                "c.md": b"# C\nkept",
            }
        )
        real = sources_module._title

        def title(path: Path, content: str) -> str:
            # Stands in for a file the owner's permissions refuse, without chmod (root ignores it).
            if path.name == "a.md":
                raise PermissionError(errno.EACCES, "denied")
            return real(path, content)

        with patch.object(sources_module, "_title", title):
            items = list(reader.items())
        self.assertEqual([Path(item.source_path).name for item in items], ["c.md"])
        self.assertEqual((reader.errors, reader.failure), (2, State.NEEDS_PERMISSION))


class ConnectorDefaultsTest(LoreTestCase):
    def test_an_app_with_nothing_to_discover_offers_no_choices(self) -> None:
        self.assertEqual(Connector.named("substack").choices(), [])

    def test_a_vault_path_that_cannot_be_resolved_is_offered_as_obsidian_names_it(
        self,
    ) -> None:
        home = Path(self.tmp.name) / "obsidian"
        home.mkdir()
        vault = str(Path(self.tmp.name) / "Loop")
        (home / "obsidian.json").write_text(
            json.dumps({"vaults": {"v1": {"path": vault, "open": True}}})
        )
        for error in (RuntimeError("loop"), OSError(errno.ELOOP, "loop")):
            with (
                self.subTest(error=type(error).__name__),
                patch.object(sources_module, "obsidian_home", return_value=home),
                patch.object(FolderReader, "locate", side_effect=error),
            ):
                [choice] = Obsidian().choices()
                self.assertEqual((choice.label, choice.locator), ("Loop", vault))


class TakeoutEdgesTest(LoreTestCase):
    def archive(self, **changed: str) -> Path:
        path = Path(self.tmp.name) / "takeout.zip"
        with zipfile.ZipFile(path, "w", zipfile.ZIP_STORED) as archive:
            for found in sorted(TAKEOUT.rglob("*")):
                if found.is_file():
                    member = found.relative_to(TAKEOUT).as_posix()
                    archive.writestr(member, changed.get(member, found.read_text()))
        return path

    def reader(self, path: Path) -> sources_module.Reader:
        return Source.owner(str(path), kind="export", connector="google-maps").reader()

    def test_an_archive_whose_maps_file_is_damaged_is_not_a_takeout(self) -> None:
        marker = "LORE-DAMAGE-MARKER"
        path = self.archive(**{REVIEWS: json.dumps({"features": [], "x": marker})})
        data = path.read_bytes()
        at = data.index(marker.encode())
        path.write_bytes(data[:at] + b"X" + data[at + 1 :])
        self.assertTrue(zipfile.is_zipfile(path))
        reader = self.reader(path)
        self.assertEqual(reader.probe(), State.UNREACHABLE)
        self.assertEqual(list(reader.items()), [])

    def test_a_reviews_file_that_is_not_json_counts_one_error_and_keeps_the_rest(
        self,
    ) -> None:
        whole = list(self.reader(self.archive()).items())
        reader = self.reader(self.archive(**{REVIEWS: "not json"}))
        items = list(reader.items())
        self.assertEqual(reader.errors, 1)
        self.assertTrue(items)
        self.assertLess(len(items), len(whole))
        self.assertNotIn(REVIEWS, {item.key.split("#")[0] for item in items})


def readwise(stub: MCPServer, **documents: str) -> MCPServer:
    """A Readwise stub listing `documents` (id → highlight text), one per page,
    every page claiming another follows; it records each list call it answers."""
    keys = list(documents)
    stub.calls = []  # type: ignore[attr-defined]

    @stub.tool(name="reader_list_documents")
    def listed(
        limit: int, response_fields: list[str], page_cursor: str | None = None
    ) -> str:
        stub.calls.append(page_cursor)  # type: ignore[attr-defined]
        index = int(page_cursor or 0)
        found = keys[index : index + 1]
        results = [
            {"id": k, "title": k.title(), "saved_at": "2026-01-05T00:00:00Z"}
            for k in found
        ]
        return json.dumps({"results": results, "nextPageCursor": str(index + 1)})

    @stub.tool(name="reader_get_document_highlights")
    def highlights(document_id: str) -> str:
        return json.dumps({"results": [{"content": documents[document_id]}]})

    return stub


class HostedEdgesTest(LoreTestCase):
    def reader(self, app: str = "readwise") -> HostedReader:
        connector = Connector.named(app)
        reader = Source.owner(connector.address(""), kind="mcp", connector=app).reader()
        assert isinstance(reader, HostedReader)
        return reader

    def test_an_app_without_its_own_server_has_nothing_to_sign_in_to(self) -> None:
        source = Source(
            "x", "", "https://example.substack.com", kind="mcp", connector="substack"
        )
        with self.assertRaisesRegex(
            SourceError, "^Substack has no server to sign in to$"
        ):
            HostedReader(source)

    def test_sign_in_shows_the_owner_where_to_approve(self) -> None:
        stub = MCPServer("readwise")
        for tool in ("reader_list_documents", "reader_get_document_highlights"):
            stub.tool(name=tool)(lambda: "")

        @asynccontextmanager
        async def connect(self: HostedReader, auth: object) -> AsyncIterator[Client]:
            await auth.context.redirect_handler("https://approve.example/x")  # type: ignore[attr-defined]
            async with Client(stub) as client:
                yield client

        shown: list[str] = []
        with patch.object(HostedReader, "connect", connect):
            self.assertTrue(self.reader().sign_in(shown.append))
        self.assertEqual(shown, ["https://approve.example/x"])

    def test_trouble_without_a_missing_account_is_the_plain_one(self) -> None:
        reader = self.reader()
        with failing(RuntimeError("down")):
            self.assertEqual(reader.probe(), State.UNREACHABLE)
        self.assertFalse(reader.unregistered)
        self.assertEqual(reader.trouble, "can't reach Readwise")

    def test_a_listing_stops_after_its_page_budget_however_many_pages_remain(
        self,
    ) -> None:
        stub = readwise(MCPServer("readwise"), a="one", b="two", c="three", d="four")
        reader = self.reader()
        reader.pages = 2
        with serving(stub):
            listed = reader.listed
        self.assertEqual([entry.key for entry in listed or []], ["a", "b"])
        self.assertEqual(stub.calls, [None, "1"])  # type: ignore[attr-defined]

    def test_a_document_with_no_highlights_is_skipped_without_an_error(self) -> None:
        stub = readwise(MCPServer("readwise"), a="Kept highlight.", b="")
        reader = self.reader()
        reader.listed = [Entry("a", "A", None), Entry("b", "B", None)]
        with serving(stub):
            items = list(reader.items())
        self.assertEqual([item.key for item in items], ["a"])
        self.assertEqual(items[0].content, "> Kept highlight.")
        self.assertEqual(items[0].source_path, f"{Readwise().address('')}#a")
        self.assertEqual((reader.errors, reader.failure), (0, None))

    def test_a_read_that_breaks_partway_keeps_what_it_read(self) -> None:
        reader = self.reader()
        reader.listed = [
            Entry("a", "A", None),
            Entry("b", "B", None),
            Entry("c", "C", None),
        ]

        async def call(client: Client, tool: str, arguments: dict[str, object]) -> str:
            if arguments == {"document_id": "a"}:
                return json.dumps({"results": [{"content": "First."}]})
            raise RuntimeError("connection dropped")

        with (
            serving(MCPServer("readwise")),
            patch.object(HostedReader, "_call", staticmethod(call)),
        ):
            items = list(reader.items())
        self.assertEqual([item.key for item in items], ["a"])
        self.assertEqual((reader.errors, reader.failure), (2, State.UNREACHABLE))

    def test_a_read_whose_sign_in_was_refused_needs_permission(self) -> None:
        reader = self.reader()
        reader.listed = [Entry("a", "A", None), Entry("b", "B", None)]
        with failing(OAuthFlowError("refused")):
            self.assertEqual(list(reader.items()), [])
        self.assertEqual((reader.errors, reader.failure), (2, State.NEEDS_PERMISSION))

    def test_connect_speaks_streamable_http_to_the_source_with_the_sign_in(
        self,
    ) -> None:
        stub = MCPServer("readwise")

        @stub.tool(name="ping")
        def ping() -> str:
            return "pong"

        seen: list[tuple[str, object]] = []

        def transport(url: str, *, http_client: object) -> MCPServer:
            seen.append((url, http_client))
            return stub

        reader = self.reader()
        auth = reader._auth()

        async def work(client: Client) -> str:
            return await HostedReader._call(client, "ping", {})

        with patch("mcp.client.streamable_http.streamable_http_client", transport):
            self.assertEqual(reader._run(auth, work), "pong")
        [(url, http)] = seen
        self.assertEqual(url, "https://mcp2.readwise.io/mcp")
        self.assertIsInstance(http, httpx2.AsyncClient)
        self.assertIs(http.auth, auth)  # type: ignore[attr-defined]
        self.assertTrue(http.is_closed)  # type: ignore[attr-defined]

    def test_readwise_reads_one_document_by_its_id(self) -> None:
        self.assertEqual(Readwise().reading("d1"), {"document_id": "d1"})


class VendorReasonTest(LoreTestCase):
    def test_an_error_that_is_both_cause_and_context_is_read_once(self) -> None:
        try:
            try:
                raise ValueError("inner")
            except ValueError as inner:
                raise RuntimeError("outer") from inner
        except RuntimeError as error:
            self.assertIs(error.__cause__, error.__context__)
            self.assertEqual(sources_module._vendor_reason(error), "")

    def test_an_unread_streamed_refusal_says_nothing(self) -> None:
        class Body(httpx2.AsyncByteStream):
            async def __aiter__(self) -> AsyncIterator[bytes]:
                yield b"never read"

        request = httpx2.Request("GET", "https://app.example/mcp")
        response = httpx2.Response(500, request=request, stream=Body())
        error = httpx2.HTTPStatusError("500", request=request, response=response)
        self.assertEqual(sources_module._vendor_reason(error), "")


class SynthesisRemoveTest(LoreTestCase):
    def memory(self, path: Path) -> Memory:
        return Memory(
            id=1,
            source="automation",
            origin="automation",
            title=path.stem,
            content="",
            project="",
            status=Status.PRIVATE,
            source_path=str(path),
            updated_at="",
        )

    def topic(self, name: str) -> Path:
        folder = self.lore_home / "memories"
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / name
        path.write_text("# topic\n", encoding="utf-8")
        return path

    def test_removing_a_topic_without_an_index_writes_no_index(self) -> None:
        path = self.topic("deploys.md")
        Synthesis().remove(self.memory(path))
        self.assertFalse(path.exists())
        self.assertFalse((path.parent / "INDEX.md").exists())

    def test_an_index_that_never_named_the_topic_is_left_byte_for_byte(self) -> None:
        path = self.topic("deploys.md")
        index = path.parent / "INDEX.md"
        body = "- other.md: something else\n- old/deploys.md: another folder\n"
        index.write_text(body, encoding="utf-8")
        os.utime(index, ns=(1_000_000_000, 1_000_000_000))
        Synthesis().remove(self.memory(path))
        self.assertFalse(path.exists())
        self.assertEqual(index.read_text(encoding="utf-8"), body)
        # Not rewritten at all: a sync watching INDEX.md sees no change.
        self.assertEqual(index.stat().st_mtime_ns, 1_000_000_000)
