# SPDX-License-Identifier: Apache-2.0
"""What a server serves: the agents found at start-up, each built once, and the look-ups a
decision makes that one instance keeps a few seconds.

`start_serving` runs once, in `create_app`: it finds the agents, builds each one's Decision
(never in a request), and returns what the routes read (`Serving`): the agents, `decision_for`
and `agent_or_404`, an organization's promoted store versions (`served_here`), and the state
`/api/health` reports. Three look-ups are kept `HOLD_SECONDS` on an instance and forgotten at
once by a change made here: automation holds (`held`, `forget_holds`), an organization's
promoted versions (`promoted_here`, `forget_promoted`) and its agents' connections
(`kept_connections`). `longest_call` says the longest one remote call an agent served here may
make, which a server's drain is to cover (ADR-0029).
"""

from __future__ import annotations

import json
import logging
import re
import threading
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import NamedTuple

from mendari import settings
from mendari.core import clock, idempotency, tenancy
from mendari.core.agent import Agent
from mendari.core.agent_store import AgentStore
from mendari.core.audit import AuditStore
from mendari.core.connections import ConnectionStore
from mendari.core.db import Bounds
from mendari.core.decision import ApprovedOverride, CallBudget, Decision
from mendari.core.origin import NOT_OWNED_CAPS
from mendari.core.phi import PhiPolicy
from mendari.core.policy import GovernanceOverride
from mendari.core.registry import SearchPath, discover, newest
from mendari.core.site_codes import SiteCodeMaps, site_codes
from mendari.errors import (
    AgentNotFoundError,
    AgentValidationError,
    MendariError,
    NoOrganization,
    Unavailable,
)
from mendari.evals import declared_dataset, load_dataset
from mendari.evals.harness import Dataset
from mendari.providers import availability, draws, slots_without_model
from mendari.providers.agent import AgentProvider, Connection
from mendari.server import security_log
from mendari.server.auth import AuthSettings
from mendari.server.cds_clients import CdsRegistry
from mendari.server.readiness import Readiness, agents_state
from mendari.server.recalls import RecallWatch
from mendari.server.shared import DECIDES
from mendari.settings import FhirValidation, applies_to, providers_for
from mendari.standards.ehr_declarations import EhrDeclarations, ehr_declarations
from mendari.standards.smart import Registration
from mendari.standards.terminology import Terminology

_DATASET_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*\Z")
# How long a decision's look-up of automation holds is reused on one instance.
HOLD_SECONDS = 5.0
# The promoted store versions' Decisions one process keeps built (LP-20h), oldest dropped first.
STORE_BUILT_MAX = 64
# The connections one process keeps read for HOLD_SECONDS (ADR-0021): past this many, all are
# read again.
CONNECTION_CACHE_MAX = 4096

providers_logger = logging.getLogger("mendari.providers")


def _again(error: MendariError) -> MendariError:
    """A new exception of `error`'s type, with its message and attributes. Raising the one
    stored error on every request would add each request's frames (its input among their
    locals) to the one traceback kept with it, for as long as the server runs."""
    fresh = type(error).__new__(type(error), *error.args)
    fresh.__dict__.update(vars(error))
    return fresh


class Promoted(NamedTuple):
    """An organization's promoted agent store versions, as its store reads them
    (`promoted_source`): those served, agent id -> (agent, promotion id, whether it may
    automate), and the agent ids of those left out because they did not load (ADR-0034)."""

    served: dict[str, tuple[Agent, str, bool]]
    left_out: tuple[str, ...]


@dataclass(frozen=True)
class Serving:
    """What `start_serving` found and built, as `create_app` hands it to the routes."""

    agents: dict[str, Agent]  # the newest version of every served agent, read from disk
    installed_by_digest: dict[str, Agent]  # historical FHIR rendering only, no new providers
    site_maps: SiteCodeMaps | None
    declarations: EhrDeclarations | None
    terms: Terminology
    built: dict[str, Decision]  # each served agent's Decision; none for one that did not build
    promoted_source: list[Callable[[str], Promoted]]
    forget_promoted: Callable[[], None]
    promoted_here: Callable[[], dict[str, tuple[Agent, str, bool]]]
    left_out_of: Callable[[str], tuple[str, ...]]
    served_here: Callable[[], dict[str, Agent]]
    agent_or_404: Callable[[str], Agent]
    variants_for: Callable[[Agent], tuple[dict[str, str], list[str]]]
    store_lock: threading.Lock
    store_decision: Callable[[Agent, str, bool], Decision]
    decision_for: Callable[[str], Decision]
    question_labels: Callable[[str, str], list[str] | None]
    recall_watch: RecallWatch
    forget_holds: Callable[[], None]
    readiness: Readiness
    local_datasets: Callable[[Agent], dict[str, Path]]
    dataset_for: Callable[[Agent, str], Dataset]
    # What `/api/health` reports of the agents, worked out once, here.
    health_providers: dict[str, dict[str, str]]
    running_models: dict[str, dict[str, str | None]]
    health_without_model: dict[str, list[str]]
    health_invalid: dict[str, str]
    health_agent_warnings: dict[str, list[str]]
    skipped_settings: dict[str, list[str]]
    unused_settings: list[str]
    not_taken: list[str]


class Call(NamedTuple):
    """One remote call an agent may make: how long it may wait, and whose it is."""

    seconds: float
    whose: str


# What a remote call is called in a sentence, by its provider's type.
_CALLED = {"agent": "service", "llm": "LLM"}


def longest_call(
    built: Mapping[str, Decision], *, store: bool, deadline_s: float | None = None
) -> Call | None:
    """The longest one remote call an agent served here may make (ADR-0029): each served agent's
    variants in use (`built`), a composite's members included, by each one's own timeout; and,
    with the agent store on (`store`), what an agent an organization adds while the server runs
    may make, held to the caps of an agent the deployment does not own (`NOT_OWNED_CAPS`). Each
    is held to the decision's deadline (`deadline_s`): every attempt of a call waits what is
    left of it at most (`providers/deadline.py` `clamp`). None: no agent here calls out. A call
    under way when the server is told to stop keeps its time, so the drain is to be at least
    this long (`mendari serve`)."""
    calls = [
        Call(seconds, f"{agent_id}, its `{leaf.info.slot}` {_CALLED.get(leaf.type, leaf.type)}")
        for agent_id, decision in sorted(built.items())
        for provider in decision.providers.values()
        for leaf in provider.leaves()
        if (seconds := leaf.call_timeout_s) is not None
    ]
    if store:
        added = "an agent added from an organization's store, its"
        calls.append(Call(NOT_OWNED_CAPS["llm"]["timeout_ms"] / 1000, f"{added} LLM"))
        calls.append(Call(float(NOT_OWNED_CAPS["agent"]["timeout_seconds"]), f"{added} service"))
    if deadline_s:
        calls = [Call(min(call.seconds, deadline_s), call.whose) for call in calls]
    return max(calls, key=lambda call: call.seconds, default=None)


def longest_wait(bounds: Bounds, kind: str) -> Call | None:
    """The longest one wait on the database a decision may have under way when the server is
    told to stop (ADR-0029): it keeps the bound it began with, so the drain is to be at least
    this long too (`mendari serve`). On Postgres, the wait for a free connection of a pool,
    one statement, or a lock another transaction holds (inside a statement); on SQLite, a lock
    (its busy timeout). A bound that is off is not counted: such a wait is the database's own.
    None: none is bounded. A named long read (a verification, an export) keeps its longer bound,
    and is not a decision's."""
    named = [(bounds.lock_s, "a lock another transaction holds, MENDARI_DB_LOCK_WAIT_S")]
    if kind == "postgres":
        named = [
            (bounds.connect_s, "a free connection to the database, MENDARI_DB_CONNECT_WAIT_S"),
            (bounds.statement_s, "a statement that runs long, MENDARI_DB_STATEMENT_S"),
            *named,
        ]
    waits = [Call(float(seconds), whose) for seconds, whose in named if seconds]
    return max(waits, key=lambda wait: wait.seconds, default=None)


def unbounded_waits(bounds: Bounds, kind: str) -> list[tuple[str, str]]:
    """The waits a decision may have under way when the server is told to stop whose bound is
    off (0), each as (its setting, what it waits for), in `longest_wait`'s order: on Postgres a
    free connection of the pool (whose wait then has no end), a statement and a lock (the
    database's own settings then hold, none unless it sets one); on SQLite a lock (its longest
    busy timeout, 24 days). No drain covers one (ADR-0029, point 8) and `longest_wait` counts
    none: `mendari serve` names each at start. The idle bound is no wait of a decision's."""
    named = [(bounds.lock_s, "MENDARI_DB_LOCK_WAIT_S", "a lock another transaction holds")]
    if kind == "postgres":
        named = [
            (bounds.connect_s, "MENDARI_DB_CONNECT_WAIT_S", "a free connection to the database"),
            (bounds.statement_s, "MENDARI_DB_STATEMENT_S", "a statement that runs long"),
            *named,
        ]
    return [(setting, what) for seconds, setting, what in named if not seconds]


def kept_connections(
    connection_store: ConnectionStore, *, connections_on: bool
) -> tuple[Callable[[], None], Callable[[str], Connection | None]]:
    """`forget_connections` and `connection_for`: each organization's connections for its
    agents, read through `connection_store` for each decision and kept a few seconds on this
    instance. `connections_on`: whether organizations may set connections here."""
    connection_cache: dict[tuple[str, str], tuple[float, Connection | None]] = {}
    connection_generation = [0]

    def forget_connections() -> None:
        connection_generation[0] += 1
        connection_cache.clear()

    def connection_for(agent_id: str) -> Connection | None:
        """The connection the organization this call acts for set for an agent, or None: none
        set, or connections are switched off here (then the deployment's own endpoint is all
        there is). One whose token does not open raises, each time it is asked: the agent's
        provider fails the call, and never falls through to another service."""
        if not connections_on:
            return None
        org = tenancy.current() or tenancy.DEFAULT_ORG
        claim = idempotency.claimed("decision")
        if claim is not None and claim.connection_for is not None:
            return claim.connection_for(org, agent_id)
        key = (org, agent_id)
        now = clock.monotonic()
        cached = connection_cache.get(key)
        if cached is not None and now - cached[0] < HOLD_SECONDS:
            return cached[1]
        generation = connection_generation[0]
        found = connection_store.resolve(org, agent_id)
        if generation == connection_generation[0]:  # none set or cleared here meanwhile
            if len(connection_cache) >= CONNECTION_CACHE_MAX:
                connection_cache.clear()
            connection_cache[key] = (now, found)
        return found

    return forget_connections, connection_for


def start_serving(
    *,
    store: AuditStore,
    agents_paths: Sequence[Path | SearchPath] | None,
    providers: Mapping[str, str] | None,
    default_providers: Mapping[str, Mapping[str, str]] | None,
    datasets_dir: Path | None,
    sign_in: AuthSettings | None,
    ehrs: Mapping[str, Registration],
    cds: CdsRegistry | None,
    phi: PhiPolicy,
    budget: CallBudget | None,
    validation: FhirValidation,
    deadline_s: float,
    connection_for: Callable[[str], Connection | None],
    recall_background: bool = True,
    draw_pool: draws.Dispatcher | None = None,
    circuits: availability.CircuitTable | None = None,
    status_org: str | None = None,
) -> Serving:
    """Find the agents and build each one's Decision, once, at start-up. `agents_paths`,
    `providers`, `default_providers` and `datasets_dir` are `create_app`'s own; the rest is
    what it read of the deployment's settings before this: `sign_in` (None: open mode), the
    registered `ehrs` and `cds` clients, the `phi` policy, the remote calls' `budget`, the FHIR
    `validation` mode, a decision's deadline and the connections' look-up (`kept_connections`).
    `recall_background` (a server's: on) reads the registries' recalls in threads of their own
    (`server/recalls.py`); off, this serving starts no thread, as several built in one process
    need (a simulation's instances): an agent from a registry is then held until its recalls
    are read by hand (`RecallWatch.refresh`).
    An agent that is not installed here, or a site code map or EHR declaration that is wrong,
    fails here, at startup; an agent whose providers cannot be built never does."""
    found = discover(agents_paths)
    only = settings.enabled_agents()  # a per-agent image serves just its agent
    missing = only - {agent.id for agent in found.agents}
    if missing:
        raise MendariError(f"MENDARI_AGENTS: agents not installed here: {sorted(missing)}")
    # The newest version of every agent found, served or not.
    installed = newest(found.agents)
    agents = {
        agent_id: agent for agent_id, agent in installed.items() if not only or agent_id in only
    }
    # The site code maps, per organization (LP-23i): unset, no code is translated. Anything wrong
    # in them, or a translation into a code no agent found here declares (served or not, so one
    # setting serves every per-agent image), fails here, at startup, naming the organization.
    site_maps = site_codes(installed.values(), signed_in=sign_in is not None)
    # What each registered EHR does not offer, declared per FHIR base (MENDARI_EHR_DECLARATIONS):
    # unset, every source is read and a refused one abstains. A base off the allow-list, not
    # registered for its organization, or a type no agent found here may read its list without,
    # fails here, at startup, naming the base.
    declarations = ehr_declarations(
        installed.values(), signed_in=sign_in is not None, ehrs=ehrs, cds=cds
    )
    # Every CodeSystem and NamingSystem the served agents need. An agent whose terminology cannot
    # be built is reported in /api/health (`invalid`) and served without it.
    terms, terminology_problems = Terminology.serving(agents.values())
    # Every served agent is built once, at start-up (below), never in a request (LP-16d): `built`
    # holds its Decision, or `unbuildable` why it could not be built, which each use raises again
    # and nothing builds again. Its deployment is recorded on its first use (`recorded`).
    built: dict[str, Decision] = {}
    unbuildable: dict[str, MendariError] = {}
    recorded: set[str] = set()
    overrides = dict(providers or {})

    # An organization's promoted agent store versions (LP-20h): read through `promoted_source`,
    # which the store sets when it is on, per organization and kept `HOLD_SECONDS` (a promotion
    # or retirement here clears it at once). Never another organization's.
    promoted_source: list[Callable[[str], Promoted]] = []
    promoted_cache: dict[str, tuple[float, int, Promoted]] = {}
    promoted_generation = [0]

    def forget_promoted() -> None:
        promoted_generation[0] += 1
        promoted_cache.clear()

    def promoted_of(org: str) -> Promoted:
        """`org`'s promoted versions, those served and those left out together, never an id
        this deployment serves from disk (which a store version never replaces). Kept only when
        no promotion or retirement came while they were read, so that what was left out is
        always told of the versions served: a read that a promotion overtook is not kept."""
        now = clock.monotonic()
        cached = promoted_cache.get(org)
        if cached is not None and now - cached[0] < HOLD_SECONDS:
            return cached[2]
        generation = promoted_generation[0]
        read = promoted_source[0](org)
        found = Promoted(
            {agent_id: kept for agent_id, kept in read.served.items() if agent_id not in agents},
            tuple(agent_id for agent_id in read.left_out if agent_id not in agents),
        )
        if generation == promoted_generation[0]:
            promoted_cache[org] = (now, generation, found)
        return found

    def promoted_here() -> dict[str, tuple[Agent, str, bool]]:
        """The caller's organization's promoted versions, agent id -> (agent, promotion id,
        whether it may automate); none without the store or without an organization."""
        if not promoted_source:
            return {}
        try:
            org = tenancy.current()
        except NoOrganization:
            return {}
        if org is None:
            return {}
        return promoted_of(org).served

    def left_out_of(org: str) -> tuple[str, ...]:
        """The agent ids of `org`'s promoted versions that did not load and are not served
        (ADR-0034), read as `promoted_here` reads the versions served: the System view's Agents
        check names them. None without the store."""
        if not promoted_source:
            return ()
        return promoted_of(org).left_out

    def served_here() -> dict[str, Agent]:
        """The agents this request may use: those read from disk at start-up, for everyone, and
        its organization's promoted store versions (LP-20h)."""
        promoted = promoted_here()
        if not promoted:
            return agents
        return {**{agent_id: served[0] for agent_id, served in promoted.items()}, **agents}

    def agent_or_404(agent_id: str) -> Agent:
        agent = agents.get(agent_id)
        if agent is None:
            served = promoted_here().get(agent_id)
            agent = None if served is None else served[0]
        if agent is None:
            raise AgentNotFoundError("no such agent")
        return agent

    skipped_settings: dict[str, list[str]] = {}
    fallbacks = {agent_id: dict(slots) for agent_id, slots in (default_providers or {}).items()}
    # Settings that apply to no served agent (an unknown slot, an agent not served): reported in
    # /api/health and the startup log, never a failed start (instances share one setting).
    unused_settings = sorted(
        f"{key}={variant}"
        for key, variant in overrides.items()
        if not any(
            applies_to(
                key, agent.id, agent.manifest.providers, named_only=agent.named_settings_only
            )
            for agent in agents.values()
        )
    )
    if unused_settings:
        providers_logger.warning(
            "provider settings that apply to no served agent: %s", ", ".join(unused_settings)
        )
    # ...and those no served agent takes at all (above, or a variant no agent with the slot has):
    # what `mendari serve --provider` refuses when typed.
    taken: set[str] = set()
    for agent in agents.values():
        agent_slots = {slot: set(spec.variants) for slot, spec in agent.manifest.providers.items()}
        chosen = providers_for(
            agent.id, agent_slots, overrides, named_only=agent.named_settings_only
        )[0]
        for key, variant in overrides.items():
            slot = key.rpartition(":")[2]
            if chosen.get(slot) == variant and applies_to(
                key, agent.id, agent_slots, named_only=agent.named_settings_only
            ):
                taken.add(key)
    not_taken = sorted(f"{key}={variant}" for key, variant in overrides.items() if key not in taken)

    def variants_for(agent: Agent) -> tuple[dict[str, str], list[str]]:
        """The variants the deployment chose for this agent's slots (the rest run the agent's
        default), and the settings that name the agent but cannot apply. An agent from a store
        takes only settings that name it, never the defaults (it spends only where the owner
        said: `Agent.named_settings_only`)."""
        slots = {slot: set(spec.variants) for slot, spec in agent.manifest.providers.items()}
        only_named = agent.named_settings_only
        chosen, skipped = providers_for(agent.id, slots, overrides, named_only=only_named)
        if only_named:
            return chosen, skipped
        for slot, variant in fallbacks.get(agent.id, {}).items():
            if slot not in chosen and variant in slots.get(slot, ()):
                chosen[slot] = variant
        return chosen, skipped

    # Say once, at startup, which slots the defaults turn on: ids and variant names only.
    filled = []
    for agent in agents.values():
        chosen = variants_for(agent)[0]
        named = providers_for(
            agent.id,
            {s: set(v.variants) for s, v in agent.manifest.providers.items()},
            overrides,
            named_only=agent.named_settings_only,
        )[0]
        filled += [f"{agent.id} {slot}={chosen[slot]}" for slot in sorted(set(chosen) - set(named))]
    if filled:
        level = logging.INFO if phi.mode == "off" else logging.WARNING
        providers_logger.log(level, "the provider defaults run %s", ", ".join(sorted(filled)))

    def caller() -> bool:
        # A work slot also admits evaluations, draft tests and connection checks. Only
        # matched caller routes can use these controls, including each order of a hook.
        return security_log.request_route() in DECIDES and (
            status_org is None or (tenancy.current() or tenancy.DEFAULT_ORG) != status_org
        )

    is_caller = caller if draw_pool is not None or circuits is not None else None

    def build(agent: Agent) -> Decision:
        """The agent bound to the providers the deployment chose for it (at start-up only)."""
        chosen, skipped = variants_for(agent)
        if skipped:
            skipped_settings[agent.id] = skipped
        try:
            return Decision(
                agent,
                providers=chosen,
                store=store,
                budget=budget,
                fhir_validation=validation,
                governance_source=approved_override,
                hold_source=held,
                origin_approval=registry_approved,
                recall_source=recall_watch.held,
                deadline_s=deadline_s,
                site_codes=site_maps,
                canned_cap=sign_in is not None,  # canned answers never automate with sign-in
                connection_source=connection_for,
                _draws=draw_pool,
                _circuits=circuits,
                _caller=is_caller,
            )
        except MendariError:
            raise
        except Exception as error:  # the agent's content: named by type, never a 500
            problem = f"its providers could not be built ({type(error).__name__})"
            raise AgentValidationError(agent.id, [problem]) from None

    # A promoted store version's Decision (LP-20h): built on its first use in this process,
    # under a lock of its own (a request that arrives while it is built waits for that build and
    # never starts a second), kept by digest and promotion; health never waits on it.
    store_built: dict[tuple[str, str], Decision] = {}
    store_building: dict[tuple[str, str], threading.Lock] = {}
    store_lock = threading.Lock()

    def store_decision(agent: Agent, promotion: str, automate: bool) -> Decision:
        """A promoted version's Decision. One promoted to recommend only (`automate` false)
        never automates, as under a hold (policy only lowers automation). A version that was
        pulled from a registry (origin `hub`) is held to what every agent from a registry is:
        it never automates until its organization approves its digest, nor while its registry
        recalls it (`Decision._origin_holds`)."""
        key = (agent.digest, promotion)

        def held_or_recommending(served: Agent) -> str | None:
            recommending = None if automate else f"promoted to recommend only ({promotion})"
            return "; ".join(filter(None, [held(served), recommending])) or None

        found = store_built.get(key)
        if found is not None:
            return found
        with store_lock:
            building = store_building.setdefault(key, threading.Lock())
        try:
            with building:
                found = store_built.get(key)
                if found is None:
                    chosen, _ = variants_for(agent)
                    try:
                        found = Decision(
                            agent,
                            providers=chosen,
                            store=store,
                            budget=budget,
                            fhir_validation=validation,
                            governance_source=approved_override,
                            hold_source=held_or_recommending,
                            origin_approval=registry_approved,
                            recall_source=recall_watch.held,
                            deadline_s=deadline_s,
                            site_codes=site_maps,
                            promotion=promotion,
                            canned_cap=sign_in is not None,
                            connection_source=connection_for,
                            _draws=draw_pool,
                            _circuits=circuits,
                            _caller=is_caller,
                        )
                    except MendariError:
                        raise
                    except Exception as error:  # the agent's content: named by type, never a 500
                        problem = f"its providers could not be built ({type(error).__name__})"
                        raise AgentValidationError(agent.id, [problem]) from None
                    with store_lock:
                        if len(store_built) >= STORE_BUILT_MAX:
                            store_built.pop(next(iter(store_built)))
                        store_built[key] = found
        finally:
            with store_lock:
                store_building.pop(key, None)
        return found

    def decision_for(agent_id: str) -> Decision:
        """A served agent's Decision, built at start-up. Its first use records the deployment, once
        per process (concurrent first uses: `record_deployment` keeps one row), with no lock
        /api/health could wait on. An agent that could not be built raises why on every use. An
        organization's promoted store version is built on its first use (LP-20h)."""
        if agent_id not in agents:
            served = promoted_here().get(agent_id)
            if served is not None:
                return store_decision(*served)
        agent = agent_or_404(agent_id)
        if agent.id in unbuildable:
            raise _again(unbuildable[agent.id])
        decision = built[agent.id]
        if agent.id not in recorded:
            environment, release = settings.deployment_place()
            store.record_deployment(
                environment=environment,
                release=release,
                agent_id=agent.id,
                agent_version=agent.version,
                agent_digest=agent.digest,
                providers={slot: info.variant for slot, info in decision.provider_info.items()},
            )
            recorded.add(agent.id)
        return decision

    def question_labels(agent_id: str, question: str) -> list[str] | None:
        """An installed agent's labels for one of its questions (None: not installed, or no such
        question), for decisions whose record has no answer to check a label against. Installed,
        not only served: a per-agent instance can share a database with other agents' decisions."""
        agent = installed.get(agent_id)
        if agent is None or question not in agent.manifest.questions:
            return None
        return agent.manifest.labels(question)

    # Automation holds (`AuditStore.hold_automation`), read per decision and kept a few seconds:
    # a hold set on another instance takes effect within HOLD_SECONDS, one set here at once.
    hold_cache: dict[tuple[str, str, str], tuple[float, str | None]] = {}
    # The recalls of the registries the served agents came from, read in the background (LP-18e).
    recall_watch = RecallWatch(agents.values(), background=recall_background)
    hold_generation = [0]  # bumped by every hold set or lifted here: older look-ups are not kept

    def forget_holds() -> None:
        hold_generation[0] += 1
        hold_cache.clear()

    def held(agent: Agent) -> str | None:
        """Why automation is held for this agent in the caller's organization now, or None."""
        org = tenancy.current() or tenancy.DEFAULT_ORG
        key = (org, agent.id, agent.digest)
        now = clock.monotonic()
        cached = hold_cache.get(key)
        if cached is not None and now - cached[0] < HOLD_SECONDS:
            return cached[1]
        generation = hold_generation[0]
        hold = store.hold_for(agent.id, agent.digest, org)
        reason = None if hold is None else f"hold {hold['id']}"
        if generation == hold_generation[0]:  # no hold set or lifted here while it was read
            hold_cache[key] = (now, reason)
        return reason

    def registry_approved(agent: Agent) -> bool:
        """Whether the caller's organization approved exactly this pulled agent (LP-18d)."""
        return store.registry_approval(agent.id, agent.digest) is not None

    def approved_override(agent: Agent) -> ApprovedOverride | None:
        """The organization's approval in force for exactly this agent, as the runtime override,
        with the approval's id, which a decision's write reads again under the lock (ADR-0037)."""
        approval = store.active_approval(agent.id, agent.digest)
        if approval is None:
            return None
        override = GovernanceOverride(
            approved_by=approval["approver"], reference=approval["reference"]
        )
        return ApprovedOverride(override=override, approval_id=str(approval["id"]))

    # Start-up builds every served agent, so /api/health reads what it found and builds nothing.
    # An agent whose providers cannot be built is listed there with the agents that did not load;
    # it never stops the start, nor turns health into an error for every other agent.
    for agent_id in sorted(agents):
        try:
            built[agent_id] = build(agents[agent_id])
        except Unavailable:
            raise
        except MendariError as error:
            unbuildable[agent_id] = error
    health_providers = {
        agent_id: {slot: info.variant for slot, info in decision.provider_info.items()}
        for agent_id, decision in built.items()
    }
    # The model each slot runs (an LLM's from its setting): monitoring compares a
    # benchmark only with the models it measured.
    running_models = {
        agent_id: {slot: info.model for slot, info in decision.provider_info.items()}
        for agent_id, decision in built.items()
    }
    health_without_model = {
        agent_id: slots
        for agent_id, running in health_providers.items()
        if (slots := slots_without_model(agents[agent_id], running))
    }
    health_unbuilt = {agent_id: str(error) for agent_id, error in unbuildable.items()}
    # Every agent that did not load, get its terminology or build: signed-in health lists them,
    # and readiness says `degraded` while there is one (`none` when no agent is built).
    health_invalid = {**found.problems, **terminology_problems, **health_unbuilt}
    readiness = Readiness(
        store.ping,
        agents_state(built=len(built), problems=len(health_invalid)),
        refused=lambda: store.writes_refused,
    )
    # An owned served agent whose provider configs, prefetch or wording templates `mendari validate`
    # refuses (`Agent.warnings`): it loads and serves what builds, and says so once here and in
    # /api/health.
    health_agent_warnings = {
        agent_id: list(agents[agent_id].warnings)
        for agent_id in sorted(agents)
        if agents[agent_id].warnings
    }
    for agent_id, warnings in health_agent_warnings.items():
        providers_logger.warning(
            "%s loads with problems (provider configs, prefetch or wording templates) that "
            "mendari validate refuses: %s",
            agents[agent_id].ref,
            "; ".join(warnings),
        )

    def local_datasets(agent: Agent) -> dict[str, Path]:
        if datasets_dir is None or not datasets_dir.is_dir():
            return {}
        return {
            path.stem: path
            for path in sorted(datasets_dir.glob("*.jsonl"))
            if _labels_questions_of(path, agent)
        }

    def dataset_for(agent: Agent, name: str) -> Dataset:
        if name in agent.manifest.evaluation.datasets:
            return declared_dataset(agent, name)
        path = local_datasets(agent).get(name)
        if not _DATASET_NAME.match(name) or path is None:
            raise AgentNotFoundError("unknown dataset")
        return load_dataset(path)

    return Serving(
        agents=agents,
        installed_by_digest={a.digest: a for a in found.agents if a.id in agents},
        site_maps=site_maps,
        declarations=declarations,
        terms=terms,
        built=built,
        promoted_source=promoted_source,
        forget_promoted=forget_promoted,
        promoted_here=promoted_here,
        left_out_of=left_out_of,
        served_here=served_here,
        agent_or_404=agent_or_404,
        variants_for=variants_for,
        store_lock=store_lock,
        store_decision=store_decision,
        decision_for=decision_for,
        question_labels=question_labels,
        recall_watch=recall_watch,
        forget_holds=forget_holds,
        readiness=readiness,
        local_datasets=local_datasets,
        dataset_for=dataset_for,
        health_providers=health_providers,
        running_models=running_models,
        health_without_model=health_without_model,
        health_invalid=health_invalid,
        health_agent_warnings=health_agent_warnings,
        skipped_settings=skipped_settings,
        unused_settings=unused_settings,
        not_taken=not_taken,
    )


def agent_providers_for(
    serving: Serving,
    kept_store: AgentStore | None,
    *,
    deadline_s: float,
    connection_for: Callable[[str], Connection | None],
) -> Callable[[str, str], tuple[Agent, list[AgentProvider]] | None]:
    """`agent_providers`, which the connection routes read (`server/connection_routes.py`): an
    agent an organization is served or holds in its store (`kept_store`; None: no agent store
    here), with the `agent` variants it runs."""
    agents, built, promoted_here = serving.agents, serving.built, serving.promoted_here
    store_decision, variants_for = serving.store_decision, serving.variants_for

    def draft_decision(agent: Agent) -> Decision:
        """A Decision for a store version that is not served, to read where its `agent`
        variants' answers would come from and to check its connection: no store, no budget,
        its own policy."""
        return Decision(
            agent,
            providers=variants_for(agent)[0],
            deadline_s=deadline_s,
            origin_cap=False,
            connection_source=connection_for,
        )

    def agent_providers(org: str, agent_id: str) -> tuple[Agent, list[AgentProvider]] | None:
        """An agent `org` is served (from the deployment's files, or a version of its store it
        promoted) or holds in its store as a draft, with the `agent` variants it runs; None for
        any other, another organization's included. An agent that could not be built has none."""
        if agent_id in agents:
            decided = built.get(agent_id)
            return agents[agent_id], [] if decided is None else decided.agent_providers()
        served = promoted_here().get(agent_id)
        try:
            if served is not None:
                return served[0], store_decision(*served).agent_providers()
            if kept_store is not None:
                for row in kept_store.versions(org, agent_id):
                    if row["state"] in ("draft", "retired"):
                        agent = kept_store.load(org, row["digest"])
                        return agent, draft_decision(agent).agent_providers()
        except Unavailable:
            raise
        except MendariError:
            return None  # a version that no longer loads or builds: not one to connect
        return None

    return agent_providers


def _labels_questions_of(path: Path, agent: Agent) -> bool:
    """A local dataset is offered to the agent whose questions its first record labels."""
    try:
        with path.open(encoding="utf-8") as handle:
            first = json.loads(handle.readline() or "null")
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return False
    labels = first.get("labels") if isinstance(first, dict) else None
    return (
        isinstance(labels, dict) and bool(labels) and set(labels) <= set(agent.manifest.questions)
    )
