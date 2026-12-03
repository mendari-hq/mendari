# SPDX-License-Identifier: Apache-2.0
"""mutmut's run of the gate code as the job `mutation` makes it, with nothing skipped in the
arguments of `len(...)` and `isinstance(...)`.

    rm -rf mutants && PYTHONHASHSEED=0 uv run python scripts/run_mutmut.py   # for `mutmut run`

mutmut 3.8.1 makes no mutant of anything in the arguments of a call to `len` or `isinstance`
(`NEVER_MUTATE_FUNCTION_CALLS`): 176 mutants of the gate code, one of them a survivor that no
test of the whole suite noticed (the third re-check's finding 3). This runs `mutmut run`, with
any arguments given here, in this process, with that set emptied (`check_mutants.unskipped`),
and so in the processes mutmut forks from it to make the mutants: mutmut makes them in a pool of
processes it forks, its start method set to "fork" as it is imported. With the set as mutmut
ships it, mutmut made 1,578 mutants of the gate code on 2026-12-03; this, 1,754.
`scripts/check_mutants.py` refuses a `mutants/` made otherwise (`made_otherwise`), so a run by
`mutmut run` alone fails the check, and `tests/test_mutation_score.py` holds that CI's job runs
this. mutmut's version is pinned (`pyproject.toml`, `uv.lock`): another may skip other code, and
`unskipped` refuses a set other than 3.8.1's.
"""

from __future__ import annotations

import importlib.util
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any


def check_mutants() -> Any:
    """`scripts/check_mutants.py`, loaded from beside this file (scripts are no package)."""
    path = Path(__file__).resolve().with_name("check_mutants.py")
    spec = importlib.util.spec_from_file_location("check_mutants", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module  # its dataclasses look their own module up by name
    spec.loader.exec_module(module)
    return module


def main(argv: Sequence[str] | None = None) -> None:
    """`mutmut run`, as its own command runs it (`cli()`, which ends the process with mutmut's
    own exit status), with any arguments given, mutmut making what it skips (`unskipped`)."""
    from mutmut.__main__ import cli

    sys.argv = ["mutmut", "run", *(sys.argv[1:] if argv is None else argv)]
    with check_mutants().unskipped():
        cli()


if __name__ == "__main__":
    main()
