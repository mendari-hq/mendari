# SPDX-License-Identifier: Apache-2.0
"""The log's two verifiers share nothing but the specification and its vectors (ADR-0039,
docs/spec/log.md section 13): the one in TypeScript (`verifiers/log/`) reads no file outside its
folder but `tests/vectors/log/` and never names the Python one, and no Python file imports from
`verifiers/`. What the TypeScript one could share through a package is held too: it runs on one
library, for ML-DSA-65, which one module imports, at the exact versions its lockfile pins, and its
tools are those the Hub pins."""

from __future__ import annotations

import ast
import json
import posixpath
import re
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
VERIFIER = "verifiers/log"
VECTORS = "tests/vectors/log"
PYTHON_VERIFIER = "log" + "_format"
# A path that climbs, in a string, a template, an import or an attribute.
CLIMBS = re.compile(r"(?:\.{1,2}/)*\.\./?(?:[\w@.-]+/?)*")
IMPORTS = re.compile(r"""(?:\bfrom|\bimport)\s*\(?\s*["']([^"'\s]+)["']""")
# The two modules of `src/` that run in Node alone. Every other one runs in a browser as it is, so
# it can open no file.
NODE_ONLY = {"src/cli.ts", "src/node-files.ts"}
# The one import from a package, and the module that makes it.
LIBRARY = "@noble/post-quantum"
LIBRARY_IMPORT = {"src/mldsa65.ts": {f"{LIBRARY}/ml-dsa.js"}}


def _files(*folders: str) -> list[str]:
    """The files git tracks or would, which are there (a sparse checkout leaves some out)."""
    listed = subprocess.run(
        ["git", "ls-files", "-z", "--cached", "--others", "--exclude-standard", "--", *folders],
        cwd=ROOT, capture_output=True, check=True,
    ).stdout.decode()  # fmt: skip
    return sorted({name for name in listed.split("\0") if name and (ROOT / name).is_file()})


def _sources() -> dict[str, str]:
    """The verifier's files that run or configure a run, by their path in its folder."""
    return {
        name.removeprefix(f"{VERIFIER}/"): (ROOT / name).read_text(encoding="utf-8")
        for name in _files(VERIFIER)
        if not name.endswith((".md", "package-lock.json"))
    }


def _outside(path: str, text: str) -> list[str]:
    """Each climbing path in `text` that leaves the verifier's folder, as it resolves from the
    repository's root: an import from its file's folder, any other path from the folder npm runs
    the scripts in."""
    imported = set(IMPORTS.findall(text))
    found = []
    for climbing in CLIMBS.findall(text):
        base = posixpath.dirname(path) if climbing in imported else ""
        resolved = posixpath.normpath(posixpath.join(VERIFIER, base, climbing))
        if not resolved.startswith(f"{VERIFIER}/"):
            found.append(resolved)
    return found


def test_the_verifier_is_found() -> None:
    assert {"package.json", "src/index.ts", "test/vectors.test.ts"} <= set(_sources())


def test_no_file_of_the_verifier_names_the_python_one() -> None:
    named = [
        name
        for name in _files(VERIFIER)
        if PYTHON_VERIFIER in (ROOT / name).read_text(encoding="utf-8") or name.endswith(".py")
    ]
    assert named == []


def test_the_verifier_reads_nothing_outside_its_folder_but_the_vectors() -> None:
    outside = {path: found for path, text in _sources().items() if (found := _outside(path, text))}
    assert outside == {"test/vector-files.ts": [VECTORS]}
    absolute = re.compile(r"""["'`](?:file:|/(?:Users|home|etc|usr|var|tmp|opt)\b|~/)""")
    assert [path for path, text in _sources().items() if absolute.search(text)] == []


def test_only_the_command_line_opens_files_and_one_module_imports_the_library() -> None:
    imported = {}
    for path, text in _sources().items():
        if not path.startswith("src/"):
            continue
        packages = {name for name in IMPORTS.findall(text) if not name.startswith("./")}
        if library := {name for name in packages if not name.startswith("node:")}:
            imported[path] = library
        assert packages == library or path in NODE_ONLY, path
        assert not re.search(r"\b(?:require|fetch|process\.binding)\s*\(", text), path
    assert imported == LIBRARY_IMPORT


def test_the_checks_above_find_what_they_are_for() -> None:
    climbing = "../../src/mendari/core/canonical.py"
    assert _outside("test/a.ts", f'readFileSync("{climbing}")') == ["src/mendari/core/canonical.py"]
    assert _outside("test/a.ts", f'import x from "../{climbing}"') == [
        "src/mendari/core/canonical.py"
    ]
    assert _outside("src/a.ts", 'join(PACKAGE, "..")') == ["verifiers"]
    assert _outside("test/a.ts", 'import { x } from "../src/index.js";') == []
    assert _outside("src/a.ts", "const all = [...first, ...rest];") == []
    assert IMPORTS.findall("import a from 'b';\nawait import(\"c\")") == ["b", "c"]


def test_the_verifier_runs_on_one_library_and_every_version_is_exact() -> None:
    package = json.loads((ROOT / VERIFIER / "package.json").read_text())
    lock = json.loads((ROOT / VERIFIER / "package-lock.json").read_text())["packages"]
    hub = json.loads((ROOT / "hub" / "package-lock.json").read_text())["packages"]
    kinds = {name for name in package if name.lower().endswith("dependencies")}
    assert kinds == {"dependencies", "devDependencies"}
    exact = re.compile(r"\d+\.\d+\.\d+")
    assert set(package["dependencies"]) == {LIBRARY}
    # What would ship: the library and what it needs, its author's, each named at one version.
    shipped = {path.removeprefix("node_modules/"): held for path, held in lock.items()
               if path and not held.get("dev")}  # fmt: skip
    assert set(shipped) == {LIBRARY, "@noble/ciphers", "@noble/curves", "@noble/hashes"}
    for needs in (package, *shipped.values()):
        for name, version in needs.get("dependencies", {}).items():
            assert exact.fullmatch(version), f"{name}: {version} is no exact version"
            assert shipped[name]["version"] == version
    tools = package["devDependencies"]
    assert set(tools) == {"typescript", "@types/node", "@playwright/test"}
    for name, version in tools.items():
        assert exact.fullmatch(version), f"{name}: {version} is no exact version"
        assert lock[f"node_modules/{name}"]["version"] == version
        assert hub[f"node_modules/{name}"]["version"] == version, f"{name}: the Hub pins another"
    assert all("integrity" in held for path, held in lock.items() if path)


def test_no_python_file_imports_from_the_verifiers() -> None:
    importing = []
    for name in _files("*.py"):
        text = (ROOT / name).read_text(encoding="utf-8")
        if "verifiers" not in text:
            continue
        for node in ast.walk(ast.parse(text)):
            if isinstance(node, ast.Import):
                modules = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom):
                modules = [node.module or "", *(alias.name for alias in node.names)]
            else:
                continue
            if any(module.split(".")[0] == "verifiers" for module in modules):
                importing.append(name)
    assert importing == []
    # Nor does the package read a file of it: an installed Mendari has no such folder.
    assert [
        name for name in _files("src") if b"verifiers/log" in (ROOT / name).read_bytes()
    ] == []  # fmt: skip
