# SPDX-License-Identifier: Apache-2.0
"""The marks on a site's cases: what says that a record came from a site's own decisions or
records.

Two commands write a site's cases, which may be patient text, into files, and each marks every
record it writes with what it is:

- `mendari feedback export`, and the route that answers the same (`evals/feedback.py`), writes
  rated and reviewed decisions as dataset records. Each carries
  `attributes.exported_by: "mendari feedback export"`.
- `mendari bulk dataset` (`standards/bulk.py`) writes a site's records, read from a Bulk FHIR
  export, as dataset records. Each carries `attributes.built_by: "mendari bulk dataset"`.

Whatever would carry an agent somewhere else looks for those marks in every file it would carry:
an archive's builder and a registry's publish (`hub/archive.py` `refuse_site_cases`). A file is
searched as bytes, never parsed, so a mark is found whatever the file is called and however it
is laid out: a dataset the agent tests with, the file a command wrote, a copy the manifest does
not name, the same cases as one JSON document, a record cut short. A file that only quotes a mark
is counted too.

The marks are the only sign. A case that looks like one of these (by its id, by where it came
from, by an attribute of that name that says something else) is not counted. Neither is what no
mark is on, or what no longer reads as JSON in UTF-8: the files `mendari bulk
export` downloads (FHIR resources as the server sent them), cases a site labelled in a file of
its own, a case retyped into an agent's data or copied without its `attributes`, a copy
compressed or in another encoding.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterable, Mapping
from typing import Any, Final

EXPORTED_BY = "exported_by"
EXPORT = "mendari feedback export"
BUILT_BY = "built_by"
BULK_DATASET = "mendari bulk dataset"
# Each mark: the attribute that carries it, and the command it names.
MARKS: Final[Mapping[str, str]] = {EXPORTED_BY: EXPORT, BUILT_BY: BULK_DATASET}
# The commands, as a refusal names them.
WRITERS: Final = " or ".join(f"`{command}`" for command in MARKS.values())
# Each mark as JSON spells it, in bytes, with or without the space a writer puts after the colon.
_SPELT = {
    key: re.compile(rb'"%s"\s*:\s*"%s"' % (re.escape(key.encode()), re.escape(value.encode())))
    for key, value in MARKS.items()
}


def times_marked(data: bytes) -> int:
    """How many times a file's bytes hold a mark: once for each case a command wrote."""
    return sum(1 for spelt in _SPELT.values() for _ in spelt.finditer(data))


def carried(records: Iterable[Mapping[str, Any]]) -> dict[str, str]:
    """The marks any of `records` (dataset records) carries, each read as a file of it is, in
    the order of `MARKS` whichever record comes first."""
    found: set[str] = set()
    for record in records:
        written = json.dumps(record).encode()
        found.update(key for key, spelt in _SPELT.items() if spelt.search(written))
    return {key: value for key, value in MARKS.items() if key in found}


def marked_files(files: Mapping[str, bytes]) -> dict[str, int]:
    """The files (path -> content) that hold a site's cases, each with how many times it is
    marked (`times_marked`)."""
    counted = {path: times_marked(data) for path, data in files.items()}
    return {path: count for path, count in counted.items() if count}
