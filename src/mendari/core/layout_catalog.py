# SPDX-License-Identifier: Apache-2.0
"""The physical catalog used by the layout reader, independent of the schema a writer makes.

Take only definitions, never application rows. Include the table in the identity of its
indexes, constraints and triggers. The two stores can share a schema. No catalog name is
interpolated into a query or copied into a diagnostic.
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Mapping, Sequence
from typing import Any

from mendari.errors import MendariError

# The two complete stores together are below this on either backend. Refuse overflow
# instead of accepting a prefix or pulling an unbounded catalog into the client.
LIMIT = 512

# SQLite stores the complete table DDL, including CHECK, DEFAULT, generated columns,
# collations and the constraints that create its internal autoindexes.
SQLITE_CATALOG = f"""
SELECT type AS kind, substr(tbl_name, 1, 128) AS owner, substr(name, 1, 128) AS name,
       CASE WHEN length(CAST(sql AS BLOB)) <= 16384 THEN sql END AS definition
FROM main.sqlite_master WHERE name NOT GLOB 'sqlite_*' LIMIT {LIMIT + 1}
"""

# Restrict all objects to the actual deployment schema. Local OIDs, physical column numbers
# (which retain gaps after DROP COLUMN), sequence values, owner names and the schema's
# spelling do not identify a layout. Resolve definitions on the server and send only
# their fingerprints. The index definition contains its schema even on the search path.
# PostgreSQL 18 also records each NOT NULL column as a constraint of its own (contype 'n').
# Drop only a validated one: the table's fingerprint already holds it (attnotnull), so the
# census and its comparison are the same on every major version. Keep a NOT VALID one, which
# attnotnull cannot tell from a validated one, as an object no manifest names.
POSTGRES_CATALOG = f"""
WITH here AS MATERIALIZED (
    SELECT c.* FROM pg_catalog.pg_class c
    WHERE c.relnamespace = quote_ident(current_schema())::regnamespace LIMIT {LIMIT + 1}
), objects(kind, owner, name, definition) AS (
    SELECT 'table', c.relname, c.relname,
           json_build_array(c.relpersistence, c.relrowsecurity, c.relforcerowsecurity,
               c.relispartition, c.relhassubclass,
               (SELECT json_agg(json_build_array(a.attname, format_type(a.atttypid, a.atttypmod),
                           a.attnotnull, a.attidentity, a.attgenerated, a.attcollation,
                           pg_get_expr(d.adbin, d.adrelid)) ORDER BY a.attnum)
                FROM pg_catalog.pg_attribute a
                LEFT JOIN pg_catalog.pg_attrdef d ON d.adrelid = a.attrelid AND d.adnum = a.attnum
                WHERE a.attrelid = c.oid AND a.attnum > 0 AND NOT a.attisdropped))::text
    FROM here c WHERE c.relkind = 'r'
    UNION ALL
    SELECT 'index', t.relname, c.relname,
           CASE WHEN i.indisvalid AND i.indisready AND i.indislive AND i.indimmediate THEN
               replace(pg_get_indexdef(c.oid), ' ON ' || quote_ident(current_schema()) || '.',
                       ' ON ') END
    FROM here c JOIN pg_catalog.pg_index i ON i.indexrelid = c.oid
    JOIN pg_catalog.pg_class t ON t.oid = i.indrelid
    UNION ALL
    SELECT 'constraint', t.relname, k.conname,
           json_build_array(k.contype, k.convalidated, pg_get_constraintdef(k.oid))::text
    FROM here t JOIN pg_catalog.pg_constraint k ON k.conrelid = t.oid
    WHERE k.contype <> 'n' OR NOT k.convalidated
    UNION ALL
    SELECT 'sequence', c.relname, c.relname,
           json_build_array(s.seqtypid, s.seqstart, s.seqincrement, s.seqmax, s.seqmin,
                            s.seqcache, s.seqcycle, c.relpersistence, t.relname, a.attname,
                            d.deptype)::text
    FROM here c JOIN pg_catalog.pg_sequence s ON s.seqrelid = c.oid
    LEFT JOIN pg_catalog.pg_depend d ON d.classid = 'pg_class'::regclass AND d.objid = c.oid
        AND d.refclassid = 'pg_class'::regclass AND d.deptype IN ('a', 'i')
    LEFT JOIN pg_catalog.pg_class t ON t.oid = d.refobjid
    LEFT JOIN pg_catalog.pg_attribute a ON a.attrelid = t.oid AND a.attnum = d.refobjsubid
    UNION ALL
    SELECT 'trigger', c.relname, t.tgname,
           json_build_array(t.tgenabled, p.pronamespace = c.relnamespace,
                 replace(pg_get_triggerdef(t.oid),
                         ' ON ' || quote_ident(current_schema()) || '.', ' ON '))::text
    FROM here c JOIN pg_catalog.pg_trigger t ON t.tgrelid = c.oid
    JOIN pg_catalog.pg_proc p ON p.oid = t.tgfoid WHERE NOT t.tgisinternal
    UNION ALL
    SELECT 'function', p.proname, p.proname,
           json_build_array(p.prokind, l.lanname, p.prorettype, p.proretset, p.proargtypes,
                            p.proisstrict, p.provolatile, p.prosecdef, p.proleakproof,
                            p.proparallel, p.proconfig, p.prosrc)::text
    FROM pg_catalog.pg_proc p JOIN pg_catalog.pg_language l ON l.oid = p.prolang
    WHERE p.pronamespace = quote_ident(current_schema())::regnamespace
    UNION ALL
    SELECT 'relation', relname, relname, NULL FROM here WHERE relkind NOT IN ('r', 'S', 'i')
    UNION ALL
    SELECT 'rule', c.relname, r.rulename, NULL
    FROM here c JOIN pg_catalog.pg_rewrite r ON r.ev_class = c.oid
    UNION ALL
    SELECT 'policy', c.relname, p.polname, NULL
    FROM here c JOIN pg_catalog.pg_policy p ON p.polrelid = c.oid
)
SELECT kind, owner, name, encode(sha256(convert_to(definition, 'UTF8')), 'hex') AS digest
FROM objects LIMIT {LIMIT + 1}
"""

# ADD COLUMN puts its own spaces around commas and parentheses. Ignore only this
# presentation difference and inter-token whitespace. Preserve quoted literals exactly.
_TABLE_TOKEN = re.compile(r"'(?:''|[^'])*'|[^ \t\n\f\r,()']+|[(),']")


def census(backend: str, rows: Sequence[Mapping[str, Any]]) -> dict[str, str]:
    """Canonical object names and definition hashes. An unknown or unusable object
    remains visible and cannot satisfy a manifest entry."""
    if len(rows) > LIMIT:
        raise MendariError("Database layout has too many objects to verify.")
    objects: dict[str, str] = {}
    for row in rows:
        kind, owner, name = row["kind"], row["owner"], row["name"]
        key = f"{kind} {owner}"
        if kind in ("index", "trigger", "constraint", "policy", "rule"):
            key += f".{name}"
        if key in objects:
            raise MendariError("Database layout contains unexpected duplicate objects.")
        if backend == "sqlite":
            sql = (row["definition"] or "").strip(" \t\n\f\r")
            if kind == "table":
                sql = " ".join(_TABLE_TOKEN.findall(sql))
            objects[key] = hashlib.sha256(sql.encode()).hexdigest()
        else:
            objects[key] = row["digest"] or ""
    return objects
