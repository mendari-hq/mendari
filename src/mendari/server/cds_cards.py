# SPDX-License-Identifier: Apache-2.0
"""Rebuild CDS cards without reading an EHR, an input, or today's served Task."""

from __future__ import annotations

from collections.abc import Iterator, Mapping, Sequence
from contextlib import suppress
from dataclasses import replace
from typing import Any

from mendari.core import idempotency
from mendari.core.agent import Agent
from mendari.core.agent_store import AgentStore
from mendari.core.audit import DecisionReplay
from mendari.core.canonical import canonical
from mendari.core.idempotency import KeyRow
from mendari.core.policy import limitation
from mendari.core.text import well_formed
from mendari.errors import AgentValidationError, CdsHooksError, FhirError
from mendari.server.fhir_replay import FhirDecisions, for_rendering
from mendari.standards import cds_hooks, data_coverage
from mendari.standards.fhir import FhirAdapter, SiteCodes


def target_commitment(secret: bytes, subject: str, refs: Mapping[str, Any]) -> str:
    return idempotency._keyed(secret, "cds-task/1", subject, canonical(refs))


def _targets(
    adapter: FhirAdapter,
    selection: cds_hooks.Selection,
    body: Mapping[str, Any],
    focus: Mapping[str, Any] | None,
    site_codes: SiteCodes | None,
) -> Iterator[Mapping[str, Any]]:
    """Candidates only. Even a newly supplied prefetch must match the original target.

    A CDS read template also identifies its resource when the EHR supplied no
    prefetch. A search need not identify any one resource and is never guessed.
    """
    # A matched order and patient usually prove the target on their own.
    # Avoid indexing the entire refreshed chart for each of up to 50 orders.
    given = body.get("context")
    context = given if isinstance(given, Mapping) else {}
    patient = context.get("patientId")
    indexed: dict[str, Any] = {}
    if isinstance(patient, str) and patient:
        indexed["Patient"] = [{"id": patient}]
    if focus is not None:
        indexed[adapter.mapping.focus] = [focus]
    yield indexed
    if focus is None:
        for template in selection.hooks.prefetch.values():
            if not template.startswith(f"{adapter.mapping.focus}/") or "?" in template:
                continue
            with suppress(FhirError):
                resource = cds_hooks.fill_template(template, context).partition("/")[2]
                yield {**indexed, adapter.mapping.focus: [{"id": resource}]}
    if sent := body.get("prefetch"):
        with suppress(FhirError):
            yield adapter.index(
                well_formed(sent),
                focus=well_formed(focus),
                excused=adapter.mapping.resources,
                site_codes=site_codes,
            )


def _card(
    agent: Agent,
    adapter: FhirAdapter,
    selection: cds_hooks.Selection,
    body: Mapping[str, Any],
    history: DecisionReplay,
    links: cds_hooks.CardLinks,
    ordinal: int,
    site_codes: SiteCodes | None,
    secret: bytes,
    expected: str,
) -> dict[str, Any] | None:
    record = history.body
    coverage = record["data_coverage"]
    unreadable = data_coverage.recorded_unreadable(adapter.mapping, coverage)
    limited = tuple(
        limitation(
            name,
            [kind for kind in spec.resources or {} if kind in without],
            record["ehr_declaration"]["attested_by"],
        )
        for name, spec in adapter.mapping.lists.items()
        if (without := coverage["lists"][name].get("not_offered"))
    )
    result = replace(for_rendering(agent, history), unreadable=unreadable, limitations=limited)
    if not cds_hooks.shows_card(selection.hooks.card, result):
        return None
    focus = selection.orders[ordinal] if selection.orders else None
    for indexed in _targets(adapter, selection, body, focus, site_codes):
        refs = adapter.task_references(indexed)
        if (
            cds_hooks.targeted(body, refs, order=focus is not None)
            and target_commitment(secret, result.id, refs) == expected
        ):
            return cds_hooks.card(agent, result, adapter.to_task(result, indexed), links)
    return cds_hooks.unavailable_card(result.id)


def original_cards(
    routes: FhirDecisions,
    versions: AgentStore | None,
    links: cds_hooks.CardLinks,
    body: Mapping[str, Any],
    histories: Sequence[DecisionReplay],
    row: KeyRow,
    secret: bytes,
    *,
    targets: Sequence[str],
) -> list[dict[str, Any]]:
    """Render in decision order with the exact original digest and current allowed links."""
    # Even an empty selection and a missing renderer must not bypass the
    # local checks on refreshed prefetch. Drafts belong to the matched context.
    cds_hooks.validate(body)
    if not histories:
        return []
    first = histories[0].body
    agent = routes.original_agent(versions, row.org, first)
    site = routes.maps.for_org(row.org) if routes.maps and first.get("site_codes") else None
    site_codes = site.sets if site else None
    missing = [cds_hooks.unavailable_card(history.body["id"]) for history in histories]
    if agent is None or (site.stamp() if site else None) != first.get("site_codes"):
        return missing
    try:
        adapter = FhirAdapter.for_agent(agent)
        selection = cds_hooks.select(agent, body, site_codes=site_codes)
    except (FhirError, AgentValidationError, CdsHooksError, OSError):
        return missing
    if selection.count != row.parts:
        return missing
    cards = []
    for i, history in enumerate(histories):
        if any(history.body.get(k) != first.get(k) for k in ("agent", "promotion", "site_codes")):
            return missing
        try:
            card = _card(
                agent,
                adapter,
                selection,
                body,
                history,
                links,
                i,
                site_codes,
                secret,
                targets[i],
            )
        except (FhirError, AgentValidationError, KeyError, ValueError, TypeError, OSError):
            card = missing[i]
        if card is not None:
            cards.append(card)
    return cards
