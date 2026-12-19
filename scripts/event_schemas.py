# SPDX-License-Identifier: Apache-2.0
"""The stored schemas and what the code stores are one inventory (ADR-0040, section 2).

    uv run python scripts/event_schemas.py            # what there is: each kind, its revisions
    uv run python scripts/event_schemas.py --check    # what does not agree, and exit 1

`tests/contracts/stored/` holds one JSON Schema for each store, kind and revision of chained
event, and one for a decision's stored record. `--check` holds them to the writer pins
(`tests/pins/`) and to the kinds the code lists:

- every kind a pinned mark chains has exactly one schema for that mark, and no schema is of a
  kind or a mark that is not pinned; the kinds of the newest pins are those the code lists;
- a schema names the keys its newest mark's pin holds, and no other, at every depth, and
  requires none that an older mark of its revision did not write. A key the code can write and
  no test has it write is in no pin: the schema lists it as `unpinned`, with why;
- where a pin holds a closed vocabulary, the schema allows those values and no other;
- the equalities a schema holds an event to, and every place it closes with the values it allows,
  are those `rules.json` lists, so that no edit of a schema alone loosens one. Nothing writes that
  file: a rule that changes is changed there by hand;
- a schema is where its `$id` says, closed (an object names its keys, or the schema of every
  value), refers to nothing but the common definitions and its own, and uses only the keywords
  listed here, so that a rule a checker would skip is refused.

Whether what is written fits them is the suite's: `tests/support/stored_contracts.py`."""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Iterator, Mapping
from pathlib import Path
from typing import Any

import jsonschema

ROOT = Path(__file__).resolve().parents[1]
if __name__ == "__main__":
    sys.path[:0] = [str(ROOT / "src"), str(ROOT)]

from tests.support import stored_contracts, writer_pin  # noqa: E402
from tests.support.stored_contracts import NAMED, Contract  # noqa: E402

DIALECT = "https://json-schema.org/draft/2020-12/schema"
RULES = "rules.json"
KEYWORDS = frozenset(
    (
        *("$schema", "$id", "$defs", "$ref", "$comment", "title", "description", "type"),
        *("properties", "required", "additionalProperties", "propertyNames", "minProperties"),
        *("items", "minItems", "maxItems", "uniqueItems", "enum", "const", "pattern"),
        *("minLength", "minimum", "maximum", "anyOf", "oneOf", "allOf", "if", "then", "else"),
    )
)
# The keywords that hold a schema by a name of their own, a list of schemas, or one schema.
_BY_NAME, _LISTS = ("properties", "$defs"), ("anyOf", "oneOf", "allOf")
_ONE = ("additionalProperties", "propertyNames", "items", "if", "then", "else")
# The keywords that only narrow what stands beside them: they name no key of their own.
_NARROWS = ("allOf", "if", "then", "else", "oneOf")


def _inner(schema: Mapping[str, Any]) -> Iterator[tuple[str, Any]]:
    """The schemas a schema holds, each with where it stands."""
    for word in _BY_NAME:
        for name, inner in schema.get(word, {}).items():
            yield f"{word}/{name}", inner
    for word in _LISTS:
        for at, inner in enumerate(schema.get(word, ())):
            yield f"{word}/{at}", inner
    for word in _ONE:
        if word in schema:
            yield word, schema[word]


def _shape(schema: Any, at: str, *, narrows: bool = False) -> Iterator[str]:
    """What a schema uses that it may not, at every depth."""
    if isinstance(schema, bool):
        return
    unknown = set(schema) - KEYWORDS - ({NAMED} if at == "#" else set())
    if unknown:
        yield f"{at}: keywords nothing here reads: {sorted(unknown)}"
    if schema.get("type") == "object" and "additionalProperties" not in schema and not narrows:
        yield f"{at}: an object that does not say what its other keys hold"
    for where, inner in _inner(schema):
        word = where.partition("/")[0]
        yield from _shape(inner, f"{at}/{where}", narrows=narrows or word in _NARROWS)


def _branches(schema: Any) -> Iterator[Mapping[str, Any]]:
    """The schemas one value may be held to: itself, and each it chooses between."""
    if not isinstance(schema, Mapping):
        return
    yield schema
    for inner in schema.get("anyOf", ()):
        yield from _branches(inner)
    if "properties" not in schema:  # a choice of shapes, not a rule on the one beside it
        for word in ("then", "else"):
            yield from _branches(schema.get(word))


def keys_of(schema: Any, prefix: str = "") -> set[str]:
    """The keys a schema names, at every depth, as the writer pin names them
    (`writer_pin.keys_of`)."""
    found: set[str] = set()
    for branch in _branches(schema):
        for key, inner in branch.get("properties", {}).items():
            found.add(f"{prefix}{key}")
            if not writer_pin.OPAQUE.match(key):
                found |= _held(inner, key, f"{prefix}{key}")
    return found


def _held(schema: Any, key: str | None, path: str) -> set[str]:
    found: set[str] = set()
    for branch in _branches(schema):
        named = branch.get("properties", {})
        others = branch.get("additionalProperties")
        if isinstance(others, Mapping) or (named and writer_pin.keyed_by_data(key, named)):
            found.add(f"{path}.*")
            for inner in [*named.values(), others]:
                found |= _held(inner, None, f"{path}.*")
        elif named:
            found |= keys_of(branch, f"{path}.")
        if "items" in branch:
            found |= _held(branch["items"], None, f"{path}[]")
    return found


def values_at(schema: Any, path: str) -> set[str] | None:
    """The values a schema allows at a key, as JSON; None where it does not close them."""
    at = [schema]
    for step in path.replace("[]", ".[]").split("."):
        at = [
            inner
            for found in at
            for branch in _branches(found)
            for inner in (
                [branch.get("items")]
                if step == "[]"
                else [branch.get("additionalProperties")]
                if step == "*"
                else [branch.get("properties", {}).get(step)]
            )
            if inner is not None
        ]
    allowed: set[str] = set()
    for found in at:
        for branch in _branches(found):
            if "enum" in branch:
                allowed |= {json.dumps(value) for value in branch["enum"]}
            elif "const" in branch:
                allowed.add(json.dumps(branch["const"]))
            elif branch.get("type") == "boolean":
                allowed |= {"true", "false"}
            elif branch.get("type") == "null":
                allowed.add("null")
            elif "anyOf" not in branch:
                return None
    return allowed


def closed_places(schema: Any, at: str = "") -> Iterator[tuple[str, Any]]:
    """Each place a schema closes to listed values (`enum`, `const`), at every depth, with each
    value it allows there: `payload.roles[]`, `written.*.state`. A name of a key is at `<key>`."""
    for branch in _branches(schema):
        for value in branch.get("enum", [branch["const"]] if "const" in branch else []):
            yield at, value
        for key, inner in branch.get("properties", {}).items():
            yield from closed_places(inner, f"{at}.{key}".lstrip("."))
        yield from closed_places(branch.get("additionalProperties"), f"{at}.*".lstrip("."))
        yield from closed_places(branch.get("propertyNames"), f"{at}.<key>".lstrip("."))
        yield from closed_places(branch.get("items"), f"{at}[]")


def rules(contract: Contract) -> dict[str, Any]:
    """What a schema holds that no pin does: its equalities, and the places it closes with the
    values it allows there, beside the event's own (`_placed`)."""
    closed: dict[str, list[Any]] = {}
    for place, value in closed_places(contract.schema):
        if place not in ("store", "event", "writer") or contract.name == _RECORD:
            closed.setdefault(place, []).append(value)
    return {
        "equal": dict(contract.equal),
        "closed": {
            place: sorted({json.dumps(value): value for value in values}.values(), key=json.dumps)
            for place, values in sorted(closed.items())
        },
    }


def _ruled(contracts: tuple[Contract, ...]) -> Iterator[str]:
    """Whether each schema has the rules `rules.json` lists for it, and no other."""
    listed = json.loads((stored_contracts.SCHEMAS / RULES).read_text())
    found = {f"{c.store} {c.name}, revision {c.revision}": rules(c) for c in contracts}
    yield from (f"{line}: {RULES} lists none of it" for line in sorted(set(found) - set(listed)))
    yield from (f"{line}: {RULES} lists it: no schema" for line in sorted(set(listed) - set(found)))
    for line in sorted(set(found) & set(listed)):
        for rule, held in found[line].items():
            kept = listed[line].get(rule, {})
            for place in sorted({*held, *kept}):
                # As text: `True` is not `1` here.
                if json.dumps(held.get(place)) != json.dumps(kept.get(place)):
                    yield f"{line}: its `{rule}` of {place} is not the one {RULES} lists"


def pins() -> dict[str, dict[int, dict[str, Any]]]:
    """Every mark's pin, by store and number."""
    found: dict[str, dict[int, dict[str, Any]]] = {store: {} for store in writer_pin.STORES}
    for path in sorted(writer_pin.PINS.glob("*.json")):
        pin = json.loads(path.read_text())
        store, _, number = pin["mark"].removeprefix("mendari-").partition("/")
        found[store][int(number)] = pin
    return found


def _pinned(pin: Mapping[str, Any], contract: Contract) -> set[str] | None:
    """The keys a mark's pin holds of what a schema is of, its compatible ones included."""
    section, named = ("documents", "document") if contract.name == _RECORD else ("kinds", "kind")
    held = pin[section].get(contract.name)
    if held is None:
        return None
    added = (e.get("keys", ()) for e in pin["compatible"] if e.get(named) == contract.name)
    return {*held, *(key for keys in added for key in keys)}


def _added_values(pin: Mapping[str, Any], contract: Contract) -> dict[str, list[Any]]:
    """The values a mark's pin records as compatible beside those it holds, by their path."""
    named = "document" if contract.name == _RECORD else "kind"
    found: dict[str, list[Any]] = {}
    for entry in pin["compatible"]:
        if entry.get(named) == contract.name:
            for path, values in entry.get("values", {}).items():
                found.setdefault(path, []).extend(values)
    return found


_RECORD = stored_contracts.RECORD


def _payload(contract: Contract) -> Mapping[str, Any]:
    found = (
        contract.schema if contract.name == _RECORD else contract.schema["properties"]["payload"]
    )
    return dict(found)


def _placed(contract: Contract, newest: int) -> Iterator[str]:
    """Whether a schema is the one its file, its `$id` and its event say."""
    current = newest in contract.marks
    name = "decision-record" if contract.name == _RECORD else contract.name
    file = f"{name}{'' if current else f'.r{contract.revision}'}.schema.json"
    if contract.path != stored_contracts.SCHEMAS / contract.store / file:
        yield f"is at {contract.path.name}, not {contract.store}/{file}"
    if contract.schema["$id"] != f"urn:mendari:stored:{contract.store}:{name}:{contract.revision}":
        yield f"its $id is {contract.schema['$id']}"
    if contract.name != _RECORD:
        held = contract.schema["properties"]
        if held["store"] != {"const": contract.store} or held["event"] != {"const": contract.name}:
            yield "its event is of another store or kind"
        if held["writer"] != {"enum": list(contract.marks)}:
            yield "its event's writer is not one of its marks"


def _agrees(contract: Contract, held: Mapping[int, dict[str, Any]]) -> Iterator[str]:
    """Whether a schema names the keys and the values its marks' pins hold."""
    payload = _payload(contract)
    named, needed = keys_of(payload), set(payload["required"])
    for mark in contract.marks:
        keys = _pinned(held[mark], contract) if mark in held else None
        if keys is None:
            yield f"mark {mark} pins no keys of it"
            continue
        if keys - named:
            yield f"names no {sorted(keys - named)}, which mark {mark} writes"
        if needed - keys:
            yield f"requires {sorted(needed - keys)}, which mark {mark} does not write"
        if mark == max(contract.marks):
            unpinned = set(contract.unpinned)
            if named - keys - unpinned:
                yield f"names {sorted(named - keys - unpinned)}, which mark {mark} does not write"
            if unpinned - (named - keys):
                yield f"lists {sorted(unpinned - (named - keys))} as unpinned, which is not so"
            added = _added_values(held[mark], contract)
            for path, values in held[mark]["values"].get(contract.name, {}).items():
                allowed = values_at(payload, path)
                if allowed != {json.dumps(value) for value in [*values, *added.get(path, ())]}:
                    yield f"allows other values of {path} than mark {mark} pins"


def problems() -> list[str]:
    """Everything that does not agree, as lines."""
    found: list[str] = []
    common = json.loads((stored_contracts.SCHEMAS / stored_contracts.COMMON).read_text())
    for path in [*stored_contracts.schema_files(), stored_contracts.SCHEMAS / "common.schema.json"]:
        schema = json.loads(path.read_text())
        where = path.relative_to(stored_contracts.SCHEMAS)
        if schema.get("$schema") != DIALECT:
            found.append(f"{where}: is not of {DIALECT}")
        jsonschema.Draft202012Validator.check_schema(schema)
        found += [f"{where}: {problem}" for problem in _shape(schema, "#")]
    unused = set(common["$defs"]) - {
        name
        for path in [*stored_contracts.SCHEMAS.rglob("*.schema.json")]
        for name in common["$defs"]
        if f'"{common["$id"]}#/$defs/{name}"' in path.read_text()
    }
    if unused:
        found.append(f"{stored_contracts.COMMON}: nothing refers to {sorted(unused)}")

    contracts, held = stored_contracts.contracts(), pins()
    of: dict[tuple[str, str], list[Contract]] = {}
    for contract in contracts:
        of.setdefault((contract.store, contract.name), []).append(contract)
        line = f"{contract.store} {contract.name}, revision {contract.revision}"
        for problem in _placed(contract, max(held[contract.store])):
            found.append(f"{line}: {problem}")
        for problem in _agrees(contract, held[contract.store]):
            found.append(f"{line}: {problem}")
    found += _ruled(contracts)
    listed = writer_pin.listed_kinds()
    for store, marks in held.items():
        written = {(store, kind) for pin in marks.values() for kind in pin["kinds"]}
        written |= {("engine", _RECORD)} if store == "engine" else set()
        schemas = {key for key in of if key[0] == store}
        found += [f"{store} {kind}: no schema" for _, kind in sorted(written - schemas)]
        found += [f"{store} {kind}: no mark writes it" for _, kind in sorted(schemas - written)]
        if set(marks[max(marks)]["kinds"]) != set(listed[store]):
            found.append(f"{store}: the kinds the code lists are not those mark {max(marks)} pins")
        for key in sorted(written & schemas):
            section = "documents" if key[1] == _RECORD else "kinds"
            wrote = [mark for mark, pin in sorted(marks.items()) if key[1] in pin[section]]
            revisions = sorted(of[key], key=lambda c: c.revision)
            if [c.revision for c in revisions] != list(range(1, len(revisions) + 1)):
                found.append(f"{store} {key[1]}: its revisions are not counted from 1")
            if [mark for c in revisions for mark in c.marks] != wrote:
                found.append(f"{store} {key[1]}: its revisions do not each have their own marks")
    return found


def main() -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").partition("\n\n")[0])
    parser.add_argument("--check", action="store_true", help="say what does not agree, or nothing")
    if not parser.parse_args().check:
        for contract in stored_contracts.contracts():
            marks = ", ".join(str(mark) for mark in contract.marks)
            print(f"{contract.store} {contract.name} /{contract.revision} (marks {marks})")
        return 0
    found = problems()
    for problem in found:
        print(problem, file=sys.stderr)
    return 1 if found else 0


if __name__ == "__main__":
    raise SystemExit(main())
