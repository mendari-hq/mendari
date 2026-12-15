# SPDX-License-Identifier: Apache-2.0
"""The published HTTP API of one release against the next, operation by operation. Stdlib only.

Every request the old operation documents has to be accepted by the new one (old ⊆ new), and
every response the new one documents has to be one a client of the old expects (new ⊆ old, for
each status). Security, permissions, roles, retry policies, required headers and the set of
statuses are compared exactly. An added operation is compatible.

A request field or parameter the new operation no longer declares is reported, even where its
schema still accepts the name: a client's value would be ignored.

Limits, all of them of what is published: a request parameter the old release never declared
counts as never sent, an added response header or an annotation as harmless, and a route hidden
from the document is `unknown`, since it publishes no schema. `tests/contracts/README.md`.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterator
from dataclasses import dataclass
from typing import Any

from tests.support.schema_inclusion import Finding, compare, token

Document = dict[str, Any]
Operation = list[Document]  # the operation, and each reference it reaches with its definition

APPLICATION = "application"
ALL = "all"
_OPERATION = {
    "operationId",
    "summary",
    "description",
    "tags",
    "deprecated",
    "security",
    "parameters",
    "requestBody",
    "responses",
}
_PARAMETER = {
    "name",
    "in",
    "required",
    "description",
    "schema",
    "example",
    "examples",
    "deprecated",
}
_HEADER = {"description", "required", "schema", "example", "examples", "deprecated"}
_MEDIA = {"schema", "example", "examples"}


@dataclass(frozen=True, order=True)
class Difference:
    """One place where compatibility is not shown. `sha256` binds both sides of it."""

    subject: str  # an operation (`GET /path`), or `APPLICATION`
    world: str  # the application configuration, or `ALL` for a fact they share
    pointer: str
    verdict: str
    sha256: str


def digest(value: Any) -> str:
    raw = json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(raw.encode()).hexdigest()


def fold(documents: Document) -> Document:
    """The documents by digest, with each definition written once and named by its place."""
    places: dict[str, int] = {}
    definitions: list[list[Any]] = []
    entries: Document = {}
    for key, value in sorted(documents.items()):
        if isinstance(value, list):
            operation, graph = value
            used = []
            for ref, schema in sorted(graph.items()):
                sha = digest([ref, schema])
                if sha not in places:
                    places[sha] = len(definitions)
                    definitions.append([ref, schema])
                used.append(places[sha])
            entries[key] = [operation, used]
        else:
            entries[key] = value
    return {"definitions": definitions, "documents": entries}


def unfold(folded: Any) -> Document:
    """The documents `fold` was given. Each has to be what its digest says."""
    documents: Document = {}
    try:
        if set(folded) != {"definitions", "documents"}:
            raise ValueError
        for key, value in folded["documents"].items():
            if isinstance(value, list):
                operation, used = value
                value = [operation, {ref: s for ref, s in (folded["definitions"][n] for n in used)}]
            if digest(value) != key:
                raise ValueError
            documents[key] = value
    except (AttributeError, IndexError, KeyError, TypeError, ValueError):
        raise ValueError("changed or invalid OpenAPI documents") from None
    return documents


def _reached(fragment: Any, graph: Document) -> Document:
    """The definitions a fragment rests on, so that its digest moves when one of them does."""
    found: Document = {}
    pending = [fragment]
    while pending:
        item = pending.pop()
        if isinstance(item, dict):
            ref = item.get("$ref")
            if isinstance(ref, str) and ref in graph and ref not in found:
                found[ref] = graph[ref]
                pending.append(graph[ref])
            pending.extend(item.values())
        elif isinstance(item, list):
            pending.extend(item)
    return found


def _outside(value: Document, allowed: set[str], at: str) -> Iterator[Finding]:
    for key in sorted(value.keys() - allowed):
        yield Finding(at + token(key), "unknown", value, None)


def _parameters(
    old: Document, new: Document, graphs: tuple[Document, Document]
) -> Iterator[Finding]:
    sides = []
    for operation in (old, new):
        named: Document = {}
        for parameter in operation.get("parameters", []):
            yield from _outside(parameter, _PARAMETER, "/parameters")
            name = parameter.get("name", "")
            where = parameter.get("in", "")
            key = f"{where}:{name.lower() if where == 'header' else name}"
            if key in named or "schema" not in parameter:
                yield Finding("/parameters" + token(key), "unknown", old, new)
            named[key] = parameter
        sides.append(named)
    olds, news = sides
    for key in sorted(olds.keys() | news.keys()):
        at = "/parameters" + token(key)
        a, b = olds.get(key), news.get(key)
        required = [bool(side and side.get("required")) for side in (a, b)]
        if b is None:
            yield Finding(at, "excluded", a, b)
        elif required[0] != required[1] and (required[1] or key.startswith("header:")):
            yield Finding(at + "/required", "excluded", a, b)
        if a is not None and b is not None:
            yield from _schemas(a, b, graphs, at, request=True)


def _schemas(
    old: Document, new: Document, graphs: tuple[Document, Document], at: str, *, request: bool
) -> Iterator[Finding]:
    """The accepting side has to accept everything the other side can send."""
    a, b = old.get("schema", True), new.get("schema", True)
    if request:
        found = compare(a, b, graphs[0], graphs[1], request=True)
    else:
        found = [
            Finding(f.pointer, f.verdict, f.new, f.old) for f in compare(b, a, graphs[1], graphs[0])
        ]
    for f in found:
        yield Finding(f"{at}/schema{f.pointer}", f.verdict, f.old, f.new)


def _content(
    old: Document, new: Document, graphs: tuple[Document, Document], at: str, *, request: bool
) -> Iterator[Finding]:
    olds, news = old.get("content", {}), new.get("content", {})
    for media in sorted(olds.keys() | news.keys()):
        here = f"{at}/content{token(media)}"
        if media not in news and not request and news:
            continue  # the new release answers in fewer of the types a client already reads
        if media not in olds and request and olds:
            continue  # a type more to send
        if media not in olds or media not in news:
            yield Finding(here, "excluded", olds.get(media), news.get(media))
            continue
        for side in (olds[media], news[media]):
            yield from _outside(side, _MEDIA, here)
        yield from _schemas(olds[media], news[media], graphs, here, request=request)


def _body(old: Document, new: Document, graphs: tuple[Document, Document]) -> Iterator[Finding]:
    a, b = old.get("requestBody"), new.get("requestBody")
    if a is None and b is None:
        return
    if a is None or b is None:
        if a is not None or (b or {}).get("required"):
            yield Finding("/requestBody", "excluded", a, b)
        return
    for side in (a, b):
        yield from _outside(side, {"description", "required", "content"}, "/requestBody")
    if b.get("required") and not a.get("required"):
        yield Finding("/requestBody/required", "excluded", a, b)
    yield from _content(a, b, graphs, "/requestBody", request=True)


def _responses(
    old: Document, new: Document, graphs: tuple[Document, Document]
) -> Iterator[Finding]:
    olds, news = old["responses"], new["responses"]
    for status in sorted(olds.keys() | news.keys()):
        at = "/responses" + token(status)
        if status not in olds or status not in news:
            yield Finding(at, "excluded", olds.get(status), news.get(status))
            continue
        a, b = olds[status], news[status]
        for side in (a, b):
            yield from _outside(side, {"description", "headers", "content"}, at)
        yield from _content(a, b, graphs, at, request=False)
        headers = [
            {name.lower(): header for name, header in side.get("headers", {}).items()}
            for side in (a, b)
        ]
        for name, header in sorted(headers[0].items()):
            here = f"{at}/headers{token(name)}"
            now = headers[1].get(name)
            if now is None or bool(header.get("required")) != bool(now.get("required")):
                yield Finding(here, "excluded", header, now)
                continue
            for side in (header, now):
                yield from _outside(side, _HEADER, here)
            yield from _schemas(header, now, graphs, here, request=False)


def _security(operation: Document) -> list[str]:
    """Alternatives in any order. An absent list and an empty one both say: no credential."""
    return sorted(digest(way) for way in operation.get("security", []))


def operations(old: Operation, new: Operation) -> list[Finding]:
    """Where one operation is not shown compatible with its predecessor."""
    (a, old_graph), (b, new_graph) = old, new
    graphs = old_graph, new_graph
    found = [*_outside(a, _OPERATION, ""), *_outside(b, _OPERATION, "")]
    if _security(a) != _security(b):
        found.append(Finding("/security", "excluded", a.get("security"), b.get("security")))
    found += [*_parameters(a, b, graphs), *_body(a, b, graphs), *_responses(a, b, graphs)]
    return [
        Finding(
            f.pointer,
            f.verdict,
            [f.old, _reached(f.old, old_graph)],
            [f.new, _reached(f.new, new_graph)],
        )
        for f in dict.fromkeys(found)
    ]


def _exact(subject: str, world: str, pointer: str, old: Any, new: Any) -> Iterator[Difference]:
    if digest(old) != digest(new):
        yield Difference(subject, world, pointer, "excluded", digest([old, new]))


def _retry(old: Document, new: Document) -> Iterator[Difference]:
    """A policy's words may change, and an attribute may be added where it is inactive."""
    for route, rule in old.items():
        now = new.get(route)
        if now is None:
            yield Difference(route, ALL, "/retry", "excluded", digest([rule, None]))
            continue
        for key in sorted((rule.keys() | now.keys()) - {"reason"}):
            if key not in rule and now[key] in (None, False):
                continue
            yield from _exact(route, ALL, "/retry" + token(key), rule.get(key), now.get(key))
    for route in sorted(new.keys() - old.keys()):
        yield Difference(route, ALL, "/retry", "excluded", digest([None, new[route]]))


def differences(old: Document, new: Document, documents: Document) -> list[Difference]:
    """Every place where the new observation is not shown compatible with the old one.

    Both are the `http` observations of `contract_http.observe`. `documents` holds what their
    digests commit to: an operation whose document is missing is an error, never a skip."""
    found: list[Difference] = []
    for key in ("worlds", "roles"):
        for name in sorted(old[key]):
            found += _exact(
                APPLICATION, ALL, f"/{key}{token(name)}", old[key][name], new[key].get(name)
            )
    found += _exact(APPLICATION, ALL, "/auth_rules", old["auth_rules"], new["auth_rules"])
    for route, modes in old["permissions"].items():
        found += _exact(route, ALL, "/permissions", modes, new["permissions"].get(route))
    found += _retry(old["retry"], new["retry"])
    compared: dict[tuple[str, str], list[Finding]] = {}
    for route, worlds in old["operations"].items():
        for world, before in worlds.items():
            after = new["operations"].get(route, {}).get(world)
            if after is None:
                found.append(Difference(route, world, "", "excluded", digest([before, None])))
                continue
            if "hidden" in (before, after):
                verdict = "unknown" if before == after else "excluded"
                found.append(Difference(route, world, "", verdict, digest([before, after])))
                continue
            if before not in documents or after not in documents:
                raise ValueError("missing OpenAPI document")
            if before == after:
                continue  # the same operation and definitions, byte for byte
            pair = before, after
            if pair not in compared:
                compared[pair] = operations(documents[before], documents[after])
            found += [
                Difference(route, world, f.pointer, f.verdict, digest([f.old, f.new]))
                for f in compared[pair]
            ]
    return sorted(found)


def allowed(groups: list[Document]) -> set[Difference]:
    """The reviewed differences: each at its exact place, with a reason, and never a pattern."""
    found: set[Difference] = set()
    for group in groups:
        if set(group) != {"reason", "differences"} or not group["reason"].strip():
            raise ValueError("empty or unclassified compatibility entry")
        for entry in group["differences"]:
            if set(entry) != {"pointer", "verdict", "sha256", "operations"}:
                raise ValueError("invalid compatibility entry")
            for subject, worlds in entry["operations"].items():
                for world in worlds:
                    item = Difference(
                        subject, world, entry["pointer"], entry["verdict"], entry["sha256"]
                    )
                    if item in found or "*" in subject + world + item.pointer:
                        raise ValueError("invalid or duplicate compatibility entry")
                    found.add(item)
    return found


def location(difference: Difference, old: Document, documents: Document) -> str:
    """Where it is, in words of the old release only: a new name may be anybody's."""
    known = {APPLICATION, ALL, *_OPERATION, *_PARAMETER, "content", "headers", "type", "const"}
    known |= {"enum", "anyOf", "oneOf", "worlds", "roles", "auth_rules", "permissions", "retry"}
    known |= {"additionalProperties", "items", "prefixItems", "default", *old["operations"]}
    known |= {key for rule in old["retry"].values() for key in rule}
    for name in ("worlds", "roles"):
        known |= old[name].keys()
    digests = {sha for worlds in old["operations"].values() for sha in worlds.values()}
    pending = [documents[sha] for sha in digests if sha in documents]
    while pending:
        item = pending.pop()
        if isinstance(item, dict):
            known |= item.keys()
            if isinstance(item.get("in"), str):
                known.add(f"{item['in']}:{item.get('name')}")
            pending.extend(item.values())
        elif isinstance(item, list):
            pending.extend(item)

    def shown(name: str) -> str:
        return name if name in known or name.isdecimal() else "<new>"

    path = "".join(
        token(shown(part.replace("~1", "/").replace("~0", "~")))
        for part in difference.pointer.split("/")[1:]
    )
    return f"{shown(difference.subject)} ({shown(difference.world)}) {path}"[:300]


def check(old: Document, new: Document, documents: Document, groups: list[Document]) -> None:
    """Fail on a difference nobody reviewed, and on a reviewed one that is no longer there."""
    review = allowed(groups)
    found = set(differences(old, new, documents))
    for problem, left in (("not shown compatible", found - review), ("stale", review - found)):
        if left:
            first = min(left)
            raise ValueError(
                f"HTTP compatibility: {len(left)} {problem}, first ({first.verdict}) at "
                + location(first, old, documents)
            )
