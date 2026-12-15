# SPDX-License-Identifier: Apache-2.0
"""Is every JSON value schema A accepts also accepted by schema B? Conservative, stdlib only.

`compare` returns no finding only when the inclusion A ⊆ B follows from rules that never guess.
Otherwise each finding has a JSON pointer and a verdict:

- `excluded`: a constraint of B does not follow from A at that place. Usually some value passes
  A and fails B there, but an unsatisfiable corner of A can also end here.
- `unknown`: a keyword outside the subset, a missing or circular reference, or a size limit.

Both fail a compatibility check. The subset of JSON Schema 2020-12 is `_ASSERTIONS` below.
Patterns and formats are compared for equality only and never run. Names, descriptions and
examples are annotations.

Inclusion alone lets a request keep a field the new schema no longer reads, since an open object
accepts any name. So for a request (`request=True`) two facts beside it are compared, and a
difference is `unknown`: each property the old schema declares is still declared, and a
`default`, which says what a missing value means, is the same. `meaning` reads both at one
place of a value through references and unions, and `properties` and `child` member by member.

A pointer follows the keywords of the two schemas, through references (`meaning` leaves out
which member of a union it went through). It may hold names taken
from them: a caller that prints it decides what may be shown.
"""

from __future__ import annotations

import json
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, field
from typing import Any

Schema = Any
Definitions = Mapping[str, Any]

_TYPES = ("null", "boolean", "number", "string", "array", "object")
_GROUPS = {
    "number": ("minimum", "exclusiveMinimum", "maximum", "exclusiveMaximum"),
    "string": ("minLength", "maxLength", "pattern", "format"),
    "array": ("minItems", "maxItems", "prefixItems", "items"),
    "object": (
        "minProperties",
        "maxProperties",
        "properties",
        "required",
        "additionalProperties",
    ),
}
_COUNTS = {key for group in _GROUPS.values() for key in group if key.startswith(("min", "max"))}
_ANNOTATIONS = {
    "title",
    "description",
    "default",
    "example",
    "examples",
    "deprecated",
    "$comment",
    "$defs",
}
_UNIONS = ("anyOf", "oneOf")
_ASSERTIONS = {"type", "enum", "const", "$ref", *_UNIONS, *(k for g in _GROUPS.values() for k in g)}
_MISSING = object()


@dataclass(frozen=True)
class Finding:
    pointer: str
    verdict: str  # `excluded` or `unknown`
    old: Schema = field(compare=False, repr=False)  # A's side: never printed
    new: Schema = field(compare=False, repr=False)  # B's side


class _Limit(Exception):
    """Too much work to decide."""


def token(name: str) -> str:
    return "/" + name.replace("~", "~0").replace("/", "~1")


def canonical(value: Any) -> str:
    """One text for one JSON value: 1 and 1.0 are one number, and neither is true."""
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    if isinstance(value, dict):
        return (
            "{"
            + ",".join(f"{json.dumps(k)}:{canonical(v)}" for k, v in sorted(value.items()))
            + "}"
        )
    if isinstance(value, list):
        return "[" + ",".join(map(canonical, value)) + "]"
    return json.dumps(value, allow_nan=False)


def _is_number(value: Any) -> bool:
    return isinstance(value, int | float) and not isinstance(value, bool)


def _type_of(value: Any) -> str:
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "boolean"
    if _is_number(value):
        return "number"
    return "string" if isinstance(value, str) else "array" if isinstance(value, list) else "object"


def _is_integer(value: Any) -> bool:
    return _is_number(value) and (isinstance(value, int) or value.is_integer())


def _types(schema: dict[str, Any]) -> tuple[str, ...]:
    kinds = schema.get("type", _TYPES)
    return (kinds,) if isinstance(kinds, str) else tuple(kinds)


def _valid_keyword(key: str, value: Any) -> bool:
    """Whether a keyword of the subset has the form the metaschema asks for."""
    if key == "type":
        kinds = [value] if isinstance(value, str) else value
        return (
            isinstance(kinds, list)
            and bool(kinds)
            and all(isinstance(kind, str) for kind in kinds)
            and len(set(kinds)) == len(kinds)
            and set(kinds) <= {*_TYPES, "integer"}
        )
    if key in _COUNTS and key not in ("minimum", "maximum"):
        return _is_integer(value) and value >= 0
    if key in ("minimum", "maximum", "exclusiveMinimum", "exclusiveMaximum"):
        return _is_number(value)
    if key in ("pattern", "format", "$ref"):
        return isinstance(value, str)
    if key == "required":
        return isinstance(value, list) and all(isinstance(name, str) for name in value)
    if key == "enum" or key in _UNIONS or key == "prefixItems":
        return isinstance(value, list) and bool(value)
    if key == "properties":
        return isinstance(value, dict)
    return True  # `const` and the keywords holding one schema, which the walk checks


def _children(schema: dict[str, Any]) -> Iterator[tuple[str, Schema]]:
    for name, child in schema.get("properties", {}).items():
        yield "/properties" + token(name), child
    for key in ("items", "additionalProperties"):
        if key in schema:
            yield token(key), schema[key]
    for key in (*_UNIONS, "prefixItems"):
        for i, child in enumerate(schema.get(key, ())):
            yield f"/{key}/{i}", child


def _members(schema: dict[str, Any]) -> Iterator[tuple[str, Schema]]:
    """The schemas of a value's own members. A property that is refused is not declared."""
    for step, child in _children(schema):
        if not step.startswith(("/anyOf/", "/oneOf/")) and child is not False:
            yield step, child


def _defaults(schemas: list[dict[str, Any]]) -> set[str]:
    return {canonical(schema["default"]) for schema in schemas if "default" in schema}


def _parts(schema: dict[str, Any]) -> list[dict[str, Any]]:
    """The schema as conjuncts: a value is valid when every one of them accepts it."""
    parts = [{key: schema[key]} for key in ("$ref", *_UNIONS, "enum", "const") if key in schema]
    base = {
        key: value
        for key, value in schema.items()
        if key == "type" or any(key in group for group in _GROUPS.values())
    }
    return [*parts, base] if base else parts


def _finite(schema: dict[str, Any]) -> list[Any] | None:
    """Every value a conjunct can accept, when it lists them."""
    if "const" in schema:
        return [schema["const"]]
    if "enum" in schema:
        values: list[Any] = schema["enum"]
        return values
    if schema.get("type") == "null":
        return [None]
    if schema.get("type") == "boolean":
        return [False, True]
    return None


class _Comparison:
    def __init__(self, old: Definitions, new: Definitions, *, request: bool, limit: int) -> None:
        self.old, self.new = old, new
        self.request = request
        self.left = limit
        # Pairs of references being compared, with how many values were entered before each.
        self.active: dict[tuple[str, str], int] = {}

    def spend(self, steps: int = 1) -> None:
        self.left -= steps
        if self.left < 0:
            raise _Limit

    # The subset, checked first and everywhere: no keyword is ignored without a finding.

    def outside(self, schema: Schema, definitions: Definitions, side: str) -> list[Finding]:
        found = []
        seen: set[str] = set()
        pending: list[tuple[str, Schema]] = [("", schema)]

        def report(pointer: str, value: Schema) -> None:
            found.append(
                Finding(
                    pointer,
                    "unknown",
                    value if side == "old" else None,
                    value if side == "new" else None,
                )
            )

        while pending:
            self.spend()
            at, item = pending.pop()
            if isinstance(item, bool):
                continue
            if not isinstance(item, dict):
                report(at, item)
                continue
            bad = [
                key
                for key, value in item.items()
                if key not in _ANNOTATIONS
                and (key not in _ASSERTIONS or not _valid_keyword(key, value))
            ]
            if bad:
                for key in bad:
                    report(at + token(key), {key: item[key]})
                continue
            pending.extend((at + step, child) for step, child in _children(item))
            ref = item.get("$ref")
            if ref is not None and ref not in seen:
                seen.add(ref)
                if ref in definitions:
                    pending.append((at, definitions[ref]))
                else:
                    report(at + "/$ref", item)
        return found

    # Inclusion. `depth` counts the arrays and objects entered.

    def included(self, a: Schema, b: Schema, at: str, depth: int) -> list[Finding]:
        self.spend()
        if a is False or b is True:
            return []
        a = {} if a is True else a
        if b is False:
            return [Finding(at, "excluded", a, b)]
        parts = _parts(b)
        if len(parts) != 1:
            return [f for part in parts for f in self.included(a, part, at, depth)]
        return self.one(a, parts[0], at, depth)

    def one(self, a: dict[str, Any], b: dict[str, Any], at: str, depth: int) -> list[Finding]:
        """A against one conjunct of B."""
        parts = _parts(a)
        if len(parts) > 1:
            # Each conjunct alone accepts at least what A does. One that is included is enough.
            # Try the like kind first, whose findings are the ones to report.
            parts.sort(key=lambda part: part.keys().isdisjoint(b))
            first: list[Finding] | None = None
            for part in parts:
                found = self.one(part, b, at, depth)
                if not found:
                    return []
                first = first or found
            return first or []
        a = parts[0] if parts else {}
        if "$ref" in a or "$ref" in b:
            return self.referenced(a, b, at, depth)
        for key in _UNIONS:
            if key in a:
                if key == "oneOf" and "oneOf" in b and self.paired(a[key], b[key], at, depth):
                    return []
                # `oneOf` accepts no more than `anyOf` of the same members.
                return [
                    f
                    for i, member in enumerate(a[key])
                    for f in self.included(member, b, f"{at}/{key}/{i}", depth)
                ]
        values = _finite(a)
        if values is not None:
            return self.listed(values, a, b, at)
        kinds = _types(a)
        if len(kinds) > 1:
            if "number" in kinds:
                kinds = tuple(kind for kind in kinds if kind != "integer")
            return list(
                dict.fromkeys(
                    f for kind in kinds for f in self.included(self.piece(a, kind), b, at, depth)
                )
            )
        a = self.piece(a, kinds[0])
        for key in _UNIONS:
            if key in b:
                return self.member(a, b, key, at, depth)
        if "enum" in b or "const" in b:
            return [Finding(at + token("enum" if "enum" in b else "const"), "excluded", a, b)]
        return self.base(a, b, kinds[0], at, depth)

    @staticmethod
    def piece(schema: dict[str, Any], kind: str) -> dict[str, Any]:
        group = _GROUPS.get("number" if kind == "integer" else kind, ())
        return {"type": kind, **{key: schema[key] for key in group if key in schema}}

    def referenced(
        self, a: dict[str, Any], b: dict[str, Any], at: str, depth: int
    ) -> list[Finding]:
        pair = (a.get("$ref") or canonical(a), b.get("$ref") or canonical(b))
        if pair in self.active:
            # A JSON value is finite. Back at the pair inside a member of it, the proof is
            # complete by induction on the value's depth. At the same value it proves nothing.
            return [] if depth > self.active[pair] else [Finding(at, "unknown", a, b)]
        self.active[pair] = depth
        try:
            return self.included(
                self.old[a["$ref"]] if "$ref" in a else a,
                self.new[b["$ref"]] if "$ref" in b else b,
                at,
                depth,
            )
        finally:
            del self.active[pair]

    def member(
        self, a: dict[str, Any], b: dict[str, Any], key: str, at: str, depth: int
    ) -> list[Finding]:
        """One member of B's union has to accept all of A. A split across members is not tried."""
        unknown = False
        for i, branch in enumerate(b[key]):
            found = self.included(a, branch, at, depth)
            if not found:
                others = [other for j, other in enumerate(b[key]) if j != i]
                if key == "anyOf" or all(self.apart(a, other) for other in others):
                    return []
                unknown = True
            unknown = unknown or any(f.verdict == "unknown" for f in found)
        return [Finding(f"{at}/{key}", "unknown" if unknown else "excluded", a, b)]

    def paired(self, olds: list[Schema], news: list[Schema], at: str, depth: int) -> bool:
        """`oneOf` members that accept the same values, one for one, accept the same union."""
        if len(olds) != len(news):
            return False
        rest = list(news)
        for old in olds:
            for i, new in enumerate(rest):
                if not self.included(old, new, at, depth) and self.covers(old, new, at, depth):
                    del rest[i]
                    break
            else:
                return False
        return True

    def covers(self, a: Schema, b: Schema, at: str, depth: int) -> bool:
        """B ⊆ A, with each side's own definitions and no assumption made the other way. Only the
        values count here: what a request loses was compared on the way forward."""
        back = _Comparison(self.new, self.old, request=False, limit=self.left)
        found = back.included(b, a, at, depth)
        self.left = back.left
        return not found

    def apart(self, a: dict[str, Any], b: Schema, depth: int = 0) -> bool:
        """No value passes both, shown by type, or by a required property of listed values."""
        self.spend()
        if isinstance(b, bool) or depth > 8:
            return b is False
        if "$ref" in b:
            return self.apart(a, self.new[b["$ref"]], depth + 1)
        for key in _UNIONS:
            if key in b and all(self.apart(a, member, depth + 1) for member in b[key]):
                return True
        kind = a.get("type")
        shared = "number" if kind == "integer" else kind
        values = [b["const"]] if "const" in b else b.get("enum")
        if values is not None and all(_type_of(value) != shared for value in values):
            return True
        if shared not in {"number" if k == "integer" else k for k in _types(b)}:
            return True
        both = set(a.get("required", ())) & set(b.get("required", ()))
        for name in both:
            left = self.choices(a.get("properties", {}).get(name), self.old)
            right = self.choices(b.get("properties", {}).get(name), self.new)
            if left is not None and right is not None and left.isdisjoint(right):
                return True
        return False

    def choices(self, schema: Schema, definitions: Definitions) -> set[str] | None:
        for _ in range(8):
            if not isinstance(schema, dict):
                return None
            values = next((v for v in map(_finite, _parts(schema)) if v is not None), None)
            if values is not None:
                return {canonical(value) for value in values}
            schema = definitions.get(schema.get("$ref", ""))
        return None

    def listed(
        self, values: list[Any], a: dict[str, Any], b: dict[str, Any], at: str
    ) -> list[Finding]:
        results = [self.accepts(b, value, 0) for value in values]
        if all(results):
            return []
        key = next((k for k in (*_UNIONS, "enum", "const", "type") if k in b), "")
        verdict = "excluded" if False in results else "unknown"
        return [Finding(at + (token(key) if key else ""), verdict, a, b)]

    def accepts(self, schema: Schema, value: Any, depth: int) -> bool | None:
        """Whether B accepts one value. None when that rests on a pattern, a format or a loop."""
        self.spend()
        if isinstance(schema, bool):
            return schema
        if depth > 64:
            return None
        results: list[bool | None] = []
        if "$ref" in schema:
            results.append(self.accepts(self.new[schema["$ref"]], value, depth + 1))
        for key in _UNIONS:
            if key in schema:
                got = [self.accepts(member, value, depth + 1) for member in schema[key]]
                if key == "anyOf":
                    results.append(True if True in got else None if None in got else False)
                elif got.count(True) > 1:
                    results.append(False)
                else:
                    results.append(None if None in got else got.count(True) == 1)
        if "enum" in schema or "const" in schema:
            for part in _parts(schema):
                if "enum" in part or "const" in part:
                    allowed = {canonical(v) for v in _finite(part) or ()}
                    results.append(canonical(value) in allowed)
        results.extend(self.constraints(schema, value, depth))
        return False if False in results else None if None in results else True

    def constraints(self, schema: dict[str, Any], value: Any, depth: int) -> Iterator[bool | None]:
        kind, kinds = _type_of(value), _types(schema)
        yield kind in kinds or ("integer" in kinds and _is_integer(value))
        if kind == "number":
            yield "minimum" not in schema or value >= schema["minimum"]
            yield "maximum" not in schema or value <= schema["maximum"]
            yield "exclusiveMinimum" not in schema or value > schema["exclusiveMinimum"]
            yield "exclusiveMaximum" not in schema or value < schema["exclusiveMaximum"]
            return
        if kind not in ("string", "array", "object"):
            return
        noun = {"string": "Length", "array": "Items", "object": "Properties"}[kind]
        yield len(value) >= schema.get("min" + noun, 0)
        yield "max" + noun not in schema or len(value) <= schema["max" + noun]
        if kind == "string":
            yield None if "pattern" in schema or "format" in schema else True
        elif kind == "array":
            prefix = schema.get("prefixItems", [])
            for i, item in enumerate(value):
                child = prefix[i] if i < len(prefix) else schema.get("items", True)
                yield self.accepts(child, item, depth + 1)
        else:
            yield set(schema.get("required", ())) <= value.keys()
            for name, item in value.items():
                child = schema.get("properties", {}).get(
                    name, schema.get("additionalProperties", True)
                )
                yield self.accepts(child, item, depth + 1)

    def base(
        self, a: dict[str, Any], b: dict[str, Any], kind: str, at: str, depth: int
    ) -> list[Finding]:
        """One type of A against B's type and that type's own keywords."""
        kinds = _types(b)
        if kind not in kinds and not (kind == "integer" and "number" in kinds):
            return [Finding(at + "/type", "excluded", a, b)]
        if kind in ("number", "integer"):
            return self.range(a, b, at)
        found = []
        for key in _GROUPS.get(kind, ()):
            if key not in b:
                continue
            if key.startswith("min"):
                good = a.get(key, 0) >= b[key]
            elif key.startswith("max"):
                good = key in a and a[key] <= b[key]
            elif key in ("pattern", "format"):
                if key in a and a[key] == b[key]:
                    continue
                verdict = "unknown" if key in a else "excluded"
                found.append(Finding(at + token(key), verdict, a, b))
                continue
            else:
                continue
            if not good:
                found.append(Finding(at + token(key), "excluded", a, b))
        if kind == "array":
            found += self.items(a, b, at, depth)
        elif kind == "object":
            found += self.properties(a, b, at, depth)
        return found

    @staticmethod
    def range(a: dict[str, Any], b: dict[str, Any], at: str) -> list[Finding]:
        found = []
        for side, sign in (("inimum", 1), ("aximum", -1)):
            inclusive, exclusive = "m" + side, "exclusiveM" + side
            # The tightest bound A gives, as (bound, whether the bound itself is out).
            bounds = [
                (sign * a[key], key == exclusive) for key in (inclusive, exclusive) if key in a
            ]
            for key in (inclusive, exclusive):
                if key in b and (not bounds or max(bounds) < (sign * b[key], key == exclusive)):
                    found.append(Finding(at + token(key), "excluded", a, b))
        return found

    def items(self, a: dict[str, Any], b: dict[str, Any], at: str, depth: int) -> list[Finding]:
        olds, news = a.get("prefixItems", []), b.get("prefixItems", [])
        found = []
        places = max(len(olds), len(news))
        most = a.get("maxItems")
        for i in range(places + 1):
            if most is not None and i >= most:
                break  # A has no array this long
            old = olds[i] if i < len(olds) else a.get("items", True)
            new = news[i] if i < len(news) else b.get("items", True)
            step = f"/prefixItems/{i}" if i < places else "/items"
            found += self.child(old, new, at + step, depth)
        return found

    def properties(
        self, a: dict[str, Any], b: dict[str, Any], at: str, depth: int
    ) -> list[Finding]:
        needed = set(a.get("required", ()))
        found = [
            Finding(f"{at}/required{token(name)}", "excluded", a, b)
            for name in sorted(set(b.get("required", ())) - needed)
        ]
        olds, news = a.get("properties", {}), b.get("properties", {})
        rest = a.get("additionalProperties", True), b.get("additionalProperties", True)
        for name in sorted(olds.keys() | news.keys()):
            here = f"{at}/properties{token(name)}"
            lost = self.child(olds.get(name, rest[0]), news.get(name, rest[1]), here, depth)
            if self.request and not lost and name not in news and olds[name] is not False:
                lost = [Finding(here, "unknown", a, b)]  # still accepted, and no longer read
            found += lost
        return found + self.child(*rest, at + "/additionalProperties", depth)

    def child(self, a: Schema, b: Schema, at: str, depth: int) -> list[Finding]:
        """The schemas of one member, entered: where a default belongs to both sides."""
        if self.request and isinstance(a, dict) and isinstance(b, dict):
            defaults = [s.get("default", _MISSING) for s in (a, b)]
            if (defaults[0] is _MISSING) != (defaults[1] is _MISSING) or (
                defaults[0] is not _MISSING and canonical(defaults[0]) != canonical(defaults[1])
            ):
                return [
                    Finding(at + "/default", "unknown", a, b),
                    *self.included(a, b, at, depth + 1),
                ]
        return self.included(a, b, at, depth + 1)

    # What a request means beside the values it may hold: the names read, and the defaults.

    def meaning(self, a: Schema, b: Schema) -> list[Finding]:
        found: list[Finding] = []
        seen: set[tuple[frozenset[int], frozenset[int]]] = set()
        pending: list[tuple[str, list[Schema], list[Schema]]] = [("", [a], [b])]
        while pending:
            at, old, new = pending.pop()
            olds, news = self.applied(old, self.old), self.applied(new, self.new)
            pair = frozenset(map(id, olds)), frozenset(map(id, news))
            if pair in seen:
                continue
            seen.add(pair)
            if _defaults(olds) != _defaults(news):
                found.append(Finding(at + "/default", "unknown", old, new))
            kept = {step for schema in news for step, _ in _children(schema)}
            for step in dict.fromkeys(step for schema in olds for step, _ in _members(schema)):
                left, right = (
                    [child for schema in side for at_, child in _members(schema) if at_ == step]
                    for side in (olds, news)
                )
                if step.startswith("/properties/") and step not in kept:
                    found.append(Finding(at + step, "unknown", left, None))
                else:
                    pending.append((at + step, left, right))
        return found

    def applied(self, schemas: list[Schema], definitions: Definitions) -> list[dict[str, Any]]:
        """Every schema that may speak of the same value: through references and unions."""
        found: dict[int, dict[str, Any]] = {}
        pending = list(schemas)
        while pending:
            self.spend()
            schema = pending.pop()
            if isinstance(schema, dict) and id(schema) not in found:
                found[id(schema)] = schema
                if "$ref" in schema:
                    pending.append(definitions[schema["$ref"]])
                pending.extend(member for key in _UNIONS for member in schema.get(key, ()))
        return list(found.values())


def compare(
    a: Schema,
    b: Schema,
    a_definitions: Definitions | None = None,
    b_definitions: Definitions | None = None,
    *,
    request: bool = False,
    limit: int = 200_000,
) -> list[Finding]:
    """Nothing when A ⊆ B, or the places where that is not shown.

    The definitions map each whole reference (`#/components/schemas/Name`) to its schema. With
    none given, a schema's own `$defs` are used. `limit` bounds the work, and past it the
    answer is `unknown`."""
    if a_definitions is None:
        a_definitions = _local(a)
    if b_definitions is None:
        b_definitions = _local(b)
    run = _Comparison(a_definitions, b_definitions, request=request, limit=limit)
    try:
        found = run.outside(a, a_definitions, "old") + run.outside(b, b_definitions, "new")
        if not found:
            found = run.child(a, b, "", 0)
            if request:
                places = {f.pointer for f in found}
                found += [f for f in run.meaning(a, b) if f.pointer not in places]
    except (_Limit, RecursionError):
        found = [Finding("", "unknown", a, b)]
    return list(dict.fromkeys(found))


def _local(schema: Schema) -> dict[str, Any]:
    own = schema.get("$defs") if isinstance(schema, dict) else None
    return {f"#/$defs/{name}": child for name, child in own.items()} if own else {}
