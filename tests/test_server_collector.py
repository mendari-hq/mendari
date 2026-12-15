# SPDX-License-Identifier: Apache-2.0
"""`mendari serve` keeps what its start made out of the garbage collector's sight. A full
collection holds the interpreter's lock while it walks every object it can see, and the event
loop, which answers every refusal, waits for all of it (notes/plans/e3-completion.md, batch 8).
Counted in objects, not timed: a time would be the machine's."""

from __future__ import annotations

import gc
from pathlib import Path
from typing import Any

import pytest
import uvicorn

from mendari import cli


@pytest.mark.parametrize("ends", [None, KeyboardInterrupt, RuntimeError])
def test_a_full_collection_walks_little_of_what_the_start_made(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, ends: type[BaseException] | None
) -> None:
    seen: dict[str, Any] = {}
    before = gc.get_freeze_count()

    def serving(self: uvicorn.Server, sockets: Any = None) -> None:
        seen["frozen"], seen["walked"] = gc.get_freeze_count(), len(gc.get_objects())
        seen["collects"] = gc.isenabled()
        self.started = True
        if ends is not None:
            raise ends

    monkeypatch.setattr(uvicorn.Server, "run", serving)
    serve = ["serve", "--db", str(tmp_path / "served.db")]
    assert cli.main(serve) == (1 if ends is RuntimeError else 0)

    assert seen["frozen"] > 50_000  # the app, its routes and the modules it imports
    assert seen["walked"] < seen["frozen"] / 20
    assert seen["collects"]  # what requests make is collected as before
    # The process that called it gets its collector back: nothing of it stays out of sight.
    assert gc.get_freeze_count() <= before
