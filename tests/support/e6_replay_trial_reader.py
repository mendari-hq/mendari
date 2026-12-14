# SPDX-License-Identifier: Apache-2.0
"""Cold side of the synthetic trial. Receive only detached members on stdin."""

from __future__ import annotations

import json
import math
import os
import platform
import sys
from typing import Any
from unittest.mock import patch

from mendari.core import replay
from mendari.core import replay_arithmetic as math64
from mendari.core.replay_wire import Facts


def _check(raw: bytes) -> dict[str, Any]:
    report = replay.document(raw, candidate=True)
    return {**report.public(), "exit": report.exit_code}


def _compare(raw: bytes) -> tuple[dict[str, Any], dict[str, Any]]:
    installed = _check(raw)
    calls = []

    def stricter(facts: Facts, profile: str) -> dict[str, Any]:
        # Raise only the first rule's inclusive minimum by one ULP. The historical
        # evaluator and the two candidate passes must each see their own facts.
        calls.append(profile)
        changed = facts.model_copy(deep=True)
        assert changed.evaluation
        rules = changed.evaluation.rules
        assert rules[0].min_score == "4000000000000000"
        rules[0] = rules[0].model_copy(update={"min_score": math64.bits(math.nextafter(2.0, 3.0))})
        return replay.evaluate(changed, profile)

    with patch.object(replay, "_CANDIDATE", stricter):
        control = _check(raw)
    assert calls == (
        [installed["source_profile"], math64.NATIVE] if installed["status"] == "same" else []
    )
    return installed, control


def _read() -> list[tuple[dict[str, Any], dict[str, Any]]]:
    # The interpreter retains audit hooks. End the check before coverage.py
    # writes its own SQLite data at process exit.
    reading = True

    def offline(event: str, args: tuple[Any, ...]) -> None:
        if reading and (
            event == "open" or event.startswith(("socket.", "sqlite3.connect", "subprocess."))
        ):
            raise AssertionError("detached read attempted external work")

    sys.addaudithook(offline)
    try:
        return [_compare(line.removesuffix(b"\n")) for line in sys.stdin.buffer]
    finally:
        reading = False


if __name__ == "__main__":
    seed = int(os.environ["PYTHONHASHSEED"])
    assert not sys.flags.ignore_environment and sys.flags.hash_randomization == (seed != 0)
    target = {
        "python": platform.python_version(),
        "seed": seed,
        "profile": math64.native_profile(),
    }
    print(json.dumps({"target": target, "rows": _read()}))
