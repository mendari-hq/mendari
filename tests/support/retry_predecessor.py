# SPDX-License-Identifier: Apache-2.0
"""Run by filename under the extracted tag's isolated Python. See test_retry_predecessor."""

from __future__ import annotations

import json
import logging
import os
import socket
import sys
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
    from mendari.server.app import create_app

    assert mendari.__version__ == "0.5.0"
    assert Path(mendari.__file__).resolve() == root / "src/mendari/__init__.py"
    mini = root / "tests/fixtures/mini-agents/actions-mini"
    with TestClient(create_app(db_path=Path.cwd() / "trial.db", agents_paths=[mini])) as client:
        for line in sys.stdin:
            step = json.loads(line)
            if step["op"] == "exit":
                break
            assert step["op"] == "request"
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
