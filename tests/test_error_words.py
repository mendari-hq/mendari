# SPDX-License-Identifier: Apache-2.0
"""Where a request was invalid, in the API's own words (`server/errors.py` `own_words`,
`declared_names`): a validation error's `loc` keeps the place, positions and the names the
route's own model declares, and leaves out a key the caller made up. ADR-0031, section 3: an
error repeats no value it was sent, and a key is one. Over HTTP, on real routes:
`tests/fixtures/contract/made-up-key.json` and the contract test."""

from __future__ import annotations

from typing import Any

from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import BaseModel, ConfigDict, Field

from mendari.server.errors import add_error_handlers, declared_names

MADE_UP = "zq-made-up-key"


class Leaf(BaseModel):
    model_config = ConfigDict(extra="forbid")

    plain: str
    spelled: int = Field(alias="camelCase")
    read_as: int = Field(default=0, validation_alias="readAs")


class Tree(BaseModel):
    """A model that holds itself, a list, a map and a choice of two shapes."""

    model_config = ConfigDict(extra="forbid")

    leaves: list[Leaf] = []
    by_name: dict[str, Leaf] = {}
    under: Tree | None = None
    either: Leaf | list[int] | None = None


def test_every_field_under_a_model_is_named_once_whatever_holds_it() -> None:
    names = list(declared_names(Tree))
    declared = {"leaves", "by_name", "under", "either", "plain", "spelled", "camelCase"}
    assert set(names) == declared | {"read_as", "readAs"}
    assert names.count("plain") == 1  # a model is read once, the one that holds itself included
    assert list(declared_names(dict[str, Any])) == []  # a body with no model declares no name


def test_a_loc_keeps_the_routes_own_names_and_drops_a_callers_key() -> None:
    app = FastAPI()
    add_error_handlers(app, csp="default-src 'none'")

    @app.post("/api/grow")
    def grow(tree: Tree, limit: int = 1) -> dict[str, Any]:
        return {}

    def refused(body: Any, **query: Any) -> list[list[Any]]:
        with TestClient(app) as client:
            answer = client.post("/api/grow", json=body, params=query)
        assert answer.status_code == 422 and MADE_UP not in answer.text, answer.text
        return [problem["loc"] for problem in answer.json()["detail"]]

    # A key the model does not take, at the top and under a list's item: left out.
    assert refused({MADE_UP: 1}) == [["body"]]
    leaf = {"plain": "a", "camelCase": 1, MADE_UP: 1}
    assert refused({"leaves": [leaf]}) == [["body", "leaves", 0]]
    # A key of a map is the caller's, and what is wrong under it is still named.
    assert refused({"by_name": {MADE_UP: {"plain": 5, "camelCase": 1}}}) == [
        ["body", "by_name", "plain"]
    ]
    # The model's own names stay, by their alias where a request spells them so, at any depth.
    assert refused({"under": {"leaves": [{"plain": "a", "camelCase": "x"}]}}) == [
        ["body", "under", "leaves", 0, "camelCase"]
    ]
    # A parameter's name is the route's own.
    assert refused({}, limit=MADE_UP) == [["query", "limit"]]
