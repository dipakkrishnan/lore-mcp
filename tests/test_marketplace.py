"""Tests for lore/marketplace.py (XC-036): the store lists itself by saying so
in its own discover, and the public list is read straight from the registry
file. No test makes a real network call or runs wrangler."""

from __future__ import annotations

import http.client
import json
import subprocess
import sys
import unittest
from io import StringIO
from pathlib import Path
from unittest.mock import Mock, patch

from helpers import LoreTestCase

from lore import blueprint, cli, deploy, marketplace
from lore.store import Store

NODE = "https://lore.example.workers.dev/mcp"
WRONG_SHAPES: list[object] = [
    [],
    {"sellers": None},
    {"sellers": ["x"]},
    {"sellers": ["x", {"node": NODE}]},
    {"sellers": {"k": {"node": NODE}}},
    {"sellers": "x"},
    "x",
]


class MarketplaceTest(LoreTestCase):
    def setUp(self) -> None:
        super().setUp()
        with Store() as store:
            store.set_setting("node_url", NODE)
            store.set_setting("node_selling", True)
        self.file = Path(self.tmp.name) / "marketplace.json"
        self.on_file(False)
        env = patch.dict("os.environ", {"LORE_MARKETPLACE_URL": self.file.as_uri()})
        env.start()
        self.addCleanup(env.stop)
        self.push = Mock(return_value=0)

    def market(self) -> marketplace.Marketplace:
        return marketplace.Marketplace(self.push)

    def on_file(self, listed: bool) -> None:
        sellers = [{"node": NODE}] if listed else [{"node": "https://other.dev/mcp"}]
        self.file.write_text(json.dumps({"sellers": sellers}))

    def pushed_name(self) -> str:
        with Store() as store:
            return store.setting(marketplace.NAME_SETTING, "")

    def test_a_damaged_blueprint_names_itself_and_lists_nothing(self) -> None:
        """BP-003: with no name passed, a damaged blueprint stops the listing with
        the file's path; a name passed lists as before."""
        path = blueprint.blueprint_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text('{"name": "Ada", ', encoding="utf-8")
        with self.assertRaises(ValueError) as refused:
            self.market().list()
        self.assertIn(str(path), str(refused.exception))
        self.assertIn("lore blueprint apply", str(refused.exception))
        self.assertEqual(self.pushed_name(), "")
        self.push.assert_not_called()
        self.market().list("Ada")
        self.assertEqual(self.pushed_name(), "Ada")

    def test_needs_an_open_store(self) -> None:
        with Store() as store:
            store.set_setting("node_url", None)
        with self.assertRaisesRegex(ValueError, "open your store"):
            self.market()

    def test_a_store_online_only_for_agents_is_not_listed(self) -> None:
        # XC-069: nothing is for sale there, so there is nothing to list; what
        # it says about itself, and taking it off the list, still work.
        with Store() as store:
            store.set_setting(deploy.SELLING_SETTING, False)
        market = self.market()
        with self.assertRaisesRegex(ValueError, "open your store for sale"):
            market.list("Ada")
        self.assertEqual(self.pushed_name(), "")
        self.on_file(True)
        self.assertEqual(
            market.status(), marketplace.Listing(state="pending", action="delist")
        )
        self.assertEqual(
            market.delist(), marketplace.Listing(state="pending", action="delist")
        )

    def test_status_reads_the_file_and_the_switch(self) -> None:
        market = self.market()
        self.assertEqual(market.status(), marketplace.Listing(state="none"))
        market.name = "Ada"
        pending = market.status()
        self.assertEqual((pending.state, pending.action), ("pending", "list"))
        self.assertEqual(pending.url, market.request_url())
        self.on_file(True)
        self.assertEqual(market.status().state, "listed")
        market.name = ""
        self.assertEqual(market.status().action, "delist")

    def test_the_request_link_prefills_the_form(self) -> None:
        url = self.market().request_url()
        self.assertTrue(
            url.startswith(
                "https://github.com/dipakkrishnan/lore-marketplace/issues/new?"
            )
        )
        self.assertIn("template=listing.yml", url)
        self.assertIn("node=https%3A%2F%2Flore.example.workers.dev%2Fmcp", url)

    def test_an_unreadable_file_is_an_oserror(self) -> None:
        self.file.write_text("not json")
        with self.assertRaisesRegex(OSError, "public list"):
            self.market().status()

    def test_a_wrong_shaped_list_is_an_oserror(self) -> None:
        # XC-076: JSON that parses but is not {"sellers": [object, ...]}.
        for body in WRONG_SHAPES:
            with self.subTest(body=body):
                self.file.write_text(json.dumps(body))
                with self.assertRaisesRegex(OSError, "could not read the public list"):
                    self.market().status()

    def test_status_on_a_wrong_shaped_list_exits_cleanly(self) -> None:
        for body in WRONG_SHAPES:
            for flags in ([], ["--json"]):
                with self.subTest(body=body, flags=flags):
                    self.file.write_text(json.dumps(body))
                    out, err = StringIO(), StringIO()
                    with patch("sys.stdout", out), patch("sys.stderr", err):
                        code = cli.main(["marketplace", "status", *flags])
                    self.assertEqual(code, 1)
                    self.assertIn("could not read the public list", err.getvalue())
                    self.assertNotIn("Traceback", err.getvalue())
                    self.assertEqual(out.getvalue(), "")

    def test_the_status_command_prints_no_traceback(self) -> None:
        # The desktop Settings row runs this command in its own process.
        self.file.write_text(json.dumps({"sellers": None}))
        ran = subprocess.run(
            [sys.executable, "-m", "lore", "marketplace", "status", "--json"],
            capture_output=True,
            text=True,
            timeout=60,
        )
        self.assertEqual(ran.returncode, 1)
        self.assertIn("could not read the public list", ran.stderr)
        self.assertNotIn("Traceback", ran.stderr)
        self.assertEqual(ran.stdout, "")

    def test_sellers_that_are_all_objects_still_read(self) -> None:
        market = self.market()
        self.file.write_text(json.dumps({"sellers": []}))
        self.assertEqual(market.status(), marketplace.Listing(state="none"))
        others = [{"node": "https://other.dev/mcp"}, {"name": "no node"}]
        self.file.write_text(json.dumps({"sellers": [*others, {"node": NODE}]}))
        self.assertEqual(market.status().action, "delist")
        market.name = "Ada"
        self.assertEqual(market.status(), marketplace.Listing(state="listed"))

    def test_listing_pushes_the_setup_name(self) -> None:
        blueprint.blueprint_path().parent.mkdir(parents=True, exist_ok=True)
        blueprint.blueprint_path().write_text(json.dumps({"name": " A\x00da "}))
        listing = self.market().list()
        self.assertEqual(self.pushed_name(), "Ada")
        self.push.assert_called_once_with()
        self.assertEqual((listing.state, listing.action), ("pending", "list"))

    def test_a_name_is_needed_and_capped(self) -> None:
        with self.assertRaisesRegex(ValueError, "display name"):
            self.market().list()
        with self.assertRaisesRegex(ValueError, "over 80"):
            self.market().list("x" * 81)
        self.push.assert_not_called()

    def test_a_failed_push_keeps_the_old_switch(self) -> None:
        self.push.side_effect = ValueError("wrangler could not write")
        with self.assertRaisesRegex(ValueError, "wrangler"):
            self.market().list("Ada")
        self.assertEqual(self.pushed_name(), "")

    def test_delisting_switches_the_store_off(self) -> None:
        # XC-075: the entry stays in the file until the next daily refresh, so
        # the answer is "leaving", not "not listed".
        self.on_file(True)
        self.market().list("Ada")
        listing = self.market().delist()
        self.assertEqual(self.pushed_name(), "")
        self.assertEqual(listing, marketplace.Listing(state="pending", action="delist"))

    def test_listing_a_store_already_on_the_list_says_listed(self) -> None:
        # XC-075: Stay listed, or List right after Delist, sends no request link.
        self.on_file(True)
        market = self.market()
        self.assertEqual(market.delist().action, "delist")
        self.assertEqual(market.list("Ada"), marketplace.Listing(state="listed"))
        self.assertEqual(self.pushed_name(), "Ada")
        self.assertEqual(self.push.call_count, 2)

    def test_off_the_list_list_and_delist_answer_as_before(self) -> None:
        market = self.market()
        listing = market.list("Ada")
        self.assertEqual((listing.state, listing.action), ("pending", "list"))
        self.assertEqual(listing.url, market.request_url())
        self.assertEqual(market.delist(), marketplace.Listing(state="none"))

    def test_a_switch_that_landed_does_not_need_the_public_list(self) -> None:
        # XC-075: the push is not rolled back when the file cannot be read, so
        # the answer falls back to what the switch alone says.
        unreadable: list[object] = ["not json", *WRONG_SHAPES]
        self.file.unlink()
        listing = self.market().list("Ada")
        self.assertEqual(listing.url, self.market().request_url())
        self.assertEqual(self.market().delist(), marketplace.Listing(state="none"))
        for body in unreadable:
            with self.subTest(body=body):
                text = body if isinstance(body, str) else json.dumps(body)
                self.file.write_text(text)
                listing = self.market().list("Ada")
                self.assertEqual(listing.url, self.market().request_url())
                self.assertEqual(self.pushed_name(), "Ada")
                self.assertEqual(
                    self.market().delist(), marketplace.Listing(state="none")
                )
                self.assertEqual(self.pushed_name(), "")

    def test_a_read_that_breaks_off_after_the_switch_still_answers(self) -> None:
        # Not every failed read is an OSError (an HTTP body cut short is an
        # http.client.HTTPException); the switch landed either way.
        with patch.object(
            marketplace.Marketplace,
            "_on_file",
            side_effect=http.client.IncompleteRead(b""),
        ):
            listing = self.market().list("Ada")
            self.assertEqual(listing.url, self.market().request_url())
            self.assertEqual(self.market().delist(), marketplace.Listing(state="none"))

    def run_cli(self, *argv: str) -> tuple[int, str]:
        worker = self.store
        worker.mkdir(parents=True, exist_ok=True)
        (worker / "wrangler.jsonc").write_text("{}")
        out = StringIO()
        with (
            patch.object(cli, "_owner_action"),
            patch.object(cli, "push_job"),
            patch("sys.stdout", out),
        ):
            code = cli.main(["marketplace", *argv])
        return code, out.getvalue()

    def test_the_commands_print_what_the_public_list_says(self) -> None:
        self.on_file(True)
        code, out = self.run_cli("list", "--name", "Ada")
        self.assertEqual(code, 0)
        self.assertIn("Listed on the marketplace.", out)
        self.assertNotIn("issues/new", out)
        code, out = self.run_cli("delist")
        self.assertEqual(code, 0)
        self.assertIn("Leaving the marketplace at the next daily refresh.", out)

    def test_the_commands_exit_cleanly_when_the_list_cannot_be_read(self) -> None:
        self.file.unlink()
        code, out = self.run_cli("list", "--name", "Ada", "--json")
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out)["url"], self.market().request_url())
        code, out = self.run_cli("delist")
        self.assertEqual(code, 0)
        self.assertIn("Not listed.", out)

    def test_the_push_carries_the_listed_name(self) -> None:
        with Store() as store:
            sql = cli._push_sql([], store.answer_settings(), "Ada")
        self.assertIn("VALUES ('listed_name','Ada');", sql)

    def test_list_pushes_the_node_and_prints_only_json(self) -> None:
        worker = self.store
        worker.mkdir(parents=True)
        (worker / "wrangler.jsonc").write_text("{}")
        out = StringIO()
        with (
            patch.object(cli, "_owner_action"),
            patch.object(
                cli, "push_job", side_effect=lambda *_: print("✓ Pushed")
            ) as push_job,
            patch("sys.stdout", out),
        ):
            code = cli.main(["marketplace", "list", "--name", "Ada", "--json"])
        push_job.assert_called_once_with(worker, False)
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out.getvalue())["state"], "pending")

    def test_status_needs_no_attended_surface(self) -> None:
        out = StringIO()
        with patch("sys.stdout", out):
            code = cli.main(["marketplace", "status", "--json"])
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out.getvalue()), {"state": "none"})

    def test_listing_is_an_owner_action(self) -> None:
        err = StringIO()
        with patch("sys.stderr", err), patch("sys.stdin") as stdin:
            stdin.isatty.return_value = False
            code = cli.main(["marketplace", "list", "--name", "Ada"])
        self.assertEqual(code, 1)
        self.assertIn("attended terminal", err.getvalue())


if __name__ == "__main__":
    unittest.main()
