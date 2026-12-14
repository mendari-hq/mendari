# SPDX-License-Identifier: Apache-2.0
"""The bridge's fixture obligations. No candidate, selector or observed outcome chooses these."""

from __future__ import annotations

import hashlib
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from tests.support.previous_suite import digest

AUDIT = "tests/test_audit.py::test_confirming_is_not_an_override[sqlite]"
REGISTRY = "tests/test_registry.py::test_a_signed_agent_is_published_once_and_read_back[sqlite]"
MEMORY = "tests/test_workflow_run_decisions.py::test_a_decision_after_an_automated_one_can_automate"
MIGRATE = "tests/test_migrate.py::test_"
CREATE = MIGRATE + "an_empty_database_is_made_at_the_current_mark_by_whoever_opens_it"
EMPTY = CREATE + "[sqlite-engine]"
PURE = MIGRATE + "the_marks_for_this_release"
SAMPLE = (AUDIT, EMPTY, PURE, REGISTRY, MEMORY)
FILES = {AUDIT: "engine", REGISTRY: "registry"}
Document = dict[str, Any]
Profile = dict[str, list[str]]


def inputs(root: Path) -> str:
    """Bind development observations to actual local inputs without asserting tag provenance."""
    paths = [root / "pyproject.toml", root / "uv.lock", root / "src/mendari/core/layouts.json"]
    for area in ("src", "scripts", "tests"):
        paths.extend((root / area).rglob("*.py"))
    return digest(
        {p.relative_to(root).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest() for p in paths}
    )


@dataclass(frozen=True)
class Named:
    node: str
    kind: str
    reason: str


def _registry_upgrades(backend: str) -> Iterator[Named]:
    """One parametrized test can use a current registry or downgrade the fixture."""
    prefix = "tests/test_registry_migration.py::test_"
    families = {
        "invalid_signing_settings_are_refused_before_an_origin_is_committed": (
            "name",
            "seed",
            "missing",
            "acceptance",
        ),
        "registry_preflight_checks_the_engine_even_without_its_environment": (
            "origin",
            "first",
            "rotated",
            "next",
        ),
        "the_migration_refuses_incomplete_engine_identity_evidence": (
            "origin",
            "root",
            "introduction",
        ),
        "opening_restates_listed_versions_once_after_the_real_head": tuple(
            f"{withdrawal}-{mark}"
            for withdrawal in ("none", "yank", "delete", "both")
            for mark in (1, 2, 3)
        ),
        "opening_leaves_pending_and_refused_records_private_until_approval": ("True", "False"),
        "an_invalid_live_version_prevents_migration_and_is_named_safely": (
            r"\u0661.0.0",
            r"1.0.0\n\x1b[31m\u202e",
            r"\u0661" * 60 + ".1.1",
        ),
        "only_a_genuine_old_deletion_leaves_an_invalid_version_behind_the_bridge": (
            "none",
            "version",
            "tombstone",
            "wrong-kind",
        ),
        # The approve variants damage data in a current store. Only migrate uses as_released.
        "an_altered_source_never_becomes_a_public_statement": tuple(
            f"{fault}-migrate"
            for fault in (
                "version-row",
                "withdrawal-row",
                "missing-yank",
                "missing-event",
                "disconnected",
                "wrong-kind",
                "wrong-subject",
                "wrong-agent",
                "wrong-version",
                "wrong-digest",
                "wrong-archive",
                "wrong-key",
                "wrong-row-hash",
                "wrong-org",
                "wrong-listed",
                "broken-hash",
                "wrong-yank-kind",
                "wrong-yank-agent",
                "removed-claim",
            )
        ),
        "migration_fails_closed_on_unusable_legacy_evidence": (
            "head-time",
            "bad-json",
            "list",
            "claim",
            "orphan",
        ),
        "a_rehashed_row_still_needs_the_right_digest_and_a_recall_of_this_version": (
            "versions",
            "yanks",
        ),
    }
    reason = "Reconstructs a pre-log registry and tests the opening migration."
    for test, params in families.items():
        for param in params:
            yield Named(prefix + f"{test}[{backend}-{param}]", "historical", reason)
    for test in (
        "the_first_registry_signer_must_match_an_existing_shipped_root",
        "failure_after_the_opening_insert_rolls_back_the_fence_and_every_statement",
        "migrating_a_registry_beside_an_engine_preserves_the_signed_engine_log",
        "approving_a_claim_with_an_old_deleted_invalid_version_never_reissues_it",
    ):
        yield Named(prefix + f"{test}[{backend}]", "historical", reason)
    for test in (
        "a_fresh_registry_also_checks_the_engine_before_making_tables",
        "new_registry_has_a_separate_empty_bridge_and_fixed_origin",
    ):
        yield Named(prefix + f"{test}[{backend}]", "absent", "Exercises registry creation.")


def _damaged_layouts(backend: str) -> Iterator[Named]:
    prefix = "tests/test_layout_bridge.py::test_"
    # The .* characters are literal parts of these pytest IDs, never regular expressions.
    for param in (
        "engine-DROP INDEX audit_events_prev_hash-missing.*audit_events_prev_hash",
        "engine-DROP TABLE log_heads-missing.*log_heads",
        "engine-DROP TABLE audit_events-missing.*audit_events",
        "registry-DROP TABLE hub_log_leaves-missing.*hub_log_leaves",
        "registry-DROP INDEX hub_events_statement-missing.*hub_events_statement",
        "engine-DROP INDEX rate_limits_expiry-missing.*rate_limits_expiry",
        "registry-DROP TABLE rate_limits-missing.*rate_limits",
        "engine-ALTER TABLE decisions DROP COLUMN held_from-changed.*decisions",
        "registry-ALTER TABLE hub_events ADD COLUMN extra TEXT-changed.*hub_events",
        "engine-CREATE TABLE e6_canary (v INTEGER)-unexpected",
        "registry-CREATE TABLE hub_e6_canary (v INTEGER)-unexpected",
        "engine-CREATE VIEW e6_canary AS SELECT 1 AS n-unexpected",
        "registry-CREATE INDEX e6_canary ON hub_events (seq)-unexpected",
    ):
        yield Named(
            prefix
            + f"equal_marks_never_authorize_repairs_or_undeclared_extensions[{backend}-{param}]",
            "broken",
            "Deliberately changes DDL without changing the writer mark.",
        )
    for param in (
        "engine-CREATE VIEW settings AS SELECT 1 AS n",
        "registry-CREATE VIEW hub_events AS SELECT 1 AS seq",
        "engine-CREATE TABLE audit_events_prev_hash (n INTEGER)",
        "registry-CREATE TABLE hub_events_prev_hash (n INTEGER)",
    ):
        yield Named(
            prefix + f"an_object_of_the_wrong_kind_cannot_look_like_a_new_store[{backend}-{param}]",
            "broken",
            "A conflicting object must prevent first open.",
        )
    for param in ("True-engine", "True-registry", "False-engine", "False-registry"):
        yield Named(
            prefix + f"first_open_requires_an_empty_catalog_or_a_verified_peer[{backend}-{param}]",
            "broken",
            "Attempts first open in an unrelated nonempty catalog.",
        )


def _declarations() -> Iterator[Named]:
    # These are finite sets of *literal* pytest IDs, independent of the tests' parametrizers,
    # manifests, discovered fixtures, installed marks, number of tests and previous outcomes.
    bridge = "tests/test_layout_bridge.py::test_"
    pins = "tests/test_writer_pin.py::test_"
    versions = "each_historical_layout_matches_its_own_catalog_before_a_named_upgrade"
    mounted = "mounted_stores_have_distinct_layouts_and_share_the_rate_table"
    kinds = ("engine", "registry")
    for backend in ("sqlite", "postgres"):
        yield from _registry_upgrades(backend)
        yield from _damaged_layouts(backend)
        for kind in kinds:
            label = f"[{backend}-{kind}]"
            yield Named(CREATE + label, "absent", "First open must create this store.")
            for test in (
                "a_store_taken_back_to_its_released_shape_is_the_one_0_2_0_made",
                "a_plain_open_leaves_an_older_store_as_it_was_and_refuses_every_write",
                "a_migration_waits_a_bounded_time_for_a_reader_of_the_chain",
                "a_migrated_store_has_the_schema_a_new_one_has",
                "two_starts_told_to_migrate_at_once_migrate_once",
                "an_older_release_refuses_a_migrated_store_at_open",
            ):
                yield Named(MIGRATE + test + label, "historical", "Requires a released /1 store.")
            for test in (
                "removing_both_anchor_and_metadata_cannot_turn_partial_ddl_into_a_new_store",
                "new_peer_requires_the_existing_stores_entire_catalog",
                "adding_the_other_store_never_rebuilds_damaged_shared_objects",
                "explicit_zero_needs_the_same_catalog_as_an_absent_marker",
            ):
                yield Named(bridge + test + label, "broken", "Deletes a required catalog object.")
            for fault in ("missing", "wrong", "nonunique", "wrong_index"):
                yield Named(
                    bridge + "a_name_alone_does_not_identify_a_writer_fence_or_index"
                    f"[{backend}-{fault}-{kind}]",
                    "broken",
                    "Requires the specified missing or substituted trigger or index.",
                )
            for marker in ("", "00", "+0", "1", "2", "e6_canary", r"0\n", r"\u0660"):
                yield Named(
                    bridge + "an_unrecognized_layout_is_refused_even_with_a_complete_catalog"
                    f"[{backend}-{marker}-{kind}]",
                    "broken",
                    "Sets an unsupported layout marker on an otherwise complete store.",
                )
        for version in (
            "engine-1",
            "engine-2",
            "engine-3",
            "engine-4",
            "engine-5",
            "registry-1",
            "registry-2",
            "registry-3",
            "registry-4",
        ):
            current = version in ("engine-5", "registry-4")
            yield Named(
                bridge + versions + f"[{backend}-{version}]",
                "exact-schema" if current else "historical",
                "Compares this writer's original catalog and absence of a layout row.",
            )
        for registry in (1, 2, 3, 4):
            for engine in (1, 2, 3, 4, 5):
                yield Named(
                    bridge + mounted + f"[{backend}-{registry}-{engine}]",
                    "exact-schema" if (registry, engine) == (4, 5) else "historical",
                    "Checks this exact pair of original revision-zero catalogs.",
                )
        suffix = f"[{backend}]"
        for test in (
            "check_diagnoses_both_stores_before_upgrading_either",
            "mounted_migration_cannot_change_one_store_before_examining_the_other",
            "an_old_mark_cannot_disguise_part_of_the_new_catalog",
            "a_changed_default_and_a_disabled_fence_are_not_the_published_layout",
            "bad_metadata_cannot_be_read_as_a_store_or_as_an_empty_database",
            "an_existing_shared_table_is_required_even_for_the_first_peer_open",
            "a_complete_shared_table_alone_is_not_an_empty_database",
            "an_older_label_does_not_make_an_older_catalog",
        ):
            yield Named(bridge + test + suffix, "broken", "Deliberate catalog and mark mismatch.")
        for test in (
            "a_store_at_mark_2_migrates_to_this_mark_and_matches_a_new_store",
            "migrate_check_says_2_would_be_migrated_to_this_mark",
            "a_decision_on_an_older_store_is_refused_before_any_provider",
            "commands_read_an_older_store_and_refuse_to_write_to_it",
            "the_mcp_server_on_an_older_store_answers_a_decision_with_the_step",
            "the_registry_on_an_older_store_answers_a_write_with_503_and_reads",
            "mendari_migrate_migrates_every_store_and_says_what_it_did",
            "mendari_migrate_check_says_what_it_would_do_and_writes_nothing",
            "mendari_migrate_says_when_the_registry_is_not_there",
            "the_site_s_migrate_migrates_database_url",
            "a_server_on_an_older_store_is_not_ready_and_answers_503_with_the_step",
            "a_fhir_route_on_a_store_that_writes_nothing_says_no_store",
            "a_server_told_to_migrate_migrates_at_start",
        ):
            yield Named(MIGRATE + test + suffix, "historical", "Starts from a pre-upgrade mark.")
        yield Named(
            MIGRATE + "mendari_migrate_refuses_a_database_that_holds_no_store" + suffix,
            "absent",
            "Requires a missing file or empty database.",
        )
        yield Named(
            MIGRATE + "the_hosted_entry_point_migrates_only_where_told_to" + suffix,
            "subprocess",
            "Three fresh interpreters open the historical store under different settings.",
        )
        yield Named(
            MIGRATE + "a_migration_only_adds_columns" + suffix,
            "no-database",
            "Runs the migration against a statement recorder.",
        )
    for kind in kinds:
        yield Named(
            pins + f"the_schema_a_new_store_has_is_the_pin_s[{kind}]",
            "exact-schema",
            "Compares every new-store object to the writer pin.",
        )
        for test in (
            "each_mark_this_release_writes_has_a_pin",
            "the_kinds_a_store_chains_are_the_pin_s",
            "the_documents_a_store_pins_are_the_listed_ones",
            "each_vocabulary_a_reader_branches_on_is_pinned_as_the_code_declares_it",
            "every_compatible_entry_says_why",
        ):
            yield Named(pins + test + f"[{kind}]", "no-database", "Checks pin data in memory.")
    yield Named(
        MIGRATE + "a_store_taken_back_to_mark_2_has_the_catalog_the_mark_2_pin_holds",
        "historical",
        "Checks the downgraded engine against its mark-2 pin.",
    )
    for mark in ("engine-4", "engine-3", "registry-3", "registry-2"):
        yield Named(
            MIGRATE + f"a_store_taken_back_to_a_mark_before_has_the_catalog_its_pin_holds[{mark}]",
            "historical",
            "Checks the downgraded store against its earlier pin.",
        )
    for seed in (0, 2):
        yield Named(
            "tests/test_e6_replay_trial.py::"
            f"test_cold_reader_separates_synthetic_agreement_from_writer_coverage[{seed}]",
            "subprocess",
            "Invokes the detached replay reader in a fresh interpreter.",
        )
    yield Named(PURE, "no-database", "Compares the two declared writer constants.")
    for mode in ("DELETE", "WAL"):
        yield Named(
            bridge + f"refused_sqlite_opens_do_not_change_journal_mode_or_leave_sidecars[{mode}]",
            "broken",
            "Drops the required decisions index before a refused open.",
        )
    for test in (
        "a_read_beside_a_server_process_that_writes_never_sees_a_break[True]",
        "a_read_beside_a_server_process_that_writes_never_sees_a_break[False]",
        "a_read_as_a_file_keeps_another_process_out_until_it_ends",
        "a_writer_let_in_as_the_read_closes_does_not_undo_the_read",
    ):
        yield Named(
            "tests/test_sqlite_connections.py::test_" + test,
            "subprocess",
            "Another Python process writes to the same SQLite file.",
        )


REVIEW = tuple(_declarations())


def reviewed(selected: Iterable[str], declarations: Iterable[Named]) -> dict[str, Named]:
    remaining = set(selected)
    found = {}
    for row in declarations:
        if (
            row.node not in remaining
            or row.kind
            not in {"absent", "broken", "historical", "exact-schema", "no-database", "subprocess"}
            or not row.reason.strip()
        ):
            raise ValueError(f"duplicate, stale or invalid bridge fixture declaration: {row.node}")
        remaining.remove(row.node)
        found[row.node] = row
    return found


def classify(node: str, profile: Profile, named: Named | None) -> str:
    if named:
        return named.kind
    # These two actual fixture definitions construct stores. The obligation to observe an
    # open is not evidence it happened. A bare db_target only yields a path or URL.
    if node == MEMORY or any(
        profile.get(name) == ["tests.conftest", name, "function"] for name in ("store", "registry")
    ):
        return "ordinary"
    return "unclassified"


def references(function: Any) -> list[str]:
    """Names in collected Python code are review leads only and never affect classification."""
    code = getattr(function, "__code__", None)
    names = {"AuditStore", "RegistryStore", "sqlite3", "Popen", "subprocess"}
    return sorted(names.intersection(code.co_names)) if code else []


def profile_of(item: Any) -> tuple[Profile, str | None, dict[str, list[str]]]:
    """Use the pinned pytest's resolved fixture closure, including autouse and overrides."""
    profile = {}
    leads = {}
    if names := references(item.obj):
        leads["test"] = names
    for name in item.fixturenames:
        definitions = item._fixtureinfo.name2fixturedefs.get(name)
        if definitions:
            definition = definitions[-1]
            function = definition.func
            if names := references(function):
                leads["fixture:" + name] = names
            profile[name] = [function.__module__, function.__name__, definition.scope]
    backend = None
    if profile.get("db_target") == ["tests.conftest", "db_target", "function"]:
        backend = item.callspec.params["db_target"]
        if backend not in ("sqlite", "postgres"):
            raise ValueError("unknown db_target parameter")
    return profile, backend, leads


def build(items: Iterable[Any], *, sample: bool) -> Document:
    profiles: dict[str, Profile] = {}
    facts = {}
    for item in items:
        profile, backend, leads = profile_of(item)
        key = digest(profile)
        profiles[key] = profile
        facts[item.nodeid] = {"profile": key, "backend": backend, "references": leads}
    return inventory(facts, profiles, sample=sample)


def inventory(
    facts: Mapping[str, Document], profiles: Mapping[str, Profile], *, sample: bool
) -> Document:
    """Reconstruct the declarations even when checking a previously written report."""
    named = reviewed(facts, (row for row in REVIEW if not sample or row.node in SAMPLE))
    if (
        not set(SAMPLE) <= facts.keys()
        or (sample and set(SAMPLE) != facts.keys())
        or {fact["profile"] for fact in facts.values()} != profiles.keys()
        or any(key != digest(profile) for key, profile in profiles.items())
    ):
        raise ValueError("missing, extra or changed bridge fixture profile")
    nodes = {}
    for node, fact in facts.items():
        profile = profiles[fact["profile"]]
        backend = fact["backend"]
        declared = named.get(node)
        kind = classify(node, profile, declared)
        has_target = profile.get("db_target") == ["tests.conftest", "db_target", "function"]
        if (
            (backend not in ("sqlite", "postgres") if has_target else backend is not None)
            or (node in (*FILES, EMPTY) and backend != "sqlite")
            or (node in FILES and kind != "ordinary")
            or (
                kind == "no-database"
                and (has_target or classify(node, profile, None) == "ordinary")
            )
        ):
            raise ValueError(f"unexpected bridge fixture obligation: {node}")
        nodes[node] = {
            "profile": fact["profile"],
            "references": fact["references"],
            "backend": backend,
            "kind": kind,
            "reason": declared.reason if declared else None,
        }
    return {"profiles": profiles, "nodes": nodes}
