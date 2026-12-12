# SPDX-License-Identifier: Apache-2.0
"""An agent, as the API describes it, reports on it and evaluates it.

- `add_agent_routes`: the served agents, one agent's detail and Decision Card, its datasets and
  examples; and the notice with whether the caller acknowledged it, which the API reference
  lists with them.
- `add_agent_report_routes`: what is read about one agent over time: the validation brief, the
  committee packet, its monitoring and the deployment's records.
- `add_eval_routes`: an evaluation run, and the saved reports.

Each is a run of routes `create_app` mounts in this order, with other modules' between them.
"""

from __future__ import annotations

import os
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any, Literal

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import Response
from pydantic import BaseModel, Field

from mendari import notices
from mendari.alerts import AlertSettings
from mendari.core import idempotency, packet, validation_brief
from mendari.core.agent import Agent
from mendari.core.audit import AuditStore
from mendari.core.card import benchmark, card_of
from mendari.core.checkpoint import key_id
from mendari.core.connections import ConnectionStore
from mendari.core.decision import CallBudget, Decision
from mendari.core.phi import PhiPolicy
from mendari.core.policy import gate_of, gate_words
from mendari.errors import EvaluationDeadline
from mendari.evals import compare, figures, leaderboard
from mendari.evals.behaviour_tests import load_cases
from mendari.evals.compare import FROM_REGISTRY, not_compared
from mendari.evals.harness import REQUEST_PATIENCE_S, Dataset, evaluation, evaluation_attempt, keep
from mendari.evals.monitoring import MAX_DAYS as MONITOR_MAX_DAYS
from mendari.evals.monitoring import MIN_DAYS as MONITOR_MIN_DAYS
from mendari.evals.monitoring import monitor
from mendari.providers import deadline, slots_without_model
from mendari.providers.agent import ENDPOINT_ENV as AGENT_ENDPOINT_ENV
from mendari.providers.agent import Connection
from mendari.server import evaluation_replay, sessions
from mendari.server.auth import Auth, AuthSettings, org_of
from mendari.server.capacity import EVAL_WORKERS
from mendari.server.recalls import RecallWatch
from mendari.server.shared import AgentFilter, AgentId, log_event, operators_hold, principal_of
from mendari.standards import cds_hooks


class EvalRequest(BaseModel):
    dataset: str = Field(min_length=1, max_length=200)
    limit: int | None = Field(default=None, ge=1)
    # Evaluate another configuration than the deployed one (e.g. for the leaderboard); the
    # remote-call cap and daily budgets still apply.
    providers: dict[str, str] | None = None


# Evaluations that call a metered, network-bound provider must fit one function invocation.
REMOTE_EVAL_LIMIT = 200


def _with_figures(report: dict[str, Any]) -> dict[str, Any]:
    """A report as served: with its figures (`mendari.evals.figures`), worked out on every read
    and never stored; null figures for a stored report they cannot be read from."""
    return {**report, "figures": figures.guarded(lambda: figures.report(report))}


def evaluation_answer(store: AuditStore, key: idempotency.KeyRow) -> idempotency.Replay | None:
    """A resend only reads history. Its comparison is the one saved on the first run."""
    report = store.replay_evaluation(key)
    return None if report is None else idempotency.Replay(_with_figures(report))


def declared_actions(agent: Agent, *, vouched: bool) -> dict[str, Any]:
    """An agent's declared actions as its detail shows them (`actions`): each with its effect,
    its gate (`policy.gate_of`, for an agent the organization does or does not vouch for, and
    tightened where its arguments can hold free text) and the gate in words
    (`policy.gate_words`), the names of its arguments (None: not checked) and whether they can
    hold free text. Nothing for an agent that declares none, so its detail is what it was."""
    declared = agent.manifest.actions
    if not declared:
        return {}
    listed = []
    for name, spec in declared.items():
        gated = {"allow_auto": spec.allow_auto, "vouched": vouched, "free_text": spec.free_text}
        schema = spec.json_schema
        listed.append(
            {
                "name": name,
                "description": spec.description,
                "effect": spec.effect.value,
                "allow_auto": spec.allow_auto,
                "gate": gate_of(spec.effect, **gated).value,
                "released": gate_words(spec.effect, **gated),
                "arguments": None if schema is None else list(schema.get("properties") or {}),
                # Whether they can hold free text (ADR-0027): anything but a menu, whatever
                # the gate. A read's or a draft's too, which are released with the decision.
                "free_text": spec.free_text,
            }
        )
    return {"actions": listed}


def _summary(agent: Agent) -> dict[str, Any]:
    m = agent.manifest
    return {
        "id": m.id,
        "version": m.version,
        "name": m.name,
        "summary": m.summary,
        "digest": agent.digest,
        # `publisher.type` is what the manifest says of itself; `origin` is where this
        # deployment found the agent (`core/origin.py`), and `origin_label` what to show for it.
        "publisher": m.publisher.model_dump(mode="json"),
        "origin": agent.origin,
        "origin_label": agent.origin_label,
        # Derived from `card.provenance` (`core/status.py`), never written by the agent.
        "status_label": agent.status_label,
        "license": m.license,
        "risk": {"level": int(m.risk.level), "category": m.risk.category},
        "primary": m.policy.primary,
        "labels": m.labels(m.policy.primary),
        "cds_service": cds_hooks.service_id(agent) if m.cds_hooks else None,
    }


def add_agent_routes(
    app: FastAPI,
    store: AuditStore,
    *,
    served_here: Callable[[], dict[str, Agent]],
    agent_or_404: Callable[[str], Agent],
    decision_for: Callable[[str], Decision],
    local_datasets: Callable[[Agent], dict[str, Path]],
    dataset_for: Callable[[Agent, str], Dataset],
    acknowledgement: notices.Mode,
    acknowledged: set[str],
) -> None:
    """Mount the agents' own routes and the notice's. `served_here`, `agent_or_404`,
    `decision_for`, `local_datasets` and `dataset_for` are `server/serving.py`'s;
    `acknowledgement` says whether the notice is asked for, and `acknowledged` holds the chain
    ids found to have acknowledged it (the guard reads the same set)."""

    @app.get(
        "/api/agents",
        tags=["Agents"],
        summary="List agents",
        name="list_agents",
    )
    def list_agents() -> list[dict[str, Any]]:
        """Every agent this deployment serves: id, version, risk level, the labels of its
        main question, and where it comes from (`origin`: `maintained`, `hub`, `local` or
        `store`, with `origin_label` to show)."""
        return [_summary(agent) for agent in sorted(served_here().values(), key=lambda p: p.id)]

    @app.get(
        "/api/agents/{namespace}/{name}",
        tags=["Agents"],
        summary="Get an agent",
        name="agent_detail",
    )
    def agent_detail(namespace: str, name: str) -> dict[str, Any]:
        """An agent's manifest, input and output JSON Schemas, active providers, benchmark,
        leaderboard and Decision Card (Markdown)."""
        agent_id = f"{namespace}/{name}"
        agent = agent_or_404(agent_id)
        decision = decision_for(agent_id)
        summary = _summary(agent)
        return {
            **summary,
            "manifest": agent.manifest.model_dump(mode="json", by_alias=True),
            "active_providers": {
                slot: {"variant": i.variant, "type": i.type, "model": i.model}
                for slot, i in decision.provider_info.items()
            },
            "without_model": slots_without_model(
                agent, {slot: i.variant for slot, i in decision.provider_info.items()}
            ),
            "input_schema": agent.input_schema,
            "output_schema": agent.output_schema,
            # An agent from a registry: what it carries about itself (its benchmark and
            # leaderboard) is its publisher's, never shown, as the registry shows none (ADR-0012).
            "benchmark": None
            if agent.origin == "hub" or (published := benchmark(agent)) is None
            else _with_figures(published),
            "leaderboard": None if agent.origin == "hub" else leaderboard.load(agent),
            "card_markdown": card_of(agent),
            "datasets": [*agent.manifest.evaluation.datasets, *local_datasets(agent)],
            # What the agent may ask to have done (spec §13.4), each with how it is gated for
            # this organization now. Absent for an agent that declares none.
            **declared_actions(agent, vouched=decision.vouched()),
        }

    @app.get(
        "/api/agents/{namespace}/{name}/datasets",
        tags=["Agents"],
        summary="List an agent's datasets",
        name="agent_datasets",
    )
    def agent_datasets(namespace: str, name: str) -> list[dict[str, Any]]:
        """The datasets an evaluation can run on, with their size (e.g. to say what a run will
        cost in remote calls before it starts)."""
        agent = agent_or_404(f"{namespace}/{name}")
        names = [*agent.manifest.evaluation.datasets, *local_datasets(agent)]
        return [{"name": n, "n": len(dataset_for(agent, n).records)} for n in names]

    @app.get(
        "/api/agents/{namespace}/{name}/examples",
        tags=["Agents"],
        summary="Example inputs",
        name="agent_examples",
    )
    def agent_examples(namespace: str, name: str) -> list[dict[str, Any]]:
        """Synthetic example inputs: the agent's own behaviour tests. Tests that do not load, or
        hold a value JSON cannot (a date, binary, a lone surrogate), answer `422` naming why."""
        agent = agent_or_404(f"{namespace}/{name}")
        return [
            {
                "name": case.get("name", "unnamed case"),
                "input": case["input"],
                "expect": case.get("expect", {}),
            }
            for case in load_cases(agent)
            if isinstance(case, dict) and isinstance(case.get("input"), dict)
        ]

    @app.get("/api/notice", tags=["Agents"], summary="The notice, and whether you acknowledged it")
    def notice(request: Request) -> dict[str, Any]:
        """What Mendari is (`text`), shown on its pages and in every JSON decide answer, and what
        a signed-in person who may decide or review acknowledges before taking data in
        (`acknowledgement`). `required`: whether this caller must acknowledge `version` first;
        `acknowledged`: whether they have."""
        principal = principal_of(request)
        asked = (
            acknowledgement == "required"
            and principal.kind == "user"
            and any(principal.may(permission) for permission in notices.GATED)
        )
        return {
            **notices.notice(),
            "acknowledgement": notices.ACKNOWLEDGEMENT,
            "required": asked,
            "acknowledged": asked and store.notice_acknowledged(notices.chain_id(principal.id)),
        }

    @app.post(
        "/api/notice/acknowledge",
        tags=["Agents"],
        summary="Acknowledge the notice",
    )
    def acknowledge_notice(request: Request) -> dict[str, Any]:
        """Records, in the audit trail and once per notice version, that the signed-in person
        acknowledged `acknowledgement` (`GET /api/notice`). Without sign-in there is no one to
        record, and nothing is asked."""
        principal = principal_of(request)
        if principal.kind != "user":
            if idempotency.claimed("notice") is not None:
                store.acknowledge_notice(None, version=notices.VERSION, actor=principal.actor)
            return {**notices.notice(), "acknowledged": False, "required": False}
        key = notices.chain_id(principal.id)
        if (
            key not in acknowledged or idempotency.claimed("notice") is not None
        ) and store.acknowledge_notice(
            key,
            version=notices.VERSION,
            actor=principal.actor,
            required=acknowledgement == "required",
        ):
            log_event(request, "notice.acknowledged", reason=f"version {notices.VERSION}")
        acknowledged.add(key)
        return {**notices.notice(), "acknowledged": True, "required": acknowledgement == "required"}


def add_agent_report_routes(
    app: FastAPI,
    auth: Auth,
    store: AuditStore,
    *,
    agent_or_404: Callable[[str], Agent],
    decision_for: Callable[[str], Decision],
    health_providers: dict[str, dict[str, str]],
    running_models: dict[str, dict[str, str | None]],
    recall_watch: RecallWatch,
    runs_deployment: Callable[[Request], bool],
    sign_in: AuthSettings | None,
    phi: PhiPolicy,
    retention_days: int,
    cron_secret: str,
    session_lifetime: sessions.Lifetime,
    checkpoint_signer: Ed25519PrivateKey | None,
    alerts: AlertSettings | None,
    provider_origins: list[str] | None,
) -> None:
    """Mount the validation brief, the committee packet, monitoring and the deployment's
    records. `health_providers` and `running_models` are the variant and the model each
    agent's slots run here; `runs_deployment` says whether a caller sees the deployment's own
    views; the rest is what the committee packet says of the deployment, as `create_app` read
    it at start-up."""

    @app.get(
        "/api/agents/{namespace}/{name}/validation-brief",
        tags=["Evaluation and monitoring"],
        summary="Executive validation & readiness brief",
        name="agent_validation_brief",
    )
    def agent_validation_brief(
        request: Request,
        namespace: str,
        name: str,
        days: int = 30,
        minutes_per_case: float = validation_brief.DEFAULT_MINUTES_PER_CASE,
        format: Literal["json", "markdown"] = "json",
    ) -> Any:
        """Aggregate clinical and operational validation brief for an agent (zero PHI): readiness
        gates, exact Clopper-Pearson confidence intervals, shadow-pilot status, reclaimable
        clinician hours, and clustered human-override patterns for closed-loop improvement.

        Computed from your organization's audit trail when asked; it is not signed (`signed` is
        `false`, and `about` says what it is). A gate's `status` is `pass`, `warn`, `fail` or
        `no_data`: a gate with nothing to measure (no decision automated, as in every shadow
        pilot; too few decisions for the monitor to compare) says so and never passes."""
        agent = agent_or_404(f"{namespace}/{name}")
        days = max(1, min(days, MONITOR_MAX_DAYS))
        minutes_per_case = max(0.5, min(minutes_per_case, 60.0))
        org = org_of(auth.acting(request))
        held = store.holds(org)
        if auth.memberships:
            held = [h if h["org"] is not None else operators_hold(h) for h in held]
        gov = store.active_approval(agent.id, agent.digest)
        reg = (
            {
                "active": store.registry_approval(agent.id, agent.digest),
            }
            if agent.origin == "hub"
            else None
        )
        mon_days = max(MONITOR_MIN_DAYS, min(days, MONITOR_MAX_DAYS))
        mon = monitor(
            store,
            agent,
            days=mon_days,
            providers=health_providers.get(agent.id),
            models=running_models.get(agent.id),
        )
        brief = validation_brief.build(
            store,
            agent,
            days=days,
            minutes_per_case=minutes_per_case,
            holds=held,
            governance_active=gov,
            registry_approval=reg,
            monitoring=mon,
        )
        if format == "markdown":
            return Response(
                validation_brief.render_markdown(brief),
                media_type="text/markdown; charset=utf-8",
                headers={
                    "content-disposition": f'attachment; filename="{name}-validation-brief.md"'
                },
            )
        return brief

    @app.get(
        "/api/agents/{namespace}/{name}/committee-packet",
        tags=["Governance"],
        summary="Committee packet",
        name="agent_committee_packet",
    )
    def committee_packet(
        request: Request,
        namespace: str,
        name: str,
        days: int = packet.DEFAULT_DAYS,
        format: Literal["json", "html"] = "json",
    ) -> Any:
        """Everything an AI governance committee reads about one agent, at the version served
        here, as your organization sees it (`mendari.committee-packet/1`): what it is and who
        made it; its intended use and what it must not be used for; its risk level and what the
        runtime enforces; how a person stays in the loop; the publisher's evidence; your
        organization's own decisions, shadow pilot, overrides and the validation brief's gates;
        known failure modes; monitoring; change control; data handling; and who approved what.
        Then two appendices: `not_stated`, every item a framework asks for that neither the
        publisher nor your organization has stated (never filled with a guess), and
        `crosswalk`, where each section relates to the CHAI Applied Model Card, the HTI-1
        source attributes, the NIST AI Risk Management Framework and the Joint Commission and
        CHAI guidance, each entry with its source, an address and the day it was checked.

        Counts, ids, label codes, names of configurations and dates only: never case text or
        patient data, and no person's name but an approver's. It is a reading aid prepared by
        the software: not signed, and not a certification, an attestation of compliance or
        legal advice. `days` is held to 14 to 180. `format=html` answers one self-contained
        page to print, as a download; `sha256` is the hash of the JSON packet without it."""
        agent = agent_or_404(f"{namespace}/{name}")
        days = max(packet.MIN_DAYS, min(days, packet.MAX_DAYS))
        org = org_of(auth.acting(request))
        held = store.holds(org)
        if auth.memberships:  # an operator's hold: what it covers, never its reason (ADR-0008)
            held = [h if h["org"] is not None else operators_hold(h) for h in held]
        deployment = packet.Deployment(
            phi_mode=phi.mode,
            input_hash=phi.hash_kind,
            retention_days=retention_days,
            scheduled=bool(cron_secret),
            sign_in=auth.enabled,
            accounts=None if sign_in is None else sign_in.accounts,
            session_idle_minutes=session_lifetime.idle // 60,
            session_max_hours=session_lifetime.absolute // 3600,
            checkpoint_key=(
                key_id(checkpoint_signer.public_key()) if checkpoint_signer is not None else None
            ),
            alert_destination=alerts is not None,
            alerts_signed=alerts is not None and bool(alerts.secret),
            provider_allowed_origins=provider_origins,
            agent_endpoint=bool(os.environ.get(AGENT_ENDPOINT_ENV, "").strip()),
            providers=health_providers.get(agent.id),
            models=running_models.get(agent.id),
        )
        built = packet.build(
            store,
            agent,
            deployment=deployment,
            days=days,
            organization=org if auth.enabled else None,
            holds=held,
            # Which version ran where is the deployment operator's in memberships mode.
            records=None if auth.memberships else store.deployments(agent.id, limit=20),
            recall=recall_watch.held(agent),
        )
        if format == "html":
            return Response(
                packet.render_html(built),
                media_type="text/html; charset=utf-8",
                headers={
                    "content-disposition": f'attachment; filename="{name}-committee-packet.html"'
                },
            )
        return built

    # -- monitoring ------------------------------------------------------------------------------

    @app.get(
        "/api/monitoring",
        tags=["Evaluation and monitoring"],
        summary="Monitor an agent over time",
    )
    def monitoring(agent_id: AgentId, days: int = 30) -> dict[str, Any]:
        """The served version of the agent over time for this organisation: weekly series, drift
        and alerts, against its benchmark only when that measured this build with the providers
        and models that run here, under the same governance (`benchmark.comparable`;
        `benchmark.reason` otherwise). `days` is held to 14 to 180, in whole weeks."""
        agent = agent_or_404(agent_id)
        days = max(MONITOR_MIN_DAYS, min(days, MONITOR_MAX_DAYS))
        report = monitor(
            store,
            agent,
            days=days,
            providers=health_providers.get(agent.id),
            models=running_models.get(agent.id),
        )
        if auth.memberships:  # when the deployment changed is the operator's (ADR-0008)
            report["configuration_since"] = None
        return report

    @app.get(
        "/api/deployments",
        tags=["Evaluation and monitoring"],
        summary="List deployments",
    )
    def deployments(
        request: Request, agent_id: AgentFilter = None, limit: int = 50
    ) -> list[dict[str, Any]]:
        """Which agent version runs where, with which providers, since when (newest first). In
        memberships mode the deployment's records are the operator's (ADR-0008): they answer to
        an administrator of the organization that operates the deployment
        (`MENDARI_OPERATOR_ORG`), and are a `404` for everyone else."""
        if not runs_deployment(request):
            raise HTTPException(404, "the deployment's records are its operator's")
        if agent_id is not None:
            decision_for(agent_or_404(agent_id).id)  # this server's own row is recorded first
        return store.deployments(agent_id, limit=min(max(limit, 0), 200))


def jobs_on_a_model(*, store_on: bool, org_limits: Mapping[str, int]) -> bool:
    """Whether a person can make an evaluation job on an `llm` variant in this deployment: its
    agent store is on (which it is only with sign-in, `server/app.py`: only a person makes a
    job), and its organizations have the evaluation quota such a job needs (`eval_llm`:
    `JobStore.create`). Where not, no refusal names a job as a road."""
    return store_on and "eval_llm" in org_limits


def _road(workers: int, *, job: bool, command: bool) -> str:
    """What the evaluation route says of a run its model account's rate limit cut
    (`errors.EvaluationCut`): how many cases it asked at once, that asking again starts it over,
    and the roads that go on, each named only where it exists for this evaluation: fewer cases;
    an evaluation job (`job`: this deployment runs them, and its organizations have the
    evaluation quota a job on a model needs), which keeps what it decides and goes at the
    account's pace; and the command (`command`: the agent is one this deployment serves from
    disk or a registry, which `mendari eval` can run). Nothing here is said to a job or to a
    command: each has words of its own."""
    asked = "one case at a time" if workers == 1 else f"{workers} cases at once"
    as_a_job = (
        ", or run it as an evaluation job (in the Agent store, under Results), which keeps the "
        "cases it decides and goes on at the account's pace"
        if job
        else ""
    )
    by_command = (
        " Whoever runs this deployment can also run `mendari eval`, which waits as long as a "
        "limit counted by the minute takes."
        if command
        else ""
    )
    return (
        f"This evaluation asked {asked}, and asking again starts it over: the calls the account "
        f"answers then are paid for again. Ask for fewer cases (`limit`){as_a_job}.{by_command}"
    )


def add_eval_routes(
    app: FastAPI,
    store: AuditStore,
    *,
    decision_for: Callable[[str], Decision],
    dataset_for: Callable[[Agent, str], Dataset],
    budget: CallBudget | None,
    deadline_s: float,
    connection_for: Callable[[str], Connection | None],
    connections: ConnectionStore | None,
    jobs_served: bool = False,
) -> None:
    """Mount the evaluation routes. An evaluation runs under the deployment's `budget` (None:
    no budget), each of its decisions under `deadline_s`, and calls the service
    `connection_for` finds for the organization. `jobs_served`: a person can make an evaluation
    job on a model here (`jobs_on_a_model`), which a refusal may then name as the road that goes
    at a model account's pace."""

    @app.post(
        evaluation_replay.PATH,
        tags=["Evaluation and monitoring"],
        summary="Run an evaluation",
    )
    def run_eval(namespace: str, name: str, request: EvalRequest, http: Request) -> dict[str, Any]:
        """Evaluate the agent (or another provider configuration) on one of its datasets, and
        compare with the published benchmark (an agent from a registry: `comparison` says it is
        not compared with the benchmark it carries). Calls to remote providers are capped at 200
        cases. A run whose remote call's daily budget the database is too busy to count is not
        kept, since its figures would count that call as an answer that failed, and neither is
        one whose report the database stays too busy to save: `503`, nothing saved, what the
        calls used counted (ADR-0029). Where this deployment's own model account turns calls
        away at its rate limit, the run waits the account's own time out and goes on, for about
        two minutes of waiting in all: past that it is a `429` with the provider's own time,
        nothing saved, what the calls used counted, and the words say how many calls the account
        answered, so that fewer cases can be asked for (`limit`).

        Send a fresh `Idempotency-Key` for each measurement. Within one day the same
        caller can recover the saved report and its original comparison without new calls.
        Keyed work is limited to four minutes across cases. An interrupted evaluation
        can start over and incur charges again. A refusal with `paid_again: true` carries
        no `Retry-After` and requires a deliberate retry."""
        claim = idempotency.claimed("evaluation")
        with evaluation_replay.resolving(claim):
            # Bind providers, agent and promotion from the same resolution.
            active = decision_for(f"{namespace}/{name}")
            agent = active.agent
            chosen = {slot: info.variant for slot, info in active.provider_info.items()}
            # Evaluation traffic measures the agent's policy and spends evaluation
            # quota. It never creates operational decisions or applies the origin cap.
            decision = Decision(
                agent,
                providers={**chosen, **(request.providers or {})},
                budget=None if budget is None else budget.for_evaluation(),
                deadline_s=deadline_s,
                origin_cap=False,
                connection_source=connection_for,
            )
            dataset = dataset_for(agent, request.dataset)
            if decision.is_remote:
                dataset = dataset.head(min(request.limit or REMOTE_EVAL_LIMIT, REMOTE_EVAL_LIMIT))
            elif request.limit:
                dataset = dataset.head(request.limit)
            baseline = benchmark(agent) if claim is not None else None
        if claim is not None:
            evaluation_replay.bind(
                claim, store, decision, active.promotion, dataset, baseline, connections
            )
        workers = EVAL_WORKERS if decision.is_remote else 1
        log_event(http, "eval.run", ids=[agent.id], count=len(dataset.records))
        road = _road(workers, job=jobs_served, command=agent.origin != "store")
        with evaluation_attempt(store, claim, road=road) as reserved:
            run = evaluation(
                decision,
                dataset,
                workers=workers,
                store=store,
                patience_s=REQUEST_PATIENCE_S,
                road=road,
                reserved=reserved,
            )
            report = run.report
            if claim is None:
                baseline = benchmark(agent)
            if (
                baseline is not None
                and request.dataset != agent.manifest.evaluation.benchmark_dataset
            ):
                # A registry benchmark is its publisher's upload, never a reference (ADR-0012).
                report["comparison"] = (
                    not_compared(FROM_REGISTRY)
                    if agent.origin == "hub"
                    else compare(report, baseline, agent.manifest.evaluation.degradation_tolerance)
                )
            save_s = deadline_s
            if reserved is not None:
                left = reserved.until - deadline.now()
                if left <= 0:
                    raise EvaluationDeadline()
                save_s = min(save_s, left + evaluation_replay.SAVE_S)
            keep(store, run, deadline_s=save_s, reserved=reserved)
        return _with_figures(report)

    @app.get(
        "/api/evals",
        tags=["Evaluation and monitoring"],
        summary="List evaluation reports",
    )
    def list_evals(agent_id: AgentFilter = None) -> list[dict[str, Any]]:
        """Saved evaluation reports, newest first, each with its figures (`figures`)."""
        return [_with_figures(report) for report in store.reports(agent_id)]
