"""List a store on the public Lore marketplace (XC-036).

The marketplace is `marketplace.json` in dipakkrishnan/lore-marketplace. A
workflow there rewrites every entry daily from each node's own `discover`, and
keeps only nodes whose `discover` says `"listed": true`. So the node is the
proof of ownership: listing switches this store on (a push that sets its
listed name) and hands back the prefilled request form, unless the store is
already in the file; delisting switches it off, and the next daily refresh
drops the entry. Both answer what `status` says once the switch lands. Nothing here holds a
credential.
"""

from __future__ import annotations

import contextlib
import json
import os
import sys
import urllib.parse
import urllib.request
from typing import Callable, Literal

from pydantic import BaseModel, ConfigDict

from . import blueprint, deploy, feedback
from .store import Store
from .ui import CONTROL_CHARACTERS

REGISTRY = "dipakkrishnan/lore-marketplace"
NAME_SETTING = "listed_name"
MAX_NAME = 80


class Listing(BaseModel):
    """Where this store stands on the public list."""

    model_config = ConfigDict(frozen=True)

    state: Literal["none", "pending", "listed"]
    action: Literal["list", "delist"] | None = None
    url: str | None = None


class Marketplace:
    def __init__(self, push: Callable[[], object]) -> None:
        self.push = push
        with Store() as store:
            node = store.setting("node_url", None)
            self.open_for_sale = deploy.selling(store)
            self.name = str(store.setting(NAME_SETTING, ""))
        if not isinstance(node, str) or not node:
            raise ValueError("open your store before listing it")
        self.node = node
        self.file_url = os.environ.get(
            "LORE_MARKETPLACE_URL",
            f"https://raw.githubusercontent.com/{REGISTRY}/main/marketplace.json",
        )

    def request_url(self) -> str:
        query = urllib.parse.urlencode({"template": "listing.yml", "node": self.node})
        return f"https://github.com/{REGISTRY}/issues/new?{query}"

    def _on_file(self) -> bool:
        request = urllib.request.Request(
            self.file_url, headers={"User-Agent": feedback.USER_AGENT}
        )
        try:
            with urllib.request.urlopen(request, timeout=20) as response:
                sellers = _sellers(json.loads(response.read()))
        except (OSError, ValueError, KeyError) as error:
            raise OSError(
                "could not read the public list of Lore sellers; check your connection"
            ) from error
        return any(seller.get("node") == self.node for seller in sellers)

    def status(self) -> Listing:
        on_file = self._on_file()
        if on_file and self.name:
            return Listing(state="listed")
        if on_file:
            return Listing(state="pending", action="delist")
        if self.name:
            return Listing(state="pending", action="list", url=self.request_url())
        return Listing(state="none")

    def list(self, name: str | None = None) -> Listing:
        # Status and delisting still work on a store online only for agents (XC-069).
        if not self.open_for_sale:
            raise ValueError("open your store for sale before listing it")
        chosen = (name or _setup_name()).translate(CONTROL_CHARACTERS).strip()
        if not chosen:
            raise ValueError("a display name is needed; pass --name")
        if len(chosen) > MAX_NAME:
            raise ValueError(f"the display name is over {MAX_NAME} characters")
        self._switch(chosen)
        return self._after_switch(
            Listing(state="pending", action="list", url=self.request_url())
        )

    def delist(self) -> Listing:
        self._switch("")
        return self._after_switch(Listing(state="none"))

    def _after_switch(self, fallback: Listing) -> Listing:
        """What `status` says now that the switch landed (XC-075).

        A store still in the public file is "listed" after list (no request to
        send) and "leaving" after delist. When the file cannot be read, answer
        from the switch alone: the push is not rolled back, so failing here
        would report a failure for a switch that already landed. Any error
        counts, since some broken reads (a body cut short) are not OSErrors.
        """
        try:
            return self.status()
        except Exception:
            return fallback

    def _switch(self, name: str) -> None:
        """Save the listed name and push it, so the node's discover says it."""
        with Store() as store:
            store.set_setting(NAME_SETTING, name)
        try:
            with contextlib.redirect_stdout(sys.stderr):
                self.push()
        except BaseException:
            with Store() as store:
                store.set_setting(NAME_SETTING, self.name)
            raise
        self.name = name


def _sellers(data: object) -> list[dict[str, object]]:
    """The file's sellers, or ValueError when it is not {"sellers": [object, ...]}.

    JSON that parses but has another shape must still read as "could not read",
    not end in a traceback or tell a listed owner they are not listed (XC-076).
    """
    sellers = data["sellers"] if isinstance(data, dict) else None
    if not isinstance(sellers, list) or not all(isinstance(s, dict) for s in sellers):
        raise ValueError("the public list of Lore sellers has the wrong shape")
    return sellers


def _setup_name() -> str:
    saved = blueprint.load_blueprint()
    name = saved.get("name") if saved else None
    return name if isinstance(name, str) else ""
