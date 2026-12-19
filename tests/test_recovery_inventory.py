# SPDX-License-Identifier: Apache-2.0
"""Every operation Mendari has is classified for recovery (ADR-0040, "Which changes must survive").

`tests/support/recovery_inventory.py` says, for each, what a recovery owes it. Here the operations
are read from the code, never from a list kept by hand, and the two must be equal:

- **events**: each kind the current writers' pins hold, and each one the source chains by name;
- **routes**: each deployment's mutating routes, and `ROUTES` (`server/idempotency.py`), which
  holds the reads that write, found there by measuring them;
- **store methods** and **tables written without an event**: the sessions read from the source
  (`tests/support/lock_tables.py`), under the chain's lock and outside it;
- **commands**: every leaf of the command line's parser;
- **jobs**: `vercel.json`'s schedules, and the routes and subcommands of `deploy/site/jobs.sh`;
- **outbound calls**: every module that makes one (`tests/test_effect_receipts.py`).

The classes are held to the code too: what is excluded as a read names no method that writes, a
restriction is never excluded, and an operation that calls a protected method is protected for the
same fact. These read names, not types, so a call through a value they cannot name is not seen.
No journal exists: this holds that the design has a place for every change, not that any is
recovered."""

from __future__ import annotations

import argparse
import ast
import inspect
import json
import re
import shutil
from collections.abc import Iterable, Iterator, Mapping
from pathlib import Path
from typing import Any

import pytest
from starlette.routing import BaseRoute, Mount

from mendari import cli
from mendari.core.audit import ENGINE_SCHEMA
from mendari.hub.registry import REGISTRY_SCHEMA
from mendari.server.idempotency import MUTATING, ROUTES
from tests.conftest import ROOT
from tests.support.contract_world import MODES, World
from tests.support.lock_tables import LOCKED, OUTSIDE, Function, Inventory, Module, load
from tests.support.recovery_inventory import (
    COUNTS,
    FACTS,
    GRANTS,
    INVENTORY,
    READS,
    SPENT,
    SURFACES,
    Classified,
)
from tests.support.recovery_inventory import OUTSIDE as ELSEWHERE
from tests.test_effect_receipts import outbound
from tests.test_idempotency_routes import offline, walk
from tests.test_lock_tables import written_tables

PACKAGE = ROOT / "src" / "mendari"
CHAINS = {"audit_events", "hub_events"}
# The calls that chain an event, with the place of its kind in their arguments.
EMITTERS = {"_append": 2, "_append_many": 1, "_chained": 0, "record_event": 1, "Statement": 0}
KIND = re.compile(r"[a-z_]+\.[a-z_]+")
# An event whose name says it takes something away. A refusal is not one: lost, it leaves a
# request waiting for a person again, with nothing allowed.
RESTRICTS = re.compile(
    r"(erased|purged|revoked|rotated|removed|replaced|ended|withdrawn|retired|cleared|closed"
    r"|held|deleted|recalled|changed)$"
)
# Tables that hold a count, a limit or a run's bookkeeping, and nothing anyone is allowed by.
BOOKKEEPING = {
    "hub_token_use",
    "monitor_days",
    "org_usage",
    "principal_usage",
    "provider_usage",
    "rate_limits",
    "settings",
    "system_runs",
    "usage_ledger",
}
# Names the store's methods share with the language's or another class's: a call says nothing.
COMMON = {"bind", "claim", "close", "get", "record", "release", "set", "write"}


def unclassified(found: Iterable[str], known: Iterable[str] = INVENTORY) -> list[str]:
    """What the code has and the inventory has not, and the reverse. Empty: they are equal."""
    found, known = set(found), set(known)
    return [f"not classified: {key}" for key in sorted(found - known)] + [
        f"not in the code: {key}" for key in sorted(known - found)
    ]


def known(surface: str) -> dict[str, Classified]:
    return {key: one for key, one in INVENTORY.items() if key.startswith(f"{surface} ")}


# -- the operations, read from the code -----------------------------------------------------------


def chained(modules: Mapping[str, Module]) -> set[str]:
    """Each kind the source chains by name, with the chain it is on."""
    kinds = set()
    for name, module in modules.items():
        chain = "registry" if name.startswith("mendari.hub") else "engine"
        for node in ast.walk(module.tree):
            if not isinstance(node, ast.Call):
                continue
            called = node.func
            named = called.attr if isinstance(called, ast.Attribute) else getattr(called, "id", "")
            place = EMITTERS.get(named)
            if place is None or len(node.args) <= place:
                continue
            for part in ast.walk(node.args[place]):
                kind = part.value if isinstance(part, ast.Constant) else None
                if isinstance(kind, str) and KIND.fullmatch(kind):
                    kinds.add(f"event {chain} {kind}")
    return kinds


def pinned() -> set[str]:
    kinds = set()
    for schema in (ENGINE_SCHEMA, REGISTRY_SCHEMA):
        pin = ROOT / "tests" / "pins" / f"{schema.mark.replace('/', '-')}.json"
        chain = schema.mark.split("/")[0].removeprefix("mendari-")
        kinds |= {f"event {chain} {kind}" for kind in json.loads(pin.read_bytes())["kinds"]}
    return kinds


def stores(tables: Inventory) -> set[str]:
    """The methods that chain (`store`), and each table written without an event (`unchained`)."""
    locked: dict[str, set[str]] = {}
    keys = set()
    for table, where in tables.tables.items():
        for site in where[LOCKED]:
            locked.setdefault(site.removeprefix("mendari."), set()).add(table)
        keys |= {f"unchained {site.removeprefix('mendari.')} {table}" for site in where[OUTSIDE]}
    for site, written in locked.items():
        if written & CHAINS:
            keys.add(f"store {site}")
        else:
            keys |= {f"unchained {site} {table}" for table in written}
    return keys


def routes(served: Iterable[BaseRoute]) -> set[str]:
    return {f"route {m} {path}" for m, path in walk(list(served)) if m in MUTATING}


def commands(parser: argparse.ArgumentParser, path: str = "") -> Iterator[tuple[str, str]]:
    """Each leaf command, with the function that runs it."""
    branches = [a for a in parser._actions if isinstance(a, argparse._SubParsersAction)]
    if not branches:
        yield path.strip(), parser.get_default("handler").__name__
    for branch in branches:
        for name, child in branch.choices.items():
            yield from commands(child, f"{path} {name}")


def jobs(schedule: str, shell: str) -> set[str]:
    found = {
        f"job host {one['requestMethod']} {one['path']}"
        for one in json.loads(schedule)["schedules"].values()
    }
    code = "\n".join(line for line in shell.splitlines() if not line.lstrip().startswith("#"))
    for method, path in re.findall(r'\bcall (GET|POST) "?(/api/[a-z/]+)', code):
        found.add(f"job site {method} {path}")
    for path in re.findall(r'\bsend "(/api/[a-z/]+)', code):  # `send` posts a file
        found.add(f"job site POST {path}")
    asked = code.split("case ${1:-daily} in", 1)[1]
    for names in re.findall(r"^([a-z-]+(?: \| [a-z-]+)*)\)$", asked, re.M):
        found |= {f"job site {name}" for name in names.split(" | ")}
    return found


@pytest.fixture(scope="module")
def modules() -> dict[str, Module]:
    return load(PACKAGE)


@pytest.fixture(scope="module")
def tables() -> Inventory:
    return written_tables()


# -- equality -------------------------------------------------------------------------------------


def test_every_event_kind_is_classified(modules: dict[str, Module]) -> None:
    named = chained(modules)
    assert len(named) > 60  # the source does spell most kinds where it chains them
    assert unclassified(pinned() | named, known("event")) == []


def test_every_store_write_is_classified(tables: Inventory) -> None:
    assert unclassified(stores(tables), {**known("store"), **known("unchained")}) == []


def test_every_route_is_classified(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    offline(monkeypatch)
    served = set()
    for mode in MODES:
        (tmp_path / mode).mkdir()
        with monkeypatch.context() as patched:
            served |= routes(World(mode, tmp_path / mode, patched).app.router.routes)
    assert served
    assert unclassified(served | {f"route {m} {p}" for m, p in ROUTES}, known("route")) == []


def test_every_command_is_classified() -> None:
    found = {f"command {name}" for name, _ in commands(cli.build_parser())}
    assert unclassified(found, known("command")) == []


def job_files() -> tuple[str, str]:
    return (
        (ROOT / "vercel.json").read_text(encoding="utf-8"),
        (ROOT / "deploy" / "site" / "jobs.sh").read_text(encoding="utf-8"),
    )


def test_every_scheduled_job_is_classified_as_the_route_it_calls() -> None:
    assert unclassified(jobs(*job_files()), known("job")) == []
    called = 0
    for key, one in known("job").items():
        route = INVENTORY.get(f"route {key.split(' ', 2)[2]}")
        if route is not None:
            called += 1
            assert one == route, key
    assert called == 9


def test_every_outbound_call_is_classified() -> None:
    assert unclassified({f"outbound {module}" for module in outbound()}, known("outbound")) == []


def test_each_entry_is_on_a_surface_that_is_read() -> None:
    assert {key.split(" ", 1)[0] for key in INVENTORY} == set(SURFACES)
    decision = (ROOT / "docs/decisions/ADR-0040-replay-upgrades-and-recovery.md").read_text()
    rows = [line for line in decision.splitlines() if line.startswith("| ")]
    for fact, words in FACTS.items():
        assert any(row.startswith(f"| {words}") for row in rows), fact
        assert any(fact in one.facts for one in INVENTORY.values()), fact


# -- the classes, held to the code ----------------------------------------------------------------


def writers(modules: Mapping[str, Module], sites: Iterable[str]) -> dict[str, set[str]]:
    """Each method's name that writes a store, with the sites it reaches: a site's own, and a
    method of a site's class that calls one on itself."""
    reached = {site: {site} for site in sites}
    methods = {
        function.site.removeprefix("mendari."): function
        for module in modules.values()
        for function in module.functions.values()
        if function.cls is not None
    }
    classes = {site.rsplit(".", 1)[0] for site in reached}
    grew = True
    while grew:
        grew = False
        for site, function in methods.items():
            owner = site.rsplit(".", 1)[0]
            if owner not in classes:
                continue
            for node in ast.walk(function.node):
                if (
                    isinstance(node, ast.Attribute)
                    and isinstance(node.value, ast.Name)
                    and node.value.id == "self"
                ):
                    more = reached.get(f"{owner}.{node.attr}", set()) - reached.get(site, set())
                    if more:
                        reached.setdefault(site, set()).update(more)
                        grew = True
    names: dict[str, set[str]] = {}
    for site, found in reached.items():
        names.setdefault(re.split(r"[.:]", site)[-1], set()).update(found)
    return names


def calls(start: Function, module: Module) -> set[str]:
    """The methods a function names (`x.method`), itself and through its module's functions."""
    seen: set[str] = set()
    named: set[str] = set()
    waiting = [start]
    while waiting:
        function = waiting.pop()
        if function.qualname in seen:
            continue
        seen.add(function.qualname)
        body = (node for statement in function.node.body for node in ast.walk(statement))
        for node in body:  # not its decorators: `@app.delete` writes nothing
            if isinstance(node, ast.Attribute):
                if not (isinstance(node.value, ast.Name) and node.value.id == "args"):
                    named.add(node.attr)  # `args.publish` is what was typed, and no method
            elif isinstance(node, ast.Name) and node.id in module.functions:
                waiting.append(module.functions[node.id])
    return named


def classes_of(site: str) -> list[Classified]:
    return [
        one
        for key, one in INVENTORY.items()
        if key == f"store {site}" or key.startswith(f"unchained {site} ")
    ]


def misplaced(key: str, named: set[str], writing: Mapping[str, set[str]]) -> list[str]:
    """What the methods an operation names say against its class: a read that names a writer, or
    a protected write by an operation that is not protected for it (where every method of that
    name protects the fact)."""
    one, wrong = INVENTORY[key], []
    for name in sorted((named & writing.keys()) - COMMON):
        if one.reason == READS:
            wrong.append(f"{key}: a read, but it names {name}")
            continue
        facts = [{f for c in classes_of(site) for f in c.facts} for site in writing[name]]
        for fact in sorted(set.intersection(*facts) - set(one.facts)):
            wrong.append(f"{key}: {name} is protected for {fact}")
    return wrong


@pytest.fixture(scope="module")
def writing(modules: dict[str, Module], tables: Inventory) -> dict[str, set[str]]:
    sites = {key.split(" ")[1] for key in stores(tables)}
    return writers(modules, sites)


def test_a_commands_class_is_what_it_calls(
    modules: dict[str, Module], writing: dict[str, set[str]]
) -> None:
    module = modules["mendari.cli"]
    wrong, protected = [], 0
    for name, handler in commands(cli.build_parser()):
        key, named = f"command {name}", calls(module.functions[handler], module)
        if name == "help":  # it builds the parser, which names every command's function
            continue
        wrong += misplaced(key, named, writing)
        protected += INVENTORY[key].kind == "intent" and bool(named & writing.keys())
    assert wrong == []
    assert protected > 15


def endpoints(served: Iterable[BaseRoute], prefix: str = "") -> Iterator[tuple[str, Any]]:
    for route in served:
        if isinstance(route, Mount):
            yield from endpoints(route.routes, prefix + route.path)
            continue
        for method in getattr(route, "methods", None) or ():
            path = prefix + str(getattr(route, "path", ""))
            yield f"route {method} {path}", inspect.unwrap(getattr(route, "endpoint"))  # noqa: B009


def test_a_routes_class_is_what_its_function_calls(
    modules: dict[str, Module],
    writing: dict[str, set[str]],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A keyed route spends its key besides (`ROUTES` says which are), so `spent` is not asked of
    its class."""
    offline(monkeypatch)
    checked, wrong = set(), []
    for mode in MODES:
        (tmp_path / mode).mkdir()
        with monkeypatch.context() as patched:
            served = World(mode, tmp_path / mode, patched).app.router.routes
        for key, endpoint in endpoints(served):
            module = modules.get(endpoint.__module__)
            if key not in INVENTORY or key in checked or module is None:
                continue
            checked.add(key)
            named = calls(module.functions[endpoint.__qualname__], module)
            _, method, path = key.split(" ")
            keyed = ROUTES[method, path].policy in ("keyed", "in_write", "derived")
            spends = f"is protected for {SPENT}"
            wrong += [
                line
                for line in misplaced(key, named, writing)
                if not (keyed and line.endswith(spends))
            ]
    assert wrong == []
    assert len(checked) >= 100


def test_a_restriction_is_never_excluded() -> None:
    restricting = {key for key in known("event") if RESTRICTS.search(key)}
    assert len(restricting) >= 30
    for key in restricting:
        assert INVENTORY[key].kind == "intent", key


def test_a_stores_method_is_protected_for_the_kinds_it_names(modules: dict[str, Module]) -> None:
    sites = {
        f.site.removeprefix("mendari."): f for m in modules.values() for f in m.functions.values()
    }
    checked = 0
    for key, one in known("store").items():
        site = key.split(" ")[1]
        chain = "registry" if site.startswith("hub.") else "engine"
        for node in ast.walk(sites[site].node):
            event = INVENTORY.get(f"event {chain} {getattr(node, 'value', None)}")
            if event is not None and event.kind == "intent":
                checked += 1
                assert set(event.facts) <= set(one.facts), (key, node.value)  # type: ignore[attr-defined]
    assert checked > 30


def test_a_count_is_kept_in_a_table_of_counts() -> None:
    for key, one in known("unchained").items():
        if one.reason == COUNTS:
            assert key.split(" ")[2] in BOOKKEEPING, key


def test_an_outbound_call_is_excluded_where_the_page_says_it_changes_nothing() -> None:
    page = (ROOT / "docs" / "security" / "effects.md").read_text(encoding="utf-8")
    made, left_out = page.split("## Excluded, and why")
    rows = dict(re.findall(r"^\| `([^`]+)` \|.*\| ([^|]+) \|$", made, re.M))
    reads = {
        f"outbound {module}" for module, kept in rows.items() if kept.startswith("None: a read")
    }
    others = {f"outbound {module}" for module in re.findall(r"^\| `([^`]+)` \|", left_out, re.M)}
    assert reads == {k for k, one in known("outbound").items() if one.reason == READS}
    assert others == {k for k, one in known("outbound").items() if one.reason == ELSEWHERE}


def senders(modules: Mapping[str, Module]) -> set[tuple[str, str]]:
    """Each function that posts to the alert webhook, itself or through one it names: a function
    of its module, or one imported at the module's top or in the function."""
    names = {
        (name, function.qualname): {
            **{own: (name, own) for own in module.functions},
            **module.imports,
            **{
                alias.asname or alias.name: (node.module or "", alias.name)
                for node in ast.walk(function.node)
                if isinstance(node, ast.ImportFrom)
                for alias in node.names
            },
        }
        for name, module in modules.items()
        for function in module.functions.values()
    }
    used = {
        key: {
            names[key][node.id]
            for node in ast.walk(modules[key[0]].functions[key[1]].node)
            if isinstance(node, ast.Name) and node.id in names[key]
        }
        for key in names
    }
    found = {("mendari.alerts", "_post")}
    while more := {key for key, named in used.items() if named & found} - found:
        found |= more
    return found


def outside(
    key: str,
    handler: str,
    modules: Mapping[str, Module],
    writing: Mapping[str, set[str]],
    sending: set[tuple[str, str]],
) -> list[str]:
    """What a command's function says against its being outside: it sends an alert, or it names a
    store's writer and asks no other deployment by that name (`hub/client.py`)."""
    module = modules["mendari.cli"]
    named = calls(module.functions[handler], module)
    asked = {
        function.node.name
        for function in modules["mendari.hub.client"].functions.values()
        if function.cls is not None
    }
    wrong = [f"{key}: it sends an alert"] if ("mendari.cli", handler) in sending else []
    return wrong + [
        f"{key}: it names {name}" for name in sorted((named & writing.keys()) - COMMON - asked)
    ]


def test_a_command_that_is_outside_writes_no_store_and_sends_no_alert(
    modules: dict[str, Module], writing: dict[str, set[str]]
) -> None:
    sending, checked = senders(modules), 0
    alerting = set()
    for name, handler in commands(cli.build_parser()):
        key = f"command {name}"
        if name != "help" and ("mendari.cli", handler) in sending:
            alerting.add(key)
        if INVENTORY[key].reason == ELSEWHERE:
            checked += 1
            assert outside(key, handler, modules, writing, sending) == []
    assert checked > 20
    alerting.remove("command serve")  # its routes send them, each an entry of its own
    assert alerting == {"command alerts test", "command monitor"}
    for key in alerting:  # as the routes that send the same
        assert INVENTORY[key] == INVENTORY["route POST /api/system/alerts/test"], key
    assert outside("planted", "cmd_monitor", modules, writing, sending) == [
        "planted: it sends an alert"
    ]
    assert outside("planted", "cmd_phi_purge", modules, writing, sending) == [
        "planted: it names end_idle_jobs",
        "planted: it names erase_datasets",
        "planted: it names erase_invitation_addresses",
        "planted: it names erase_later_notes",
        "planted: it names purge",
        "planted: it names purge_access",
        "planted: it names purge_uploads",
    ]


def test_a_jobs_read_runs_in_a_read_only_transaction() -> None:
    _, shell = job_files()
    for key, one in known("job").items():
        if one.reason == READS:
            name = re.escape(key.split(" ")[2])
            body = re.search(rf"^(?:[a-z-]+ \| )*{name}\)\n(.*?)^    ;;$", shell, re.M | re.S)
            assert body is not None and "BEGIN READ ONLY" in body[1], key


@pytest.mark.parametrize(
    "wrong",
    [
        {"kind": "intent"},
        {"kind": "intent", "facts": ("nothing",)},
        {"kind": "intent", "facts": ("spent",), "reason": GRANTS},
        {"kind": "derived"},
        {"kind": "invalidated"},
        {"kind": "excluded"},
        {"kind": "excluded", "reason": "later"},
        {"kind": "unknown"},
    ],
)
def test_a_class_is_one_of_the_four(wrong: dict[str, str]) -> None:
    with pytest.raises(ValueError, match="not a class"):
        Classified(**wrong)  # type: ignore[arg-type]


# -- the controls: each must be found -------------------------------------------------------------


@pytest.mark.parametrize(
    "removed",
    [
        "event engine input.erased",
        "event registry token.revoked",
        "event registry site.ticket_withdrawn",
        "event engine agent_connection.cleared",
        "store core.audit._retention:_Retention.erase_input",
        "store hub.registry:RegistryStore.revoke_token",
        "store hub.sites:SiteStore.withdraw_ticket",
        "store core.connections:ConnectionStore.clear",
        "unchained core.audit._machines:_Machines.issue_token oauth_tokens",
    ],
)
def test_a_real_path_without_its_class_is_found(
    removed: str, modules: dict[str, Module], tables: Inventory
) -> None:
    found = pinned() | chained(modules) | stores(tables)
    read = {key for key in INVENTORY if key.split(" ")[0] in ("event", "store", "unchained")}
    assert unclassified(found, read) == []
    assert unclassified(found, read - {removed}) == [f"not classified: {removed}"]


def test_a_planted_event_is_found(tmp_path: Path) -> None:
    planted = tmp_path / "mendari"
    planted.mkdir()
    (planted / "consents.py").write_text(
        'def withdraw(store, db):\n    store._append(db, "consent:1", "consent.withdrawn", {})\n',
        encoding="utf-8",
    )
    assert unclassified(pinned() | chained(load(planted)), known("event")) == [
        "not classified: event engine consent.withdrawn"
    ]


def test_a_planted_unchained_write_is_found(tmp_path: Path) -> None:
    package = tmp_path / "mendari"
    shutil.copytree(PACKAGE, package, ignore=shutil.ignore_patterns("__pycache__", "dashboard"))
    (package / "core" / "planted.py").write_text(
        "class Planted:\n"
        "    def mark_consent(self) -> None:\n"
        "        with self._db.unchained() as db:\n"
        '            db.all("UPDATE consents SET seen = 1")\n',
        encoding="utf-8",
    )
    found = stores(written_tables(package))
    assert unclassified(found, {**known("store"), **known("unchained")}) == [
        "not classified: unchained core.planted:Planted.mark_consent consents"
    ]


def test_a_planted_route_is_found(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    offline(monkeypatch)
    app = World("open", tmp_path, monkeypatch).app
    before = routes(app.router.routes)
    app.post("/api/planted")(lambda: None)
    added = routes(app.router.routes) - before
    assert unclassified(known("route").keys() | added, known("route")) == [
        "not classified: route POST /api/planted"
    ]


def test_a_planted_command_job_and_call_are_found() -> None:
    parser = cli.build_parser()
    branch = next(a for a in parser._actions if isinstance(a, argparse._SubParsersAction))
    branch.add_parser("planted").set_defaults(handler=cli.cmd_list)
    found = {f"command {name}" for name, _ in commands(parser)}
    assert unclassified(found, known("command")) == ["not classified: command planted"]
    schedule, shell = job_files()
    moved = shell.replace("\ndrop)\n", "\nplanted)\n").replace(
        "call GET /api/internal/retention", "call GET /api/internal/planted"
    )
    assert unclassified(jobs(schedule, moved), known("job")) == [
        "not classified: job site GET /api/internal/planted",
        "not classified: job site planted",
        "not in the code: job site GET /api/internal/retention",
        "not in the code: job site drop",
    ]


def test_a_misplaced_class_is_found(writing: dict[str, set[str]]) -> None:
    assert misplaced("command access keys", {"revoke_api_key"}, writing) == [
        "command access keys: a read, but it names revoke_api_key"
    ]
    assert misplaced("command access invite", {"erase_input"}, writing) == [
        "command access invite: erase_input is protected for erased"
    ]
