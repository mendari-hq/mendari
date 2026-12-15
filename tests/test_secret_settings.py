# SPDX-License-Identifier: Apache-2.0
"""An executable inventory of every environment setting, each classified (E7, section 3).

`tests/contracts/secret_settings.json` lists every setting the package reads (`read_by:
package`) and every one the deploy templates and `install.py` set for another program (`read_by:
other`), each `secret_key` (key material), `credential`, `public_key` or `non_secret`. The source
is scanned (`tests/support/environment_reads.py`), never imported for it:

- a name the package reads that the inventory does not list fails, and so does an entry the
  package no longer reads;
- a read whose name is built at run time is a dynamic site; a new one fails until the
  inventory lists it, and the names it lists are exactly those the package gives it: each call
  of a listed helper is followed, so a new name given to one fails whatever its spelling, and
  so does a name the scan cannot follow;
- `install.py` writes only listed settings, and generates only secrets;
- the templates (`docker-compose.yml`, `deploy/site`, `deploy/kubernetes`) set only listed
  settings, and give a secret only by reference, never a value.

The planted values of `tests/test_key_canary.py` are drawn for every secret this file holds.
Nothing here reads a value of the environment.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest
import yaml

from mendari import install
from tests.support import environment_reads
from tests.support.environment_reads import SETTING_NAME, scan

ROOT = Path(__file__).resolve().parents[1]
INVENTORY = json.loads((ROOT / "tests" / "contracts" / "secret_settings.json").read_text())
SETTINGS: dict[str, dict[str, str]] = INVENTORY["settings"]
DYNAMIC: dict[str, list[str]] = INVENTORY["dynamic"]
PREFIXES: dict[str, str] = INVENTORY["prefixes"]
SANDBOX_LITERALS: dict[str, str] = INVENTORY["sandbox_literals"]
CLASSES = set(INVENTORY["classes"])
SECRET = {"secret_key", "credential"}
COMPOSE_FILES = (ROOT / "docker-compose.yml", ROOT / "deploy" / "site" / "docker-compose.yml")
KUBERNETES_FILES = tuple(sorted((ROOT / "deploy" / "kubernetes").glob("*.yaml")))
# A name in a template's environment: capitals, digits and underscores (HOME and SECRET too).
ENVIRONMENT_KEY = re.compile(r"[A-Z][A-Z0-9_]*")
REFERENCE = re.compile(r"\$\{([A-Z][A-Z0-9_]*)(?:(:?[-?])([^}]*))?\}")
FROM_LITERAL = re.compile(r"--from-literal=([A-Z][A-Z0-9_]*)=")
COMMENTED_KEY = re.compile(r"^\s*#\s*([A-Z][A-Z0-9_]*):", re.MULTILINE)


def secrets_read() -> set[str]:
    """Every secret key and credential the package reads: what the key canary plants."""
    return {
        name
        for name, entry in SETTINGS.items()
        if entry["class"] in SECRET and entry["read_by"] == "package"
    }


@pytest.fixture(scope="module")
def scanned() -> environment_reads.Scan:
    return scan()


def test_the_inventory_is_well_formed() -> None:
    assert INVENTORY["settings"] == dict(sorted(SETTINGS.items()))
    for name, entry in SETTINGS.items():
        assert set(entry) <= {"class", "read_by", "note"}, name
        assert entry["class"] in CLASSES, name
        assert entry["read_by"] in ("package", "other"), name
        assert ENVIRONMENT_KEY.fullmatch(name), name
        # A secret says what it is for: the inventory is also the custody plan's list.
        assert entry["class"] == "non_secret" or entry.get("note"), name
    for site, names in DYNAMIC.items():
        assert names == sorted(set(names)) and names, site
    assert set(SANDBOX_LITERALS) <= {n for n, e in SETTINGS.items() if e["read_by"] == "other"}


def test_every_name_the_package_reads_is_listed_and_every_listed_one_is_read(
    scanned: environment_reads.Scan,
) -> None:
    read = set(scanned.reads) | {name for names in DYNAMIC.values() for name in names}
    listed = {name for name, entry in SETTINGS.items() if entry["read_by"] == "package"}
    assert sorted(read - listed) == [], "read by the package and not in the inventory"
    assert sorted(listed - read) == [], "in the inventory as read, and read nowhere"


def test_every_read_whose_name_is_built_at_run_time_is_listed_with_its_names(
    scanned: environment_reads.Scan,
) -> None:
    assert sorted(scanned.dynamic) == sorted(DYNAMIC), "a dynamic read the inventory does not list"


def test_each_dynamic_read_is_given_exactly_the_names_listed(
    scanned: environment_reads.Scan,
) -> None:
    """The names are traced from the calls of each helper, its defaults and its loops. One that
    cannot be traced fails too: the scan says where, and is taught it or the code is written
    plainly."""
    assert scanned.untraced == {}, "a read whose names the scan cannot follow"
    assert {site: sorted(names) for site, names in scanned.given.items()} == DYNAMIC


def test_every_setting_the_package_spells_is_listed(scanned: environment_reads.Scan) -> None:
    """Each `MENDARI_` string in the source is a listed setting or a listed prefix: a setting
    added behind a read the scan does not know (a mapping of another name) is still found."""
    named = {name for name in scanned.spelled if name.startswith("MENDARI_")}
    assert sorted(named - set(SETTINGS) - set(PREFIXES)) == []
    assert set(PREFIXES) <= named


def test_the_installer_writes_only_listed_settings_and_generates_only_secrets() -> None:
    for name in install.MANAGED:
        assert name in SETTINGS, name
    for name in install.GENERATED:
        assert SETTINGS[name]["class"] in SECRET, name
    # Every secret the installer writes is one it generates or one a person gives it.
    written = {name for name in install.MANAGED if SETTINGS[name]["class"] in SECRET}
    asked = {"MENDARI_OIDC_CLIENT_SECRET", "MENDARI_ALERT_WEBHOOK"}
    assert written == set(install.GENERATED) | asked


def _compose_environments() -> list[tuple[str, str, str]]:
    found = []
    for path in COMPOSE_FILES:
        services = yaml.safe_load(path.read_text())["services"]
        for service, body in services.items():
            environment = body.get("environment") or {}
            if isinstance(environment, list):
                environment = dict(item.partition("=")[::2] for item in environment)
            for name, value in environment.items():
                if ENVIRONMENT_KEY.fullmatch(name):
                    found.append((f"{path.name}:{service}", name, str(value)))
    return found


def _given_only_by_reference(value: str) -> bool:
    """A secret's value in a template: a reference to a secret setting, with no default, or an
    empty one, and nothing else that could be a secret."""
    references = list(REFERENCE.finditer(value))
    if not references:
        return value == ""
    for reference in references:
        named, default = reference.group(1), reference.group(3) or ""
        if SETTINGS.get(named, {}).get("class") not in SECRET:
            return False
        if reference.group(2) in ("-", ":-") and default:
            return False
    return True


def test_the_templates_set_only_listed_settings_and_a_secret_only_by_reference() -> None:
    seen = 0
    for where, name, value in _compose_environments():
        seen += 1
        assert name in SETTINGS, f"{where}: {name}"
        for reference in REFERENCE.finditer(value):
            assert reference.group(1) in SETTINGS, f"{where}: {reference.group(1)}"
        if SETTINGS[name]["class"] in SECRET and name not in SANDBOX_LITERALS:
            assert _given_only_by_reference(value), f"{where}: {name} holds a value"
    assert seen > 30  # the parse found the services' environments


def test_a_template_never_gives_a_reference_a_secret_default() -> None:
    for path in COMPOSE_FILES:
        for reference in REFERENCE.finditer(path.read_text()):
            named = reference.group(1)
            entry = SETTINGS.get(named)
            assert entry is not None, f"{path.name}: {named}"
            if entry["class"] in SECRET and reference.group(2) in ("-", ":-"):
                assert not reference.group(3), f"{path.name}: {named} has a default"


def test_kubernetes_keeps_secrets_in_its_secret_and_settings_in_its_config_map() -> None:
    configured: list[str] = []
    for path in KUBERNETES_FILES:
        text = path.read_text()
        for document in yaml.safe_load_all(text):
            if document and document.get("kind") == "ConfigMap":
                configured.extend(document["data"])
        configured.extend(COMMENTED_KEY.findall(text))
        for name in FROM_LITERAL.findall(text):
            assert SETTINGS[name]["class"] in SECRET, f"{path.name}: {name}"
    assert configured
    for name in configured:
        assert name in SETTINGS, name
        assert SETTINGS[name]["class"] not in SECRET, f"{name} is in a ConfigMap"
        assert SETTINGS[name]["read_by"] == "package", name


SAMPLE = """
import os
from os import environ, getenv
from os import environ as held, getenv as asked
from .names import ENDPOINTS, IMPORTED
from . import names

OWN = "MENDARI_OWN"


def reads(name: str, mapping=os.environ) -> None:
    os.environ.get("MENDARI_LITERAL")
    os.environ[OWN]
    os.getenv(IMPORTED)
    names.ATTRIBUTE in os.environ
    mapping.get("MENDARI_OTHER")
    environ.get(name)
    os.environ.get("MENDARI_" + name)
    getenv("VENDOR_TOKEN", "")
    asked(key="VENDOR_KEY")
    held.get("VENDOR_HELD")


def helper(name: str, default: str = "", *, second: str = "VENDOR_DEFAULT") -> str:
    return getenv(name, default) + getenv(second, "")


def loops() -> None:
    for name, _ in (("VENDOR_PAIR", 1), (OWN, 2)):
        os.environ.get(name)
    [os.environ.get(each) for each in ENDPOINTS]
    asked_for = ["VENDOR_LISTED"] if OWN else []
    asked_for.append(names.ATTRIBUTE)

    def inner() -> None:
        [os.environ.get(item) for item in asked_for]

    base = "VENDOR_"

    def joined(end: str) -> None:
        os.environ.get(base + end)

    joined("JOINED")
"""
CALLER = """
from . import reader
from .reader import helper
from .reader import helper as other


def calls(value: str) -> None:
    helper("VENDOR_LITERAL")
    other(name="VENDOR_KEYWORD", second="VENDOR_SECOND")
    reader.helper("VENDOR_MODULE")
    forwarded("VENDOR_FORWARDED")


def forwarded(value: str) -> None:
    helper(value)
"""
LOST = """
import os

from .reader import helper


def opaque(names: dict[str, str]) -> None:
    helper(names["a"])
    map(helper, names)
    helper(*names)
"""


def sample(tmp_path: Path, **modules: str) -> environment_reads.Scan:
    package = tmp_path / "sample"
    package.mkdir()
    (package / "__init__.py").write_text("")
    (package / "names.py").write_text(
        'IMPORTED = "MENDARI_IMPORTED"\nATTRIBUTE = "MENDARI_ATTR"\n'
        'ENDPOINTS = (IMPORTED, "VENDOR_ENDPOINT")\n'
    )
    for name, source in modules.items():
        (package / f"{name}.py").write_text(source)
    return scan(package)


def test_the_scan_finds_each_way_a_module_reads_the_environment(tmp_path: Path) -> None:
    """The control: a package that reads in every form the scan knows."""
    found = sample(tmp_path, reader=SAMPLE, caller=CALLER)
    assert set(found.reads) == {
        "MENDARI_LITERAL",
        "MENDARI_OWN",
        "MENDARI_IMPORTED",
        "MENDARI_ATTR",
        "VENDOR_TOKEN",
        "VENDOR_KEY",
        "VENDOR_HELD",
    }
    # `mapping.get` is not `environ`'s, and is not a read the scan sees: the package's own
    # helpers that take a mapping name it `environ` (agent_kit.py `_authorized`).
    assert SETTING_NAME.fullmatch("MENDARI_OTHER") and "MENDARI_OTHER" in found.spelled
    # Each name a helper is given, from every module that calls it, by whatever name.
    assert found.untraced == {}
    assert found.given == {
        "sample.reader:reads": set(),  # nothing calls it
        "sample.reader:helper": {
            "VENDOR_LITERAL",
            "VENDOR_KEYWORD",
            "VENDOR_SECOND",
            "VENDOR_MODULE",
            "VENDOR_FORWARDED",
            "VENDOR_DEFAULT",
        },
        "sample.reader:loops": {
            "VENDOR_PAIR",
            "MENDARI_OWN",
            "MENDARI_IMPORTED",
            "VENDOR_ENDPOINT",
        },
        "sample.reader:loops.inner": {"VENDOR_LISTED", "MENDARI_ATTR"},
        "sample.reader:loops.joined": {"VENDOR_JOINED"},
    }
    assert set(found.dynamic) == set(found.given)


def test_the_scan_says_where_a_name_cannot_be_followed(tmp_path: Path) -> None:
    """A helper given a value no source spells, handed on uncalled, or called with a spread."""
    found = sample(tmp_path, reader=SAMPLE, lost=LOST)
    line = LOST.splitlines().index('    helper(names["a"])') + 1
    assert found.untraced == {"sample.reader:helper": {f"sample.lost:{line + n}" for n in range(3)}}


def test_secrets_read_are_what_the_canary_plants() -> None:
    """The key canary plants every secret the package reads: the classes say which."""
    planted = secrets_read()
    assert {"MENDARI_PHI_KEY", "MENDARI_INPUT_HASH_KEY", "CRON_SECRET"} <= planted
    assert not planted & {name for name, e in SETTINGS.items() if e["class"] == "public_key"}
