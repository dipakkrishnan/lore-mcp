"""Tests for `lore.cli` — every command an owner can actually type.

Two properties are load-bearing across the whole file: no command in here can
disclose anything (only a publication does that), and a command that fails does
so with an exit code and a message rather than a traceback.
"""

from __future__ import annotations

import argparse
import io
import json
import os
import re
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from contextlib import contextmanager, redirect_stderr, redirect_stdout
from datetime import datetime, timedelta, timezone
from io import StringIO
from pathlib import Path
from typing import Iterator
from unittest.mock import MagicMock, patch

from helpers import LoreTestCase, blueprint_input, captured

from lore import automation, blueprint, cli, feedback
from lore import capture as capture_module
from lore import deploy as deploy_module
from lore import sources as sources_module
from lore.cloudflare import Account
from lore.store import (
    AnswerSettings,
    JobKind,
    JobStatus,
    PublicationKind,
    Status,
    Store,
)


def write_launch_key(path: Path, text: str) -> None:
    """Write a key file the way the desktop app does: the owner's, readable by no one else."""
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    path.parent.chmod(0o700)
    path.touch(mode=0o600)
    path.write_text(text, encoding="utf-8")


@contextmanager
def desktop_stdin(text: str) -> Iterator[None]:
    """Stand in for Electron main piping a decision with its launch key."""
    with tempfile.TemporaryDirectory() as directory:
        write_launch_key(Path(directory) / "attended.d/launch", "1\nlaunch-key\n")
        with (
            patch.object(cli, "attended_folder", return_value=Path(directory)),
            patch.dict(os.environ, {"LORE_ATTENDED_KEY": "launch-key"}),
            patch.object(sys, "stdin", StringIO(text)),
        ):
            yield


class ParserTest(unittest.TestCase):
    def test_unknown_values_are_refused_by_the_parser(self) -> None:
        for argv in (
            ["review", "--status", "external"],
            ["review", "--all", "external"],
            ["serve", "--transport", "grpc"],
            ["sync", "--source", "notion"],
            ["sources", "add"],  # a folder is required
            ["sources", "choices"],  # an app is required
            ["sources", "remove", "folder-1"],  # keep or delete must be chosen
            ["sources", "remove", "folder-1", "--keep", "--delete"],
            ["publication", "extras"],  # a subcommand is required
            ["node"],  # `node` alone does nothing; a subcommand is required
            ["answer"],
            ["telemetry"],
        ):
            with self.subTest(argv=argv):
                with captured(), patch.object(sys, "stderr", StringIO()):
                    with self.assertRaises(SystemExit):
                        cli.parser().parse_args(argv)


class MainDispatchTest(LoreTestCase):
    def test_every_command_routes_to_its_handler(self) -> None:
        for argv, target, expected_args in (
            (["setup", "--yes"], "setup", (True,)),
            (
                ["sync", "--source", "codex", "--source", "claude"],
                "sync",
                ({"codex", "claude"},),
            ),
            (["sync"], "sync", (None,)),
            (["review", "a", "b"], "review", ("a b", "private", 0, None)),
            (
                ["review", "--status", "private", "--all", "discarded"],
                "review",
                ("", "private", 0, "discarded"),
            ),
            (["search", "a", "--limit", "5"], "search", ("a", None, 5, False, None)),
            (
                ["search", "--source", "substack"],
                "search",
                ("", None, 20, False, "substack"),
            ),
            (["profile", "p.json"], "profile", ("p.json", True)),
            (["profile", "p.json", "--no-schedule"], "profile", ("p.json", False)),
            (["capture", "apply", "-"], "capture_apply", ("-",)),
            (["status"], "status", ()),
            (["help"], "manual", ()),
            (["bids", "match"], "bids_match", ()),
            (["price", "2"], "price", (2.0,)),
            (["price"], "price", (None,)),
            (["answer", "on", "p.txt", "2"], "answer_enable", ("p.txt", 2.0)),
            (["answer", "off"], "answer_disable", ()),
            (["telemetry", "on"], "telemetry_set", (True,)),
            (["telemetry", "off"], "telemetry_set", (False,)),
            (["telemetry", "status"], "telemetry_status", ()),
            (["blueprint", "apply", "f.json"], "blueprint_apply", ("f.json",)),
            (["blueprint", "show"], "blueprint_show", ()),
            (["blueprint"], "blueprint_show", ()),
            (["publication", "review", "c.json"], "publication_apply", ("c.json",)),
            (["publication", "list"], "publication_list", ()),
            (["publication"], "publication_list", ()),
            (["publication", "draft", "-"], "publication_draft", ("-",)),
            (["publication", "candidates"], "publication_candidates", ()),
            (["publication", "decide"], "publication_decide", ()),
            (["publication", "extras", "draft", "-"], "extras_draft", ("-",)),
            (["publication", "extras", "candidates"], "extras_candidates", ()),
            (["publication", "extras", "review"], "extras_review", ()),
            (["publication", "extras", "decide"], "extras_decide", ()),
            (["publication", "revoke", "7"], "publication_revoke", (7,)),
            (["publication", "reapprove", "7"], "publication_reapprove", ([7],)),
            (
                ["publication", "reapprove", "7", "8"],
                "publication_reapprove",
                ([7, 8],),
            ),
            (
                [
                    "report-feedback",
                    "--title",
                    "T",
                    "--email",
                    "e@x.com",
                    "--description",
                    "D",
                    "--json",
                ],
                "report_feedback",
                ("T", "e@x.com", "D", None, True),
            ),
        ):
            with self.subTest(argv=argv):
                with patch.object(cli, target, return_value=0) as handler:
                    self.assertEqual(cli.main(argv), 0)
                self.assertEqual(handler.call_args.args, expected_args)

    def test_serve_forwards_the_transport_arguments(self) -> None:
        with patch("lore.mcp.main", return_value=0) as serve:
            self.assertEqual(cli.main(["serve", "--port", "9001"]), 0)
        self.assertEqual(
            serve.call_args.args[0],
            ["--transport", "stdio", "--host", "127.0.0.1", "--port", "9001"],
        )
        with patch("lore.mcp.main", return_value=0) as serve:
            cli.main(["serve", "--token", "abc"])
        self.assertIn("--token", serve.call_args.args[0])

    def test_push_forwards_the_worker_directory_and_target(self) -> None:
        with patch.object(cli, "push", return_value=0) as push:
            self.assertEqual(cli.main(["push", "--local"]), 0)
        self.assertTrue(push.call_args.kwargs["local"])
        with patch.object(cli, "push", return_value=0) as push:
            cli.main(["push", "--worker-dir", "lore/node"])
        self.assertEqual(push.call_args.args, ("lore/node",))
        self.assertFalse(push.call_args.kwargs["local"])

    def test_node_sales_prints_the_ledger_as_json_or_text(self) -> None:
        row = {
            "kind": "publication",
            "item_id": "0000000000000000fcdb4b42",
            "title": "A",
            "price_usd": 0.01,
            "network": "eip155:84532",
            "payer": "0xpayer",
            "tx": "0xtx",
            "sold_at": "2026-09-02T18:00:00Z",
        }
        rows = [deploy_module.Sale(**row)]
        with patch("lore.deploy.sales", return_value=rows), captured() as output:
            self.assertEqual(cli.main(["node", "sales", "--json"]), 0)
        self.assertEqual(json.loads(output.getvalue()), [row | {"refund_owed": False}])
        with patch("lore.deploy.sales", return_value=rows), captured() as output:
            self.assertEqual(cli.main(["node", "sales"]), 0)
        self.assertIn("1 sale · $0.01", output.getvalue())
        self.assertIn("2026-09-02  $0.01  A", output.getvalue())
        owed = [deploy_module.Sale(**row | {"kind": "answer", "refund_owed": True})]
        with patch("lore.deploy.sales", return_value=owed), captured() as output:
            self.assertEqual(cli.main(["node", "sales"]), 0)
        self.assertIn("(refund owed to 0xpayer)", output.getvalue())
        free = row | {"price_usd": 0, "network": "free", "payer": "", "tx": "free_1"}
        rows = [deploy_module.Sale(**free), deploy_module.Sale(**row)]
        with patch("lore.deploy.sales", return_value=rows), captured() as output:
            self.assertEqual(cli.main(["node", "sales"]), 0)
        self.assertIn("1 sale · $0.01 · 1 free copy", output.getvalue())
        self.assertIn("2026-09-02    free  A", output.getvalue())
        self.assertNotIn("refund owed", output.getvalue())

    def test_node_sales_shows_prices_below_a_cent(self) -> None:
        row = {
            "kind": "publication",
            "item_id": "0000000000000000fcdb4b42",
            "title": "A",
            "price_usd": 0.001,
            "network": "eip155:84532",
            "payer": "0xpayer",
            "tx": "0xtx",
            "sold_at": "2026-09-02T18:00:00Z",
        }
        rows = [deploy_module.Sale(**row | {"tx": f"0xtx{n}"}) for n in range(3)]
        with patch("lore.deploy.sales", return_value=rows), captured() as output:
            self.assertEqual(cli.main(["node", "sales"]), 0)
        self.assertIn("3 sales · $0.003", output.getvalue())
        self.assertIn("2026-09-02  $0.001  A", output.getvalue())

    def test_node_views_prints_counts_as_json(self) -> None:
        rows = [deploy_module.PageViews(item_id="0000000000000000fcdb4b42", views=7)]
        with patch("lore.deploy.views", return_value=rows), captured() as output:
            self.assertEqual(cli.main(["node", "views", "--json"]), 0)
        self.assertEqual(
            json.loads(output.getvalue()),
            [{"item_id": "0000000000000000fcdb4b42", "views": 7}],
        )

    def test_node_deploy_forwards_the_wallet_and_the_network(self) -> None:
        with patch("lore.deploy.deploy", return_value=0) as deploy:
            self.assertEqual(cli.main(["node", "deploy", "--wallet", "0x1"]), 0)
        self.assertEqual(deploy.call_args.args, ("0x1", None))
        with patch("lore.deploy.deploy", return_value=0) as deploy:
            self.assertEqual(cli.main(["node", "deploy", "--network", "real"]), 0)
        self.assertEqual(deploy.call_args.args, (None, "real"))
        self.assertEqual(deploy.call_args.kwargs, {"inbox_only": False})

    def test_node_deploy_inbox_only_needs_nothing_else_and_opens_no_store(
        self,
    ) -> None:
        # XC-069: online for the owner's agents; the store.opened event waits
        # for the deploy that puts something on sale, and store.online says so (XC-085).
        with (
            patch("lore.deploy.deploy", return_value=0) as deploy,
            patch("lore.usage.record") as record,
        ):
            self.assertEqual(cli.main(["node", "deploy", "--inbox-only"]), 0)
        self.assertEqual(deploy.call_args.args, (None, None))
        self.assertEqual(deploy.call_args.kwargs, {"inbox_only": True})
        record.assert_called_once_with("store.online")

    def test_node_deploy_remembers_the_account_chosen_before_deploying(self) -> None:
        account = "f" * 32
        with patch("lore.deploy.deploy", return_value=0):
            self.assertEqual(
                cli.main(["node", "deploy", "--inbox-only", "--account", account]), 0
            )
        with Store() as store:
            self.assertEqual(store.setting(deploy_module.ACCOUNT_SETTING), account)

    def test_a_store_failure_is_one_plain_line(self) -> None:
        failed = deploy_module.StoreFailed(
            "email_unverified", deploy_module.VERIFY_EMAIL, "all of it\nover lines"
        )
        with (
            patch("lore.deploy.deploy", side_effect=failed),
            redirect_stderr(StringIO()) as said,
        ):
            self.assertEqual(cli.main(["node", "deploy", "--inbox-only"]), 1)
        self.assertEqual(said.getvalue(), f"lore: {deploy_module.VERIFY_EMAIL}\n")

    def test_node_accounts_lists_them_as_json(self) -> None:
        found = [Account(id="a" * 32, name="Ada's Account")]
        with patch("lore.deploy.accounts", return_value=found), captured() as output:
            self.assertEqual(cli.main(["node", "accounts", "--json"]), 0)
        self.assertEqual(
            json.loads(output.getvalue()), [{"id": "a" * 32, "name": "Ada's Account"}]
        )

    def test_status_says_a_store_online_for_agents_sells_nothing(self) -> None:
        with Store() as store:
            store.set_setting("node_url", "https://lore.example.workers.dev/mcp")
            store.set_setting("node_selling", True)
            store.set_setting(deploy_module.SELLING_SETTING, False)
        with captured() as output:
            cli.status()
        text = output.getvalue()
        self.assertIn("Node (last deploy): https://lore.example.workers.dev/mcp", text)
        self.assertIn("Online for your agents; nothing is for sale.", text)
        self.assertIn("0 active publications\n", text)
        self.assertNotIn("externally usable", text)
        self.assertIn("lore node deploy --wallet", text)

    def test_node_secret_reads_the_value_from_an_attended_stdin_only(self) -> None:
        with (
            patch("lore.deploy.secret", return_value=0) as secret,
            desktop_stdin("key-id\n"),
        ):
            self.assertEqual(cli.main(["node", "secret", "CDP_API_KEY_ID"]), 0)
        self.assertEqual(secret.call_args.args, ("CDP_API_KEY_ID", "key-id"))
        with (
            patch("lore.deploy.secret", return_value=0) as secret,
            patch.object(sys, "stdin", StringIO("key-id\n")),
            patch.object(cli, "_interactive", return_value=False),
            patch("sys.stderr", new_callable=StringIO) as stderr,
        ):
            self.assertEqual(cli.main(["node", "secret", "CDP_API_KEY_ID"]), 1)
        self.assertIn("attended terminal or the Lore desktop app", stderr.getvalue())
        secret.assert_not_called()

    def test_node_secret_hides_a_typed_value_in_a_terminal(self) -> None:
        """MON-006: provider API keys are typed here, so they are never echoed."""
        with (
            patch("lore.deploy.secret", return_value=0) as secret,
            patch.object(cli, "_interactive", return_value=True),
            patch.object(sys.stdin, "isatty", return_value=True),
            patch("getpass.getpass", return_value=" sk-ant \n") as hidden,
        ):
            self.assertEqual(cli.main(["node", "secret", "ANTHROPIC_API_KEY"]), 0)
        hidden.assert_called_once()
        self.assertEqual(secret.call_args.args, ("ANTHROPIC_API_KEY", "sk-ant"))

    def test_node_secrets_lists_names_without_owner_gate(self) -> None:
        names = ["ANTHROPIC_API_KEY", "LORE_WALLET"]
        with (
            patch("lore.deploy.secret_names", return_value=names),
            patch.object(cli, "_interactive", return_value=False),
            captured() as output,
        ):
            self.assertEqual(cli.main(["node", "secrets"]), 0)
        self.assertEqual(output.getvalue().split(), names)
        with (
            patch("lore.deploy.secret_names", return_value=names),
            captured() as output,
        ):
            self.assertEqual(cli.main(["node", "secrets", "--json"]), 0)
        self.assertEqual(json.loads(output.getvalue()), names)

    def test_no_command_falls_back_to_status_when_not_interactive(self) -> None:
        with (
            patch.object(sys.stdin, "isatty", return_value=False),
            captured() as output,
        ):
            self.assertEqual(cli.main([]), 0)
        self.assertIn("Library", output.getvalue())

    def test_no_command_opens_the_dashboard_on_a_terminal(self) -> None:
        with (
            patch.object(sys.stdin, "isatty", return_value=True),
            patch("sys.stdout.isatty", return_value=True),
            patch.object(cli, "dashboard", return_value=0) as dashboard,
        ):
            self.assertEqual(cli.main([]), 0)
        dashboard.assert_called_once()

    def test_an_interrupt_exits_130_rather_than_a_traceback(self) -> None:
        for error in (KeyboardInterrupt, EOFError):
            with self.subTest(error=error.__name__):
                with (
                    patch.object(cli, "status", side_effect=error),
                    captured() as output,
                ):
                    self.assertEqual(cli.main(["status"]), 130)
                self.assertIn("Cancelled", output.getvalue())

    def test_an_expected_failure_exits_1_with_a_message_on_stderr(self) -> None:
        for error in (ValueError("bad price"), OSError("disk gone")):
            with self.subTest(error=error):
                errors = StringIO()
                with (
                    patch.object(cli, "status", side_effect=error),
                    patch.object(sys, "stderr", errors),
                ):
                    self.assertEqual(cli.main(["status"]), 1)
                self.assertIn(f"lore: {error}", errors.getvalue())

    def test_an_unexpected_failure_is_not_swallowed(self) -> None:
        # Only OSError and ValueError are owner-facing conditions; anything else
        # is a bug, and hiding it behind exit 1 would make it unreportable.
        with patch.object(cli, "status", side_effect=RuntimeError("boom")):
            with self.assertRaises(RuntimeError):
                cli.main(["status"])


class SetupTest(LoreTestCase):
    def test_setup_imports_then_hands_off_to_the_agent(self) -> None:
        memory = self.codex_home / "memories/MEMORY.md"
        memory.parent.mkdir(parents=True)
        memory.write_text("# Preference\n\nKeep setup short.")

        with captured() as output:
            self.assertEqual(cli.setup(True), 0)

        text = output.getvalue()
        self.assertIn("Imported 1 candidate memories", text)
        self.assertIn("Onboard me to Lore", text)
        # Session transcripts are the thing owners fear most; say so up front.
        self.assertIn("Session transcripts stay untouched", text)
        automation_dir = self.lore_home / "automation"
        self.assertEqual(oct(automation_dir.stat().st_mode)[-3:], "700")
        with Store() as store:
            self.assertEqual(store.setting("sources"), ["codex"])

    def test_setup_asks_before_enabling_each_detected_source(self) -> None:
        (self.codex_home / "memories").mkdir(parents=True)
        (self.codex_home / "memories/MEMORY.md").write_text("# C\n\ncodex lesson")
        (self.claude_home / "projects/demo/memory").mkdir(parents=True)
        (self.claude_home / "projects/demo/memory/m.md").write_text(
            "# D\n\nclaude lesson"
        )

        with (
            patch.object(cli, "confirm", side_effect=[True, False]),
            captured() as output,
        ):
            self.assertEqual(cli.setup(), 0)
        self.assertIn("Imported 1 candidate memories", output.getvalue())
        with Store() as store:
            self.assertEqual(store.setting("sources"), ["codex"])

    def test_a_source_that_is_not_installed_is_reported_not_offered(self) -> None:
        with patch.object(cli, "confirm") as confirm, captured() as output:
            self.assertEqual(cli.setup(), 0)
        confirm.assert_not_called()
        self.assertIn("not found", output.getvalue())
        # Synthesis is not a detected agent; it must not appear in the list.
        self.assertNotIn("Synthesis", output.getvalue())


class SourcesCommandTest(LoreTestCase):
    def folder(self, count: int = 3) -> Path:
        root = Path(self.tmp.name) / "notes"
        root.mkdir()
        for index in range(count):
            (root / f"note-{index}.md").write_text(
                f"# Note {index}\n\nA lesson long enough to be worth keeping."
            )
        return root

    def json_command(self, *argv: str) -> object:
        with captured() as output:
            self.assertEqual(cli.main([*argv, "--json"]), 0)
        return json.loads(output.getvalue())

    def test_a_folder_can_be_previewed_added_read_listed_and_removed(self) -> None:
        root = self.folder()
        preview = self.json_command("sources", "preview", "--folder", str(root))
        self.assertEqual(preview["count"], 3)
        self.assertEqual(preview["skipped"], 0)
        self.assertEqual(preview["state"], "connected")

        added = self.json_command(
            "sources", "add", "--folder", str(root), "--label", "Notes"
        )
        self.assertEqual(added["label"], "Notes")
        self.assertEqual(added["imported"], 3)
        self.assertEqual(added["state"], "connected")

        listed = self.json_command("sources", "list")
        self.assertEqual([entry["name"] for entry in listed], [added["name"]])

        read = self.json_command("sources", "read", str(added["name"]))
        self.assertEqual(
            read,
            [
                {
                    "name": added["name"],
                    "label": "Notes",
                    "connector": None,
                    "app": None,
                    "added": 0,
                    "updated": 0,
                    "unchanged": 3,
                    "removed": 0,
                    "errors": 0,
                    "state": "connected",
                }
            ],
        )

        removed = self.json_command("sources", "remove", str(added["name"]), "--delete")
        self.assertEqual(
            removed,
            {
                "name": added["name"],
                "removed": True,
                "memories": {"deleted": 3, "kept": 0},
            },
        )
        with Store() as store:
            self.assertEqual(store.counts()["private"], 0)

    def test_the_text_output_names_every_state(self) -> None:
        root = self.folder(1)
        (self.codex_home / "memories").mkdir(parents=True)
        with captured() as output:
            self.assertEqual(cli.main(["sources", "add", "--folder", str(root)]), 0)
            self.assertEqual(cli.main(["sources", "list"]), 0)
        text = output.getvalue()
        self.assertIn("connected", text)
        self.assertIn("off", text)
        self.assertIn("1 imported", text)

    def test_a_bad_source_argument_exits_two_with_one_line(self) -> None:
        for argv in (
            ["sources", "add", "--folder", str(Path(self.tmp.name) / "gone")],
            ["sources", "remove", "codex", "--keep"],
            ["sources", "remove", "folder-0", "--keep"],
            ["sources", "read", "nope"],
        ):
            with self.subTest(argv=argv):
                with captured(), patch("sys.stderr", new_callable=StringIO) as stderr:
                    self.assertEqual(cli.main(argv), 2)
                self.assertEqual(len(stderr.getvalue().splitlines()), 1)
                self.assertTrue(stderr.getvalue().startswith("lore: "))

    @contextmanager
    def connecting(self) -> Iterator[MagicMock]:
        """Stand in for the registry, so a case sees only what the parser sent."""
        connected = {
            "name": "obsidian-1",
            "label": "Obsidian",
            "state": "connected",
            "imported": 0,
            "enabled": True,
        }
        with patch.object(
            sources_module.Registry, "connect", return_value=connected
        ) as connect:
            yield connect

    def test_connect_takes_its_locator_after_options_and_a_double_dash(self) -> None:
        # The desktop app sends the fourth shape. Older argparse gives up on the
        # optional locator as soon as an option follows the app, so each of
        # these has to hold on the lowest Python `pyproject.toml` allows.
        for tail, locator, replacing in (
            (["/vault"], "/vault", None),
            (["--", "/vault"], "/vault", None),
            (["--json", "--", "/vault"], "/vault", None),
            (["--replace", "old", "--json", "--", "/vault"], "/vault", "old"),
            (["--json", "/vault"], "/vault", None),
            (["--json", "--", "-vault"], "-vault", None),
            (["--json"], "", None),
        ):
            with self.subTest(tail=tail), self.connecting() as connect, captured():
                self.assertEqual(cli.main(["sources", "connect", "obsidian", *tail]), 0)
                connect.assert_called_once()
                self.assertEqual(connect.call_args.args, ("obsidian", locator))
                self.assertEqual(connect.call_args.kwargs["replacing"], replacing)

    def test_connect_recovers_a_locator_the_parser_left_over(self) -> None:
        # What older argparse hands back, replayed so the recovery is exercised
        # on every Python rather than only on the ones that need it.
        for extra in (["--", "/vault"], ["/vault"], ["--", "-vault"]):
            stranded = argparse.Namespace(
                command="sources",
                sources_command="connect",
                connector="obsidian",
                locator="",
                replace=None,
                json=True,
            )
            with (
                self.subTest(extra=extra),
                patch.object(
                    argparse.ArgumentParser,
                    "parse_known_args",
                    return_value=(stranded, list(extra)),
                ),
                self.connecting() as connect,
                captured(),
            ):
                self.assertEqual(cli.main(["ignored"]), 0)
                self.assertEqual(connect.call_args.args, ("obsidian", extra[-1]))

    def test_connect_still_refuses_what_is_not_one_locator(self) -> None:
        for argv in (
            ["sources", "connect", "obsidian", "--bogus"],
            ["sources", "connect", "obsidian", "--json", "--bogus"],
            ["sources", "connect", "obsidian", "--", "/vault", "/other"],
            ["sources", "connect", "obsidian", "/vault", "--json", "--", "/other"],
            ["sources", "list", "extra"],
            ["status", "--", "extra"],
        ):
            with (
                self.subTest(argv=argv),
                self.connecting() as connect,
                captured(),
                patch.object(sys, "stderr", StringIO()),
            ):
                with self.assertRaises(SystemExit) as refused:
                    cli.main(argv)
                self.assertEqual(refused.exception.code, 2)
                # An empty locator means the current folder to a folder reader.
                connect.assert_not_called()


APPROVAL_LINE = (Path(__file__).parent / "fixtures" / "approval-line.txt").read_text()


class ApprovalLineTest(LoreTestCase):
    """XC-057: the line the desktop opens the approval page from, emitted as the CLI
    prints it. app/desktop/test/unit/app.test.cjs parses the same fixture."""

    url = APPROVAL_LINE.split(": ", 1)[1]

    def connect(self, sign_in) -> tuple[int, str, str]:  # type: ignore[no-untyped-def]
        from fixtures.granola import Granola
        from test_hosted import serving

        out, err = StringIO(), StringIO()
        with (
            serving(Granola().server),
            patch.object(sources_module.HostedReader, "sign_in", sign_in),
            redirect_stdout(out),
            redirect_stderr(err),
        ):
            code = cli.main(["sources", "connect", "granola", "--json"])
        return code, out.getvalue(), err.getvalue()

    def test_connecting_a_hosted_app_prints_the_approval_line_on_stderr_and_json_on_stdout(
        self,
    ) -> None:
        def sign_in(reader: object, show) -> bool:  # type: ignore[no-untyped-def]
            show(self.url)
            return True

        code, out, err = self.connect(sign_in)
        self.assertEqual(code, 0, err)
        self.assertEqual(err, APPROVAL_LINE + "\n")
        (line,) = out.splitlines()
        self.assertEqual(json.loads(line)["connector"], "granola")
        self.assertNotIn("Approve", out)
        self.assertNotIn("{", err)

    def test_the_approval_line_is_flushed_before_the_wait(self) -> None:
        raw = io.BytesIO()
        # Buffered like a pipe to the desktop: nothing reaches `raw` until a flush.
        stream = io.TextIOWrapper(raw, encoding="utf-8", write_through=False)
        seen: list[bytes] = []

        def sign_in(reader: object, show) -> bool:  # type: ignore[no-untyped-def]
            show(self.url)
            seen.append(raw.getvalue())  # the CLI now blocks on the loopback
            return True

        from fixtures.granola import Granola
        from test_hosted import serving

        with (
            serving(Granola().server),
            patch.object(sources_module.HostedReader, "sign_in", sign_in),
            captured(),
            patch.object(sys, "stderr", stream),
        ):
            self.assertEqual(cli.main(["sources", "connect", "granola", "--json"]), 0)
        self.assertEqual(seen, [(APPROVAL_LINE + "\n").encode()])

    def test_a_refused_sign_in_leaves_one_lore_line_and_exit_2(self) -> None:
        def sign_in(reader: object, show) -> bool:  # type: ignore[no-untyped-def]
            raise sources_module.SourceError("Granola didn't let Lore in. Try again.")

        code, out, err = self.connect(sign_in)
        self.assertEqual(code, 2)
        self.assertEqual(
            err.splitlines()[-1], "lore: Granola didn't let Lore in. Try again."
        )
        self.assertEqual(out, "")


class ChoicesTest(LoreTestCase):
    """CAP-022, F-obs-01: what `lore sources choices obsidian` prints."""

    def choices(self, *flags: str) -> tuple[int, str]:
        with captured() as out:
            code = cli.main(["sources", "choices", "obsidian", *flags])
        return code, out.getvalue()

    def test_choices_prints_the_vaults_or_an_empty_list(self) -> None:
        home = Path(self.tmp.name) / "obsidian"
        with patch.dict(os.environ, {"OBSIDIAN_HOME": str(home)}):
            self.assertEqual(self.choices("--json"), (0, "[]\n"))
            home.mkdir()
            work, notes = Path(self.tmp.name) / "Work", Path(self.tmp.name) / "Notes"
            work.mkdir()
            notes.mkdir()
            (home / "obsidian.json").write_text(
                json.dumps(
                    {
                        "vaults": {
                            "a": {"path": str(work)},
                            "b": {"path": str(notes), "open": True},
                        }
                    }
                )
            )
            code, out = self.choices("--json")
            self.assertEqual(code, 0)
            self.assertEqual(
                json.loads(out),
                [
                    {"label": "Notes", "locator": str(notes.resolve()), "open": True},
                    {"label": "Work", "locator": str(work.resolve()), "open": False},
                ],
            )
            code, out = self.choices()
        self.assertEqual(
            out.splitlines(),
            [f"  {'Notes':<20} {notes.resolve()}", f"  {'Work':<20} {work.resolve()}"],
        )


class SupportedPythonTest(unittest.TestCase):
    def test_ci_runs_this_file_on_the_lowest_python_the_package_allows(self) -> None:
        # `python-floor.yml` is what makes the cases above mean "every supported
        # Python"; it only does while it names the floor `pyproject.toml` declares.
        root = Path(__file__).resolve().parents[1]
        declared = re.search(
            r'^requires-python = ">=(\d+\.\d+)"$',
            (root / "pyproject.toml").read_text(encoding="utf-8"),
            re.MULTILINE,
        )
        assert declared is not None
        workflow = (root / ".github/workflows/python-floor.yml").read_text(
            encoding="utf-8"
        )
        self.assertIn(f"--python {declared.group(1)} ", workflow)
        self.assertIn("-p test_cli.py", workflow)


class SyncTest(LoreTestCase):
    def test_sync_reports_per_source_counts(self) -> None:
        (self.codex_home / "memories").mkdir(parents=True)
        (self.codex_home / "memories/MEMORY.md").write_text("# C\n\ncodex lesson")
        with captured() as output:
            self.assertEqual(cli.sync({"codex"}), 0)
        self.assertIn("codex", output.getvalue())
        self.assertIn("1 added", output.getvalue())

    def test_sync_without_names_uses_the_configured_sources_plus_synthesis(
        self,
    ) -> None:
        # Synthesis output is always re-imported: the owner never opted into a
        # source they did not configure, they opted into their own library.
        with Store() as store:
            store.set_setting("sources", ["codex"])
        with patch("lore.cli.Registry.scan", return_value={}) as scan:
            self.assertEqual(cli.sync(), 0)
        self.assertEqual(scan.call_args.args[0], {"codex", "automation"})

    def test_sync_also_refreshes_the_folders_the_owner_connected(self) -> None:
        root = Path(self.tmp.name) / "notes"
        root.mkdir()
        (root / "note.md").write_text("# Note\n\nA lesson long enough to be kept.")
        with Store() as store:
            name = sources_module.Registry(store).add(str(root))["name"]
        with captured() as output:
            self.assertEqual(cli.sync(), 0)
        self.assertIn(f"{name}", output.getvalue())


class ScheduledSynthesisRecordTest(LoreTestCase):
    """Both ends of the scheduled-synthesis record run through `sync`, because
    they are the only two moments of that run Lore is present for."""

    def synthesis_jobs(self) -> list:
        with Store() as store:
            return [j for j in store.recent_jobs() if j.kind is JobKind.SYNTHESIS]

    def test_the_pre_run_hook_opens_a_row_no_process_owns(self) -> None:
        # The scheduler runs this itself, so the start is observed. Nothing owns
        # the row: the runner execs away into the agent.
        with captured():
            self.assertEqual(cli.sync(record_job=True), 0)
        opened = self.synthesis_jobs()
        self.assertEqual(len(opened), 1)
        self.assertIs(opened[0].status, JobStatus.RUNNING)
        with Store() as store:
            row = store.db.execute(
                "SELECT owner_pid,deadline_at FROM owner_jobs WHERE id=?",
                (opened[0].id,),
            ).fetchone()
        self.assertIsNone(row["owner_pid"])
        self.assertIsNotNone(row["deadline_at"])

    def test_the_tail_sync_closes_the_run_it_belongs_to(self) -> None:
        with captured():
            cli.sync(record_job=True)
            self.assertEqual(cli.sync({"automation"}), 0)
        closed = self.synthesis_jobs()
        self.assertEqual(len(closed), 1)
        self.assertIs(closed[0].status, JobStatus.SUCCEEDED)
        self.assertEqual(closed[0].summary, "synthesized")

    def test_a_hand_run_tail_sync_never_invents_a_scheduled_run(self) -> None:
        with captured():
            self.assertEqual(cli.sync({"automation"}), 0)
        self.assertEqual(self.synthesis_jobs(), [])

    def test_a_run_that_never_reports_is_conceded_not_called_successful(self) -> None:
        with captured():
            cli.sync(record_job=True)
        with Store() as store:
            store.reap_jobs(datetime.now(timezone.utc) + timedelta(hours=2))
        conceded = self.synthesis_jobs()[0]
        self.assertIs(conceded.status, JobStatus.INCOMPLETE)
        self.assertNotEqual(conceded.status, JobStatus.SUCCEEDED)
        self.assertNotEqual(conceded.status, JobStatus.FAILED)


class JobCommandTest(LoreTestCase):
    def test_the_job_verb_runs_unattended(self) -> None:
        # Its two callers that matter — the synthesis LaunchAgent's pre-run hook
        # and the desktop app — have no terminal and set no attended marker.
        with patch.object(cli, "_interactive", return_value=False), captured() as out:
            self.assertEqual(
                cli.main(["job", "start", "synthesis", "--timeout-minutes", "60"]), 0
            )
        job_id = json.loads(out.getvalue())["id"]
        with captured():
            self.assertEqual(
                cli.main(
                    [
                        "job",
                        "finish",
                        str(job_id),
                        "succeeded",
                        "--summary",
                        "synthesized",
                    ]
                ),
                0,
            )
        with Store() as store:
            self.assertIs(store.recent_jobs()[0].status, JobStatus.SUCCEEDED)

    def test_the_summary_vocabulary_is_closed_at_the_process_boundary(self) -> None:
        # argparse rejects free text before any Python runs, which is what stops
        # a shell hook interpolating an error message into owner history.
        with captured():
            cli.main(["job", "start", "push", "--timeout-minutes", "60"])
        with self.assertRaises(SystemExit) as exit_code:
            cli.main(
                ["job", "finish", "1", "failed", "--summary", "npx wrangler d1 execute"]
            )
        self.assertEqual(exit_code.exception.code, 2)
        with Store() as store:
            self.assertIs(store.recent_jobs()[0].status, JobStatus.RUNNING)

    def test_reap_concedes_a_run_whose_owner_is_gone(self) -> None:
        with captured():
            cli.main(
                [
                    "job",
                    "start",
                    "capture",
                    "--pid",
                    "4000000",
                    "--timeout-minutes",
                    "720",
                ]
            )
        with captured() as out:
            self.assertEqual(cli.main(["job", "reap"]), 0)
        self.assertEqual(json.loads(out.getvalue())["reaped"], 1)
        with Store() as store:
            self.assertIs(store.recent_jobs()[0].status, JobStatus.INCOMPLETE)


class ReviewTest(LoreTestCase):
    def test_review_defaults_to_the_private_library(self) -> None:
        # Nothing is ever 'pending' now, so review's default queue must be the
        # private library or the command is a permanent no-op.
        self.seed_memory("Kept lesson")
        self.seed_memory("Other lesson")
        with patch.object(cli, "ask", return_value="d"), captured():
            self.assertEqual(cli.review(), 0)
        with Store() as store:
            self.assertEqual(store.counts(), {"private": 0, "discarded": 2})

    def test_review_can_bring_a_discarded_memory_back(self) -> None:
        self.seed_memory("Kept lesson", "discarded")
        with patch.object(cli, "ask", return_value="k"), captured():
            self.assertEqual(cli.review("lesson", "discarded", 0), 0)
        with Store() as store:
            self.assertIs(store.search("lesson")[0].status, Status.PRIVATE)

    def test_review_offers_no_way_to_disclose(self) -> None:
        # `p` is accepted as a legacy keystroke but means private, not publish;
        # any unrecognized key simply re-prompts rather than acting.
        self.seed_memory("Kept lesson")
        with (
            patch.object(cli, "ask", side_effect=["x", "publish", "p"]),
            captured() as output,
        ):
            self.assertEqual(cli.review(), 0)
        self.assertNotIn("publish", output.getvalue().lower())
        with Store() as store:
            self.assertEqual(store.counts()["private"], 1)

    def test_skip_leaves_a_memory_alone_and_quit_stops_the_queue(self) -> None:
        self.seed_memory("First lesson")
        self.seed_memory("Second lesson")
        with patch.object(cli, "ask", side_effect=["s", "d"]), captured() as output:
            self.assertEqual(cli.review(), 0)
        self.assertIn("Review complete", output.getvalue())
        with Store() as store:
            self.assertEqual(store.counts(), {"private": 1, "discarded": 1})

        with patch.object(cli, "ask", return_value="q"), captured() as output:
            self.assertEqual(cli.review(), 0)
        self.assertNotIn("Review complete", output.getvalue())
        with Store() as store:
            self.assertEqual(store.counts()["private"], 1)

    def test_an_empty_queue_says_so_instead_of_prompting(self) -> None:
        with patch.object(cli, "ask") as ask, captured() as output:
            self.assertEqual(cli.review(), 0)
        ask.assert_not_called()
        self.assertIn("No private memories to review", output.getvalue())

    def test_a_limit_bounds_the_queue_and_a_negative_one_is_refused(self) -> None:
        for title in ("First lesson", "Second lesson", "Third lesson"):
            self.seed_memory(title)
        with patch.object(cli, "ask", return_value="d"), captured() as output:
            self.assertEqual(cli.review("", "private", 2), 0)
        self.assertIn("of 2", output.getvalue())
        with Store() as store:
            self.assertEqual(store.counts()["discarded"], 2)
        with self.assertRaisesRegex(ValueError, "limit cannot be negative"):
            cli.review("", "private", -1)

    def test_all_status_bulk_discards_a_filtered_set_without_prompting(self) -> None:
        for title in ("First lesson", "Second lesson", "Third lesson"):
            self.seed_memory(title)
        with patch.object(cli, "ask") as ask, captured() as output:
            self.assertEqual(cli.review("", "private", 0, "discarded"), 0)
        ask.assert_not_called()
        self.assertIn("Marked 3 memories as discarded", output.getvalue())
        with Store() as store:
            self.assertEqual(store.counts(), {"private": 0, "discarded": 3})

    def test_all_status_reports_only_rows_actually_changed(self) -> None:
        self.seed_memory("Already discarded", "discarded")
        self.seed_memory("Still private")
        with captured() as output:
            # Filtering on status=discarded means only the first memory matches;
            # marking it discarded again should change nothing.
            self.assertEqual(cli.review("", "discarded", 0, "discarded"), 0)
        self.assertIn("Marked 0 memories as discarded", output.getvalue())

    def test_all_status_on_an_empty_match_says_so_and_marks_nothing(self) -> None:
        with patch.object(cli, "ask") as ask, captured() as output:
            self.assertEqual(cli.review("", "private", 0, "discarded"), 0)
        ask.assert_not_called()
        self.assertIn("No private memories to review", output.getvalue())

    def test_apply_all_remaining_from_inside_the_interactive_loop(self) -> None:
        for title in ("First lesson", "Second lesson", "Third lesson"):
            self.seed_memory(title)
        # Keep the first card individually, then discard everything left.
        with patch.object(cli, "ask", side_effect=["k", "D"]), captured() as output:
            self.assertEqual(cli.review(), 0)
        self.assertIn("Marked 2 memories as discarded", output.getvalue())
        with Store() as store:
            self.assertEqual(store.counts(), {"private": 1, "discarded": 2})

    def test_apply_all_remaining_reports_only_rows_actually_changed(self) -> None:
        self.seed_memory("Only lesson")
        with patch.object(cli, "ask", return_value="K"), captured() as output:
            self.assertEqual(cli.review(), 0)
        # It was already private, so keeping it private "for all remaining"
        # changes nothing — the count must say so, not report the match size.
        self.assertIn("Marked 0 memories as private", output.getvalue())


class SearchTest(LoreTestCase):
    def test_search_prints_cards_or_json_and_says_when_there_is_nothing(self) -> None:
        self.seed_memory("Kept lesson")
        with captured() as output:
            self.assertEqual(cli.search("lesson", None, 20, False), 0)
        self.assertIn("Kept lesson", output.getvalue())

        with captured() as output:
            self.assertEqual(cli.search("lesson", None, 20, True), 0)
        payload = json.loads(output.getvalue())
        self.assertEqual(payload[0]["title"], "Kept lesson")
        self.assertEqual(payload[0]["status"], "private")

        with captured() as output:
            self.assertEqual(cli.search("absent", None, 20, False), 0)
        self.assertIn("No matching memories", output.getvalue())
        with captured() as output:
            cli.search("absent", None, 20, True)
        self.assertEqual(json.loads(output.getvalue()), [])


class ShowMemoryTest(LoreTestCase):
    def test_show_prints_one_memory_and_refuses_an_unknown_id(self) -> None:
        memory_id = self.seed_memory("Kept lesson")
        with captured() as output:
            self.assertEqual(cli.show_memory(memory_id, True), 0)
        payload = json.loads(output.getvalue())
        self.assertEqual(payload["id"], memory_id)
        self.assertEqual(payload["title"], "Kept lesson")
        self.assertIn("content", payload)
        self.assertEqual(
            payload["sources"],
            [{"kind": "app", "id": "test", "label": "test", "mark": "", "at": None}],
        )
        with captured() as output:
            self.assertEqual(cli.show_memory(memory_id, False), 0)
        self.assertIn("Kept lesson", output.getvalue())
        with self.assertRaisesRegex(ValueError, "memory not found: 999"):
            cli.show_memory(999, True)
        self.assertEqual(cli.main(["memory", "show", "999"]), 1)


class CreditMemoryTest(LoreTestCase):
    def test_credit_puts_a_routine_on_record_and_show_leads_with_it(self) -> None:
        # APP-213: the desktop app credits what a reading wrote, once it lands.
        memory_id = self.seed_memory("Weekly notes")
        credit = {
            "ids": [memory_id],
            "by": {"kind": "routine", "id": "r1", "label": "Sunday", "mark": "clock"},
        }
        with patch("sys.stdin", StringIO(json.dumps(credit))), captured() as output:
            self.assertEqual(cli.main(["memory", "credit", "-"]), 0)
        self.assertEqual(json.loads(output.getvalue()), {"credited": 1})
        with captured() as output:
            cli.show_memory(memory_id, True)
        [source] = json.loads(output.getvalue())["sources"]
        self.assertEqual(
            (source["kind"], source["label"], source["mark"]),
            ("routine", "Sunday", "clock"),
        )

    def test_credit_refuses_what_is_not_a_contributor(self) -> None:
        for bad in (
            {"ids": [], "by": {"kind": "app", "id": "a", "label": "A"}},
            {"ids": [0], "by": {"kind": "app", "id": "a", "label": "A"}},
            {"ids": [1], "by": {"kind": "robot", "id": "a", "label": "A"}},
            {"ids": [True], "by": {"kind": "app", "id": "a", "label": "A"}},
            {"ids": ["1"], "by": {"kind": "app", "id": "a", "label": "A"}},
            {"ids": [1.0], "by": {"kind": "app", "id": "a", "label": "A"}},
            {
                "ids": [1],
                "by": {"kind": "app", "id": "a", "label": "A", "mark": "../../x"},
            },
            {
                "ids": [1],
                "by": {"kind": "app", "id": "a", "label": "A", "mark": "nowhere"},
            },
        ):
            with patch("sys.stdin", StringIO(json.dumps(bad))), captured():
                self.assertEqual(cli.main(["memory", "credit", "-"]), 1)


class JudgeMemoryTest(LoreTestCase):
    def test_judge_keeps_a_verdict_and_show_carries_it(self) -> None:
        # APP-235: the desktop app keeps what a reading judged, so the sheet can say it.
        memory_id = self.seed_memory("Travel preferences")
        with captured() as output:
            cli.show_memory(memory_id, True)
        self.assertIsNone(json.loads(output.getvalue())["verdict"])
        judged = {
            "memories": [
                {"id": memory_id, "sell": False, "work": False, "why": "a preference"}
            ]
        }
        with patch("sys.stdin", StringIO(json.dumps(judged))), captured() as output:
            self.assertEqual(cli.main(["memory", "judge", "-"]), 0)
        self.assertEqual(json.loads(output.getvalue()), {"judged": 1})
        with captured() as output:
            cli.show_memory(memory_id, True)
        self.assertEqual(
            json.loads(output.getvalue())["verdict"],
            {"sell": False, "work": False, "why": "a preference"},
        )

    def test_judge_refuses_what_is_not_a_verdict(self) -> None:
        for bad in (
            {"memories": []},
            {"memories": [{"id": 0, "sell": True, "work": False}]},
            {"memories": [{"id": "1", "sell": True, "work": False}]},
            {"memories": [{"id": 1, "sell": True}]},
            {"memories": [{"id": 1, "sell": True, "work": False, "why": "x" * 201}]},
        ):
            with patch("sys.stdin", StringIO(json.dumps(bad))), captured():
                self.assertEqual(cli.main(["memory", "judge", "-"]), 1)


class RenameMemoryTest(LoreTestCase):
    def test_rename_updates_the_title_and_refuses_an_unknown_id(self) -> None:
        memory_id = self.seed_memory("Old title")
        with captured() as output:
            self.assertEqual(cli.rename_memory(memory_id, "New title", True), 0)
        payload = json.loads(output.getvalue())
        self.assertEqual(payload["id"], memory_id)
        self.assertEqual(payload["title"], "New title")
        with captured() as output:
            self.assertEqual(cli.show_memory(memory_id, True), 0)
        self.assertEqual(json.loads(output.getvalue())["title"], "New title")
        with self.assertRaisesRegex(ValueError, "memory not found: 999"):
            cli.rename_memory(999, "New title", True)
        self.assertEqual(cli.main(["memory", "rename", "999", "New title"]), 1)

    def test_rename_refuses_a_blank_title(self) -> None:
        memory_id = self.seed_memory("Old title")
        with self.assertRaisesRegex(ValueError, "title cannot be empty"):
            cli.rename_memory(memory_id, "   ", True)


class EditMemoryTest(LoreTestCase):
    def test_edit_updates_the_content_and_refuses_an_unknown_id(self) -> None:
        memory_id = self.seed_memory("Kept lesson")
        with captured() as output:
            self.assertEqual(
                cli.edit_memory(memory_id, "New content entirely", True), 0
            )
        payload = json.loads(output.getvalue())
        self.assertEqual(payload["id"], memory_id)
        self.assertEqual(payload["content"], "New content entirely")
        with captured() as output:
            self.assertEqual(cli.show_memory(memory_id, True), 0)
        self.assertEqual(
            json.loads(output.getvalue())["content"], "New content entirely"
        )
        with self.assertRaisesRegex(ValueError, "memory not found: 999"):
            cli.edit_memory(999, "New content", True)
        self.assertEqual(cli.main(["memory", "edit", "999", "New content"]), 1)

    def test_edit_refuses_blank_content(self) -> None:
        memory_id = self.seed_memory("Kept lesson")
        with self.assertRaisesRegex(ValueError, "content cannot be empty"):
            cli.edit_memory(memory_id, "   ", True)

    def test_edit_reads_content_from_stdin_when_given_the_stdin_flag(self) -> None:
        memory_id = self.seed_memory("Kept lesson")
        with (
            patch.object(sys, "stdin", StringIO("Content piped in from stdin")),
            captured() as output,
        ):
            self.assertEqual(cli.edit_memory(memory_id, None, True, from_stdin=True), 0)
        self.assertEqual(
            json.loads(output.getvalue())["content"], "Content piped in from stdin"
        )

    def test_edit_accepts_literal_dash_as_content(self) -> None:
        """A memory whose content is literally `-` must not trigger stdin reads."""
        memory_id = self.seed_memory("Kept lesson")
        with captured() as output:
            self.assertEqual(cli.edit_memory(memory_id, "-", True), 0)
        self.assertEqual(json.loads(output.getvalue())["content"], "-")

    def test_edit_requires_content_or_stdin_flag(self) -> None:
        memory_id = self.seed_memory("Kept lesson")
        with self.assertRaisesRegex(ValueError, "content is required unless --stdin"):
            cli.edit_memory(memory_id, None, True)
        self.assertEqual(cli.main(["memory", "edit", str(memory_id)]), 1)


class DeleteMemoryTest(LoreTestCase):
    def capture(self, title: str) -> int:
        [saved] = capture_module.save(
            [{"title": title, "content": f"{title} the owner wrote down"}]
        )
        return int(saved["id"])

    def test_delete_removes_a_captured_memory_and_refuses_an_unknown_id(self) -> None:
        memory_id = self.capture("Stale lesson")
        kept = self.capture("Kept lesson")
        with captured() as output:
            self.assertEqual(
                cli.main(["memory", "delete", str(memory_id), "--json"]), 0
            )
        self.assertEqual(json.loads(output.getvalue()), {"deleted": memory_id})
        with Store() as store:
            self.assertIsNone(store.get(memory_id))
            self.assertEqual([m.id for m in store.search("lesson")], [kept])
        with self.assertRaisesRegex(ValueError, f"memory not found: {memory_id}"):
            cli.delete_memory(memory_id, True)
        self.assertEqual(cli.main(["memory", "delete", str(memory_id)]), 1)

    def test_delete_keeps_a_memory_a_publication_uses(self) -> None:
        for memory_id in (self.seed_memory("Pricing lesson"), self.capture("Mine")):
            with Store() as store:
                published = store.add_publication(
                    title="Pricing claim",
                    content="a bounded claim about pricing agent APIs",
                    topic="pricing",
                    provenance=[memory_id],
                )
                store.revoke_publication(published)
            with self.assertRaisesRegex(ValueError, "A piece you published uses"):
                cli.delete_memory(memory_id, True)
            with Store() as store:
                self.assertIsNotNone(store.get(memory_id))
                self.assertEqual(store.counts()["discarded"], 0)

    def test_deleting_a_synthesized_memory_removes_its_file_and_index_line(
        self,
    ) -> None:
        root = self.lore_home / "memories"
        (root / "projects").mkdir(parents=True)
        (root / "projects/wedge.md").write_text("# Wedge\n\nA lesson to drop.")
        (root / "projects/deep-review-wedge.md").write_text(
            "# Deep review\n\nA lesson to keep."
        )
        (root / "INDEX.md").write_text(
            "# Index\n\n"
            "- `projects/wedge.md`: the wedge.\n"
            "- `projects/deep-review-wedge.md`: the review wedge.\n"
        )
        with Store() as store:
            sources_module.Registry(store).scan({"automation"})
            [dropped] = store.search("drop")
        with captured():
            self.assertEqual(cli.delete_memory(dropped.id, True), 0)
        self.assertFalse((root / "projects/wedge.md").exists())
        self.assertTrue((root / "projects/deep-review-wedge.md").exists())
        self.assertEqual(
            (root / "INDEX.md").read_text(),
            "# Index\n\n- `projects/deep-review-wedge.md`: the review wedge.\n",
        )
        with Store() as store:
            report = sources_module.Registry(store).scan({"automation"})
            self.assertEqual(report["automation"]["added"], 0)
            self.assertEqual(store.search("drop"), [])

    def test_a_deleted_folder_memory_stays_gone_when_the_folder_is_read_again(
        self,
    ) -> None:
        root = Path(self.tmp.name) / "vault"
        root.mkdir()
        note = root / "note.md"
        note.write_text("# Note\n\nA note long enough to be a memory, to delete.")
        (root / "other.md").write_text("# Other\n\nA note long enough to stay put.")
        with Store() as store:
            name = str(sources_module.Registry(store).add(str(root))["name"])
            [deleted] = store.search("delete")
        with captured():
            self.assertEqual(cli.delete_memory(deleted.id, True), 0)
        self.assertTrue(note.exists(), "the owner's own file is never Lore's")
        note.write_text("# Note\n\nA note long enough to be a memory, changed since.")
        with Store() as store:
            report = sources_module.Registry(store).scan({name})[name]
            self.assertEqual((report["added"], report["updated"]), (0, 1))
            self.assertEqual(
                [m.title for m in store.search("", status="private")], ["Other"]
            )
            self.assertEqual(store.counts()["discarded"], 1)
            self.assertEqual(store.source_counts(), {name: 1})


class StatusTest(LoreTestCase):
    def test_status_counts_private_and_discarded_separately(self) -> None:
        self.seed_memory("Kept lesson")
        self.seed_memory("Dropped lesson", "discarded")
        with captured() as output:
            self.assertEqual(cli.status(), 0)
        text = output.getvalue()
        self.assertIn("1 private", text)
        self.assertIn("1 discarded", text)
        self.assertIn("0 active publications", text)
        self.assertIn("Publication price: not set", text)
        # A discarded memory must never be counted as private.
        self.assertNotIn("2 private", text)

    def test_status_reports_price_publications_and_the_last_deployed_node(self) -> None:
        source = self.seed_memory("Ops lesson")
        with Store() as store:
            store.set_setting("price_usd", 1.0)
            store.set_setting("sources", ["codex"])
            store.set_setting("node_url", "https://lore.example.workers.dev/mcp")
            store.set_setting("node_selling", True)
            store.add_publication(
                title="Guide",
                content="text",
                topic="ops",
                provenance=[source],
            )
        with captured() as output:
            cli.status()
        text = output.getvalue()
        self.assertIn(
            "1 active publication (approved on this Mac; "
            "`lore desktop-state` shows what is live)",
            text,
        )
        self.assertNotIn("externally usable", text)
        self.assertIn("Publication price: $1.00", text)
        self.assertIn("Node (last deploy): https://lore.example.workers.dev/mcp", text)
        self.assertNotIn("nothing is for sale", text)
        self.assertIn("● Codex", text)
        self.assertIn("○ Claude Code", text)

    def test_status_shows_prices_below_a_cent(self) -> None:
        with Store() as store:
            store.set_setting("price_usd", 0.001)
            store.set_answer_settings(
                AnswerSettings(
                    answer_price_usd=0.001,
                    answer_enabled=True,
                    proxy_preamble="Act as Ada's concise, evidence-first proxy.",
                )
            )
        with captured() as output:
            cli.status()
        text = output.getvalue()
        self.assertIn("Publication price: $0.001", text)
        self.assertIn("enabled ($0.001 per answer)", text)

    def test_status_keeps_reminding_while_a_revocation_has_not_reached_the_node(
        self,
    ) -> None:
        with Store() as store:
            store.set_setting("revocation_pending", True)
        with captured() as output:
            cli.status()
        text = output.getvalue()
        self.assertIn("NOT reached the deployed node", text)
        self.assertIn("lore push", text)

    def test_status_keeps_reminding_while_an_approval_has_not_reached_the_node(
        self,
    ) -> None:
        with Store() as store:
            store.set_setting("publish_pending", True)
        with captured() as output:
            cli.status()
        text = output.getvalue()
        self.assertIn("NOT reached the deployed node", text)
        self.assertIn("does not serve the new set yet", text)
        self.assertIn("lore push", text)

    def test_status_nudges_when_a_publication_outlived_its_source(self) -> None:
        memory_id = self.seed_memory("Project lesson")
        with Store() as store:
            store.add_publication(
                title="Claim",
                content="x",
                topic="ops",
                provenance=[memory_id],
            )
            store.put(
                source="test",
                origin="native",
                source_path="Project lesson",
                source_key="Project lesson",
                fingerprint="changed",
                title="Project lesson",
                content="a changed body",
            )
        with captured() as output:
            cli.status()
        self.assertIn("derives from a memory", output.getvalue())
        self.assertIn("Re-approve or revoke", output.getvalue())


class PriceTest(LoreTestCase):
    def test_price_shows_and_sets_with_free_as_a_real_answer(self) -> None:
        with captured() as output:
            self.assertEqual(cli.price(None), 0)
        self.assertIn("not set", output.getvalue())

        with captured() as output:
            self.assertEqual(cli.price(1.239), 0)
        self.assertIn("$1.239", output.getvalue())
        with Store() as store:
            self.assertEqual(store.setting("price_usd"), 1.239)

        with captured() as output:
            cli.price(None)
        self.assertIn("$1.239 per publication", output.getvalue())

        with captured() as output:
            self.assertEqual(cli.price(0), 0)
        self.assertIn("Publications are free", output.getvalue())

    def test_price_below_a_cent_is_shown_whole(self) -> None:
        with captured() as output:
            self.assertEqual(cli.price(0.001), 0)
        self.assertIn("Publication price set to $0.001", output.getvalue())
        with captured() as output:
            cli.price(None)
        self.assertIn("$0.001 per publication", output.getvalue())

    def test_price_that_rounds_to_zero_is_free(self) -> None:
        with captured() as output:
            self.assertEqual(cli.price(0.0000004), 0)
        self.assertIn("Publications are free", output.getvalue())
        self.assertNotIn("$0.00", output.getvalue())
        with Store() as store:
            self.assertEqual(store.setting("price_usd"), 0.0)

    def test_usd_keeps_two_to_six_decimals(self) -> None:
        cases = {
            0.001: "$0.001",
            1.239: "$1.239",
            0.5: "$0.50",
            1: "$1.00",
            0.01: "$0.01",
            0: "$0.00",
            0.0000004: "$0.00",
            0.1234567: "$0.123457",
            0.0030000000000000005: "$0.003",
        }
        for amount, expected in cases.items():
            with self.subTest(amount=amount):
                self.assertEqual(cli._usd(amount), expected)

    def test_free_copies_default_to_three_and_zero_turns_them_off(self) -> None:
        with captured() as output:
            self.assertEqual(cli.main(["free-copies"]), 0)
        self.assertIn("3 free copies per piece", output.getvalue())
        with captured() as output:
            self.assertEqual(cli.main(["free-copies", "1"]), 0)
        self.assertIn("The first 1 copy of each piece is free", output.getvalue())
        with Store() as store:
            self.assertEqual(store.setting(cli.FREE_COPIES_SETTING), 1)
        with captured() as output:
            self.assertEqual(cli.free_copies(0), 0)
        self.assertIn("No free copies", output.getvalue())
        with self.assertRaisesRegex(ValueError, "zero or more"):
            cli.free_copies(-1)

    def test_support_email_is_set_shown_and_turned_off(self) -> None:
        with captured() as output:
            self.assertEqual(cli.main(["support"]), 0)
        self.assertIn("No support email", output.getvalue())
        with captured() as output:
            self.assertEqual(cli.main(["support", "help@example.com"]), 0)
        self.assertIn("Buyers write to help@example.com", output.getvalue())
        with Store() as store:
            self.assertEqual(
                store.setting(cli.SUPPORT_EMAIL_SETTING), "help@example.com"
            )
        with self.assertRaisesRegex(ValueError, "email address"):
            cli.support_email("<script>@x")
        with captured():
            self.assertEqual(cli.support_email("off"), 0)
        with Store() as store:
            self.assertEqual(store.setting(cli.SUPPORT_EMAIL_SETTING), "")

    def test_prices_that_cannot_be_charged_are_refused(self) -> None:
        for amount in (float("nan"), float("inf"), -1.0):
            with self.subTest(amount=amount):
                with self.assertRaisesRegex(ValueError, "finite, non-negative"):
                    cli.price(amount)

    def test_a_price_change_warns_that_a_deployed_node_still_charges_the_old_one(
        self,
    ) -> None:
        with Store() as store:
            store.set_setting("node_url", "https://lore.example.workers.dev/mcp")
            store.set_setting("node_selling", True)
        with captured() as output:
            cli.price(0.50)
        self.assertIn("still charges its old price", output.getvalue())

    def test_a_price_change_says_nothing_about_deploys_when_none_exists(self) -> None:
        with captured() as output:
            cli.price(0.50)
        self.assertNotIn("still charges", output.getvalue())


class CardsCommandTest(LoreTestCase):
    @staticmethod
    def _attended():
        return patch.object(cli, "_interactive", return_value=True)

    def test_cards_need_a_price_of_at_least_fifty_cents(self) -> None:
        with self._attended(), captured():
            cli.price(0.49)
            with self.assertRaisesRegex(ValueError, "less than \\$0.50"):
                cli.cards("account", "acct_1Seller")
            cli.price(0.50)
            self.assertEqual(cli.cards("account", "acct_1Seller"), 0)
        with Store() as store:
            self.assertEqual(store.setting("stripe_account"), "acct_1Seller")

    def test_a_card_store_cannot_be_priced_under_fifty_cents_until_cards_are_off(
        self,
    ) -> None:
        with self._attended(), captured():
            cli.price(3)
            cli.cards("account", "acct_1Seller")
            with self.assertRaisesRegex(ValueError, "lore cards off"):
                cli.price(0.01)
            cli.cards("off", None)
            self.assertEqual(cli.price(0.01), 0)

    def test_only_a_stripe_account_id_is_accepted(self) -> None:
        with self._attended(), captured():
            cli.price(3)
            for bad in ("", "acct_", "sk_live_abc", "acct_1 ; rm", "https://x"):
                with self.subTest(bad=bad), self.assertRaisesRegex(ValueError, "acct_"):
                    cli.cards("account", bad)

    def test_changing_cards_needs_the_owner(self) -> None:
        with patch.object(cli, "_interactive", return_value=False):
            with self.assertRaisesRegex(ValueError, "attended terminal"):
                cli.cards("account", "acct_1Seller")

    def test_status_says_where_cards_go(self) -> None:
        with captured() as output:
            cli.cards(None, None)
        self.assertIn("Not taking cards", output.getvalue())

    def test_connect_opens_one_account_and_reuses_it_until_stripe_clears_it(
        self,
    ) -> None:
        opened = patch.object(
            cli.cards_module, "open_account", return_value=("acct_1New", "a" * 64)
        )
        with self._attended(), opened as open_account, captured() as output:
            cli.cards("connect", None, True)
            cli.cards("connect", None, True)
        self.assertEqual(open_account.call_count, 1)
        first = json.loads(output.getvalue().splitlines()[0])
        self.assertEqual(first["account"], "acct_1New")
        self.assertIn("/onboard?account=acct_1New&token=", first["url"])
        with Store() as store:
            self.assertEqual(store.setting("stripe_account_pending"), "acct_1New")
            self.assertEqual(store.setting("stripe_account"), None)

    def test_checkout_calls_name_lore_so_cloudflare_lets_them_through(self) -> None:
        # Cloudflare refuses Python's default user agent with a 403 (error 1010).
        with patch("urllib.request.urlopen") as urlopen:
            response = urlopen.return_value.__enter__.return_value
            response.read.return_value = b'{"account": "acct_1New", "token": "t"}'
            cli.cards_module.open_account()
        request = urlopen.call_args.args[0]
        self.assertEqual(request.get_header("User-agent"), feedback.USER_AGENT)

    def test_status_asks_stripe_about_a_pending_account_and_activating_it_clears_it(
        self,
    ) -> None:
        with Store() as store:
            store.set_setting("stripe_account_pending", "acct_1New")
            store.set_setting("stripe_account_token", "a" * 64)
        with patch.object(
            cli.cards_module, "status", return_value=(True, False)
        ) as status:
            with captured() as output:
                cli.cards(None, None, True)
        status.assert_called_once_with("acct_1New", "a" * 64)
        self.assertEqual(
            json.loads(output.getvalue()),
            {
                "account": "",
                "pending": "acct_1New",
                "ready": True,
                "checking": False,
                "minimum_usd": 0.5,
            },
        )
        with self._attended(), captured():
            cli.price(3)
            cli.cards("account", "acct_1New")
            cli.cards("off", None)
        with Store() as store:
            self.assertEqual(store.setting("stripe_account"), "")
            # Off keeps the account, so turning cards back on opens no new one.
            self.assertEqual(store.setting("stripe_account_pending"), "acct_1New")

    def test_status_still_answers_when_checkout_is_unreachable(self) -> None:
        with Store() as store:
            store.set_setting("stripe_account_pending", "acct_1New")
            store.set_setting("stripe_account_token", "a" * 64)
        with (
            patch.object(cli.cards_module, "status", side_effect=OSError("offline")),
            captured() as output,
        ):
            cli.cards(None, None, True)
        self.assertIsNone(json.loads(output.getvalue())["ready"])


class AnswerCommandTest(LoreTestCase):
    def proxy_file(
        self, text: str = "Act as Ada's concise, evidence-first proxy."
    ) -> str:
        path = self.lore_home / "proxy.txt"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        return str(path)

    def test_enabling_needs_an_attended_terminal(self) -> None:
        with patch.object(cli, "_interactive", return_value=False):
            with self.assertRaisesRegex(ValueError, "attended interactive terminal"):
                cli.answer_enable(self.proxy_file(), 0.5)

    def test_enabling_approves_proxy_price_and_switch_together(self) -> None:
        path = self.proxy_file()
        with (
            patch.object(cli, "_interactive", return_value=True),
            patch.object(cli, "confirm", return_value=False),
            captured() as output,
        ):
            self.assertEqual(cli.answer_enable(path, 0.5), 0)
        self.assertIn("Act as Ada", output.getvalue())
        with Store() as store:
            self.assertIsNone(store.setting("proxy_preamble", None))

        with (
            patch.object(cli, "_interactive", return_value=True),
            patch.object(cli, "confirm", return_value=True),
            captured() as output,
        ):
            self.assertEqual(cli.answer_enable(path, 0.5), 0)
        self.assertIn("enabled at $0.50", output.getvalue())
        with Store() as store:
            settings = store.answer_settings()
        self.assertEqual(
            settings.proxy_preamble, "Act as Ada's concise, evidence-first proxy."
        )
        self.assertEqual(settings.answer_price_usd, 0.5)
        self.assertTrue(settings.answer_enabled)

    def test_enabling_below_a_cent_shows_the_whole_price(self) -> None:
        with (
            patch.object(cli, "_interactive", return_value=True),
            patch.object(cli, "confirm", return_value=True),
            captured() as output,
        ):
            self.assertEqual(cli.answer_enable(self.proxy_file(), 0.001), 0)
        self.assertIn("$0.001 per answer", output.getvalue())

    def test_invalid_price_or_empty_proxy_is_refused(self) -> None:
        for amount in (0.0, -1.0, float("nan"), float("inf")):
            with self.subTest(amount=amount):
                with (
                    patch.object(cli, "_interactive", return_value=True),
                    self.assertRaisesRegex(ValueError, "positive"),
                ):
                    cli.answer_enable(self.proxy_file(), amount)
        with patch.object(cli, "_interactive", return_value=True):
            with self.assertRaisesRegex(ValueError, "empty"):
                cli.answer_enable(self.proxy_file("   \n"), 0.5)

    def test_disabling_needs_nothing_and_reminds_about_push(self) -> None:
        with captured() as output:
            self.assertEqual(cli.answer_disable(), 0)
        self.assertIn("disabled", output.getvalue())
        self.assertIn("lore push", output.getvalue())


class TelemetryCommandTest(LoreTestCase):
    def test_status_defaults_to_on_for_a_fresh_install(self) -> None:
        with captured() as output:
            self.assertEqual(cli.telemetry_status(), 0)
        self.assertEqual(output.getvalue().strip(), "on")

    def test_off_then_on_round_trips_through_the_setting(self) -> None:
        with captured() as output:
            self.assertEqual(cli.telemetry_set(False), 0)
        self.assertIn("disabled", output.getvalue())
        with Store() as store:
            self.assertFalse(store.setting("telemetry_enabled", True))
        with captured() as output:
            self.assertEqual(cli.telemetry_status(), 0)
        self.assertEqual(output.getvalue().strip(), "off")

        with captured() as output:
            self.assertEqual(cli.telemetry_set(True), 0)
        self.assertIn("enabled", output.getvalue())
        with Store() as store:
            self.assertTrue(store.setting("telemetry_enabled", False))
        with captured() as output:
            self.assertEqual(cli.telemetry_status(), 0)
        self.assertEqual(output.getvalue().strip(), "on")


class ProfileTest(LoreTestCase):
    def test_a_profile_is_saved_and_scheduled(self) -> None:
        path = self.lore_home / "profile.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"role": "maintainer", "executor": "codex"}))
        with patch.object(automation, "install") as install, captured() as output:
            self.assertEqual(cli.profile(str(path)), 0)
        self.assertIn("Saved profile", output.getvalue())
        self.assertIn("Configured Codex local schedule", output.getvalue())
        install.assert_called_once()
        self.assertEqual(
            json.loads(automation.profile_path().read_text())["role"], "maintainer"
        )

    def test_a_profile_can_be_read_from_stdin(self) -> None:
        payload = StringIO(json.dumps({"role": "maintainer", "executor": "claude"}))
        with (
            patch.object(sys, "stdin", payload),
            patch.object(automation, "install"),
            captured() as output,
        ):
            self.assertEqual(cli.profile("-"), 0)
        self.assertIn("Configured Claude local schedule", output.getvalue())

    def test_no_schedule_saves_without_touching_the_installed_schedule(self) -> None:
        path = self.lore_home / "profile.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"role": "maintainer", "executor": "codex"}))
        with patch.object(automation, "install") as install, captured() as output:
            self.assertEqual(cli.profile(str(path), schedule=False), 0)
        install.assert_not_called()
        self.assertIn("Existing schedules were not changed", output.getvalue())

    def test_dogfood_profile_does_not_touch_the_installed_schedule(self) -> None:
        path = self.lore_home / "profile.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"role": "maintainer", "executor": "codex"}))
        with (
            patch.dict(os.environ, {"LORE_SKIP_SCHEDULE": "1"}),
            patch.object(automation, "install") as install,
            captured(),
        ):
            self.assertEqual(cli.profile(str(path)), 0)
        install.assert_not_called()

    def test_a_profile_that_is_not_an_object_is_refused(self) -> None:
        path = self.lore_home / "profile.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(["not", "an", "object"]))
        with self.assertRaisesRegex(ValueError, "valid dictionary"):
            cli.profile(str(path))

    def test_profile_reports_a_failed_schedule_instead_of_a_bare_error(self) -> None:
        path = self.lore_home / "profile.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"role": "maintainer", "executor": "claude"}))

        errors = StringIO()
        with (
            patch.object(
                automation,
                "install",
                side_effect=OSError("Claude CLI is not installed"),
            ),
            patch.object(sys, "stderr", errors),
        ):
            self.assertEqual(cli.profile(str(path)), 1)

        report = errors.getvalue()
        self.assertIn("schedule was not installed", report)
        self.assertIn("Claude CLI is not installed", report)
        self.assertIn("which claude", report)
        # The profile is on disk, so the retry command it points at has something to read.
        self.assertIn(str(automation.profile_path()), report)
        self.assertTrue(automation.profile_path().is_file())

    def test_a_blank_executor_reports_a_retry_command_instead_of_crashing(self) -> None:
        # executor: "" is a valid saved profile (no schedule chosen yet); scheduling
        # it anyway fails Agent("") before automation.install() is ever reached. The
        # widened `except` must still catch it rather than let the construction
        # raise straight past the handler.
        path = self.lore_home / "profile.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"role": "maintainer", "executor": ""}))

        errors = StringIO()
        with patch.object(sys, "stderr", errors):
            self.assertEqual(cli.profile(str(path)), 1)

        report = errors.getvalue()
        self.assertIn("schedule was not installed", report)
        self.assertIn(str(automation.profile_path()), report)

    def test_a_missing_executor_key_reports_a_retry_command_instead_of_crashing(
        self,
    ) -> None:
        # A partial-onboarding profile that never set "executor" comes back from
        # save_profile()'s exclude_unset=True with no "executor" key at all — distinct
        # from the blank-string case above. Bare `data["executor"]` raises KeyError,
        # which the except clause does not catch, escaping past the handler.
        path = self.lore_home / "profile.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"role": "maintainer"}))

        errors = StringIO()
        with patch.object(sys, "stderr", errors):
            self.assertEqual(cli.profile(str(path)), 1)

        report = errors.getvalue()
        self.assertIn("schedule was not installed", report)
        self.assertIn(str(automation.profile_path()), report)


class CaptureCommandTest(LoreTestCase):
    def test_capture_apply_reads_stdin_and_prints_the_outcome(self) -> None:
        payload = StringIO(json.dumps([{"title": "A lesson", "content": "the body"}]))
        with patch.object(sys, "stdin", payload), captured() as output:
            self.assertEqual(cli.capture_apply("-"), 0)
        saved = json.loads(output.getvalue())
        self.assertEqual(saved[0]["status"], "added")
        self.assertEqual(saved[0]["title"], "A lesson")
        with Store() as store:
            self.assertEqual(store.counts()["private"], 1)

    def test_capture_apply_reads_a_file(self) -> None:
        path = self.lore_home / "capture.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps([{"title": "A lesson", "content": "the body"}]))
        with captured() as output:
            self.assertEqual(cli.capture_apply(str(path)), 0)
        self.assertEqual(json.loads(output.getvalue())[0]["status"], "added")

    def test_an_invalid_batch_is_refused_before_anything_is_saved(self) -> None:
        payload = StringIO(json.dumps([{"title": "", "content": "x"}]))
        with patch.object(sys, "stdin", payload):
            with self.assertRaises(ValueError):
                cli.capture_apply("-")
        with Store() as store:
            self.assertEqual(store.counts()["private"], 0)


class BlueprintCommandTest(LoreTestCase):
    def _write(self, data: dict) -> str:
        path = self.lore_home / "blueprint-input.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(data))
        return str(path)

    def test_apply_then_show_renders_the_lore_map(self) -> None:
        with captured() as output:
            self.assertEqual(
                cli.blueprint_apply(
                    self._write(blueprint_input(persona="storyteller"))
                ),
                0,
            )
        self.assertIn("captured", output.getvalue().lower())
        self.assertIn(str(blueprint.lore_map_path()), output.getvalue())

        with captured() as output:
            self.assertEqual(cli.blueprint_show(), 0)
        self.assertIn("Chapters", output.getvalue())

    def test_apply_reads_the_blueprint_from_stdin(self) -> None:
        payload = StringIO(json.dumps(blueprint_input(name="Grace")))
        with patch.object(sys, "stdin", payload), captured():
            self.assertEqual(cli.blueprint_apply("-"), 0)
        self.assertEqual(blueprint.load_blueprint()["name"], "Grace")

    def test_show_falls_back_to_the_raw_blueprint_then_to_a_nudge(self) -> None:
        with captured() as output:
            self.assertEqual(cli.blueprint_show(), 0)
        self.assertIn("No blueprint yet", output.getvalue())

        blueprint.apply(self._write(blueprint_input()))
        blueprint.lore_map_path().unlink()
        with captured() as output:
            self.assertEqual(cli.blueprint_show(), 0)
        self.assertEqual(json.loads(output.getvalue())["name"], "Ada")


class PublicationApplyTest(LoreTestCase):
    """Approval is the only act that makes anything externally readable, so the
    guards on it are the product's central promise, not input validation."""

    def setUp(self) -> None:
        super().setUp()
        self.memory_id = self.seed_memory("Pricing lesson")

    def candidates(self, *overrides: dict) -> str:
        base = {
            "title": "Pricing claim",
            "content": "a bounded claim about pricing agent APIs",
            "topic": "pricing",
            "teaser": "What this claim tells a buyer about pricing",
            "provenance": [self.memory_id],
        }
        path = self.lore_home / "candidates.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps([base | o for o in (overrides or ({},))]))
        return str(path)

    @staticmethod
    def _attended():
        return patch.object(cli, "_interactive", return_value=True)

    def test_approval_refuses_to_run_unattended(self) -> None:
        # A piped or backgrounded approval is an agent approving on the owner's
        # behalf, which is the one thing that must never be possible.
        with patch.object(cli, "_interactive", return_value=False):
            with self.assertRaisesRegex(ValueError, "attended interactive terminal"):
                cli.publication_apply(self.candidates())
        with Store() as store:
            self.assertEqual(store.list_publications(), [])

    def test_interactive_requires_both_ends_of_the_terminal(self) -> None:
        for stdin, stdout, expected in (
            (True, True, True),
            (True, False, False),
            (False, True, False),
            (False, False, False),
        ):
            with self.subTest(stdin=stdin, stdout=stdout):
                with (
                    patch.object(sys.stdin, "isatty", return_value=stdin),
                    patch("sys.stdout.isatty", return_value=stdout),
                ):
                    self.assertIs(cli._interactive(), expected)

    def test_approve_edit_and_reject(self) -> None:
        path = self.candidates(
            {"title": "First claim"},
            {"title": "Second claim"},
            {"title": "Third claim"},
        )
        # Approve the first; edit then approve the second; reject the third.
        # The edit prompt asks title, teaser, sample, useful if, not useful if,
        # then content in that order.
        answers = [
            "a",
            "e",
            "Edited claim",
            "",
            "Two demos, one deck.",
            "",
            "",
            "",
            "a",
            "r",
        ]
        with (
            self._attended(),
            patch.object(cli, "ask", side_effect=answers),
            captured() as out,
        ):
            self.assertEqual(cli.publication_apply(path), 0)
        self.assertIn("Approved 2 publications", out.getvalue())
        with Store() as store:
            saved = {p.title: p for p in store.list_publications()}
        self.assertEqual(set(saved), {"First claim", "Edited claim"})
        # An empty answer at the edit prompt keeps the current value.
        self.assertEqual(
            saved["Edited claim"].content, "a bounded claim about pricing agent APIs"
        )
        self.assertEqual(saved["Edited claim"].sample, "Two demos, one deck.")

    def test_rejecting_everything_saves_nothing_and_says_so(self) -> None:
        with (
            self._attended(),
            patch.object(cli, "ask", return_value="r"),
            captured() as out,
        ):
            self.assertEqual(cli.publication_apply(self.candidates()), 0)
        self.assertIn("Approved 0 publications", out.getvalue())
        self.assertNotIn("answerable over MCP", out.getvalue())
        with Store() as store:
            self.assertEqual(store.list_publications(), [])

    def test_an_unrecognized_key_rejects_rather_than_approving(self) -> None:
        # The default at the prompt is `r`. A stray keystroke must never be the
        # thing that discloses a publication.
        with self._attended(), patch.object(cli, "ask", return_value="x"), captured():
            self.assertEqual(cli.publication_apply(self.candidates()), 0)
        with Store() as store:
            self.assertEqual(store.list_publications(), [])

    def test_quitting_keeps_what_was_already_approved(self) -> None:
        path = self.candidates({"title": "First claim"}, {"title": "Second claim"})
        with (
            self._attended(),
            patch.object(cli, "ask", side_effect=["a", "q"]),
            captured() as out,
        ):
            self.assertEqual(cli.publication_apply(path), 0)
        self.assertIn("Approved 1 publication", out.getvalue())
        with Store() as store:
            self.assertEqual(
                [p.title for p in store.list_publications()], ["First claim"]
            )

    def test_an_approval_tells_the_owner_it_is_reachable_and_how_to_undo(self) -> None:
        with (
            self._attended(),
            patch.object(cli, "ask", return_value="a"),
            captured() as out,
        ):
            cli.publication_apply(self.candidates())
        text = out.getvalue()
        self.assertIn("answerable over MCP", text)
        self.assertIn("lore publication revoke", text)
        # The topic is externally visible, so approving the card approves it too.
        self.assertIn("topic: pricing", text)

    def test_a_malformed_candidates_file_is_refused(self) -> None:
        for payload, message in (
            ({}, "valid array"),
            ([], "at least 1 item"),
            (["not an object"], "should be an object"),
        ):
            path = self.lore_home / "bad.json"
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(payload))
            with self.subTest(payload=payload):
                with self._attended():
                    with self.assertRaisesRegex(ValueError, message):
                        cli.publication_apply(str(path))

    def test_a_bad_candidate_is_refused_before_the_owner_sees_it(self) -> None:
        # Validation happens up front, so the owner is never shown a card that
        # cannot be saved, and a bad batch never half-applies.
        for override, message in (
            ({"title": "  "}, "at least 1 character"),
            ({"content": ""}, "at least 1 character"),
            ({"topic": ""}, "at least 1 character"),
            ({"teaser": ""}, "non-empty teaser"),
            ({"provenance": []}, "at least 1 item"),
            ({"provenance": "1"}, "valid array"),
            ({"provenance": [True]}, "valid integer"),
            ({"provenance": [9999]}, "unknown memories"),
            ({"extra": "field"}, "Extra inputs are not permitted"),
            ({"kind": "secret"}, "claim.*content"),
        ):
            with self.subTest(override=override):
                with self._attended(), patch.object(cli, "ask") as ask:
                    with self.assertRaisesRegex(ValueError, message):
                        cli.publication_apply(self.candidates(override))
                ask.assert_not_called()

    def test_a_content_candidate_keeps_its_kind(self) -> None:
        with self._attended(), patch.object(cli, "ask", return_value="a"), captured():
            cli.publication_apply(self.candidates({"kind": "content"}))
        with Store() as store:
            self.assertIs(store.list_publications()[0].kind, PublicationKind.CONTENT)

    def test_approving_without_a_deployed_node_stays_local(self) -> None:
        with self._attended(), patch.object(cli, "ask", return_value="a"), captured():
            with patch.object(cli, "push") as push:
                self.assertEqual(cli.publication_apply(self.candidates()), 0)
        push.assert_not_called()
        with Store() as store:
            self.assertFalse(store.setting("publish_pending", False))

    def test_approving_on_a_store_online_only_for_agents_waits_for_it_to_open(
        self,
    ) -> None:
        # XC-069: the deploy that opens it for sale, after a price and a payout
        # address, pushes what was approved; nothing goes out before that.
        with Store() as store:
            store.set_setting("node_url", "https://node.example/mcp")
            store.set_setting("node_selling", True)
            store.set_setting(deploy_module.SELLING_SETTING, False)
        with self._attended(), patch.object(cli, "ask", return_value="a"), captured():
            with patch.object(cli, "push") as push:
                self.assertEqual(cli.publication_apply(self.candidates()), 0)
        push.assert_not_called()
        with Store() as store:
            self.assertEqual(len(store.list_publications(active_only=True)), 1)
            self.assertFalse(store.setting("publish_pending", False))

    def test_approving_several_candidates_in_one_sitting_pushes_once_not_per_card(
        self,
    ) -> None:
        # MON-013: batched so the interactive loop in `publication_apply`
        # doesn't cost one edge write per approved card.
        path = self.candidates({"title": "First claim"}, {"title": "Second claim"})
        with Store() as store:
            store.set_setting("node_url", "https://node.example/mcp")
            store.set_setting("node_selling", True)
        with (
            self._attended(),
            patch.object(cli, "ask", side_effect=["a", "a"]),
            patch.object(cli, "push", return_value=0) as push,
            captured(),
        ):
            self.assertEqual(cli.publication_apply(path), 0)
        push.assert_called_once_with(str(cli.store_folder()))

    def test_a_desktop_approval_leaves_the_push_to_the_app(self) -> None:
        # APP-226: the app pushes once the owner confirms what goes out.
        with Store() as store:
            store.set_setting("node_url", "https://node.example/mcp")
            store.set_setting("node_selling", True)
        with (
            self._attended(),
            patch.dict(os.environ, {"LORE_HOLD_PUSH": "1"}),
            patch.object(cli, "ask", return_value="a"),
            patch.object(cli, "push") as push,
            captured(),
        ):
            self.assertEqual(cli.publication_apply(self.candidates()), 0)
        push.assert_not_called()
        with Store() as store:
            self.assertEqual(len(store.list_publications(active_only=True)), 1)
            self.assertTrue(store.setting("publish_pending", False))

    def test_a_failed_approval_push_is_recorded_never_silently_dropped(self) -> None:
        with Store() as store:
            store.set_setting("node_url", "https://node.example/mcp")
            store.set_setting("node_selling", True)
        with (
            self._attended(),
            patch.object(cli, "ask", return_value="a"),
            patch.object(cli, "push", side_effect=ValueError("wrangler down")),
            captured(),
            self.assertRaises(ValueError) as raised,
        ):
            cli.publication_apply(self.candidates())
        self.assertIn("lore push", str(raised.exception))
        with Store() as store:
            self.assertEqual(len(store.list_publications(active_only=True)), 1)
            self.assertTrue(store.setting("publish_pending", False))

    def drafted(self, *overrides: dict) -> list[dict]:
        """Stage candidates the way the desktop agent does: a JSON array on stdin."""
        with open(self.candidates(*overrides), encoding="utf-8") as batch:
            with patch.object(sys, "stdin", batch), captured():
                self.assertEqual(cli.publication_draft("-"), 0)
        return json.loads(self.staged_path.read_text(encoding="utf-8"))

    @property
    def staged_path(self) -> Path:
        return self.lore_home / "publish-candidates.json"

    def test_drafting_validates_then_stages_for_approval(self) -> None:
        with patch.object(cli.usage, "record") as record:
            staged = self.drafted({"title": "First"}, {"title": "Second"})
        record.assert_called_once_with("piece.drafted")
        self.assertEqual([c["title"] for c in staged], ["First", "Second"])
        with captured() as out:
            self.assertEqual(cli.publication_candidates(), 0)
        self.assertEqual(json.loads(out.getvalue()), staged)
        with self.assertRaisesRegex(ValueError, "unknown memories"):
            cli.publication_draft(self.candidates({"provenance": [9999]}))
        self.assertEqual(json.loads(self.staged_path.read_text()), staged)
        with Store() as store:
            self.assertEqual(store.list_publications(), [])

    def test_a_draft_that_repeats_a_piece_for_sale_is_skipped(self) -> None:
        with Store() as store:
            store.add_publication(
                title="Prove the real request path before calling a product ready",
                content="a bounded claim",
                topic="pricing",
                provenance=[self.memory_id],
            )
        batch = self.candidates(
            {"title": "Prove the real request path before calling it ready"},
            {"title": "Unit tests miss the install path"},
        )
        with captured(), redirect_stderr(StringIO()) as out:
            self.assertEqual(cli.publication_draft(batch), 0)
        staged = json.loads(self.staged_path.read_text(encoding="utf-8"))
        self.assertEqual(
            [c["title"] for c in staged], ["Unit tests miss the install path"]
        )
        self.assertIn("already for sale", out.getvalue())
        with self.assertRaisesRegex(ValueError, "already for sale"):
            cli.publication_draft(
                self.candidates(
                    {
                        "title": "Prove the real request path before calling a product ready"
                    }
                )
            )
        # Answering a bid from a memory that already has a standing piece is not a repeat.
        bid_draft = self.drafted(
            {
                "title": "Prove the real request path before calling a product ready",
                "bid": "k3v9q2m7xa",
            }
        )
        self.assertEqual(len(bid_draft), 1)
        self.assertEqual(bid_draft[0]["bid"], "k3v9q2m7xa")

    def test_nothing_is_staged_until_something_is_drafted(self) -> None:
        with captured() as out:
            self.assertEqual(cli.publication_candidates(), 0)
        self.assertEqual(json.loads(out.getvalue()), [])

    def test_the_desktop_app_approves_exactly_the_card_it_showed(self) -> None:
        first, second = self.drafted({"title": "First"}, {"title": "Second"})
        with desktop_stdin(json.dumps({"candidate": first, "approve": True})):
            with captured() as out:
                self.assertEqual(cli.publication_decide(), 0)
        self.assertEqual(json.loads(out.getvalue()), {"approved": 1, "remaining": 1})
        with desktop_stdin(json.dumps({"candidate": second, "approve": False})):
            with captured():
                self.assertEqual(cli.publication_decide(), 0)
        with Store() as store:
            self.assertEqual([p.title for p in store.list_publications()], ["First"])
        self.assertFalse(self.staged_path.exists())

    def test_an_answer_to_a_bid_keeps_the_bid_from_draft_to_piece(self) -> None:
        (drafted,) = self.drafted({"bid": "k3v9q2m7xa"})
        self.assertEqual(drafted["bid"], "k3v9q2m7xa")
        with desktop_stdin(json.dumps({"candidate": drafted, "approve": True})):
            with captured():
                self.assertEqual(cli.publication_decide(), 0)
        with Store() as store:
            [piece] = store.list_publications()
        self.assertEqual(piece.bid, "k3v9q2m7xa")
        with self.assertRaisesRegex(ValueError, "bid"):
            cli.publication_draft(self.candidates({"bid": "not a bid"}))

    def test_the_desktop_app_pushes_each_approved_card_immediately(self) -> None:
        # MON-013, mirroring MON-004's granularity: the desktop app calls
        # `publication_decide` once per card, so each call is already one
        # discrete owner action — push per call, not batched.
        first, second = self.drafted({"title": "First"}, {"title": "Second"})
        with Store() as store:
            store.set_setting("node_url", "https://node.example/mcp")
            store.set_setting("node_selling", True)
        with (
            desktop_stdin(json.dumps({"candidate": first, "approve": True})),
            patch.object(cli, "push", return_value=0) as push,
            captured(),
        ):
            self.assertEqual(cli.publication_decide(), 0)
        push.assert_called_once_with(str(cli.store_folder()))
        with (
            desktop_stdin(json.dumps({"candidate": second, "approve": True})),
            patch.object(cli, "push", return_value=0) as push,
            captured(),
        ):
            self.assertEqual(cli.publication_decide(), 0)
        push.assert_called_once_with(str(cli.store_folder()))

    def test_a_failed_desktop_approval_push_is_recorded_never_silently_dropped(
        self,
    ) -> None:
        (first,) = self.drafted()
        with Store() as store:
            store.set_setting("node_url", "https://node.example/mcp")
            store.set_setting("node_selling", True)
        with (
            desktop_stdin(json.dumps({"candidate": first, "approve": True})),
            patch.object(cli, "push", side_effect=ValueError("wrangler down")),
            captured(),
            self.assertRaises(ValueError) as raised,
        ):
            cli.publication_decide()
        self.assertIn("lore push", str(raised.exception))
        with Store() as store:
            self.assertEqual(len(store.list_publications(active_only=True)), 1)
            self.assertTrue(store.setting("publish_pending", False))
        # A failed push must not leave the card stuck in staged.json — retrying
        # the same call would otherwise re-approve it and duplicate the
        # publication (round 1 review finding).
        with captured() as out:
            cli.publication_candidates()
        self.assertEqual(json.loads(out.getvalue()), [])

    def test_the_owner_can_edit_prose_but_not_a_drafts_identity(self) -> None:
        (original,) = self.drafted()
        edited = original | {
            "title": "Owner title",
            "teaser": "What did the owner clarify?",
            "content": "The owner's final wording.",
        }
        for field, value in (
            ("topic", "different"),
            ("kind", "content"),
            ("provenance", [self.seed_memory("other evidence")]),
            ("bid", "k3v9q2m7xa"),
        ):
            with self.subTest(field=field):
                payload = {
                    "original": original,
                    "candidate": edited | {field: value},
                    "approve": True,
                }
                with desktop_stdin(json.dumps(payload)):
                    with self.assertRaisesRegex(ValueError, "only a draft's wording"):
                        cli.publication_decide()
        with desktop_stdin(
            json.dumps(
                {
                    "original": original,
                    "candidate": edited | {"teaser": ""},
                    "approve": True,
                }
            )
        ):
            with self.assertRaisesRegex(ValueError, "non-empty teaser"):
                cli.publication_decide()
        self.assertTrue(self.staged_path.exists())
        with desktop_stdin(
            json.dumps({"original": original, "candidate": edited, "approve": True})
        ):
            with captured():
                self.assertEqual(cli.publication_decide(), 0)
        with Store() as store:
            publication = store.list_publications()[0]
        self.assertEqual(
            (publication.title, publication.teaser, publication.content),
            (edited["title"], edited["teaser"], edited["content"]),
        )
        self.assertEqual(publication.kind.value, original["kind"])
        self.assertEqual(publication.topic, original["topic"])
        self.assertEqual(publication.provenance, original["provenance"])
        self.assertFalse(self.staged_path.exists())

    def test_identical_drafts_are_consumed_one_card_at_a_time(self) -> None:
        memory = self.seed_memory("twin evidence")
        card = {
            "title": "Twin claim",
            "teaser": "What did the twin runs show?",
            "content": "The same lesson, drafted twice.",
            "kind": "claim",
            "topic": "testing",
            "provenance": [memory],
        }
        with desktop_stdin(json.dumps([card, card])), captured():
            cli.publication_draft("-")
        self.assertEqual(cli._candidates_path().stat().st_mode & 0o777, 0o600)
        with (
            desktop_stdin(json.dumps({"candidate": card, "approve": False})),
            captured() as out,
        ):
            self.assertEqual(cli.publication_decide(), 0)
        self.assertEqual(json.loads(out.getvalue())["remaining"], 1)
        with (
            desktop_stdin(json.dumps({"candidate": card, "approve": True})),
            captured(),
        ):
            self.assertEqual(cli.publication_decide(), 0)
        with Store() as store:
            self.assertEqual(len(store.list_publications(active_only=True)), 1)

    def test_a_card_that_was_never_drafted_or_was_altered_saves_nothing(self) -> None:
        (first,) = self.drafted()
        for candidate, message in (
            (first | {"content": "a different claim"}, "not drafted"),
            (first | {"extra": 1}, "Extra inputs"),
            ({}, "Field required"),
        ):
            with self.subTest(candidate=candidate):
                with desktop_stdin(
                    json.dumps({"candidate": candidate, "approve": True})
                ):
                    with self.assertRaisesRegex(ValueError, message):
                        cli.publication_decide()
        with Store() as store:
            self.assertEqual(store.list_publications(), [])
        self.assertTrue(self.staged_path.exists())

    def test_stdin_decisions_are_refused_off_the_desktop_app(self) -> None:
        # Only the key Electron main wrote this launch opens the gate: the old
        # marker, a guess, or the right key on a TTY is the model's shell or a script.
        (first,) = self.drafted()
        payload = json.dumps({"candidate": first, "approve": True})
        with tempfile.TemporaryDirectory() as directory:
            write_launch_key(Path(directory) / "attended", "launch-key")
            for env, tty in (
                ({"LORE_ATTENDED_KEY": ""}, False),
                ({"LORE_ATTENDED_KEY": "", "LORE_ATTENDED_SURFACE": "desktop"}, False),
                ({"LORE_ATTENDED_KEY": "guess"}, False),
                ({"LORE_ATTENDED_KEY": "launch-key"}, True),
            ):
                stdin = StringIO(payload)
                with self.subTest(env=env, tty=tty):
                    with (
                        patch.object(
                            cli, "attended_folder", return_value=Path(directory)
                        ),
                        patch.dict(os.environ, env),
                        patch.object(sys, "stdin", stdin),
                        patch.object(stdin, "isatty", return_value=tty),
                    ):
                        with self.assertRaisesRegex(
                            ValueError, "only from the Lore desktop app"
                        ):
                            cli.publication_decide()
        with Store() as store:
            self.assertEqual(store.list_publications(), [])
        self.assertTrue(self.staged_path.exists())

    def test_no_key_file_means_no_desktop_app(self) -> None:
        with (
            patch.object(cli, "attended_folder", return_value=Path("/nonexistent")),
            patch.dict(os.environ, {"LORE_ATTENDED_KEY": "launch-key"}),
            patch.object(sys, "stdin", StringIO("")),
        ):
            self.assertFalse(cli._attended())

    @contextmanager
    def _keys(self) -> Iterator[Path]:
        """A Lore folder with an empty `attended.d`, standing in for the account's."""
        with (
            tempfile.TemporaryDirectory() as directory,
            patch.object(cli, "attended_folder", return_value=Path(directory)),
            patch.object(sys, "stdin", StringIO("")),
        ):
            (Path(directory) / "attended.d").mkdir(mode=0o700)
            yield Path(directory)

    def _accepts(self, key: str) -> bool:
        with patch.dict(os.environ, {"LORE_ATTENDED_KEY": key}):
            return cli._attended()

    def test_each_running_app_keeps_its_own_key(self) -> None:
        with self._keys() as folder:
            write_launch_key(folder / "attended.d/one", "101\nfirst-key\n")
            write_launch_key(folder / "attended.d/two", "202\nsecond-key\n")
            self.assertTrue(self._accepts("first-key"))
            self.assertTrue(self._accepts("second-key"))
            self.assertFalse(self._accepts("third-key"))
            self.assertFalse(self._accepts("101"))

    def test_the_older_single_key_file_still_works_for_one_release(self) -> None:
        with self._keys() as folder:
            write_launch_key(folder / "attended", "legacy-key")
            write_launch_key(folder / "attended.d/one", "101\nnew-key\n")
            self.assertTrue(self._accepts("legacy-key"))
            self.assertTrue(self._accepts("new-key"))

    def test_only_small_regular_files_count_as_keys(self) -> None:
        with self._keys() as folder:
            elsewhere = folder / "elsewhere"
            elsewhere.write_text("linked-key", encoding="utf-8")
            (folder / "attended.d/link").symlink_to(elsewhere)
            (folder / "attended").symlink_to(elsewhere)
            big = "x" * cli.KEY_FILE_BYTES + "\nbig-key\n"
            write_launch_key(folder / "attended.d/big", big)
            (folder / "attended.d/folder").mkdir()
            os.mkfifo(folder / "attended.d/pipe")
            for key in ("linked-key", "big-key"):
                self.assertFalse(self._accepts(key), key)

    def test_a_crowded_folder_is_read_only_so_far(self) -> None:
        with self._keys() as folder:
            for i in range(cli.KEY_FILES * 2):
                write_launch_key(folder / f"attended.d/{i}", f"{i}\nkey-{i}\n")
            accepted = [
                i for i in range(cli.KEY_FILES * 2) if self._accepts(f"key-{i}")
            ]
            self.assertEqual(len(accepted), cli.KEY_FILES)

    def test_junk_in_the_folder_cannot_crowd_out_a_real_key(self) -> None:
        with self._keys() as folder:
            for i in range(255):
                (folder / f"attended.d/junk-{i}").mkdir()
            write_launch_key(folder / "attended.d/launch", "1\nreal-key\n")
            self.assertTrue(self._accepts("real-key"))

    def test_only_the_owners_closed_files_count(self) -> None:
        with self._keys() as folder:
            write_launch_key(folder / "attended.d/open", "1\nopen-key\n")
            (folder / "attended.d/open").chmod(0o644)
            write_launch_key(folder / "attended.d/linked", "1\nlinked-key\n")
            os.link(folder / "attended.d/linked", folder / "elsewhere")
            write_launch_key(folder / "attended", "legacy-key")
            (folder / "attended").chmod(0o644)
            for key in ("open-key", "linked-key", "legacy-key"):
                self.assertFalse(self._accepts(key), key)
            write_launch_key(folder / "attended.d/mine", "1\nmine-key\n")
            self.assertTrue(self._accepts("mine-key"))
            with patch.object(cli.os, "getuid", return_value=os.getuid() + 1):
                self.assertFalse(self._accepts("mine-key"), "someone else's file")

    def test_only_the_owners_closed_folder_counts(self) -> None:
        with self._keys() as folder:
            write_launch_key(folder / "attended.d/launch", "1\nlaunch-key\n")
            (folder / "attended.d").chmod(0o755)
            self.assertFalse(self._accepts("launch-key"), "a folder others can read")
            (folder / "attended.d").chmod(0o700)
            self.assertTrue(self._accepts("launch-key"))
            (folder / "attended.d").rename(folder / "real")
            (folder / "attended.d").symlink_to(folder / "real")
            self.assertFalse(self._accepts("launch-key"), "a link to a folder")

    def test_the_key_is_read_from_the_account_home_not_home(self) -> None:
        # A shell can point HOME anywhere it can write; the account's home stays put.
        with tempfile.TemporaryDirectory() as directory:
            account, moved = Path(directory) / "account", Path(directory) / "moved"
            for home, key in ((account, "launch-key"), (moved, "planted-key")):
                path = home / "Library/Application Support/Lore/attended.d/launch"
                write_launch_key(path, f"1\n{key}\n")
            user = MagicMock(pw_dir=str(account))
            for key, attended in (("planted-key", False), ("launch-key", True)):
                with (
                    self.subTest(key=key),
                    patch.object(cli.pwd, "getpwuid", return_value=user),
                    patch.dict(
                        os.environ, {"HOME": str(moved), "LORE_ATTENDED_KEY": key}
                    ),
                    patch.object(sys, "stdin", StringIO("")),
                ):
                    self.assertEqual(cli._attended(), attended)


class PublicationExtrasTest(LoreTestCase):
    """New free parts for a live piece go through the same owner gate as a new
    piece, and change it in place: same public id, same paid content."""

    def setUp(self) -> None:
        super().setUp()
        with Store() as store:
            self.piece = store.add_publication(
                title="Pricing claim",
                content="a bounded claim about pricing agent APIs",
                topic="pricing",
                teaser="What did pricing teach?",
                provenance=[self.seed_memory("Pricing lesson")],
            )
            self.public_id = store.active_publication(self.piece).public_id

    def drafted(self, *overrides: dict) -> list[dict]:
        base = {"publication_id": self.piece, "sample": "We started at a dollar."}
        batch = json.dumps([base | o for o in (overrides or ({},))])
        with patch.object(sys, "stdin", StringIO(batch)), captured():
            self.assertEqual(cli.extras_draft("-"), 0)
        return json.loads(cli._extras_path().read_text(encoding="utf-8"))

    def live(self):
        with Store() as store:
            return store.active_publication(self.piece)

    def test_drafting_stages_without_changing_the_piece(self) -> None:
        (staged,) = self.drafted({"useful_if": "you price an API"})
        self.assertEqual(cli._extras_path().stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.live().sample, "")
        with captured() as out:
            self.assertEqual(cli.extras_candidates(), 0)
        (card,) = json.loads(out.getvalue())
        self.assertEqual(card["extras"], staged)
        self.assertEqual(card["piece"]["title"], "Pricing claim")
        self.assertNotIn("content", card["piece"])
        for bad, message in (
            ({"publication_id": 9999}, "no active publication"),
            ({"sample": "a bounded claim about pricing agent APIs"}, "free sample"),
            ({"title": "x"}, "Extra inputs"),
        ):
            with self.subTest(bad=bad), self.assertRaisesRegex(ValueError, message):
                self.drafted(bad)
        self.assertEqual(json.loads(cli._extras_path().read_text()), [staged])

    def test_the_desktop_app_updates_the_piece_in_place_and_pushes(self) -> None:
        first, second = self.drafted({}, {"useful_if": "you sell to developers"})
        edited = first | {"sample": "The owner's own excerpt."}
        with Store() as store:
            store.set_setting("node_url", "https://node.example/mcp")
            store.set_setting("node_selling", True)
        with (
            desktop_stdin(
                json.dumps({"original": first, "extras": edited, "approve": True})
            ),
            patch.object(cli, "push", return_value=0) as push,
            captured() as out,
        ):
            self.assertEqual(cli.extras_decide(), 0)
        push.assert_called_once_with(str(cli.store_folder()))
        self.assertEqual(json.loads(out.getvalue()), {"approved": 1, "remaining": 1})
        piece = self.live()
        self.assertEqual(
            (piece.public_id, piece.sample, piece.content),
            (
                self.public_id,
                "The owner's own excerpt.",
                "a bounded claim about pricing agent APIs",
            ),
        )
        with desktop_stdin(json.dumps({"extras": second, "approve": False})):
            with captured():
                self.assertEqual(cli.extras_decide(), 0)
        self.assertEqual(self.live().useful_if, "")
        self.assertFalse(cli._extras_path().exists())
        with Store() as store:
            self.assertEqual(len(store.list_publications()), 1)

    def test_a_batch_saves_every_card_then_pushes_once(self) -> None:
        with Store() as store:
            other = store.add_publication(
                title="Other",
                content="other paid text",
                topic="pricing",
                provenance=[self.seed_memory("Other lesson")],
            )
            store.set_setting("node_url", "https://node.example/mcp")
            store.set_setting("node_selling", True)
        first, second, third = self.drafted(
            {},
            {"publication_id": other, "useful_if": "you sell to developers"},
            {"useful_if": "never approved"},
        )
        batch = [
            {
                "original": first,
                "extras": first | {"sample": "Edited."},
                "approve": True,
            },
            {"extras": second, "approve": True},
        ]
        with (
            desktop_stdin(json.dumps(batch)),
            patch.object(cli, "push", return_value=0) as push,
            captured() as out,
        ):
            self.assertEqual(cli.extras_decide(), 0)
        push.assert_called_once_with(str(cli.store_folder()))
        self.assertEqual(json.loads(out.getvalue()), {"approved": 2, "remaining": 1})
        self.assertEqual(self.live().sample, "Edited.")
        with Store() as store:
            self.assertEqual(
                store.active_publication(other).useful_if, "you sell to developers"
            )
        self.assertEqual(json.loads(cli._extras_path().read_text()), [third])

    def test_one_bad_card_in_a_batch_saves_none(self) -> None:
        (first,) = self.drafted()
        batch = [
            {"extras": first, "approve": True},
            {"extras": first | {"sample": "never drafted"}, "approve": True},
        ]
        with desktop_stdin(json.dumps(batch)):
            with self.assertRaisesRegex(ValueError, "not drafted"):
                cli.extras_decide()
        self.assertEqual(self.live().sample, "")
        self.assertEqual(json.loads(cli._extras_path().read_text()), [first])

    def test_a_card_must_be_drafted_and_keep_its_piece(self) -> None:
        with Store() as store:
            other = store.add_publication(
                title="Other",
                content="other paid text",
                topic="pricing",
                provenance=[self.seed_memory("Other lesson")],
            )
        (first,) = self.drafted()
        for payload, message in (
            ({"extras": first | {"sample": "never drafted"}}, "not drafted"),
            (
                {"original": first, "extras": first | {"publication_id": other}},
                "only a draft's wording",
            ),
        ):
            with self.subTest(payload=payload):
                with desktop_stdin(json.dumps(payload | {"approve": True})):
                    with self.assertRaisesRegex(ValueError, message):
                        cli.extras_decide()
        self.assertEqual(self.live().sample, "")
        self.assertTrue(cli._extras_path().exists())

    def test_piped_approval_is_refused(self) -> None:
        (first,) = self.drafted()
        with patch.object(sys, "stdin", StringIO(json.dumps({"extras": first}))):
            with self.assertRaisesRegex(ValueError, "only from the Lore desktop app"):
                cli.extras_decide()
        with (
            patch.object(cli, "_interactive", return_value=False),
            patch.object(cli, "_attended", return_value=False),
            self.assertRaisesRegex(ValueError, "attended terminal"),
        ):
            cli.extras_review()
        self.assertEqual(self.live().sample, "")

    def test_the_terminal_edits_approves_and_rejects(self) -> None:
        with Store() as store:
            other = store.add_publication(
                title="Other",
                content="other paid text",
                topic="pricing",
                provenance=[self.seed_memory("Other lesson")],
            )
        self.drafted({}, {"publication_id": other, "useful_if": "skip me"})
        answers = ["e", "", "you price an API", "", "a", "r"]
        with (
            patch.object(cli, "_interactive", return_value=True),
            patch.object(cli, "ask", side_effect=answers),
            captured() as out,
        ):
            self.assertEqual(cli.extras_review(), 0)
        self.assertIn("Updated 1 piece", out.getvalue())
        piece = self.live()
        self.assertEqual(
            (piece.sample, piece.useful_if),
            ("We started at a dollar.", "you price an API"),
        )
        with Store() as store:
            self.assertEqual(store.active_publication(other).useful_if, "")
        self.assertFalse(cli._extras_path().exists())


class PublicationCommandTest(LoreTestCase):
    def setUp(self) -> None:
        super().setUp()
        interactive = patch.object(cli, "_interactive", return_value=True)
        interactive.start()
        self.addCleanup(interactive.stop)
        self.memory_id = self.seed_memory("Pricing lesson")

    def publish(
        self, title: str = "Pricing claim", provenance: list[int] | None = None
    ) -> int:
        with Store() as store:
            return store.add_publication(
                title=title,
                content="a bounded claim",
                topic="pricing",
                provenance=provenance or [self.memory_id],
            )

    def test_list_shows_state_and_ids_or_points_at_the_skill(self) -> None:
        with captured() as out:
            self.assertEqual(cli.publication_list(), 0)
        self.assertIn("No publications", out.getvalue())
        self.assertIn("lore-publish", out.getvalue())

        active = self.publish("Active claim")
        revoked = self.publish("Revoked claim")
        with Store() as store:
            store.revoke_publication(revoked)
        with captured() as out:
            cli.publication_list()
        text = out.getvalue()
        for expected in (
            "Active claim",
            "Revoked claim",
            "active",
            "revoked",
            f"id {active}",
            f"id {revoked}",
        ):
            with self.subTest(expected=expected):
                self.assertIn(expected, text)

    def test_list_shows_what_changed_and_a_diff_behind_a_flag(self) -> None:
        self.publish()
        with Store() as store:
            store.put(
                source="test",
                origin="native",
                source_path="Pricing lesson",
                source_key="Pricing lesson",
                fingerprint="changed",
                title="Pricing lesson",
                content="a changed body",
            )
        with captured() as out:
            cli.publication_list()
        text = out.getvalue()
        self.assertIn('"Pricing lesson" was rewritten by', text)
        self.assertIn("-Pricing lesson about deployment", text)
        self.assertIn("+a changed body", text)

    def test_list_shows_changed_lines_that_start_with_dashes_or_pluses(self) -> None:
        def write(content: str, fingerprint: str) -> None:
            with Store() as store:
                store.put(
                    source="test",
                    origin="native",
                    source_path="Pricing lesson",
                    source_key="Pricing lesson",
                    fingerprint=fingerprint,
                    title="Pricing lesson",
                    content=content,
                )

        # The snapshot taken at publish holds the approved text.
        write("title\n---\nbody\n--flag", "approved")
        self.publish()
        write("title\nbody\n++x", "changed")
        with captured() as out:
            cli.publication_list()
        lines = out.getvalue().splitlines()
        for expected in ("      ----", "      ---flag", "      +++x"):
            with self.subTest(expected=expected):
                self.assertIn(expected, lines)
        text = out.getvalue()
        self.assertNotIn("--- approved", text)
        self.assertNotIn("+++ current", text)

    def test_list_groups_publications_flagged_by_the_same_change(self) -> None:
        first = self.publish("First claim")
        second = self.publish("Second claim")
        with Store() as store:
            store.put(
                source="test",
                origin="native",
                source_path="Pricing lesson",
                source_key="Pricing lesson",
                fingerprint="changed",
                title="Pricing lesson",
                content="a changed body",
            )
        with captured() as out:
            cli.publication_list()
        text = out.getvalue()
        self.assertIn(f"lore publication reapprove {first} {second}", text)

    def test_list_degrades_to_name_and_date_without_a_snapshot(self) -> None:
        pid = self.publish()
        with Store() as store:
            store.db.execute(
                "DELETE FROM publication_sources WHERE publication_id=?", (pid,)
            )
            store.db.commit()
            store.put(
                source="test",
                origin="native",
                source_path="Pricing lesson",
                source_key="Pricing lesson",
                fingerprint="changed",
                title="Pricing lesson",
                content="a changed body",
            )
        with captured() as out:
            cli.publication_list()
        text = out.getvalue()
        self.assertIn('"Pricing lesson" was rewritten by', text)
        self.assertIn("no snapshot from before this feature shipped", text)

    def test_owner_actions_refuse_pipes_that_are_not_the_desktop_app(self) -> None:
        pid = self.publish()
        with patch.object(cli, "_interactive", return_value=False):
            for action in (
                lambda: cli.publication_revoke(pid),
                lambda: cli.publication_reapprove([pid]),
                lambda: cli.push(str(cli.store_folder())),
            ):
                with self.assertRaisesRegex(
                    ValueError, "attended terminal or the Lore desktop app"
                ):
                    action()
            with desktop_stdin(""), patch.object(cli, "push") as push, captured():
                self.assertEqual(cli.publication_revoke(pid), 0)
            push.assert_not_called()

    def test_revoke_without_a_deployed_node_stays_local(self) -> None:
        pid = self.publish()
        with patch.object(cli, "push") as push, captured() as out:
            self.assertEqual(cli.publication_revoke(pid), 0)
        push.assert_not_called()
        self.assertIn(f"Revoked publication {pid}", out.getvalue())
        with Store() as store:
            self.assertEqual(store.list_publications(active_only=True), [])
            self.assertFalse(store.setting("revocation_pending", False))

    def test_revoke_pushes_to_the_deployed_node_immediately(self) -> None:
        # "Immediately" is the MON-004 invariant: revoking may not wait for
        # whenever the owner next remembers to push.
        pid = self.publish()
        with Store() as store:
            store.set_setting("node_url", "https://node.example/mcp")
            store.set_setting("node_selling", True)
        with patch.object(cli, "push", return_value=0) as push, captured():
            self.assertEqual(cli.publication_revoke(pid), 0)
        push.assert_called_once_with(str(cli.store_folder()))

    def test_a_desktop_revoke_leaves_the_push_to_the_app(self) -> None:
        pid = self.publish()
        with Store() as store:
            store.set_setting("node_url", "https://node.example/mcp")
            store.set_setting("node_selling", True)
        with (
            patch.dict(os.environ, {"LORE_HOLD_PUSH": "1"}),
            patch.object(cli, "push") as push,
            captured(),
        ):
            self.assertEqual(cli.publication_revoke(pid), 0)
        push.assert_not_called()
        with Store() as store:
            self.assertEqual(store.list_publications(active_only=True), [])
            self.assertTrue(store.setting("revocation_pending", False))

    def test_a_failed_revocation_push_is_recorded_never_silently_dropped(self) -> None:
        pid = self.publish()
        with Store() as store:
            store.set_setting("node_url", "https://node.example/mcp")
            store.set_setting("node_selling", True)
        with (
            patch.object(cli, "push", side_effect=ValueError("wrangler down")),
            captured(),
            self.assertRaises(ValueError) as raised,
        ):
            cli.publication_revoke(pid)
        self.assertIn("lore push", str(raised.exception))
        with Store() as store:
            # The local revocation still landed...
            self.assertEqual(store.list_publications(active_only=True), [])
            # ...and the unreached edge is recorded, not forgotten.
            self.assertTrue(store.setting("revocation_pending", False))

    def test_reapprove_clears_the_stale_flag_without_changing_the_text(self) -> None:
        pid = self.publish()
        with Store() as store:
            store.put(
                source="test",
                origin="native",
                source_path="Pricing lesson",
                source_key="Pricing lesson",
                fingerprint="changed",
                title="Pricing lesson",
                content="a changed body",
            )
            self.assertEqual([p.id for p in store.stale_publications()], [pid])
        with captured() as out:
            self.assertEqual(cli.publication_reapprove([pid]), 0)
        self.assertIn(f"Re-approved publication {pid}", out.getvalue())
        with Store() as store:
            self.assertEqual(store.stale_publications(), [])
            self.assertEqual(store.list_publications()[0].content, "a bounded claim")

    def test_reapprove_accepts_multiple_ids_as_one_decision(self) -> None:
        other_memory = self.seed_memory("Other lesson")
        first = self.publish()
        second = self.publish(title="Other claim", provenance=[other_memory])
        with Store() as store:
            store.put(
                source="test",
                origin="native",
                source_path="Pricing lesson",
                source_key="Pricing lesson",
                fingerprint="changed",
                title="Pricing lesson",
                content="a changed body",
            )
            store.put(
                source="test",
                origin="native",
                source_path="Other lesson",
                source_key="Other lesson",
                fingerprint="changed-too",
                title="Other lesson",
                content="a different changed body",
            )
            self.assertEqual(
                {p.id for p in store.stale_publications()}, {first, second}
            )
        with captured() as out:
            self.assertEqual(cli.publication_reapprove([first, second]), 0)
        self.assertIn(f"Re-approved publications {first}, {second}", out.getvalue())
        with Store() as store:
            self.assertEqual(store.stale_publications(), [])

    def test_acting_on_an_unknown_id_is_a_clean_error(self) -> None:
        for command, arg in (
            (cli.publication_revoke, 404),
            (cli.publication_reapprove, [404]),
        ):
            with self.subTest(command=command.__name__):
                with self.assertRaisesRegex(ValueError, "publication not found"):
                    command(arg)


class PushTest(LoreTestCase):
    """`lore push` is what makes a local revocation true at the edge."""

    def setUp(self) -> None:
        super().setUp()
        interactive = patch.object(cli, "_interactive", return_value=True)
        interactive.start()
        self.addCleanup(interactive.stop)
        self.memory_id = self.seed_memory("Pricing lesson")
        self.worker = self.store
        self.worker.mkdir(parents=True)
        (self.worker / "wrangler.jsonc").write_text("{}")
        # A store its owner opened for sale (XC-069); unset is a new store that sells nothing.
        with Store() as store:
            store.set_setting(deploy_module.SELLING_SETTING, True)

    def publish(self, **overrides: object) -> int:
        with Store() as store:
            return store.add_publication(
                **{
                    "title": "Pricing claim",
                    "content": "a bounded claim",
                    "topic": "pricing",
                    "provenance": [self.memory_id],
                }
                | overrides
            )

    def active(self) -> list:
        with Store() as store:
            return store.list_publications(active_only=True)

    def push_sql(self, publications: list) -> str:
        with Store() as store:
            return cli._push_sql(publications, store.answer_settings(), "")

    def _push(self, returncode: int = 0, **kwargs: object):
        result = subprocess.CompletedProcess(("wrangler",), returncode)
        with patch("subprocess.run", return_value=result) as run, captured() as out:
            code = cli.push(str(self.worker), **kwargs)  # type: ignore[arg-type]
        return code, run, out

    def test_push_replaces_the_whole_set_rather_than_diffing(self) -> None:
        # Full replace is what guarantees a revoked publication is gone: nothing
        # absent from the script survives it. Full replace includes the schema
        # (DROP+CREATE) so a node deployed before the current columns existed
        # converges on the current shape.
        kept = self.publish(title="Kept claim", teaser="an ad")
        gone = self.publish(title="Gone claim")
        with Store() as store:
            store.revoke_publication(gone)
            kept_public_id = next(
                p.public_id for p in store.list_publications() if p.id == kept
            )
        sql = self.push_sql(self.active())
        self.assertIn("DROP TABLE IF EXISTS publications;", sql)
        self.assertIn("CREATE TABLE publications", sql)
        self.assertIn("Kept claim", sql)
        self.assertNotIn("Gone claim", sql)
        self.assertIn(f"'{kept_public_id}'", sql)
        # The local integer id never leaves this machine — the edge is keyed
        # on the opaque public id, so revocations leave no visible gap.
        self.assertNotIn(f"({kept},", sql)

    def test_push_sql_carries_the_support_email(self) -> None:
        with Store() as store:
            sql = cli._push_sql(
                [], store.answer_settings(), "", support_email="help@example.com"
            )
        self.assertIn("VALUES ('support_email','help@example.com');", sql)

    def test_push_sql_carries_the_price_so_it_needs_no_redeploy(self) -> None:
        with Store() as store:
            answer = store.answer_settings()
        sql = cli._push_sql([], answer, "", price_usd=1.0)
        self.assertIn("VALUES ('price_usd','1.000000');", sql)
        self.assertNotIn("'price_usd'", cli._push_sql([], answer, ""))

    def test_push_sql_escapes_quotes_rather_than_breaking_the_script(self) -> None:
        # An apostrophe in an owner's own prose would otherwise truncate the
        # statement and publish something they never approved.
        self.publish(
            title="Ada" + chr(39) + "s claim",
            content="it" + chr(39) + "s bounded",
            teaser="What Ada" + chr(39) + "s claim tells a buyer",
        )
        sql = self.push_sql(self.active())
        q = chr(39)
        self.assertIn(f"{q}Ada{q}{q}s claim{q}", sql)
        self.assertIn(f"{q}it{q}{q}s bounded{q}", sql)
        self.assertIn(f"{q}What Ada{q}{q}s claim tells a buyer{q}", sql)
        self.assertNotIn(f"{q}Ada{q}s claim{q}", sql)

    def test_push_sql_is_executable_sqlite_against_a_node_created_before_current_columns(
        self,
    ) -> None:
        self.publish(teaser="an ad", sample="a free bit", useful_if="you price APIs")
        sql = self.push_sql(self.active())
        with sqlite3.connect(":memory:") as db:
            db.execute(
                "CREATE TABLE publications (id INTEGER PRIMARY KEY, title TEXT NOT NULL, "
                "content TEXT NOT NULL, kind TEXT NOT NULL, topic TEXT NOT NULL DEFAULT '')"
            )
            db.executescript(sql)
            row = db.execute(
                "SELECT public_id, title, topic, teaser, sample, useful_if, not_useful_if "
                "FROM publications"
            ).fetchone()
        self.assertEqual(
            row,
            (
                self.active()[0].public_id,
                "Pricing claim",
                "pricing",
                "an ad",
                "a free bit",
                "you price APIs",
                "",
            ),
        )

    def test_an_empty_active_set_is_still_a_valid_push(self) -> None:
        # Revoking everything has to be pushable, or the final revocation can
        # never reach the edge.
        sql = self.push_sql([])
        self.assertIn("DROP TABLE IF EXISTS publications;", sql)
        self.assertNotIn("INSERT INTO publications", sql)

    def test_push_ships_the_stripe_account_beside_the_listed_name(self) -> None:
        with Store() as store:
            sql = cli._push_sql([], store.answer_settings(), "Ada", "acct_1Seller")
        self.assertIn("('stripe_account','acct_1Seller')", sql)
        self.assertIn("('listed_name','Ada')", sql)

    def test_push_ships_the_free_copies_setting(self) -> None:
        self.assertIn("('free_copies','3')", self.push_sql([]))
        with Store() as store:
            sql = cli._push_sql([], store.answer_settings(), "", "", 0)
        self.assertIn("('free_copies','0')", sql)

    def test_push_ships_the_answer_settings_alongside_publications(self) -> None:
        with Store() as store:
            store.set_setting(
                "proxy_preamble", "Ada" + chr(39) + "s public proxy charter"
            )
            store.set_setting("answer_price_usd", 0.5)
            store.set_setting("answer_enabled", True)
        sql = self.push_sql([])
        # CAP-039: every setting but the store's inbox key is replaced.
        self.assertIn("CREATE TABLE IF NOT EXISTS node_settings", sql)
        self.assertIn(
            "DELETE FROM node_settings WHERE key NOT IN "
            "('inbox_salt', 'inbox_public_key');",
            sql,
        )
        q = chr(39)
        self.assertIn(f"{q}Ada{q}{q}s public proxy charter{q}", sql)
        self.assertIn(f"{q}answer_price_usd{q},{q}0.500000{q}", sql)
        self.assertIn(f"{q}answer_enabled{q},{q}true{q}", sql)

    def test_push_ships_disabled_defaults_so_an_unconfigured_node_stays_off(
        self,
    ) -> None:
        sql = self.push_sql([])
        self.assertIn("'answer_enabled','false'", sql)
        self.assertIn("'answer_price_usd','0.000000'", sql)

    def test_push_refuses_a_hand_enabled_tier_missing_proxy_or_price(self) -> None:
        with Store() as store:
            store.set_setting("answer_enabled", True)
        with self.assertRaises(ValueError):
            self.push_sql([])

    def test_pushing_nothing_reports_it_as_valid_rather_than_an_error(self) -> None:
        # After revoking everything, the owner still has to push, and the node
        # serving nothing is the intended outcome — not a failure to explain.
        code, _, out = self._push()
        self.assertEqual(code, 0)
        self.assertIn("Pushed 0 active publications", out.getvalue())
        self.assertIn("valid state, not an error", out.getvalue())

    def test_push_targets_remote_by_default_and_local_on_request(self) -> None:
        self.publish()
        _, run, out = self._push()
        command = run.call_args.args[0]
        self.assertIn("--remote", command)
        self.assertNotIn("--local", command)
        self.assertEqual(run.call_args.kwargs["cwd"], self.worker)
        self.assertIn("deployed node", out.getvalue())

        _, run, out = self._push(local=True)
        self.assertIn("--local", run.call_args.args[0])
        self.assertIn("local dev database", out.getvalue())

    def test_a_remote_push_ties_the_card_account_to_this_store_and_a_local_one_does_not(
        self,
    ) -> None:
        with Store() as store:
            store.set_setting("stripe_account", "acct_1Seller")
            store.set_setting("stripe_account_token", "a" * 64)
            store.set_setting("node_url", "https://ada.workers.dev/mcp")
            store.set_setting("node_selling", True)
        with patch.object(cli.cards_module, "bind") as bind:
            self._push(local=True)
            bind.assert_not_called()
            self._push()
        bind.assert_called_once_with(
            "acct_1Seller", "a" * 64, "https://ada.workers.dev"
        )

    def test_a_push_still_succeeds_when_card_checkout_is_unreachable(self) -> None:
        with Store() as store:
            store.set_setting("stripe_account", "acct_1Seller")
            store.set_setting("stripe_account_token", "a" * 64)
            store.set_setting("node_url", "https://ada.workers.dev/mcp")
            store.set_setting("node_selling", True)
        with (
            patch.object(cli.cards_module, "bind", side_effect=OSError("offline")),
            patch.object(cli, "warn") as warned,
        ):
            code, _run, _out = self._push()
        self.assertEqual(code, 0)
        self.assertIn("can't pay by card until the next push", warned.call_args.args[0])

    def test_a_remote_push_clears_a_pending_revocation_but_a_local_one_does_not(
        self,
    ) -> None:
        # A remote push is a full replace, so it discharges the debt; a push
        # to the local dev database proves nothing about the deployed node.
        with Store() as store:
            store.set_setting("revocation_pending", True)
        self._push(local=True)
        with Store() as store:
            self.assertTrue(store.setting("revocation_pending", False))
        self._push()
        with Store() as store:
            self.assertFalse(store.setting("revocation_pending", True))

    def test_a_remote_push_clears_a_pending_publish_but_a_local_one_does_not(
        self,
    ) -> None:
        # MON-013's mirror of the revocation case above: a remote push is a
        # full replace, so it discharges a pending approval too.
        with Store() as store:
            store.set_setting("publish_pending", True)
        self._push(local=True)
        with Store() as store:
            self.assertTrue(store.setting("publish_pending", False))
        self._push()
        with Store() as store:
            self.assertFalse(store.setting("publish_pending", True))

    def test_a_failed_edge_write_is_retried_once_before_it_fails_the_push(
        self,
    ) -> None:
        # The edge write is transactional, and Cloudflare has refused the first
        # write after a sign-in refresh and accepted the next; the retry is
        # what keeps that from reaching the owner. A second failure is real.
        self.publish()
        failed = subprocess.CompletedProcess(("wrangler",), 1)
        passed = subprocess.CompletedProcess(("wrangler",), 0)
        with (
            patch("subprocess.run", side_effect=[failed, passed]) as run,
            patch("time.sleep") as sleep,
            captured() as out,
        ):
            self.assertEqual(cli.push(str(self.worker)), 0)
        self.assertEqual(run.call_count, 2)
        self.assertEqual(run.call_args_list[0], run.call_args_list[1])
        sleep.assert_called_once()
        self.assertIn("Pushed 1 active publication", out.getvalue())
        with (
            patch("subprocess.run", side_effect=[failed, failed]) as run,
            patch("time.sleep"),
            captured(),
            self.assertRaisesRegex(ValueError, "could not write the edge database"),
        ):
            cli.push(str(self.worker))
        self.assertEqual(run.call_count, 2)
        with Store() as store:
            self.assertEqual(store.recent_jobs()[0].summary, "edge_write_failed")

    def test_a_wedged_edge_write_is_bounded_rather_than_hanging_the_push(
        self,
    ) -> None:
        # MON-023: the D1 write inside `_push` is routed through
        # `deploy_module._run`, so a wedged `wrangler d1 execute` (no attended
        # terminal to answer a hung prompt) must fail after
        # SUBPROCESS_TIMEOUT_S rather than hang the push — and the owner's
        # turn — forever, the same way every other deploy-chain subprocess
        # already does.
        self.publish()
        error = subprocess.TimeoutExpired(
            ("wrangler", "d1", "execute"), 300, output="", stderr="stuck"
        )
        with (
            patch("subprocess.run", side_effect=error),
            captured(),
            self.assertRaisesRegex(ValueError, "could not write the edge database"),
        ):
            cli.push(str(self.worker))
        with Store() as store:
            self.assertEqual(store.recent_jobs()[0].summary, "edge_write_failed")

    def test_the_sql_file_is_cleaned_up_after_a_push(self) -> None:
        self.publish()
        _, run, _ = self._push()
        command = run.call_args.args[0]
        script = command[command.index("--file") + 1]
        self.assertFalse(Path(script).exists())

    def test_pushing_without_a_node_says_how_to_get_one(self) -> None:
        with self.assertRaisesRegex(ValueError, "lore node deploy"):
            cli.push(str(self.lore_home / "absent"))

    def test_a_wrangler_failure_names_the_likely_causes(self) -> None:
        self.publish()
        with self.assertRaisesRegex(ValueError, "wrangler login"):
            self._push(returncode=1)

    def test_a_failed_push_surfaces_the_subprocess_error_over_the_fixed_guess(
        self,
    ) -> None:
        # MON-012: a push failure unrelated to login/D1 (e.g. a broken Node
        # environment) was previously misattributed to wrangler login/D1 by a
        # fixed guess message that never looked at the subprocess's own
        # output. The real cause must be visible without --verbose.
        self.publish()
        failed = subprocess.CompletedProcess(
            ("wrangler",), 1, stdout="", stderr="node:internal MODULE_NOT_FOUND"
        )
        with (
            patch("subprocess.run", return_value=failed),
            patch("time.sleep"),
            captured(),
            self.assertRaisesRegex(ValueError, "MODULE_NOT_FOUND"),
        ):
            cli.push(str(self.worker))

    def test_a_store_not_selling_is_sent_no_piece_and_never_told_to_sell(
        self,
    ) -> None:
        # XC-069: an explicit no gets settings and the agents' inbox keys only,
        # never a piece's text; a store from before the choice sends no key.
        self.publish(content="PIECE-TEXT", teaser="an ad")
        # (choice, address, pieces sent, selling key sent)
        cases = (
            (False, "https://lore.example.workers.dev/mcp", False, "false"),
            # A store from before XC-069, address recorded or kept by hand with
            # --worker-dir (Codex scenario 2): exactly as 0.1.15 pushed it.
            (None, None, True, None),
            (None, "https://lore.example.workers.dev/mcp", True, None),
            (True, None, True, "true"),
        )
        sent: list[str] = []

        def run(args, **kwargs):  # type: ignore[no-untyped-def]
            sent.append(Path(args[args.index("--file") + 1]).read_text())
            return subprocess.CompletedProcess(args, 0)

        for chosen, node_url, sells, key in cases:
            with self.subTest(chosen=chosen, node_url=node_url):
                with Store() as store:
                    store.set_setting(deploy_module.SELLING_SETTING, chosen)
                    store.set_setting("node_url", node_url)
                with patch("subprocess.run", side_effect=run), captured() as out:
                    cli.push(str(self.worker))
                script = sent[-1]
                self.assertEqual("PIECE-TEXT" in script, sells, script)
                if key is None:
                    self.assertNotIn("'selling'", script)
                else:
                    self.assertIn(f"('selling','{key}')", script)
                self.assertIn(
                    "Pushed 1 active publication" if sells else "Pushed 0",
                    out.getvalue(),
                )

    def test_a_local_push_always_sells_in_the_dev_database(self) -> None:
        # `--local` fills the database `wrangler dev` reads, never a store
        # buyers reach, so it carries the pieces whatever the owner's store does.
        self.publish(content="PIECE-TEXT", teaser="an ad")
        with Store() as store:
            store.set_setting(deploy_module.SELLING_SETTING, False)
            store.set_setting("node_url", "https://lore.example.workers.dev/mcp")
            store.set_setting("node_selling", True)
        sent: list[tuple[list[str], str]] = []

        def run(args, **kwargs):  # type: ignore[no-untyped-def]
            sent.append((list(args), Path(args[args.index("--file") + 1]).read_text()))
            return subprocess.CompletedProcess(args, 0)

        with patch("subprocess.run", side_effect=run), captured():
            cli.push(str(self.worker), local=True)
        command, script = sent[-1]
        self.assertIn("--local", command)
        self.assertNotIn("--remote", command)
        self.assertIn("PIECE-TEXT", script)
        self.assertIn("('selling','true')", script)

    def test_a_push_is_recorded_in_owner_history(self) -> None:
        self.publish()
        self._push()
        with Store() as store:
            recorded = store.recent_jobs()[0]
        self.assertIs(recorded.kind, JobKind.PUSH)
        self.assertIs(recorded.status, JobStatus.SUCCEEDED)
        self.assertEqual(recorded.summary, "pushed")
        self.assertEqual(recorded.count, 1)

    def test_a_failed_push_records_the_failure_without_the_command_that_caused_it(
        self,
    ) -> None:
        # The cause names wrangler, a database, and a login command. The owner
        # sees all of it in the error; owner history keeps only a code.
        self.publish()
        with self.assertRaises(ValueError):
            self._push(returncode=1)
        with Store() as store:
            recorded = store.recent_jobs()[0]
        self.assertIs(recorded.status, JobStatus.FAILED)
        self.assertEqual(recorded.summary, "edge_write_failed")
        stored = str(recorded.summary)
        for leak in ("wrangler", "npx", "/", "lore-publications"):
            with self.subTest(leak=leak):
                self.assertNotIn(leak, stored)

    def test_a_refused_push_is_not_recorded_as_a_run(self) -> None:
        # A missing node source is a precondition the owner sees immediately,
        # not a run that happened and failed.
        with self.assertRaises(ValueError):
            cli.push(str(self.lore_home / "absent"))
        with Store() as store:
            self.assertEqual(store.recent_jobs(), [])


class ReportFeedbackTest(LoreTestCase):
    def setUp(self) -> None:
        super().setUp()
        # Every case below is about the command itself, not the release gate,
        # so pin a relay to keep the gate out of the way. The gate has its
        # own case: test_refuses_when_no_relay_has_been_pinned.
        pinned = patch.object(feedback, "RELAY_URL", "https://feedback.example/report")
        pinned.start()
        self.addCleanup(pinned.stop)

    def _receipt(self) -> feedback.Receipt:
        return feedback.Receipt(
            ok=True,
            issue_url="https://github.com/dipakkrishnan/lore-mcp/issues/1",
            issue_number=1,
        )

    def test_refuses_when_no_relay_has_been_pinned(self) -> None:
        """A build with no relay address must say so before prompting, not
        after the owner has typed a whole report."""
        with (
            patch.object(cli, "_interactive", return_value=True),
            patch.object(feedback, "RELAY_URL", None),
            patch.dict(os.environ, {}, clear=False) as environment,
        ):
            environment.pop(feedback.RELAY_ENV, None)
            with patch.object(cli.feedback_module, "report_feedback") as submit:
                with self.assertRaisesRegex(ValueError, "not wired up"):
                    cli.report_feedback(None, None, None, None, False)
            submit.assert_not_called()

    def test_refuses_unattended_use(self) -> None:
        with patch.object(cli, "_interactive", return_value=False):
            with self.assertRaisesRegex(
                ValueError, "attended terminal or the Lore desktop app"
            ):
                cli.report_feedback("T", None, "D", None, False)

    def test_non_interactive_needs_a_title(self) -> None:
        with patch.object(cli, "_interactive", return_value=True):
            with self.assertRaisesRegex(ValueError, "needs --title"):
                cli.report_feedback(None, "a@b.com", "D", None, False)

    def test_non_interactive_needs_exactly_one_description_source(self) -> None:
        with patch.object(cli, "_interactive", return_value=True):
            with self.assertRaisesRegex(ValueError, "exactly one of"):
                cli.report_feedback("T", None, "D", "file.txt", False)
            with self.assertRaisesRegex(ValueError, "exactly one of"):
                cli.report_feedback("T", None, None, None, False)

    def test_non_interactive_json_output(self) -> None:
        with (
            patch.object(cli, "_interactive", return_value=True),
            patch.object(
                cli.feedback_module, "report_feedback", return_value=self._receipt()
            ) as submit,
            captured() as out,
        ):
            self.assertEqual(cli.report_feedback("T", "a@b.com", "D", None, True), 0)
        self.assertEqual(submit.call_args.kwargs["title"], "T")
        self.assertEqual(submit.call_args.kwargs["email"], "a@b.com")
        self.assertEqual(submit.call_args.kwargs["description"], "D")
        self.assertEqual(submit.call_args.kwargs["source"], "cli")
        self.assertEqual(
            json.loads(out.getvalue()),
            {"url": "https://github.com/dipakkrishnan/lore-mcp/issues/1", "number": 1},
        )

    def test_non_interactive_text_output(self) -> None:
        with (
            patch.object(cli, "_interactive", return_value=True),
            patch.object(
                cli.feedback_module, "report_feedback", return_value=self._receipt()
            ),
            captured() as out,
        ):
            self.assertEqual(cli.report_feedback("T", None, "D", None, False), 0)
        self.assertIn(
            "Filed as https://github.com/dipakkrishnan/lore-mcp/issues/1",
            out.getvalue(),
        )

    def test_description_file_dash_reads_stdin(self) -> None:
        with (
            patch.object(cli, "_interactive", return_value=True),
            patch.object(sys, "stdin", StringIO("from a file\n")),
            patch.object(
                cli.feedback_module, "report_feedback", return_value=self._receipt()
            ) as submit,
            captured(),
        ):
            self.assertEqual(cli.report_feedback("T", None, None, "-", False), 0)
        self.assertEqual(submit.call_args.kwargs["description"], "from a file\n")

    def test_description_file_reads_a_real_path(self) -> None:
        path = self.lore_home / "description.txt"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("from disk", encoding="utf-8")
        with (
            patch.object(cli, "_interactive", return_value=True),
            patch.object(
                cli.feedback_module, "report_feedback", return_value=self._receipt()
            ) as submit,
            captured(),
        ):
            self.assertEqual(cli.report_feedback("T", None, None, str(path), False), 0)
        self.assertEqual(submit.call_args.kwargs["description"], "from disk")

    def test_interactive_prompts_for_every_field_and_submits(self) -> None:
        answers = iter(["A Title", "someone@example.com"])
        with (
            patch.object(cli, "_interactive", return_value=True),
            patch.object(cli, "ask", side_effect=lambda *a, **k: next(answers)),
            patch.object(cli, "ask_lines", return_value="A description"),
            patch.object(
                cli.feedback_module, "report_feedback", return_value=self._receipt()
            ) as submit,
            captured(),
        ):
            self.assertEqual(cli.report_feedback(None, None, None, None, False), 0)
        self.assertEqual(submit.call_args.kwargs["title"], "A Title")
        self.assertEqual(submit.call_args.kwargs["email"], "someone@example.com")
        self.assertEqual(submit.call_args.kwargs["description"], "A description")

    def test_interactive_with_no_email_sends_none(self) -> None:
        answers = iter(["A Title", ""])
        with (
            patch.object(cli, "_interactive", return_value=True),
            patch.object(cli, "ask", side_effect=lambda *a, **k: next(answers)),
            patch.object(cli, "ask_lines", return_value="A description"),
            patch.object(
                cli.feedback_module, "report_feedback", return_value=self._receipt()
            ) as submit,
            captured(),
        ):
            self.assertEqual(cli.report_feedback(None, None, None, None, False), 0)
        self.assertIsNone(submit.call_args.kwargs["email"])

    def test_the_desktop_app_can_drive_it_attended_and_is_labeled_desktop(self) -> None:
        with (
            desktop_stdin(""),
            patch.object(
                cli.feedback_module, "report_feedback", return_value=self._receipt()
            ) as submit,
            captured(),
        ):
            self.assertEqual(cli.report_feedback("T", None, "D", None, True), 0)
        self.assertEqual(submit.call_args.kwargs["source"], "desktop")

    def test_a_relay_failure_propagates_as_the_cli_error_convention(self) -> None:
        with (
            patch.object(cli, "_interactive", return_value=True),
            patch.object(
                cli.feedback_module,
                "report_feedback",
                side_effect=OSError("could not reach the feedback service"),
            ),
        ):
            with self.assertRaises(OSError):
                cli.report_feedback("T", None, "D", None, False)


class DashboardTest(LoreTestCase):
    def test_the_dashboard_routes_each_key_and_quits(self) -> None:
        self.seed_memory("Kept lesson")
        answers = ["/", "lesson", "/", "", "r", "s", "x", "q"]
        with (
            patch.object(cli, "ask", side_effect=answers),
            patch.object(cli, "review", return_value=0) as review,
            patch.object(cli, "sync", return_value=0) as sync,
            captured() as output,
        ):
            self.assertEqual(cli.dashboard(), 0)
        text = output.getvalue()
        self.assertIn("Kept lesson", text)  # the search ran and printed a card
        review.assert_called_once_with("", "private", 0)
        sync.assert_called_once_with()
        self.assertIn("[q] quit", text)


class OwnerOnlyCommandsTest(LoreTestCase):
    """What the desktop agent's shell is: no terminal, no desktop key. Every owner-only
    command refuses there. The app runs them itself, so nothing relies on this refusal."""

    COMMANDS = (
        ["push"],
        ["node", "secret", "CDP_API_KEY_ID"],
        ["publication", "decide"],
        ["publication", "review", "candidates.json"],
        ["publication", "revoke", "1"],
        ["publication", "reapprove", "1"],
        ["publication", "extras", "decide"],
        ["marketplace", "list"],
        ["marketplace", "delist"],
        ["cards", "connect"],
        ["cards", "account", "acct_1Seller"],
        ["cards", "off"],
        ["agents", "connect", "--app", "claude", "--", "Claude"],
        ["agents", "key", "claude"],
        ["agents", "revoke", "claude", "--keep"],
        ["answer", "on", "proxy.txt", "0.1"],
    )

    def test_each_refuses_without_a_terminal_or_the_desktop_app(self) -> None:
        with Store() as store:
            store.set_setting("node_url", "https://store.example/mcp")
        for argv in self.COMMANDS:
            with (
                self.subTest(argv=argv),
                patch.object(sys, "stdin", StringIO("{}")),
                captured(),
                redirect_stderr(StringIO()) as err,
            ):
                self.assertEqual(cli.main(argv), 1)
                self.assertRegex(
                    err.getvalue(),
                    "needs an attended (interactive )?terminal|accepted only from the Lore desktop app",
                )


if __name__ == "__main__":
    unittest.main()
