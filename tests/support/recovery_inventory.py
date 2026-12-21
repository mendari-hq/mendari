# SPDX-License-Identifier: Apache-2.0
"""What recovery does with each thing Mendari changes (ADR-0040, "Which changes must survive").

One entry for every operation of the product, by surface (`SURFACES`): an event kind either chain
holds, a route that changes anything, a store method that chains (a direct store call), a table a
method writes without chaining, a command, a scheduled job, and a module that calls another system.
`tests/test_recovery_inventory.py` reads the same operations from the code and requires exactly
these, so a new path without a class fails.

Of this, what `ERASED` names is built (ADR-0042, `core/recovery/lane.py`), where a deployment
enrols. Nothing else is, and no class says it is. An entry says what the
recovery of ADR-0040 owes the operation when the restored copy is older than it. Each has one class:

- `intent`: a durable intent precedes it, for the `facts` it protects (rows of ADR-0040's table);
- `invalidated`: every row of its kind is ended by a restore, whichever the copy holds;
- `derived`: rebuilt from a source that is verified apart, named in `why`;
- `excluded`: nothing to do, for a `reason` (`REASONS`). The test checks each where the code can
  show it: a command or a route that reads, a command or a module that is outside, a count's table.
  That a lost record or a lost grant is harmless, and what a shell job or a route that is outside
  does, is said here and not checked.

Where an operation does several things, its class is the strictest of them: one that can narrow a
right is an intent even where it can also widen one. A route's class is its own change's: the key a
request spends is written by `core/idempotency.py`, whose writes are entries of their own."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Final

# The protected facts, a row each of ADR-0040's table, in its order.
ERASED: Final = "erased"
RIGHTS: Final = "rights"
SESSIONS: Final = "sessions"
STOPS: Final = "stops"
REVIEWS: Final = "reviews"
SPENT: Final = "spent"
FACTS: Final = {
    ERASED: "Input erased or purged, note erased, written items erased or round closed",
    RIGHTS: "Key revoked, rotated or shortened, client revoked or its key set replaced",
    SESSIONS: "Ended sessions, one-time assertions, tokens and external credentials",
    STOPS: "Holds, revoked risk and registry approvals, recalled or withdrawn versions",
    REVIEWS: "Reviews and text or action releases and denials",
    SPENT: "Keyed request, proposal, start, receipt and delivery",
}

READS: Final = "reads"
GRANTS: Final = "grants"
LOST: Final = "lost"
COUNTS: Final = "counts"
OUTSIDE: Final = "outside"
REASONS: Final = {
    READS: "it changes no store: it names no method that writes one",
    GRANTS: "it only widens what is allowed: lost, it leaves less allowed or asks a person again",
    LOST: "a record that neither allows nor stops anything: lost with the cut, and counted as loss",
    COUNTS: "a count, a limit or a run's own bookkeeping: it starts again",
    OUTSIDE: "it changes no store here and sends no alert: it writes this machine's files, reads a "
    "source, asks a model for an evaluation, or asks another deployment, whose own routes are here",
}


@dataclass(frozen=True)
class Classified:
    kind: str  # intent, invalidated, derived or excluded
    facts: tuple[str, ...] = ()
    reason: str = ""
    why: str = ""

    def __post_init__(self) -> None:
        good = {
            "intent": bool(self.facts) and set(self.facts) <= FACTS.keys() and not self.reason,
            "invalidated": not self.facts and not self.reason and bool(self.why),
            "derived": not self.facts and not self.reason and bool(self.why),
            "excluded": not self.facts and self.reason in REASONS,
        }
        if not good.get(self.kind, False):
            raise ValueError(f"not a class: {self}")


def intent(*facts: str) -> Classified:
    return Classified("intent", facts=facts)


def excluded(reason: str) -> Classified:
    return Classified("excluded", reason=reason)


def derived(source: str) -> Classified:
    return Classified("derived", why=source)


SIGN_INS = Classified(
    "invalidated", why="a restore ends every sign-in, launch, pending flow and OAuth token"
)
SERVING = derived(
    "the agents it serves, recorded again; what it is asked is a route, classified here"
)
MIGRATED = derived("the release's own migrations, run again on the restored copy")
OLD_LOG = Classified(
    "invalidated", why="a restore opens a fresh log, its name reserved outside the database first"
)
LEAVES = derived("the chain's events, verified, from which a fresh log's leaves are built")
CHECKPOINT = derived(
    "the verified chain: recovery signs a fresh one, checked against those kept out"
)
PROVIDER = derived("the identity provider's claims, at the person's next sign-in")
SERVED = derived("the agents and the release the recovered server serves, recorded at first sight")
SETTINGS = derived("the deployment's configuration, read again when the store opens")
NEEDED = derived(
    "the versions' rows, which say the files still needed: the next run frees the rest"
)
ARCHIVED = derived("the archive's own locked objects, read again by the next export")

SURFACES: Final = ("event", "route", "store", "unchained", "command", "job", "outbound")
INVENTORY: dict[str, Classified] = {}


def _add(surface: str, found: Classified, names: str) -> None:
    """One class for each name, a line each: `surface name`. A name is classified once."""
    for name in filter(None, (line.strip() for line in names.splitlines())):
        key = f"{surface} {name}"
        if key in INVENTORY:
            raise ValueError(f"classified twice: {key}")
        INVENTORY[key] = found


# -- the events of both chains --------------------------------------------------------------------
_add(
    "event",
    intent(ERASED),
    """
    engine input.erased
    engine input.purged
    engine note.erased
    engine retention.purged
    engine written.erased
    engine written.round_closed
    """,
)
_add(
    "event",
    intent(RIGHTS),
    """
    engine client.keys_replaced
    engine client.revoked
    engine invitation.accepted
    engine invitation.revoked
    engine key.revoked
    engine key.rotated
    engine membership.removed
    engine membership.roles_changed
    engine store_key.revoked
    registry key.revoked
    registry namespace.publisher_type_set
    registry site.closed
    registry site.key_revoked
    registry token.revoked
    """,
)
_add(
    "event",
    intent(SESSIONS),
    """
    engine sessions.ended
    registry site.ticket_reported
    registry site.ticket_withdrawn
    """,
)
_add(
    "event",
    intent(STOPS),
    """
    engine agent_connection.cleared
    engine agent_connection.set
    engine automation.held
    engine governance.revoked
    engine phi.rotated
    engine registry_agent.revoked
    engine store_version.retired
    engine store_version.withdrawn
    registry agent.deleted
    registry agent.recalled
    registry agent.reviewed
    """,
)
_add(
    "event",
    intent(REVIEWS),
    """
    engine action.resolved
    engine output.held
    engine output.resolved
    engine review.resolved
    """,
)
_add(
    "event",
    intent(SPENT),
    """
    engine action.effected
    engine action.proposed
    engine action.started
    engine decision.created
    engine store_job.created
    """,
)
_add("event", OLD_LOG, "engine log.reopened")
_add("event", SERVED, "engine deployment.recorded")
_add("event", SETTINGS, "engine input_hash.epoch")
_add("event", PROVIDER, "engine user.recorded")
_add(
    "event",
    derived("the registry's checked rows: a fresh log states each publication and withdrawal once"),
    """
    registry agent.published
    registry agent.yanked
    """,
)
_add(
    "event",
    excluded(GRANTS),
    """
    engine access.handled
    engine access.requested
    engine agent_connection.origin_allowed
    engine automation.lifted
    engine client.registered
    engine governance.approved
    engine invitation.created
    engine key.created
    engine membership.bound
    engine membership.created
    engine notice.acknowledged
    engine organization.created
    engine registry_agent.approved
    engine store_key.added
    engine store_version.promoted
    registry agent.accepted
    registry key.added
    registry namespace.approved
    registry namespace.claimed
    registry namespace.created
    registry namespace.refused
    registry site.correction_opened
    registry site.key_added
    registry site.refused
    registry site.registered
    registry site.ticket_issued
    registry site.verified
    registry token.issued
    """,
)
_add(
    "event",
    excluded(LOST),
    """
    engine card.feedback
    engine eval.recorded
    engine feedback.recorded
    engine input.read
    engine outcome.recorded
    engine store_dataset.created
    engine store_dataset.proposal_accepted
    engine store_dataset.proposal_dismissed
    engine store_version.created
    engine written.assigned
    engine written.graded
    engine written.item_read
    engine written.round_created
    registry agent.submitted
    registry evaluation.published
    registry evaluation.superseded
    registry report.shared
    """,
)

# -- the store methods that chain (a direct store call takes the same class as its route) ---------
_add(
    "store",
    intent(ERASED),
    """
    core.audit._retention:_Retention.erase_again
    core.audit._retention:_Retention.erase_input
    core.audit._retention:_Retention.erase_later_notes
    core.audit._retention:_Retention.erase_note
    core.audit._retention:_Retention.purge
    core.audit._retention:_Retention.purge_inputs
    core.audit._retention:_Retention.purge_notes
    core.audit._retention:_Retention.purge_written
    core.written:WrittenStore.close
    """,
)
_add(
    "store",
    intent(RIGHTS),
    """
    core.agent_store:AgentStore.revoke_key
    core.audit._accounts:_Accounts.accept_invitation
    core.audit._accounts:_Accounts.bootstrap
    core.audit._accounts:_Accounts.first_administrator
    core.audit._accounts:_Accounts.remove_membership
    core.audit._accounts:_Accounts.revoke_invitation
    core.audit._accounts:_Accounts.set_membership_roles
    core.audit._machines:_Machines.replace_client_keys
    core.audit._machines:_Machines.revoke_api_key
    core.audit._machines:_Machines.revoke_client
    core.audit._machines:_Machines.rotate_api_key
    hub.registry:RegistryStore.revoke_key
    hub.registry:RegistryStore.revoke_token
    hub.registry:RegistryStore.set_publisher_type
    hub.sites:SiteStore.close_site
    hub.sites:SiteStore.revoke_site_key
    """,
)
_add(
    "store",
    intent(SESSIONS),
    """
    core.audit._sessions:_Sessions.end_sessions
    hub.site_reports:SiteReportStore.accept_submission
    hub.sites:SiteStore.request_ticket
    hub.sites:SiteStore.withdraw_ticket
    """,
)
_add(
    "store",
    intent(STOPS),
    """
    core.agent_store:AgentStore.promote
    core.agent_store:AgentStore.retire
    core.agent_store:AgentStore.withdraw
    core.audit._governance:_Governance.hold_automation
    core.audit._governance:_Governance.revoke_approval
    core.audit._governance:_Governance.revoke_registry_approval
    core.audit._rotation:_Rotation._apply_inputs
    core.audit._rotation:_Rotation._rotate_connections
    core.audit._rotation:_Rotation._rotate_datasets
    core.audit._rotation:_Rotation._rotate_notes
    core.audit._rotation:_Rotation._rotate_written
    core.connections:ConnectionStore.clear
    core.connections:ConnectionStore.set
    hub.registry:RegistryStore.delete
    hub.registry:RegistryStore.recall
    hub.registry:RegistryStore.review
    """,
)
_add("store", intent(REVIEWS), "core.audit._review:_Review.resolve_review")
_add(
    "store",
    intent(REVIEWS, SPENT),
    """
    core.audit._decisions:_Decisions.record
    core.audit._review:_Review.propose_action
    """,
)
_add(
    "store",
    intent(SPENT),
    """
    core.audit._review:_Review.record_receipt
    core.audit._review:_Review.start_action
    evals.store_jobs:JobStore._finish
    evals.store_jobs:JobStore.create
    """,
)
_add("store", OLD_LOG, "core.audit._log:_Log.reopen_log")
_add("store", SERVED, "core.audit._operations:_Operations.record_deployment")
_add("store", PROVIDER, "core.audit._accounts:_Accounts.record_user")
_add(
    "store",
    derived("the registry's checked rows, from which the migration states what was published"),
    "hub.registry:_attest",
)
_add(
    "store",
    excluded(GRANTS),
    """
    core.agent_store:AgentStore.add_key
    core.audit._accounts:_Accounts._organization
    core.audit._accounts:_Accounts.add_membership
    core.audit._accounts:_Accounts.bind_pending
    core.audit._accounts:_Accounts.create_invitation
    core.audit._accounts:_Accounts.handle_access_request
    core.audit._accounts:_Accounts.request_access
    core.audit._governance:_Governance.acknowledge_notice
    core.audit._governance:_Governance.approve_automation
    core.audit._governance:_Governance.approve_registry_agent
    core.audit._governance:_Governance.lift_hold
    core.audit._machines:_Machines.create_api_key
    core.audit._machines:_Machines.register_client
    hub.registry:RegistryStore.add_key
    hub.registry:RegistryStore.claim
    hub.registry:RegistryStore.countersign
    hub.registry:RegistryStore.create_namespace
    hub.registry:RegistryStore.decide_claim
    hub.registry:RegistryStore.mint_token
    hub.sites:SiteStore.add_site_key
    hub.sites:SiteStore.decide_site
    hub.sites:SiteStore.register_site
    """,
)
_add(
    "store",
    excluded(LOST),
    """
    core.agent_store:AgentStore._insert
    core.agent_store:AgentStore.add_dataset
    core.agent_store:AgentStore.decide_proposal
    core.audit._decisions:_Decisions.chain_input_reads
    core.audit._decisions:_Decisions.reveal_inputs
    core.audit._feedback:_Feedback.record_card_feedback
    core.audit._feedback:_Feedback.record_feedback
    core.audit._reports:_Reports.save_report
    core.audit._review:_Review.record_outcome
    core.written:WrittenStore._assign_part
    core.written:WrittenStore.create_round
    core.written:WrittenStore.next_item
    core.written:WrittenStore.record_grades
    hub.evaluations:EvaluationStore.publish_evaluation
    hub.registry:RegistryStore.publish
    """,
)

# -- the tables written without an event, each with the method that writes it ----------------------
_add(
    "unchained",
    intent(SPENT),
    """
    core.agent_store:AgentStore.add_part hub_idempotency
    core.agent_store:AgentStore.add_part idempotency_keys
    core.agent_store:AgentStore.begin_upload hub_idempotency
    core.agent_store:AgentStore.begin_upload idempotency_keys
    core.agent_store:OrgPins._compare idempotency_keys
    core.agent_store:PullReservation.bind idempotency_keys
    core.audit._operations:_Operations.record_alert alert_deliveries
    core.audit._operations:_Operations.update_alert alert_deliveries
    core.idempotency:IdempotencyKeys._ended hub_idempotency
    core.idempotency:IdempotencyKeys._ended idempotency_keys
    core.idempotency:IdempotencyKeys.acknowledge idempotency_keys
    core.idempotency:IdempotencyKeys.bind_evaluation idempotency_keys
    core.idempotency:IdempotencyKeys.reserve hub_idempotency
    core.idempotency:IdempotencyKeys.reserve hub_idempotency_parts
    core.idempotency:IdempotencyKeys.reserve idempotency_keys
    core.idempotency:IdempotencyKeys.reserve idempotency_parts
    core.idempotency:IdempotencyKeys.take_over hub_idempotency
    core.idempotency:IdempotencyKeys.take_over idempotency_keys
    core.upload_lease:Lease.reject idempotency_keys
    core.upload_lease:reserve idempotency_keys
    evals.store_jobs:JobStore._attach idempotency_keys
    evals.store_jobs:JobStore._fail idempotency_keys
    evals.store_jobs:JobStore._fail store_jobs
    evals.store_jobs:JobStore._keep idempotency_keys
    evals.store_jobs:JobStore._keep store_jobs
    evals.store_jobs:JobStore._release store_jobs
    evals.store_jobs:JobStore._release_step idempotency_keys
    evals.store_jobs:JobStore._release_step store_jobs
    evals.store_jobs:JobStore.advance idempotency_keys
    evals.store_jobs:JobStore.advance store_jobs
    server.store_tests:_write idempotency_keys
    """,
)
_add(
    "unchained",
    intent(ERASED),
    """
    core.written:WrittenStore.close_again settings
    core.written:WrittenStore.close_again written_rounds
    """,
)
_add(
    "unchained",
    intent(SESSIONS),
    "core.audit._sessions:_Sessions.smart_claim smart_sessions",
)
_add(
    "unchained",
    intent(STOPS),
    """
    core.agent_store:OrgPins._compare settings
    core.agent_store:OrgPins._compare store_pins
    core.audit._rotation:_Rotation.rotate_phi settings
    """,
)
_add(
    "unchained",
    SIGN_INS,
    """
    core.audit._machines:_Machines.issue_token oauth_tokens
    core.audit._retention:_Retention.purge_access oauth_tokens
    core.audit._retention:_Retention.purge_access smart_sessions
    core.audit._sessions:_Sessions.smart_delete smart_sessions
    core.audit._sessions:_Sessions.smart_put smart_sessions
    core.audit._sessions:_Sessions.smart_read smart_sessions
    core.audit._sessions:_Sessions.smart_replace smart_sessions
    core.audit._sessions:_Sessions.smart_take smart_sessions
    core.audit._sessions:_Sessions.smart_touch smart_sessions
    """,
)
_add(
    "unchained",
    LEAVES,
    """
    core.log.integrator:Integrator._tried hub_log_heads
    core.log.integrator:Integrator._tried hub_log_leaves
    core.log.integrator:Integrator._tried hub_log_tiles
    core.log.integrator:Integrator._tried hub_log_walked
    core.log.integrator:Integrator._tried hub_meta
    core.log.integrator:Integrator._tried log_heads
    core.log.integrator:Integrator._tried log_leaves
    core.log.integrator:Integrator._tried log_tiles
    core.log.integrator:Integrator._tried log_walked
    core.log.integrator:Integrator._tried settings
    """,
)
_add(
    "unchained",
    CHECKPOINT,
    """
    core.audit._verify:_Verification.record_checkpoint audit_checkpoints
    core.audit._verify:_Verification.record_checkpoint checkpoint_statements
    """,
)
_add("unchained", PROVIDER, "core.audit._accounts:_Accounts._kept_current users")
_add("unchained", SETTINGS, "core.audit._base:_Base._protected settings")
_add(
    "unchained",
    ARCHIVED,
    """
    core.log.archive_checks:Memory.doubt settings
    core.log.archive_checks:Memory.remember settings
    core.log.archive_session:project settings
    """,
)
_add(
    "unchained",
    SERVED,
    "core.audit._operations:_Operations.capability_since capability_versions",
)
_add(
    "unchained",
    derived(
        "the job's creation time, which the next sweep reads again: it fails the job again, "
        "and an advance before it finds the job as the copy left it"
    ),
    """
    core.agent_store:AgentStore.end_idle_jobs store_jobs
    """,
)
_add(
    "unchained",
    derived(
        "the chain's erased and purged inputs, replayed on the restored copy: the next sweep "
        "opens each dataset again and erases the ones that hold such an input"
    ),
    """
    core.agent_store:AgentStore.erase_datasets store_datasets
    """,
)
_add(
    "unchained",
    derived("the invitation's own times, which the next sweep reads again"),
    """
    core.audit._retention:_Retention.erase_invitation_addresses invitations
    """,
)
_add(
    "unchained",
    NEEDED,
    """
    core.agent_store:AgentStore.purge store_files
    hub.registry:RegistryStore.purge_archives hub_archives
    """,
)
_add(
    "unchained",
    excluded(GRANTS),
    """
    core.idempotency:IdempotencyKeys.forget hub_idempotency
    core.idempotency:IdempotencyKeys.forget hub_idempotency_parts
    core.idempotency:IdempotencyKeys.forget idempotency_keys
    core.idempotency:IdempotencyKeys.forget idempotency_parts
    core.idempotency:IdempotencyKeys.purge hub_idempotency
    core.idempotency:IdempotencyKeys.purge hub_idempotency_parts
    core.idempotency:IdempotencyKeys.purge idempotency_keys
    core.idempotency:IdempotencyKeys.purge idempotency_parts
    core.upload_lease:Lease.release idempotency_keys
    hub.sites:SiteStore._forget_nonces hub_site_nonces
    """,
)
_add(
    "unchained",
    excluded(LOST),
    """
    core.agent_store:AgentStore._keep_files store_files
    core.agent_store:AgentStore.add_part store_upload_parts
    core.agent_store:AgentStore.begin_upload store_upload_parts
    core.agent_store:AgentStore.begin_upload store_uploads
    core.agent_store:AgentStore.finish_upload store_upload_parts
    core.agent_store:AgentStore.finish_upload store_uploads
    core.agent_store:AgentStore.purge_uploads store_jobs
    core.agent_store:AgentStore.purge_uploads store_upload_parts
    core.agent_store:AgentStore.purge_uploads store_uploads
    hub.registry:RegistryStore._keep_archive hub_archives
    """,
)
_add(
    "unchained",
    excluded(COUNTS),
    """
    core.audit._log:_Log.log_alive settings
    core.recovery.lane:ErasureLane._keep_refused settings
    core.recovery.lane:ErasureLane._mark settings
    core.recovery.lane:ErasureLane._tell_refused settings
    core.audit._operations:_Operations.claim_monitoring monitor_days
    core.audit._operations:_Operations.finish_monitoring monitor_days
    core.audit._operations:_Operations.list_monitoring monitor_days
    core.audit._operations:_Operations.list_monitoring settings
    core.audit._operations:_Operations.record_run system_runs
    core.audit._operations:_Operations.report_missed_monitoring settings
    core.audit._usage:_Usage.add_usage usage_ledger
    core.audit._usage:_Usage.consume_call org_usage
    core.audit._usage:_Usage.consume_call provider_usage
    core.audit._usage:_Usage.consume_org org_usage
    core.audit._usage:_Usage.consume_principal principal_usage
    core.audit._usage:_Usage.give_back_call org_usage
    core.audit._usage:_Usage.give_back_call provider_usage
    core.rate_buckets:RateBuckets.rate_purge rate_limits
    core.rate_buckets:RateBuckets.rate_take rate_limits
    evals.store_jobs:JobStore._keep usage_ledger
    hub.registry:RegistryStore.token_used hub_token_use
    """,
)

# -- the routes ----------------------------------------------------------------------------------
_add(
    "route",
    intent(ERASED),
    """
    GET /api/internal/retention
    POST /api/audit/{decision_id}/erase
    """,
)
_add(
    "route",
    intent(RIGHTS),
    """
    DELETE /api/auth/clients/{client_id}
    DELETE /api/auth/invitations/{invitation_id}
    DELETE /api/auth/keys/{key_id}
    DELETE /api/auth/members/{membership_id}
    DELETE /api/registry/sites/{site_id}/keys/{key_id}
    DELETE /api/registry/tokens/{token_id}
    DELETE /api/store/keys/{key_id}
    GET /auth/callback
    POST /api/auth/clients/{client_id}/keys
    POST /api/auth/invitations/accept
    POST /api/auth/keys/{key_id}/rotate
    POST /api/registry/review/namespaces/{namespace}/publisher-type
    PUT /api/auth/members/{membership_id}/roles
    """,
)
_add(
    "route",
    intent(SESSIONS),
    """
    POST /auth/token
    POST /registry/v1/agents/{namespace}/{name}/{version}/reports
    POST /registry/v1/tickets
    POST /registry/v1/tickets/{ticket_id}/withdraw
    """,
)
_add(
    "route",
    intent(STOPS),
    """
    DELETE /api/connections/{namespace}/{name}
    DELETE /api/governance/{approval_id}
    DELETE /api/registry-approvals/{approval_id}
    DELETE /api/store/versions/{digest}
    POST /api/holds
    POST /api/registry/review/agents/{namespace}/{name}/{version}
    POST /api/registry/review/agents/{namespace}/{name}/{version}/delete
    POST /api/registry/review/agents/{namespace}/{name}/{version}/recall
    POST /api/store/promotions
    POST /api/store/promotions/{promotion_id}/retire
    POST /api/store/pulls
    POST /registry/v1/agents/{namespace}/{name}/{version}/yank
    PUT /api/connections/{namespace}/{name}
    """,
)
_add("route", intent(REVIEWS), "POST /api/review/{decision_id}")
_add(
    "route",
    intent(REVIEWS, SPENT),
    """
    POST /api/agents/{namespace}/{name}/actions
    POST /api/agents/{namespace}/{name}/decide
    POST /api/agents/{namespace}/{name}/fhir/decide
    POST /api/smart/decide
    POST /fhir/$decide
    """,
)
_add(
    "route",
    intent(SESSIONS, REVIEWS, SPENT),
    "POST /cds-services/{service_id}",
)
_add(
    "route",
    intent(SPENT),
    """
    GET /api/internal/monitor
    POST /api/actions/{action_id}/receipt
    POST /api/actions/{action_id}/start
    POST /api/store/jobs
    POST /api/store/jobs/{job_id}/advance
    POST /api/store/uploads/{upload_id}/complete
    POST /api/system/alerts/test
    """,
)
_add(
    "route",
    SIGN_INS,
    """
    GET /auth/login
    GET /smart/callback
    GET /smart/launch
    POST /api/auth/organization
    POST /api/smart/logout
    POST /auth/logout
    """,
)
_add("route", LEAVES, "GET /api/internal/log")
_add("route", CHECKPOINT, "GET /api/internal/checkpoint")
_add(
    "route",
    SERVED,
    """
    GET /api/agents/{namespace}/{name}
    GET /fhir/metadata
    """,
)
_add(
    "route",
    excluded(GRANTS),
    """
    DELETE /api/holds/{hold_id}
    POST /api/auth/access-requests
    POST /api/auth/access-requests/{request_id}
    POST /api/auth/clients
    POST /api/auth/invitations
    POST /api/auth/keys
    POST /api/governance
    POST /api/notice/acknowledge
    POST /api/registry-approvals
    POST /api/registry/namespaces
    POST /api/registry/namespaces/{namespace}/keys
    POST /api/registry/review/namespaces/{namespace}
    POST /api/registry/review/sites/{site_id}
    POST /api/registry/sites
    POST /api/registry/sites/{site_id}/keys
    POST /api/registry/tokens
    POST /api/store/keys
    POST /registry/v1/namespaces/{namespace}/keys
    """,
)
_add(
    "route",
    excluded(LOST),
    """
    GET /api/agents/{namespace}/{name}/feedback/export
    GET /api/audit/{decision_id}
    GET /api/feedback
    GET /api/review
    GET /api/store/comparisons
    GET /api/store/versions/{digest}/proposed-tests
    POST /api/agents/{namespace}/{name}/evals
    POST /api/audit/{decision_id}/feedback
    POST /api/audit/{decision_id}/outcome
    POST /api/store/agents/{namespace}/{name}/improvement
    POST /api/store/copies
    POST /api/store/datasets
    POST /api/store/uploads
    POST /api/store/versions
    POST /api/store/versions/{digest}/edits
    POST /api/store/versions/{digest}/proposed-tests/{dataset_id}/{case_id}
    POST /api/store/versions/{digest}/tests
    POST /api/written/labelling/{assignment_id}
    POST /cds-services/{service_id}/feedback
    POST /registry/v1/agents/{namespace}/{name}/{version}/evaluations
    PUT /api/store/uploads/{upload_id}/parts/{n}
    PUT /registry/v1/agents/{namespace}/{name}/{version}
    """,
)
_add(
    "route",
    excluded(COUNTS),
    """
    POST /api/internal/backup
    POST /api/system/audit/verify
    POST /api/system/ehr-check
    """,
)
_add("route", excluded(OUTSIDE), "POST /api/internal/log/export")
_add(
    "route",
    excluded(READS),
    """
    POST /api/connections/{namespace}/{name}/check
    POST /fhir/AuditEvent/_search
    POST /fhir/CodeSystem/_search
    POST /fhir/Provenance/_search
    POST /fhir/Task/_search
    """,
)

# -- the commands (`mendari ...`) ----------------------------------------------------------------
_add(
    "command",
    intent(ERASED),
    """
    notes erase
    phi erase
    phi purge
    recovery enrol
    recovery erasures
    written round close
    """,
)
_add(
    "command",
    intent(RIGHTS),
    """
    access bootstrap
    access revoke all
    access revoke client
    access revoke key
    registry publisher-type
    registry revoke-key
    registry revoke-token
    registry site-close
    registry site-revoke-key
    """,
)
_add(
    "command",
    intent(SESSIONS),
    """
    access end-sessions
    registry accept-report
    """,
)
_add(
    "command",
    intent(STOPS),
    """
    automation hold
    phi rotate
    registry delete
    registry recall
    registry review
    store withdraw
    """,
)
_add(
    "command",
    intent(SPENT),  # each posts to the alert webhook, as its route does
    """
    alerts test
    monitor
    """,
)
_add(
    "command",
    intent(REVIEWS, SPENT),
    """
    decide
    mcp
    """,
)
_add(
    "command",
    OLD_LOG,
    """
    log reopen
    log rotate-key
    """,
)
_add(
    "command",
    SERVING,
    """
    registry serve
    serve
    """,
)
_add("command", MIGRATED, "migrate")
_add("command", CHECKPOINT, "audit checkpoint")
_add(
    "command",
    NEEDED,
    """
    registry purge-archives
    store purge
    """,
)
_add(
    "command",
    excluded(GRANTS),
    """
    access invite
    access org create
    automation lift
    registry approve
    registry claim
    registry countersign
    registry refuse
    registry site
    registry site-key
    registry site-verify
    registry token
    """,
)
_add(
    "command",
    excluded(LOST),
    """
    written round assign
    written round create
    """,
)
_add(
    "command",
    excluded(READS),
    """
    access check
    access clients
    access keys
    access members
    access org list
    access requests
    archive verify
    audit replay
    audit verify
    automation list
    compare
    data check
    data coverage
    help
    leaderboard
    list
    log head
    log verify
    probe
    registry checkpoint
    registry claims
    registry sites
    registry tokens
    registry verify
    release-key rotate
    schema
    search
    smart check
    store verify
    store versions
    system outstanding
    system slo
    test
    usage
    validate
    written round list
    written round progress
    """,
)
_add(
    "command",
    excluded(OUTSIDE),
    """
    archive build
    audit export
    bulk dataset
    bulk export
    calibrate
    card
    demo
    eval
    feedback export
    keys generate
    keys register
    log export
    log restore-archive
    recovery custodian
    login
    new
    packet
    pull
    push
    sandbox bulk-check
    sandbox cds-client
    sandbox pilot-check
    sandbox seed
    sandbox smart-launch
    sandbox worker
    site init
    site key
    site submit
    site ticket
    written eval
    yank
    """,
)

# -- the scheduled jobs: the host's (`vercel.json`) and one machine's (`deploy/site/jobs.sh`) ------
_add(
    "job",
    intent(ERASED),
    """
    host GET /api/internal/retention
    site GET /api/internal/retention
    """,
)
_add(
    "job",
    intent(SPENT),
    """
    host GET /api/internal/monitor
    site GET /api/internal/monitor
    """,
)
_add(
    "job",
    CHECKPOINT,
    """
    host GET /api/internal/checkpoint
    site GET /api/internal/checkpoint
    """,
)
_add("job", LEAVES, "host GET /api/internal/log")
_add("job", excluded(COUNTS), "site POST /api/internal/backup")
_add(
    "job",
    excluded(READS),
    """
    site check-stopped
    site forks
    """,
)
_add(
    "job",
    excluded(OUTSIDE),
    """
    site POST /api/internal/log/export
    site archive-off
    site archive-on
    site backup
    site daily
    site log
    site once
    site upgrade-backup
    """,
)
_add(
    "job",
    Classified("invalidated", why="the restore's own steps on its copies, taken again whole"),
    """
    site drop
    site restore-into
    site seed
    site swap
    """,
)

# -- the modules that call another system (docs/security/effects.md) ------------------------------
_add("outbound", intent(SPENT), "alerts.py\nproviders/http.py\nproviders/reach.py")
_add("outbound", intent(STOPS), "hub/client.py")
_add("outbound", ARCHIVED, "core/log/s3.py")
_add("outbound", intent(ERASED), "core/recovery/custodian.py")
_add(
    "outbound",
    excluded(OUTSIDE),
    """
    client/_client.py
    install.py
    retrying.py
    sandbox/cds_client.py
    sandbox/fhir_workflow.py
    sandbox/pilot_check.py
    sandbox/smart_launch.py
    """,
)
_add(
    "outbound",
    excluded(READS),
    """
    server/recalls.py
    standards/fhir_client.py
    """,
)
