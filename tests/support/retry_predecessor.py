# SPDX-License-Identifier: Apache-2.0
"""Run by filename under the extracted tag's isolated Python. See test_retry_predecessor.

`DATABASE_URL` names the database, a SQLite file or a Postgres URL, which the tag's own
`create_app(db_path=...)` and `RegistryStore` take as they are. Python opens no socket here: the
driver of Postgres (libpq) reaches the local test server by its address."""

from __future__ import annotations

import json
import logging
import os
import socket
import sys
from contextlib import ExitStack
from pathlib import Path
from typing import Any


def _offline(*args: Any, **kwargs: Any) -> Any:
    raise AssertionError("the tagged interpreter attempted a network connection")


def _answer(result: Any) -> None:
    print(json.dumps({"ok": True, "result": result}), flush=True)


def main() -> None:
    root = Path(sys.prefix).resolve().parent
    sys.path.insert(0, str(root / "src"))
    sys.dont_write_bytecode = True
    logging.disable()
    socket.socket.connect = _offline  # type: ignore[method-assign]
    socket.getaddrinfo = _offline
    os.environ.update(
        MENDARI_PHI_MODE="off", MENDARI_RATE_LIMITS="off", MENDARI_NOTICE_ACKNOWLEDGEMENT="off"
    )
    from fastapi.testclient import TestClient

    import mendari
    from mendari.core import failpoints, idempotency
    from mendari.errors import MendariError, StoreBusy, WriterFenced
    from mendari.hub.registry import RegistryStore
    from mendari.server.app import create_app

    def pause(name: str, context: Any) -> None:
        claim = idempotency.claimed("decision")
        assert claim and claim.upstream and not claim.committed
        _answer(name)
        # The parent either kills this process here or lets the real middleware unwind.
        assert json.loads(sys.stdin.readline())["op"] == "busy"
        raise StoreBusy("lock")

    assert mendari.__version__ == os.environ["MENDARI_PREDECESSOR"]
    assert Path(mendari.__file__).resolve() == root / "src/mendari/__init__.py"
    mini = root / "tests/fixtures/mini-agents/actions-mini"
    target = os.environ["DATABASE_URL"]
    registry = None
    with (
        ExitStack() as stack,
        TestClient(create_app(db_path=target, agents_paths=[mini])) as client,
    ):
        for line in sys.stdin:
            step = json.loads(line)
            if step["op"] == "exit":
                break
            if step["op"] == "registry":
                try:
                    if registry is None:
                        registry = stack.enter_context(RegistryStore(target))
                    if "create" in step:
                        registry.create_namespace(step["create"], "community", "Synthetic")
                    _answer(registry.verify()["ok"])
                except MendariError as error:
                    if isinstance(error, WriterFenced):
                        assert registry and isinstance(registry.writes_refused, WriterFenced)
                    failure = {"type": type(error).__name__, "message": str(error)}
                    print(json.dumps({"ok": False, "error": failure}), flush=True)
                continue
            assert step["op"] in ("request", "pause")
            points = {"decision.record.before": pause} if step["op"] == "pause" else {}
            with failpoints.install(points):
                reply = client.request(**step["request"])
            _answer(
                [
                    reply.status_code,
                    reply.headers.get("Idempotent-Replayed"),
                    reply.json() if reply.content else None,
                ]
            )
    _answer({})


if __name__ == "__main__":
    main()
