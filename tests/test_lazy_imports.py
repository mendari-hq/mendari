# SPDX-License-Identifier: Apache-2.0
"""Importing the package loads none of its public names' modules until one is asked for (PEP
562, `mendari/__init__.py`), and the store (`core/db.py`, `core/audit`) loads no provider: each
in a fresh interpreter, where nothing else imported them first."""

from __future__ import annotations

import json
import subprocess
import sys

import pytest

import mendari


def loaded_after(statement: str, modules: list[str]) -> dict[str, bool]:
    """Which of `modules` a fresh interpreter holds after running `statement`."""
    held = f"{{m: m in sys.modules for m in {modules!r}}}"
    probe = f"import json, sys\n{statement}\nprint(json.dumps({held}))"
    run = subprocess.run([sys.executable, "-c", probe], capture_output=True, text=True, check=True)
    loaded: dict[str, bool] = json.loads(run.stdout)
    return loaded


HEAVY = ["mendari.core.agent", "mendari.core.decision", "mendari.providers", "httpx", "jsonschema"]


def test_the_package_loads_none_of_its_names_until_one_is_asked_for() -> None:
    assert loaded_after("import mendari", HEAVY) == dict.fromkeys(HEAVY, False)
    assert loaded_after("from mendari import Decision", HEAVY)["mendari.core.decision"]


@pytest.mark.parametrize("module", ["mendari.core.db", "mendari.core.audit"])
def test_the_store_loads_no_provider(module: str) -> None:
    providers = ["mendari.providers", "mendari.providers.deadline", "httpx"]
    assert loaded_after(f"import {module}", providers) == dict.fromkeys(providers, False)


def test_every_public_name_is_there_and_nothing_else() -> None:
    for name in mendari.__all__:
        assert getattr(mendari, name).__name__ == name, name
    assert set(mendari.__all__) <= set(dir(mendari))
    with pytest.raises(AttributeError, match="no attribute 'Nothing'"):
        mendari.Nothing  # noqa: B018
    from mendari import alerts  # a module of the package, still imported as one

    assert alerts.__name__ == "mendari.alerts"


STORE_AND_REGISTRY = ["mendari.core.audit", "mendari.core.registry"]
HELP = """
import contextlib, io
from mendari import cli
with contextlib.redirect_stdout(io.StringIO()), contextlib.suppress(SystemExit):
    cli.main(["--help"])
"""


@pytest.mark.parametrize("statement", ["import mendari.cli", HELP], ids=["import", "help"])
def test_the_command_line_loads_what_a_command_uses_only_with_that_command(
    statement: str,
) -> None:
    """`mendari --help`, and importing the command line, load no agent, decision, provider,
    store or registry: each command imports those it uses."""
    modules = HEAVY + STORE_AND_REGISTRY
    assert loaded_after(statement, modules) == dict.fromkeys(modules, False)
