# SPDX-License-Identifier: Apache-2.0
"""The inputs fuzzing found, kept (ADR-0031, section 2): each one, minimized, is run through
the target that found it, every time, beside what the targets draw.

`tests/fixtures/fuzz/<name>.json` holds one input:

- `target`: the fuzz target's name (`standards.verify_id_token`: the file, then the test);
- `input`: the value, written so that a JSON file can hold it: `{"text": ...}` (a lone
  surrogate as `\\ud800`), `{"bytes": <base64>}`, `{"json": ...}`, `{"tuple": [...]}` or
  `{"list": [...]}` of those, `{"repeat": [<one of those>, n]}` for a long run of one piece,
  `{"join": [...]}` of texts or of bytes, and `{"nested": [depth, kind]}`;
- `found`: what the parser did with it when it was found, and `fixed`: what holds it now;
- `within_s` (optional): the CPU the parser may take on it, where what was found is a stall;
- `pending` (in place of `fixed`): the defect is fixed elsewhere and not yet here. The input is
  expected to fail until that fix is merged, and passes from then on: the mark is removed with
  the merge, and whatever its target leaves out of what it draws comes back with it.
"""

from __future__ import annotations

import base64
import json
import time
from pathlib import Path
from typing import Any

import pytest

from tests import (  # the targets register themselves as they are defined
    test_fuzz_core_parsers,
    test_fuzz_server_hub_parsers,
    test_fuzz_standards_parsers,
)
from tests.support.parser_cases import TARGETS, Nested
from tests.support.timing import time_bound

CORPUS = Path(__file__).parent / "fixtures" / "fuzz"
FILES = (test_fuzz_core_parsers, test_fuzz_standards_parsers, test_fuzz_server_hub_parsers)
FIELDS = {"target", "input", "found"}


def value_of(written: dict[str, Any]) -> Any:
    """The input a corpus file writes."""
    ((kind, held),) = written.items()
    if kind == "text":
        assert isinstance(held, str)
        return held
    if kind == "bytes":
        return base64.b64decode(held)
    if kind == "json":
        return held
    if kind in ("tuple", "list"):
        return (tuple if kind == "tuple" else list)(value_of(item) for item in held)
    if kind == "repeat":
        return value_of(held[0]) * held[1]
    if kind == "join":
        pieces = [value_of(item) for item in held]
        return type(pieces[0])().join(pieces)
    assert kind == "nested", kind
    return Nested(*held)


def cases() -> list[Any]:
    found = []
    for path in sorted(CORPUS.glob("*.json")):
        case = json.loads(path.read_text(encoding="utf-8"))
        pending = case.get("pending")
        marks = [pytest.mark.xfail(reason=pending, strict=False)] if pending else []
        found.append(pytest.param(case, id=path.stem, marks=marks))
    return found


@pytest.mark.parametrize("case", cases())
def test_an_input_fuzzing_found_stays_handled(case: dict[str, Any]) -> None:
    assert set(case) in (
        FIELDS | {"fixed"},
        FIELDS | {"pending"},
        FIELDS | {"fixed", "within_s"},
        FIELDS | {"pending", "within_s"},
    ), sorted(case)
    began = time.thread_time()
    TARGETS[case["target"]](value_of(case["input"]))
    spent = time.thread_time() - began
    assert spent <= time_bound(case.get("within_s", float("inf"))), f"{spent:.2f} s of CPU"


def test_every_target_is_one_the_corpus_can_name() -> None:
    """Each target has its file's name and its own, and the corpus names only targets."""
    assert all(module.__name__ for module in FILES)
    for path in CORPUS.glob("*.json"):
        assert json.loads(path.read_text(encoding="utf-8"))["target"] in TARGETS, path.name
    assert {name.split(".")[0] for name in TARGETS} == {"core", "standards", "server_hub"}
