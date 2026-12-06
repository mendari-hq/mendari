# SPDX-License-Identifier: Apache-2.0
"""Two organizations, every route, in memberships mode (ADR-0008): the test of
`tests/test_two_organizations.py`, whose module holds it all, run here for the other accounts
mode. A module of its own, so that pytest-xdist runs the two modes, each a minute or more, on
two workers side by side (they were one test's two parameters, and a 241 s straggler on one
worker, 2026-12-05), and `--suite-part` may put them in two parts."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest

from tests.test_two_organizations import World, every_route_shows_neither, world_of


@pytest.fixture
def world(db_target: str, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[World]:
    yield from world_of("memberships", db_target, monkeypatch, tmp_path)


def test_every_route_called_as_two_organizations_shows_neither_the_others_data(
    world: World,
) -> None:
    every_route_shows_neither(world)
