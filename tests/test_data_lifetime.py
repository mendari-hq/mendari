# SPDX-License-Identifier: Apache-2.0
"""Every actual /6 and /4 field needs a disposition, even when evidence is missing."""

from __future__ import annotations

from collections import Counter
from typing import Any

import pytest

from mendari import AuditStore
from mendari.hub.registry import RegistryStore
from tests.support import data_lifetime as lifetime
from tests.support import queue_layout
from tests.support.released import execute


@pytest.mark.parametrize(
    "order, tables, fields",
    [
        (("engine",), 52, 411),
        (("registry",), 28, 184),
        (("engine", "registry"), 79, 592),
        (("registry", "engine"), 79, 592),
    ],
)
def test_each_catalog_matches_the_inventory_in_both_directions(
    db_target: str, order: tuple[str, ...], tables: int, fields: int
) -> None:
    for name in order:
        with AuditStore(db_target) if name == "engine" else RegistryStore(db_target):
            pass
    actual = lifetime.catalog(db_target)
    assert len(actual) == fields
    assert len({table for table, column in actual}) == tables
    rules = lifetime.checked(lifetime.read())
    lifetime.compare(rules, order, actual)
    if "engine" in order:
        # The queue indexes have no fields of their own, but the content rules are reviewed
        # for the mark's catalog: a missing index, one with the wrong predicate or a layout
        # row (the mark's migration deletes it) is refused.
        execute(db_target, f"DROP INDEX {queue_layout.AGENT}")
        with pytest.raises(ValueError, match="unreviewed layout"):
            lifetime.catalog(db_target)
        wrong = queue_layout.indexes(db_target)[1].replace("'pending'", "'resolved'")
        execute(db_target, wrong)
        with pytest.raises(ValueError, match="unreviewed layout"):
            lifetime.catalog(db_target)
        execute(db_target, f"DROP INDEX {queue_layout.AGENT}", queue_layout.indexes(db_target)[1])
        assert lifetime.catalog(db_target) == actual
        execute(db_target, queue_layout.MARKER)
        with pytest.raises(ValueError, match="unreviewed layout"):
            lifetime.catalog(db_target)
    if len(order) == 2:
        assert Counter(actual.values()) == {
            "TEXT": 496,
            "BLOB": 13,
            "INTEGER": 53,
            "BIGINT": 26,
            "REAL": 4,
        }
        assert Counter(rule.check for rule in rules.values()) == {
            "content": 91,
            "identity": 126,
            "scalar": 292,
            "number": 83,
        }
        assert {key for key, rule in rules.items() if len(rule.stores) > 1} == {
            ("rate_limits", field) for field in ("bucket", "tat", "expires_at")
        }


def test_a_new_column_fails_even_if_the_writer_pin_did_not_change(db_target: str) -> None:
    with AuditStore(db_target):
        pass
    actual = lifetime.catalog(db_target)
    rules = lifetime.checked(lifetime.read())
    lifetime.compare(rules, ("engine",), actual)
    # Mutate only the observed catalog. No production DDL or writer pin is changed.
    actual["decision_inputs", "attachment"] = "BLOB"
    with pytest.raises(ValueError, match=r"unclassified.*decision_inputs\.attachment"):
        lifetime.compare(rules, ("engine",), actual)
    del actual["decision_inputs", "attachment"]
    actual["notes", "sealed"] = "BLOB"
    with pytest.raises(ValueError, match=r"type.*notes\.sealed"):
        lifetime.compare(rules, ("engine",), actual)
    del actual["notes", "sealed"]
    with pytest.raises(ValueError, match=r"missing.*notes\.sealed"):
        lifetime.compare(rules, ("engine",), actual)


@pytest.mark.parametrize(
    "change",
    [
        "omitted column",
        "misclassified",
        "unknown table",
        "wrong store",
        "missing reader",
        "blank owner",
        "missing clock",
        "missing operation",
        "no residual",
        "no copies",
        "unknown destination",
        "unknown custodian",
        "no format",
        "no key purpose",
        "no limits",
        "missing variant",
        "unknown status",
        "unproved claim",
        "exemption",
    ],
)
def test_incomplete_or_conflicting_lifetime_rules_fail(change: str) -> None:
    data: dict[str, Any] = lifetime.read()
    tables = data["tables"]
    table = tables["decision_inputs"]
    body = table["columns"]["ciphertext"]
    retention = data["retention"][table["lifetime"]]
    if change == "omitted column":
        del table["columns"]["ciphertext"]
    elif change == "misclassified":
        tables["decisions"]["columns"]["org"]["check"] = "scalar"
    elif change == "unknown table":
        tables["other"] = table
    elif change == "wrong store":
        tables["rate_limits"]["stores"] = ["engine"]
    elif change == "missing reader":
        del table["readers"]
    elif change == "blank owner":
        table["owner"] = " "
    elif change == "missing clock":
        del retention["clock"]
    elif change == "missing operation":
        del retention["erasure"]
    elif change == "no residual":
        del retention["residual"]
    elif change == "no copies":
        table["copies"] = []
    elif change == "unknown destination":
        table["copies"] = ["forgotten.data"]
    elif change == "unknown custodian":
        del data["media"]["backup"]["custodian"]
    elif change == "no format":
        del body["encoding"]
    elif change == "no key purpose":
        del body["key"]
    elif change == "no limits":
        del body["max_bytes"]
    elif change == "missing variant":
        del tables["smart_sessions"]["columns"]["data"]["variants"]["member"]
    elif change == "unknown status":
        data["observations"]["source"]["status"] = "clean"
    elif change == "unproved claim":
        data["observations"]["source"]["fields"].append("store_datasets.data")
    else:
        body["ignore"] = True
    with pytest.raises(ValueError):
        lifetime.checked(data)


@pytest.mark.parametrize("name", ["sealed", " sealed "])
def test_json_cannot_silently_collapse_a_duplicate_rule(name: str) -> None:
    with pytest.raises(ValueError, match="duplicate"):
        lifetime.parse('{"notes":{"sealed":1,"' + name + '":2}}')


def test_paths_are_reviewed_separately_for_each_document_and_each_event_kind() -> None:
    paths = lifetime.paths()
    lifetime.check_paths(paths)
    assert len(paths["audit_events.payload"]) == 65
    assert len(paths["hub_events.payload"]) == 29
    assert len(paths) - 2 == 21
    assert sum(len(group) for variants in paths.values() for group in variants.values()) == 1583


def test_every_compatible_grading_path_is_required_in_the_reviewed_inventory() -> None:
    pin = lifetime.parse((lifetime.TESTS / "pins/mendari-engine-6.json").read_bytes())
    field = "written_rounds.report"
    extra = {
        key
        for entry in pin["compatible"]
        if entry.get("document") == field
        for key in entry["keys"]
    }
    assert len(extra) == 5 and extra.isdisjoint(pin["documents"][field])
    assert set(lifetime.paths()[field]["document"]) == set(pin["documents"][field]) | extra
    for key in sorted(extra):
        paths = lifetime.paths()
        paths[field]["document"].remove(key)
        with pytest.raises(ValueError, match=r"unclassified.*written_rounds\.report"):
            lifetime.check_paths(paths)


@pytest.mark.parametrize("change", ["missing", "duplicate", "kind", "extra", "wrong kind"])
def test_even_one_missing_or_unknown_nested_path_fails(change: str) -> None:
    paths = lifetime.paths()
    events = paths["audit_events.payload"]
    if change == "missing":
        paths["decisions.record"]["document"].remove("answers.*.evidence")
    elif change == "duplicate":
        events["review.resolved"].append("note_ref.sha256")
    elif change == "kind":
        del paths["hub_events.payload"]["namespace.refused"]
    elif change == "extra":
        events["decision.created"].append("case.free_text")
    else:
        events["review.resolved"].remove("note_ref.sha256")
        events["decision.created"].append("note_ref.sha256")
    with pytest.raises(ValueError):
        lifetime.check_paths(paths)


@pytest.mark.parametrize(
    "table, key",
    [
        ("settings", "schema"),
        ("settings", "phi_key_known:" + "a" * 16),
        ("settings", "log.archive." + "f" * 64 + "." + "b" * 64),
        ("settings", "log.archive." + "f" * 64 + ".checks"),
        ("hub_meta", "log.root-introduction"),
        ("smart_sessions", "oidc-pending"),
    ],
)
def test_dynamic_keys_are_scoped_and_bounded(table: str, key: str) -> None:
    rules = lifetime.checked(lifetime.read())
    assert lifetime.variant(rules, table, key)
    with pytest.raises(ValueError, match="unclassified"):
        lifetime.variant(rules, table, key + ".extra")
    with pytest.raises(ValueError, match="unclassified"):
        lifetime.variant(rules, "hub_meta", "phi_key_known:" + "a" * 16)


def test_each_path_and_physical_field_resolves_to_a_content_or_storage_rule() -> None:
    rules = lifetime.checked(lifetime.read())
    for key, rule in rules.items():
        assert rule.encoding and rule.max_bytes and rule.key, key
        assert rule.copies and rule.table.unknowns, key
    for field, variants in lifetime.paths().items():
        table, column = field.split(".")
        rule = rules[table, column]
        assert rule.check == "content" and rule.paths == variants
    assert not rules["hub_tickets", "digest"].evidence  # no operation looked at it
    assert rules["notes", "id"].retention != rules["notes", "sealed"].retention
    assert rules["written_items", "id"].retention != rules["written_items", "body"].retention


def test_evidence_counts_distinguish_observations_links_and_distinct_fields() -> None:
    data = lifetime.read()
    rules = lifetime.checked(data)
    observed = {key: rule for key, rule in rules.items() if rule.evidence}
    assert (len(observed), len(rules) - len(observed)) == (348, 244)
    assert len({table for table, _ in observed}) == 75
    assert Counter(r.check for r in observed.values()) == {
        "content": 91,
        "identity": 112,
        "scalar": 136,
        "number": 9,
    }
    assert Counter(tuple(r.stores) for r in observed.values()) == {
        ("engine",): 249,
        ("registry",): 96,
        ("engine", "registry"): 3,
    }
    # A field can have several observations under one status and several statuses.
    assert Counter(o["status"] for o in data["observations"].values()) == {
        "covered": 29,
        "retained": 43,
        "unsupported": 1,
    }
    assert Counter(o.status for r in observed.values() for o in r.evidence) == {
        "covered": 90,
        "retained": 315,
        "unsupported": 1,
    }
    assert Counter(tuple(sorted({o.status for o in r.evidence})) for r in observed.values()) == {
        ("covered",): 56,
        ("retained",): 284,
        ("covered", "retained"): 7,
        ("covered", "retained", "unsupported"): 1,
    }


def test_the_record_writer_is_listed_for_every_table_it_inserts_into() -> None:
    rules = lifetime.checked(lifetime.read())
    assert {
        table for (table, _), rule in rules.items() if "core/audit/_write.py" in rule.table.writers
    } == {
        "settings",
        "decisions",
        "notes",
        "decision_inputs",
        "usage_ledger",
        "audit_events",
    }


def test_input_echoes_and_improvement_case_references_have_distinct_destinations() -> None:
    rules = lifetime.checked(lifetime.read())
    source = rules["decision_inputs", "ciphertext"]
    assert {"notes.sealed", "store_datasets.data"} <= set(source.copies)
    assert not source.column.references
    assert "notes.sealed" not in rules["decision_inputs", "created_at"].copies
    assert "notes.sealed" not in rules["decision_inputs", "details"].copies
    assert "notes.sealed" in rules["decisions", "record"].copies  # Off/full source
    assert "audit_events.payload" in rules["notes", "sealed"].column.references
    body = rules["store_datasets", "data"]
    references = {"store_proposals.case_id", "audit_events.payload", "store_datasets.report"}
    assert references <= set(body.copies)
    assert body.column.references.keys() == references
    dataset_id = rules["store_datasets", "id"]
    assert "store_proposals.case_id" not in dataset_id.copies
    assert {
        "audit_events.decision_id",
        "audit_events.payload",
        "store_jobs.dataset",
        "store_proposals.dataset_id",
    } == dataset_id.column.references.keys()
    assert "store_proposals.dataset_id" not in body.copies
    assert "audit_events.decision_id" not in body.copies


def test_uploaded_text_and_identifiers_have_separate_copy_paths() -> None:
    rules = lifetime.checked(lifetime.read())
    upload = rules["store_uploads", "id"]
    assert {"store_upload_parts.upload_id", "idempotency_keys.principal"} <= set(
        upload.column.references
    )
    assert "idempotency_keys.principal" not in rules["store_upload_parts", "data"].copies
    body = rules["store_datasets", "data"]
    # A group value can become report text as a JSON key. The check report lists case ids.
    for target in ("eval_reports.report", "eval_reports.ledger"):
        assert target in body.copies and target not in body.column.references
    assert "store_datasets.report" in body.column.references
    assert {"store_datasets.report", "store_jobs.header", "eval_reports.dataset"} <= set(
        rules["store_datasets", "name"].copies
    )
    assert "store_versions.files" in rules["store_files", "sha256"].column.references
    assert "audit_events.decision_id" in rules["store_versions", "id"].column.references
    assert "feedback.superseded_by" in rules["feedback", "id"].column.references
    assert "notes.id" in rules["feedback", "id"].column.references
    assert "written_assignments.item_id" in rules["written_items", "id"].column.references
    assert "written_assignments.item_id" not in rules["written_items", "item"].copies
    assert "written_rounds.ledger" in rules["written_items", "item"].column.references
    assert "audit_events.payload" in rules["written_assignments", "grades"].column.references


def test_a_reference_must_describe_a_listed_destination() -> None:
    data = lifetime.read()
    body = data["tables"]["store_datasets"]["columns"]["data"]
    body["copies"].remove("store_proposals.case_id")
    with pytest.raises(ValueError, match=r"reference.*store_datasets\.data"):
        lifetime.checked(data)


def test_a_known_body_variant_cannot_disappear_or_gain_a_catch_all() -> None:
    data = lifetime.read()
    variants = data["tables"]["store_datasets"]["columns"]["data"]["variants"]
    variants["*"] = variants.pop("improvement/sealed")
    with pytest.raises(ValueError, match="variant"):
        lifetime.checked(data)


def test_each_engine_kind_has_one_owner_lookup_including_non_organization_events() -> None:
    from mendari.core.audit import _schema

    rules = lifetime.checked(lifetime.read())
    anchors = rules["audit_events", "payload"].column.variants
    expected = {
        **dict.fromkeys(_schema.DECISION_KINDS, "decisions.org"),
        **dict.fromkeys(_schema.PERSON_KINDS, "@person"),
        **dict.fromkeys(_schema.DEPLOYMENT_KINDS, "@deployment"),
    }
    for kind, subject in _schema.ADMINISTRATIVE_KINDS.items():
        table, identity, owner = _schema.SUBJECT_TABLES[subject]
        assert (table, identity) in rules
        expected[kind] = f"{table}.{owner}"
    assert anchors == expected


def test_registry_events_keep_site_and_publisher_ownership_separate() -> None:
    from mendari.hub.registry import REGISTRY_EVENTS, ROWS

    rules = lifetime.checked(lifetime.read())
    anchors = rules["hub_events", "payload"].column.variants
    assert anchors and anchors.keys() == REGISTRY_EVENTS
    assert {field.split(".")[0] for field in anchors.values()} == {row[0] for row in ROWS.values()}
    for event, target in anchors.items():
        table, column = target.split(".")
        assert (table, column) in rules
        if event == "report.shared" or event.startswith("site."):
            assert table in {
                "hub_sites",
                "hub_site_keys",
                "hub_tickets",
                "hub_site_reports",
                "hub_ticket_corrections",
            }
        else:
            assert table.startswith("hub_") and column in {"name", "namespace", "org"}
    assert anchors["report.shared"] == "hub_site_reports.site"
    assert anchors["site.ticket_issued"] == "hub_tickets.site"
    assert anchors["agent.published"] == "hub_versions.namespace"
