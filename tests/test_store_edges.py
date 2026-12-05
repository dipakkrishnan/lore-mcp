"""Tests for the edges of `lore.store` the main store tests leave alone.

A memory whose frontmatter says nothing about it still gets a gist from its prose;
`text_lines` keeps an empty text and a trailing line end from making lines; a
publication SQLite gave no id is refused rather than saved half-way; and a
collection keeps its name and price when the owner gives it a blank name or a
price that is not a number.
"""

from __future__ import annotations

import math
from types import SimpleNamespace
from unittest import mock

from helpers import LoreTestCase

from lore.store import Store, gist, text_lines


class GistWithoutADescriptionTest(LoreTestCase):
    """Frontmatter without a `description:` hands the gist to the body's prose."""

    def test_the_body_speaks_when_the_frontmatter_says_nothing_about_it(self) -> None:
        content = "---\nname: Leak me.\n---\n# Title\nBody first. Second."
        self.assertEqual(gist(content), "Body first.")


class TextLinesTest(LoreTestCase):
    """A text splits only where a line really ends."""

    def test_an_empty_text_has_no_lines(self) -> None:
        self.assertEqual(text_lines(""), [])

    def test_a_trailing_line_end_adds_no_empty_line(self) -> None:
        self.assertEqual(text_lines("a\nb\n"), ["a", "b"])

    def test_only_the_last_line_end_is_dropped(self) -> None:
        self.assertEqual(text_lines("a\n\n"), ["a", ""])

    def test_every_kind_of_line_end_splits(self) -> None:
        self.assertEqual(text_lines("a\r\nb\rc\nd"), ["a", "b", "c", "d"])

    def test_a_form_feed_is_not_a_line_end(self) -> None:
        self.assertEqual(text_lines("a\x0cb c"), ["a\x0cb c"])


class _NoRowId:
    """A connection that runs every statement but answers the publication insert
    with a cursor that carries no row id, as SQLite never should."""

    def __init__(self, db) -> None:
        self._db = db

    def execute(self, sql: str, *args):
        cursor = self._db.execute(sql, *args)
        if sql.lstrip().startswith("INSERT INTO publications"):
            return SimpleNamespace(lastrowid=None)
        return cursor

    def __getattr__(self, name: str):
        return getattr(self._db, name)


class PublicationWithoutAnIdTest(LoreTestCase):
    """A publication SQLite gives no id is an error, not a publication."""

    def test_no_row_id_raises_and_saves_nothing(self) -> None:
        memory = self.seed_memory("Source")
        with Store() as store:
            with mock.patch.object(store, "db", _NoRowId(store.db)):
                with self.assertRaisesRegex(OSError, "did not return an id"):
                    store.add_publication(
                        title="T",
                        topic="Ops",
                        content="Body.",
                        teaser="Tease.",
                        provenance=[memory],
                    )
        with Store() as store:
            self.assertEqual(store.list_publications(), [])


class CollectionRefusalsTest(LoreTestCase):
    """A blank name or a price that is not a number leaves a collection as it was."""

    def test_a_blank_name_is_refused(self) -> None:
        with Store() as store:
            collection = store.new_collection("Playbook")
            piece = store.add_to_collection(collection.id, "A", "text")
            with self.assertRaisesRegex(ValueError, "needs a name"):
                store.rename_collection(collection.id, "   ")
            self.assertEqual(store.collection(collection.id).title, "Playbook")
            self.assertEqual(store.get_publication(piece.public_id).topic, "Playbook")

    def test_a_price_that_is_not_a_number_zero_or_more_is_refused(self) -> None:
        with Store() as store:
            collection = store.new_collection()
            store.price_collection(collection.id, 4)
            for price in (-1.0, math.nan, math.inf, -math.inf):
                with self.subTest(price=price):
                    with self.assertRaisesRegex(ValueError, "zero or more"):
                        store.price_collection(collection.id, price)
                    self.assertEqual(store.collection(collection.id).price_usd, 4)
