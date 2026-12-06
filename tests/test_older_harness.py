# SPDX-License-Identifier: Apache-2.0
"""The harness of the older-release tests (`tests/support/older.py`), held where every change is
tested, since `-m older` runs only where the releases are installed: `served_registry`, which
serves this tree's registry to an older release's client from a thread of the test, leaves
nothing running and nothing open, whichever of its steps fails."""

from __future__ import annotations

import threading
from typing import Any

import httpx
import pytest
import uvicorn

from mendari.errors import MendariError
from mendari.hub.registry import RegistryStore
from tests.support.older import STEP_SECONDS, served_registry


class Watched:
    """Every registry store opened and closed, and every server made and the thread that ran
    it, while a test runs; the store opened `fail_at`-th, if set, is refused."""

    def __init__(self) -> None:
        self.opened: list[RegistryStore] = []
        self.closed: list[RegistryStore] = []
        self.servers: list[uvicorn.Server] = []
        self.threads: list[threading.Thread] = []
        self.fail_at: int | None = None

    def left(self) -> list[str]:
        """What a block left behind: a store still open, a server never told to stop, a thread
        of one still running."""
        left = [
            f"a store left open ({index + 1} of {len(self.opened)})"
            for index, store in enumerate(self.opened)
            if not any(store is closed for closed in self.closed)
        ]
        left += ["a server never told to stop" for server in self.servers if not server.should_exit]
        left += [f"{thread.name} still running" for thread in self.threads if thread.is_alive()]
        return left


@pytest.fixture
def watched(monkeypatch: pytest.MonkeyPatch) -> Watched:
    seen = Watched()
    opening, closing = RegistryStore.__init__, RegistryStore.close
    making, running = uvicorn.Server.__init__, uvicorn.Server.run

    def opened(store: RegistryStore, *args: Any, **kwargs: Any) -> None:
        if seen.fail_at == len(seen.opened) + 1:
            raise MendariError("a planted refusal to open the registry's database")
        opening(store, *args, **kwargs)
        seen.opened.append(store)

    def closed(store: RegistryStore) -> None:
        seen.closed.append(store)
        closing(store)

    def made(server: uvicorn.Server, *args: Any, **kwargs: Any) -> None:
        making(server, *args, **kwargs)
        seen.servers.append(server)

    def run(server: uvicorn.Server, *args: Any, **kwargs: Any) -> None:
        seen.threads.append(threading.current_thread())
        running(server, *args, **kwargs)

    monkeypatch.setattr(RegistryStore, "__init__", opened)
    monkeypatch.setattr(RegistryStore, "close", closed)
    monkeypatch.setattr(uvicorn.Server, "__init__", made)
    monkeypatch.setattr(uvicorn.Server, "run", run)
    return seen


@pytest.mark.parametrize("fail_at", [1, 2])
def test_a_registry_store_that_does_not_open_leaves_nothing_running(
    db_target: str, watched: Watched, fail_at: int
) -> None:
    """The first store or the second refused as it opens: the error is the test's, and no
    server was started, nor any store left open."""
    watched.fail_at = fail_at
    with pytest.raises(MendariError, match="planted"), served_registry(db_target):
        pass
    assert watched.left() == []


def test_a_served_registry_answers_and_leaves_nothing_running(
    db_target: str, watched: Watched
) -> None:
    with served_registry(db_target) as served:
        answered = httpx.get(f"{served.url}/v1/namespaces/mendari", timeout=STEP_SECONDS)
        assert answered.status_code == 200, answered.text
        assert len(watched.opened) == 2 and len(watched.servers) == 1
    assert watched.left() == []
