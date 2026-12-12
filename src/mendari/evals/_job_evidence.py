# SPDX-License-Identifier: Apache-2.0
"""Evidence shared by stored job resumes, report retries and comparisons.

Check only saved facts and the original inputs. A past deployment could select a variant
the job left unspecified. Comparing finished jobs must never construct today's providers
or regrade an older report. Callers parse untrusted rows under _dataset_evidence.
"""

from __future__ import annotations

import json
import re
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import replace
from typing import Any

from mendari.core import _improvement
from mendari.core.agent import Agent
from mendari.core.agent_store import StoreError, _dataset_evidence
from mendari.core.decision import Decision
from mendari.evals import ledger, metrics
from mendari.evals.harness import Dataset
from mendari.evals.result import OUTCOMES
from mendari.providers.base import finite_number


def _require(ok: bool) -> None:
    if not ok:
        raise StoreError("the job's saved evidence is inconsistent", 409)


def _same(actual: Any, expected: Any) -> None:
    """A JSON boolean or a float cannot stand in for a count."""
    _require(ledger.canonical(actual) == ledger.canonical(expected))


def config(row: Mapping[str, Any]) -> dict[str, Any]:
    """Read the same unambiguous configuration when showing a job and when running it."""
    with _dataset_evidence():
        _require(isinstance(row["config"], str))
        saved = _improvement.evidence_object(row["config"])
        chosen = saved["variants"]
        _require(
            set(saved) == {"variants"}
            and isinstance(chosen, dict)
            and all(isinstance(name, str) for name in chosen.values())
        )
        return saved


def variants(row: Mapping[str, Any], target: Agent) -> dict[str, str]:
    chosen = config(row)["variants"]
    slots = target.manifest.providers
    _require(all(slot in slots and name in slots[slot].variants for slot, name in chosen.items()))
    return chosen


def _array(raw: str, count: int) -> list[Any]:
    _require(isinstance(raw, str))
    items = json.loads(raw, object_pairs_hook=_improvement._once)
    _require(isinstance(items, list) and len(items) == count)
    return items


def _count(value: Any) -> bool:
    return type(value) is int and value >= 0 and finite_number(value) is not None


def latencies(row: Mapping[str, Any]) -> list[int]:
    raw = row["latencies"]
    values = _array("[]" if raw is None else raw, row["done"])
    _require(all(_count(value) for value in values))
    return values


def lines(row: Mapping[str, Any], order: Sequence[str]) -> list[dict[str, Any]]:
    """Check what joining would otherwise discard (extra answers or fields)."""
    saved = _array(row["lines"], row["done"])
    _require(bool(saved) == (row["header"] is not None))
    questions = set(order)
    for case in saved:
        answers = case["q"]
        _require(
            isinstance(answers, dict)
            and answers.keys() <= questions
            and all(
                isinstance(entry, list)
                and len(entry) == 6
                and (entry[4] is None or (isinstance(entry[4], str) and bool(entry[4])))
                for entry in answers.values()
            )
        )
    return saved


def check_dispatch(
    decision: Decision,
    target: Agent,
    data: Dataset,
    chosen: Mapping[str, str],
    previous: ledger.Ledger | None,
) -> None:
    """A later slice cannot silently run under different deployment settings."""
    actual = decision.agent
    _require(
        (actual.id, actual.version, actual.digest) == (target.id, target.version, target.digest)
    )
    providers = decision.provider_info
    _require(all(providers[slot].variant == name for slot, name in chosen.items()))
    if previous is not None:
        # Project the writer's exact settings without deciding a case.
        current = ledger.build(decision, replace(data, records=[]), []).header
        for key in ("providers", "policy"):
            _same(previous.header[key], current[key])


def _header(row: Mapping[str, Any], data: Dataset, target: Agent, first: Mapping[str, Any]) -> int:
    """The initial header is for the first slice alone, even on a limited job."""
    size = first["cases"]["n"]
    _require(type(size) is int and 0 < size <= row["done"])
    manifest = target.manifest
    chosen = variants(row, target)
    providers = first["providers"]
    _require(isinstance(providers, dict) and providers.keys() == manifest.providers.keys())
    for slot, provider in providers.items():
        name = provider["variant"]
        _require(
            set(provider) == {"variant", "type", "model"}
            and name == chosen.get(slot, name)
            and provider["type"] == manifest.providers[slot].variants[name].type
            and (provider["model"] is None or isinstance(provider["model"], str))
        )
    governance = first["policy"]["governance"]
    if governance is not None:
        _require(
            set(governance) == {"allow_auto", "reference_sha256"}
            and type(governance["allow_auto"]) is bool
            and re.fullmatch("[0-9a-f]{64}", governance["reference_sha256"]) is not None
        )
    _same(
        first,
        {
            "format": ledger.FORMAT,
            "agent": {"id": target.id, "version": target.version, "digest": target.digest},
            "dataset": {"name": data.name, "sha256": data.sha256, "n": size, "limit": None},
            "cases": {"hash": ledger.CASE_HASH, "key": "dataset/v1", "n": size},
            "primary": manifest.policy.primary,
            "questions": {q: list(manifest.labels(q)) for q in manifest.questions},
            "critical": [[item.question, item.label] for item in manifest.evaluation.critical],
            "subgroups": list(manifest.evaluation.subgroups),
            "providers": providers,
            "policy": {
                "risk_level": int(manifest.risk.level),
                "thresholds": manifest.policy.thresholds.model_dump(),
                "governance": governance,
            },
            "models": first["models"],
        },
    )
    return size


def _case(case: Mapping[str, Any], record: Mapping[str, Any], header: Mapping[str, Any]) -> None:
    """Ledger.loads checks field shapes and indices. The dataset fixes every denominator."""
    labels = record.get("labels", {})
    attributes = record.get("attributes", {})
    _require(isinstance(labels, dict) and isinstance(attributes, dict))
    cost, *tokens = case["u"]
    _require(
        set(case) == {"c", "o", "r", "q", "k", "u", "a"}
        and case["o"] in OUTCOMES
        and (case["o"] != "AUTO" or case["r"] is not None)
        and (case["o"] != "ABSTAIN" or case["r"] is None)
        and (case["r"] is None or case["r"] in header["questions"][header["primary"]])
        and (cost is None or (finite_number(cost) is not None and cost >= 0))
        and all(_count(value) for value in tokens)
    )
    _require(
        {q: e[0] for q, e in case["q"].items() if e[0] is not None} == labels
        and case["k"]
        == [i for i, (q, label) in enumerate(header["critical"]) if labels.get(q) == label]
        and case["a"]
        == {
            name: str(attributes.get(name, "unknown"))[: ledger.ATTRIBUTE_CHARS]
            for name in header["subgroups"]
        }
    )
    for question, entry in case["q"].items():
        truth, predicted, confidence, probabilities, model, error = entry
        if predicted is None:
            _require(
                confidence is None
                and probabilities is None
                and model is None
                and (truth is not None or error is not None)
            )
        else:
            _require(
                confidence is not None
                and probabilities is not None
                and all(0 <= p <= 1 for p in probabilities)
                # Each probability is rounded independently by ledger.build.
                and abs(sum(probabilities) - 1) <= len(probabilities) * 10**-ledger.DIGITS
                and confidence == probabilities[header["questions"][question].index(predicted)]
            )


def check_ledger(
    row: Mapping[str, Any],
    data: Dataset,
    target: Agent,
    first: Mapping[str, Any],
    built: ledger.Ledger,
) -> None:
    """Compare a structurally checked ledger with the first slice and exact source prefix."""
    size = _header(row, data, target, first)
    count = row["done"]
    _require(len(built.cases) == count)
    models: dict[str, int] = {}
    for i, case in enumerate(built.cases):
        record = data.records[i]
        _require(case["c"] == ledger.case_hash(data.case_key, record["id"]))
        _case(case, record, first)
        # Model numbers follow manifest order, not the sorted order in storage.
        for question in target.manifest.questions:
            if question in case["q"] and (index := case["q"][question][4]) is not None:
                model = built.header["models"][index]
                _require(bool(model) and models.setdefault(model, len(models)) == index)
        if i + 1 == size:
            _same(first["models"], list(models))
    _require(finite_number(sum(case["u"][0] or 0 for case in built.cases)) is not None)
    n = len(data.records)
    _same(
        built.header,
        {
            **first,
            "dataset": {**first["dataset"], "n": n, "limit": None if count == n else count},
            "cases": {**first["cases"], "n": count},
            "models": list(models),
        },
    )


def check_report(
    row: Mapping[str, Any],
    data: Dataset,
    target: Agent,
    report: Mapping[str, Any],
    saved: ledger.Ledger,
) -> None:
    """Only the result and ledger are committed. Check their links to the job independently."""
    _require(row["done"] == row["total"])
    _array(row["lines"], 0)  # A completed job has moved all of its lines to the ledger.
    first = _improvement.evidence_object(row["header"])
    check_ledger(row, data, target, first, saved)
    _same(report["run"]["latency_ms"], metrics.percentiles(latencies(row)))
    _same(report["providers"], first["providers"])
    _same(report["primary"], first["primary"])
    policy = first["policy"]
    _same(
        report["policy"],
        {
            "risk_level": policy["risk_level"],
            "thresholds": policy["thresholds"],
            "governance_override": policy["governance"],
        },
    )
    outcomes = Counter(case["o"] for case in saved.cases)
    _same(report["decisions"]["outcome_counts"], {o: outcomes[o] for o in OUTCOMES})
    labelled = Counter(q for case in saved.cases for q, e in case["q"].items() if e[0] is not None)
    _require(isinstance(report["questions"], dict))
    _same({q: figures["n"] for q, figures in report["questions"].items()}, dict(labelled))
