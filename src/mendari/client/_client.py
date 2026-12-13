# SPDX-License-Identifier: Apache-2.0
"""`Client`: Mendari's HTTP API for a runner, on keys (ADR-0037, section 7)."""

from __future__ import annotations

import base64
import contextlib
import inspect
import json
import re
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Literal
from urllib.parse import quote

import httpx

from mendari import log_format
from mendari.client._logs import (
    ANOTHER_ENTRY,
    NO_EXPORT,
    NO_HEAD,
    NO_TRUST_ENTRY,
    STATE,
    TOO_SLOW,
    ExportChecked,
    LogCheckFailed,
    LogHeads,
    LogTrust,
    Moved,
    Pending,
    SplitView,
    commitment_of,
    raised,
)
from mendari.client._registry import REGISTRY_OPERATIONS, RegistryClient, registry_path
from mendari.client._releases import ReleaseDowngraded, Releases
from mendari.release_format import CHECKS, ReleaseRefused, Trusted
from mendari.retrying import (
    CDS_ASSERTION,
    DEADLINE_S,
    HEADER,
    JOB_STEP,
    KEYED_DEADLINE_S,
    KEYED_EMPTY,
    KEYED_UNTIL,
    MAX_ANSWER_BYTES,
    READ_KEYED_BYTES,
    AnswerTooLarge,
    Retrying,
    new_key,
    read_within,
)

_STORE_CALLS = {
    "complete_upload": ("POST", "/api/store/uploads/{upload_id}/complete"),
    "add_dataset": ("POST", "/api/store/datasets"),
    "build_improvement": ("POST", "/api/store/agents/{namespace}/{name}/improvement"),
    "create_job": ("POST", "/api/store/jobs"),
    "test_version": ("POST", "/api/store/versions/{digest}/tests"),
    "advance_job": ("POST", "/api/store/jobs/{job_id}/advance"),
    "decide_proposed_test": (
        "POST",
        "/api/store/versions/{digest}/proposed-tests/{dataset_id}/{case_id}",
    ),
    "begin_upload": ("POST", "/api/store/uploads"),
    "upload_part": ("PUT", "/api/store/uploads/{upload_id}/parts/{n}"),
    "upload_archive": ("POST", "/api/store/versions"),
    "copy_agent": ("POST", "/api/store/copies"),
    "pull_agent": ("POST", "/api/store/pulls"),
    "edit_version": ("POST", "/api/store/versions/{digest}/edits"),
    "add_store_key": ("POST", "/api/store/keys"),
    "revoke_store_key": ("DELETE", "/api/store/keys/{key_id}"),
    "promote_version": ("POST", "/api/store/promotions"),
    "retire_promotion": ("POST", "/api/store/promotions/{promotion_id}/retire"),
    "withdraw_version": ("DELETE", "/api/store/versions/{digest}"),
}

# Each keyed operation of the API, by its method and the route's template, and the call here
# that makes it (`tests/test_client_contract.py` holds it to the server's table of keyed routes).
OPERATIONS: dict[tuple[str, str], str] = {
    **REGISTRY_OPERATIONS,
    **{route: name for name, route in _STORE_CALLS.items()},
    ("POST", "/api/agents/{namespace}/{name}/decide"): "decide",
    ("POST", "/api/agents/{namespace}/{name}/evals"): "evaluate",
    ("POST", "/cds-services/{service_id}/feedback"): "card_feedback",
    ("POST", "/api/agents/{namespace}/{name}/fhir/decide"): "decide_fhir",
    ("POST", "/fhir/$decide"): "fhir_decide",
    ("POST", "/api/smart/decide"): "smart_decide",
    ("POST", "/cds-services/{service_id}"): "cds_invoke",
    ("POST", "/api/agents/{namespace}/{name}/actions"): "ask_action",
    ("POST", "/api/actions/{action_id}/start"): "start",
    ("POST", "/api/actions/{action_id}/receipt"): "receipt",
    ("POST", "/api/audit/{decision_id}/outcome"): "outcome",
    ("POST", "/api/review/{decision_id}"): "review",
    ("POST", "/api/audit/{decision_id}/feedback"): "feedback",
    ("POST", "/api/audit/{decision_id}/erase"): "erase",
    ("POST", "/api/written/labelling/{assignment_id}"): "grade",
    ("POST", "/api/notice/acknowledge"): "acknowledge_notice",
    ("POST", "/api/auth/keys"): "create_api_key",
    ("POST", "/api/auth/keys/{key_id}/rotate"): "rotate_api_key",
    ("POST", "/api/auth/invitations"): "create_invitation",
    ("POST", "/api/auth/invitations/accept"): "accept_invitation",
    ("POST", "/api/auth/access-requests"): "request_access",
    ("POST", "/api/auth/access-requests/{request_id}"): "handle_access_request",
    ("PUT", "/api/auth/members/{membership_id}/roles"): "set_membership_roles",
    ("POST", "/api/auth/clients"): "register_client",
    ("POST", "/api/auth/clients/{client_id}/keys"): "replace_client_keys",
    ("PUT", "/api/connections/{namespace}/{name}"): "set_connection",
    ("DELETE", "/api/connections/{namespace}/{name}"): "clear_connection",
    ("DELETE", "/api/auth/keys/{key_id}"): "revoke_api_key",
    ("DELETE", "/api/auth/invitations/{invitation_id}"): "revoke_invitation",
    ("DELETE", "/api/auth/clients/{client_id}"): "revoke_client",
    ("DELETE", "/api/auth/members/{membership_id}"): "remove_membership",
    ("POST", "/api/governance"): "approve_automation",
    ("DELETE", "/api/governance/{approval_id}"): "revoke_approval",
    ("POST", "/api/registry-approvals"): "approve_registry_agent",
    ("DELETE", "/api/registry-approvals/{approval_id}"): "revoke_registry_approval",
    ("POST", "/api/holds"): "hold",
    ("DELETE", "/api/holds/{hold_id}"): "lift",
}
KEY_SET_PATH = "/.well-known/mendari-release-keys"
REPLAYED_HEADER = "idempotent-replayed"
OUTCOMES = ("done", "failed", "unknown")
# Fresh judgments allowed when the runner received only historical releases.
FRESH_ASKS = 5
# The log's routes a client reads (docs/spec/log.md section 9), and the files of an export it
# reads, `checkpoint` first: `log-keys.json` only grows and is written before the checkpoint it
# covers, so the two read in this order are what one snapshot would give (section 8.2).
LOG_HEAD_PATH = "/api/log/head"
LOG_KEYS_PATH = "/api/log/keys"
LOG_PROOF_PATH = "/api/log/proof/consistency"
LOG_RECEIPT_PATH = "/api/log/receipts/"
EXPORT_FILES = ("checkpoint", "log-keys.json")
# Each file of an export is read no further than its cap: a checkpoint is a note, log-keys.json a
# key document. Past it, `too_large`, before the rest is held.
EXPORT_CAPS = {"checkpoint": log_format.MAX_NOTE_BYTES, "log-keys.json": log_format.MAX_KEYS_BYTES}
# The engine's log routes, read no further than theirs: the head's answer is its note in JSON (a
# note each of whose bytes is escaped fits a line of heads.jsonl) and its origin; a receipt, full
# or pending, is at most MAX_RECEIPT_BYTES (section 9.1); a consistency proof is 64 hashes at
# most, each 32 bytes in base64 (past it, no proof was read: `consistency`).
HEAD_CAP = log_format.MAX_HEAD_LINE_BYTES + 1024
PROOF_CAP = (log_format.MAX_CONSISTENCY_HASHES + 1) * 64 + 64
# How many times a step is asked again when another client of the state file kept another head
# between its proof and the step (`Moved`).
STEP_TRIES = 5
# A refusal of an answer's receipt that is never kept for its decision: it may pass when asked
# again (another proof, a clock set right, the file usable, a head signed), or it is no word on
# the receipt at all.
_PASSING = frozenset(
    {log_format.CONSISTENCY, log_format.TIME, STATE, NO_HEAD, TOO_SLOW, ANOTHER_ENTRY}
)
_AGENT = re.compile(r"\A[a-z0-9][a-z0-9-]*/[a-z0-9][a-z0-9-]*\Z")


def _monotonic() -> float:
    return time.monotonic()


def _monotonic_now() -> float:
    """`_monotonic`, looked up as it is called (an answer's bound reads it: `read_within`)."""
    return _monotonic()


def _wall_ms() -> int:
    """The client's wall clock in ms: a head's time is held to it (section 10.3, step 2)."""
    return int(time.time() * 1000)


def _cookie_name(base: str, host: str) -> str:
    """Match the server's local names without extending the cleartext transport policy."""
    host = host.lower().rstrip(".")
    return (
        base
        if "." not in host or host.endswith(".localhost") or host == "127.0.0.1"
        else "__Host-" + base
    )


def _parsed(content: bytes) -> Any:
    """An answer's body as JSON, or None where it is not JSON."""
    try:
        return json.loads(content)
    except ValueError:
        return None


def _as_sent(value: Any) -> Any:
    """`value` as JSON carries it (a tuple a list), so an echo compares with what was sent."""
    return json.loads(json.dumps(value))


@dataclass(frozen=True)
class Answer:
    """One call's answer: its status and body, the key it was sent with, and, where it was
    answered from an earlier request with that key, `replayed` and what the replay does not
    carry (`unavailable`, by field: `not_replayed`, `not_kept`, ...). A replay is data, never an
    error. `claims`: the release token's, once checked (`ask_action`)."""

    status: int
    body: Any
    key: str | None
    replayed: bool = False
    unavailable: Mapping[str, str] = field(default_factory=dict)
    arrived: float = 0.0
    claims: Mapping[str, Any] | None = None
    content: bytes = b""  # the body's bytes as received: what a receipt's commitment is of
    # Why the answer's receipt was not kept nor checked (None: it was): the engine recorded the
    # decision all the same, so the answer is given, never held back. Where the engine's answer
    # is at fault (`origin`, `event_hash`, `malformed`, ...), the decision's later checks refuse
    # with it; a `SplitView` is a fork of the log another check found.
    log_failure: LogCheckFailed | None = None
    # The decisions whose pending receipts keeping this one dropped past `MAX_PENDING`: their
    # later checks refuse (`dropped`), since nothing is left to check them against.
    log_dropped: tuple[str, ...] = ()

    # The route selects the committed view and the location of the decision id.
    log_route: str = log_format.ROUTES[0]
    # A settled job refusal's wait applies to the next step. Preserve
    # the server's full delay, even when it exceeds the automatic deadline.
    job_step_settled: bool = False
    retry_after_s: int | None = None

    @property
    def _historical(self) -> bool:
        """Either the HTTP header or the action replay metadata identifies history."""
        return self.replayed or (
            isinstance(self.body, dict) and self.body.get("replay") is not None
        )

    def _subject(self, route: str) -> str | None:
        body = self.body
        if route in log_format.ROUTES[1:] and isinstance(body, dict):
            body = body.get("decision")
        subject = body.get("id") if isinstance(body, dict) else None
        return subject if isinstance(subject, str) else None


class CallFailed(Exception):
    """An answer that was not a success: `answer` holds it (its status and body)."""

    def __init__(self, what: str, answer: Answer):
        reason = answer.body.get("reason") if isinstance(answer.body, dict) else None
        detail = f" ({reason})" if isinstance(reason, str) else ""
        super().__init__(f"{what}: HTTP {answer.status}{detail}")
        self.answer = answer


@dataclass(frozen=True)
class Ran:
    """What `run_action` did with one action: its id and Mendari's word on it (`disposition`,
    `reason`), whether the runner's effect was called (`ran`), and, for an online action, its
    start and the receipt's outcome."""

    action_id: str | None
    disposition: str
    reason: str
    ran: bool
    check: str | None = None
    start_id: str | None = None
    outcome: str | None = None


Effect = Callable[..., Any]


def _fhir_omissions(body: Any) -> dict[str, str]:
    """Read only the closed replay fields of an informational incomplete issue."""
    missing = {}
    entries = body.get("entry") if isinstance(body, dict) else None
    for entry in entries if isinstance(entries, list) else ():
        item = entry.get("resource") if isinstance(entry, dict) else None
        if not isinstance(item, dict) or item.get("resourceType") != "OperationOutcome":
            continue
        issues = item.get("issue")
        for issue in issues if isinstance(issues, list) else ():
            if not isinstance(issue, dict) or issue.get("severity") != "information":
                continue
            details = issue.get("details")
            if issue.get("code") != "incomplete" or not isinstance(details, dict):
                continue
            field_name, codes = details.get("text"), details.get("coding")
            if field_name not in ("evidence", "input_issues.resource", "reasons"):
                continue
            if isinstance(codes, list) and codes and isinstance(codes[0], dict):
                why = codes[0].get("code")
                if why in ("not_kept", "sealed"):
                    missing[field_name] = why
    return missing


def _receipt_headers(salt: str | None, wait: int | None) -> dict[str, str]:
    headers = {"accept": "application/json"}
    if salt is not None:
        headers["Mendari-Answer-Salt"] = salt
    if wait is not None:
        if type(wait) is not int or not 1 <= wait <= 5:
            raise ValueError("wait must be between 1 and 5 seconds")
        headers["Prefer"] = f"wait={wait}"
    return headers


def _links(after: Sequence[str], shadow: bool) -> list[tuple[str, str]]:
    if isinstance(after, str):
        raise ValueError("after must be a sequence of decision ids")
    links = [("after", value) for value in after]
    if shadow:
        links.append(("shadow", "true"))
    return links


class _Omitted:
    """Omitting a connection token keeps it on the same endpoint. None clears it."""


_OMITTED = _Omitted()


class Client(RegistryClient):
    """Mendari's API for a runner: `url` the deployment's address, `token` an API key that may
    decide (a bearer token), `transport` the HTTP transport underneath (`Retrying` is put over
    it), `deadline_s` how long a keyed call is asked again. `audience` is the principal release
    tokens are addressed to (by default read once from `GET /api/auth/me`), and `pinned` the
    deployment's release key entry, where it is not pinned on first use: given, it says tokens
    are on there, and a released answer without one is refused from the first.

    `log`: the engine's log's trust entry and its export (`LogTrust`, from configuration only),
    whose heads, receipts and export this client checks and keeps (`LogHeads`, in `log_state`,
    by default `~/.config/mendari/log-heads.json`; docs/spec/log.md section 10.3). `log_clock`
    is this client's clock in ms, `export_transport` the transport an export published over
    HTTP is read with."""

    def __init__(
        self,
        url: str | httpx.URL,
        *,
        token: str | None = None,
        session_cookie: str | None = None,
        organization: str | None = None,
        joining_only: bool = False,
        transport: httpx.BaseTransport | None = None,
        deadline_s: float | None = None,
        timeout_s: float = 60.0,
        audience: str | None = None,
        pinned: Trusted | None = None,
        log: LogTrust | None = None,
        log_state: Path | str | None = None,
        log_clock: Callable[[], int] | None = None,
        export_transport: httpx.BaseTransport | None = None,
    ) -> None:
        headers = {"accept": "application/json"}
        self._joining_only = joining_only
        if session_cookie is not None or organization is not None or joining_only:
            address = httpx.URL(url)
            local = address.host in ("localhost", "127.0.0.1", "::1")
            name = _cookie_name("mendari_session", address.host)
            if (
                token is not None
                or address.scheme not in (("https", "http") if local else ("https",))
                or not address.host
                or address.userinfo
                or address.query
                or address.fragment
                or session_cookie is None
                or not re.fullmatch(name + r"=[A-Za-z0-9_-]{16,256}", session_cookie)
                or (joining_only and organization is not None)
                or (
                    not joining_only
                    and (not organization or not re.fullmatch(r"[!-~]{1,255}", organization))
                )
            ):
                raise ValueError("use one local or HTTPS session with its active organization")
            headers.update({"cookie": session_cookie, "x-mendari-request": "1"})
            if organization is not None:
                headers["x-mendari-org"] = organization
        if token:
            headers["authorization"] = f"Bearer {token}"
        # Every answer read within the timeout in all, not each read (`read_within`).
        self._retrying = Retrying(
            transport, deadline_s=DEADLINE_S if deadline_s is None else deadline_s
        )
        self._http = read_within(
            httpx.Client(
                base_url=str(url).rstrip("/"),
                headers=headers,
                timeout=timeout_s,
                follow_redirects=False,
                transport=self._retrying,
            ),
            timeout_s,
            _monotonic_now,
        )
        self._audience = audience
        self.releases = Releases(self._key_set, pinned=pinned)
        self.log = log
        self.log_heads = LogHeads(log_state)
        self._log_clock = log_clock or _wall_ms
        self._timeout_s = timeout_s
        # The default covers a lost evaluation lease and another entire run.
        self._evaluation_deadline_s = 2 * DEADLINE_S if deadline_s is None else deadline_s
        self._export_transport = export_transport

    def __enter__(self) -> Client:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    def close(self) -> None:
        self._http.close()

    # -- the calls ---------------------------------------------------------------------------

    def _admin(
        self, operation: str, key: str | None, body: dict[str, Any] | None = None, **params: str
    ) -> Answer:
        if "cookie" not in self._http.headers or "x-mendari-org" not in self._http.headers:
            raise ValueError("registry administration requires a session and its organization")
        method, path = registry_path(operation, params)
        return self._ok(
            operation,
            self._send(
                method,
                path,
                json=body,
                key=key,
                keyed=True,
                empty=operation == "revoke_publisher_token",
            ),
        )

    def _send(
        self,
        method: str,
        path: str,
        *,
        json: Any = None,
        content: bytes | None = None,
        key: str | None = None,
        keyed: bool,
        empty: bool = False,
        fhir_headers: Mapping[str, str] | None = None,
        cds_assertion: Callable[[], str] | None = None,
        query: Sequence[tuple[str, str]] | None = None,
        evaluation: bool = False,
        job_step: bool = False,
        job_pause: str | None = None,
        keyed_until: float | None = None,
    ) -> Answer:
        if self._joining_only and OPERATIONS.get((method, path)) not in (
            "request_access",
            "accept_invitation",
        ):
            raise ValueError("a joining session can only request access or accept an invitation")
        headers = dict(fhir_headers or {})
        if content is not None:
            headers["content-type"] = "application/octet-stream"
        extensions: dict[str, Any] = {}
        if keyed:
            if key is None:
                key = new_key()
            elif not key.strip():
                raise ValueError("the idempotency key cannot be empty")
            headers[HEADER] = key
            # All keyed SDK calls expect a JSON object or an empty 204.
            # Read it before leaving the bounded retry loop, even on replay.
            extensions[READ_KEYED_BYTES] = MAX_ANSWER_BYTES
            extensions[KEYED_EMPTY] = empty
            if keyed_until is not None:
                extensions[KEYED_UNTIL] = keyed_until
        if evaluation or job_step:
            extensions[KEYED_DEADLINE_S] = self._evaluation_deadline_s
        if job_step:
            extensions[JOB_STEP] = True
            if job_pause is not None:
                headers["X-Mendari-Job-Pause"] = job_pause
        if cds_assertion is not None:
            extensions[CDS_ASSERTION] = cds_assertion
        with self._http.stream(
            method,
            path,
            json=json,
            content=content,
            headers=headers,
            params=None if query is None else tuple(query),
            extensions=extensions,
        ) as response:
            # Read as it comes, no further than `MAX_ANSWER_BYTES` (a host that sends without end
            # holds no memory) nor longer than the timeout once its headers are in (the client's
            # own bound, `read_within`, holds the try as a whole).
            deadline = _monotonic() + self._timeout_s
            taken = bytearray()
            for part in response.iter_bytes():
                taken += part
                if len(taken) > MAX_ANSWER_BYTES:
                    raise AnswerTooLarge(f"an answer is {MAX_ANSWER_BYTES} bytes at most")
                if _monotonic() > deadline:
                    raise httpx.ReadTimeout(
                        f"the answer took longer than {self._timeout_s:g} s in all",
                        request=response.request,
                    )
        content = bytes(taken)
        arrived = _monotonic()
        body = _parsed(content) if content else None
        replayed = response.headers.get(REPLAYED_HEADER) == "true"
        replay = body.get("replay") if isinstance(body, dict) else None
        unavailable = replay.get("unavailable") if isinstance(replay, dict) else None
        wait = response.headers.get("Retry-After", "").strip()
        return Answer(
            status=response.status_code,
            body=body,
            key=key if keyed else None,
            replayed=replayed,
            unavailable=dict(unavailable) if isinstance(unavailable, dict) else {},
            arrived=arrived,
            content=content,
            job_step_settled=job_step and response.headers.get("Mendari-Job-Step") == "settled",
            retry_after_s=int(wait) if re.fullmatch(r"[0-9]{1,10}", wait) else None,
        )

    @staticmethod
    def _ok(what: str, answer: Answer) -> Answer:
        if not 200 <= answer.status < 300:
            raise CallFailed(what, answer)
        return answer

    @staticmethod
    def _agent(agent_id: str) -> str:
        if not _AGENT.match(agent_id):
            raise ValueError("an agent's id is namespace/name")
        return agent_id

    def decide(
        self,
        agent_id: str,
        case: Mapping[str, Any],
        *,
        key: str | None = None,
    ) -> Answer:
        """A decision for `case` by `agent_id` (`POST /api/agents/{agent}/decide`), keyed: sent
        again after a lost answer, it is answered by the first. Its released actions' tokens are
        not checked here: `run_action` asks for each again, which judges the stops now."""
        path = f"/api/agents/{self._agent(agent_id)}/decide"
        answer = self._ok("decide", self._send("POST", path, json=dict(case), key=key, keyed=True))
        return self._kept_pending(answer)

    def evaluate(
        self,
        agent_id: str,
        dataset: str,
        *,
        limit: int | None = None,
        providers: Mapping[str, str] | None = None,
        key: str | None = None,
    ) -> Answer:
        """Run one synchronous evaluation. A committed retry returns its saved comparison.

        The default retry deadline is 600 seconds. A refusal with `paid_again`
        raises CallFailed without a retry. A lost request that never committed
        can restart the whole run and pay for direct model calls again.
        """
        path = f"/api/agents/{self._agent(agent_id)}/evals"
        body: dict[str, Any] = {"dataset": dataset}
        if limit is not None:
            body["limit"] = limit
        if providers is not None:
            body["providers"] = dict(providers)
        return self._ok(
            "evaluate", self._send("POST", path, json=body, key=key, keyed=True, evaluation=True)
        )

    def decide_fhir(
        self,
        agent_id: str,
        data: Mapping[str, Any],
        *,
        after: Sequence[str] = (),
        shadow: bool = False,
        salt: str | None = None,
        wait: int | None = None,
        key: str | None = None,
    ) -> Answer:
        """Send a Bundle, resource or prefetch for a JSON decision, proposed Task and receipt.

        Reuse the same random base64url salt and key on retries. An incomplete replay
        names withheld fields in Answer.unavailable and may have no safe Task.
        """
        headers = {"content-type": "application/fhir+json", **_receipt_headers(salt, wait)}
        path = f"/api/agents/{self._agent(agent_id)}/fhir/decide"
        reply = self._send(
            "POST",
            path,
            json=dict(data),
            keyed=True,
            key=key,
            fhir_headers=headers,
            query=_links(after, shadow),
        )
        answer = self._ok("decide_fhir", reply)
        return self._kept_pending(replace(answer, log_route=log_format.ROUTES[1]))

    def smart_decide(
        self,
        agent_id: str,
        focus: str,
        *,
        launch_cookie: str,
        launch_id: str,
        salt: str | None = None,
        wait: int | None = None,
        key: str | None = None,
    ) -> Answer:
        """Decide for one existing SMART launch, pinned across all transport retries.

        Give the engine's single launch cookie as name=value and the launch_id from
        /api/smart/session. Use a client without a bearer or sign-in cookie. Only this
        request carries the launch credential, never a log read or a call to the EHR.
        """
        address = self._http.base_url
        local = address.host in ("localhost", "127.0.0.1", "::1")
        name = _cookie_name("mendari_smart", address.host)
        if (
            "authorization" in self._http.headers
            or "cookie" in self._http.headers
            or address.scheme not in (("https", "http") if local else ("https",))
            or not address.host
            or address.userinfo
            or address.query
            or address.fragment
            or not re.fullmatch(name + r"=[A-Za-z0-9_-]{16,256}", launch_cookie)
            or not re.fullmatch(r"[0-9a-f]{16}", launch_id)
        ):
            raise ValueError("use one local or HTTPS SMART launch with its launch id")
        headers = {
            **_receipt_headers(salt, wait),
            "content-type": "application/json",
            "cookie": launch_cookie,
            "x-mendari-request": "1",
            "x-mendari-launch": launch_id,
        }
        reply = self._send(
            "POST",
            "/api/smart/decide",
            json={"agent_id": self._agent(agent_id), "focus": focus},
            keyed=True,
            key=key,
            fhir_headers=headers,
        )
        answer = self._ok("smart_decide", reply)
        return self._kept_pending(replace(answer, log_route=log_format.ROUTES[2]))

    def fhir_decide(
        self,
        agent_id: str,
        data: Mapping[str, Any],
        *,
        version: str | None = None,
        focus: str | None = None,
        after: Sequence[str] = (),
        shadow: bool = False,
        key: str | None = None,
    ) -> Answer:
        """Invoke POST /fhir/$decide on a Bundle. The collection Bundle carries its
        own OperationOutcome issues for missing fields and has no body receipt."""
        parameters: list[dict[str, Any]] = [
            {"name": "agent", "valueString": self._agent(agent_id)},
            {"name": "data", "resource": dict(data)},
        ]
        for name, value in (("version", version), ("focus", focus)):
            if value is not None:
                parameters.append({"name": name, "valueString": value})
        reply = self._send(
            "POST",
            "/fhir/$decide",
            json={"resourceType": "Parameters", "parameter": parameters},
            keyed=True,
            key=key,
            query=_links(after, shadow),
            fhir_headers={
                "content-type": "application/fhir+json",
                "accept": "application/fhir+json",
            },
        )
        answer = self._ok("fhir_decide", reply)
        if answer.replayed:
            return replace(answer, unavailable=_fhir_omissions(answer.body))
        return answer

    def _cds_path(self, service_id: str, assertion: Callable[[], str] | None) -> str:
        if not re.fullmatch(r"[a-z0-9][a-z0-9-]*\.[a-z0-9][a-z0-9-]*", service_id):
            raise ValueError("a CDS service id is namespace.name")
        if assertion is not None and (
            "cookie" in self._http.headers or "authorization" in self._http.headers
        ):
            raise ValueError("a CDS assertion requires a client without another credential")
        return f"/cds-services/{service_id}"

    def cds_invoke(
        self,
        service_id: str,
        request: Mapping[str, Any],
        *,
        key: str | None = None,
        assertion: Callable[[], str] | None = None,
    ) -> Answer:
        """Call one CDS service. A registered client supplies a signer for this
        service's audience, returning a new JWT and jti on every attempt.
        Keep Answer.key and the same request to resume an interrupted order hook.
        """
        answer = self._send(
            "POST",
            self._cds_path(service_id, assertion),
            json=dict(request),
            key=key,
            keyed=True,
            fhir_headers={"content-type": "application/json"},
            cds_assertion=assertion,
        )
        return self._ok("cds_invoke", answer)

    def ask_action(
        self,
        agent_id: str,
        decision_id: str,
        name: str,
        arguments: Mapping[str, Any] | None = None,
        *,
        key: str | None = None,
    ) -> Answer:
        """Ask for an action judgment. Check any release token against the caller's arguments.

        An explicit key can retrieve an unsigned historical answer. Without a caller key,
        a historical release requires a fresh judgment. A withheld token also requires
        a new judgment. All asks share one deadline and at most `FRESH_ASKS` new keys.
        Use `run_action` to check a release and invoke an effect.
        """
        path = f"/api/agents/{self._agent(agent_id)}/actions"
        asked: dict[str, Any] = dict(arguments or {})
        body = {"decision_id": decision_id, "name": name, "arguments": asked}
        until = self._retrying.keyed_deadline()
        for index in range(1 + (FRESH_ASKS if until is not None else 0)):
            answer = self._ok(
                "ask_action",
                self._send(
                    "POST",
                    path,
                    json=body,
                    key=key if index == 0 else None,
                    keyed=True,
                    keyed_until=until,
                ),
            )
            item = answer.body if isinstance(answer.body, dict) else {}
            if item.get("disposition") != "released":
                return answer
            if not answer._historical:
                break
            # An explicit key can retrieve the original unsigned judgment
            # as history. The runner always starts without a caller key.
            if (
                index == 0
                and key is not None
                and answer.unavailable.get("release") != "not_replayed"
            ):
                self.releases.missing()
                return answer
        else:
            self.releases.missing()
            raise ReleaseRefused("replayed", "no current action judgment was received")
        token = item.get("release")
        if token is None:
            self.releases.missing()  # tokens off here, unless they were seen: then refused
            return answer
        if "arguments" in item and _as_sent(item["arguments"]) != _as_sent(asked):
            raise ReleaseRefused("other_arguments", "the answer names other arguments")
        claims = self.releases.check(
            str(token),
            audience=self.audience(),
            arrived=answer.arrived,
            action_id=str(item.get("id")),
            decision_id=decision_id,
            name=name,
            arguments=asked,  # the runner's own: it acts on these
        )
        return replace(answer, claims=claims)

    def start(
        self,
        action_id: str,
        *,
        token: str | None = None,
        decision_id: str | None = None,
        key: str | None = None,
    ) -> Answer:
        """An online action started (`POST /api/actions/{action_id}/start`), keyed: with its
        release token where tokens are on, else its decision's id. Its answer is returned as it
        came (a `409` says why the action is not started: `started`, `offline`, a stop)."""
        body: dict[str, Any] = {}
        if token is not None:
            body["token"] = token
        if decision_id is not None:
            body["decision_id"] = decision_id
        path = f"/api/actions/{quote(action_id, safe='')}/start"
        return self._send("POST", path, json=body, key=key, keyed=True)

    def receipt(
        self,
        action_id: str,
        *,
        decision_id: str,
        start_id: str,
        outcome: str,
        key: str | None = None,
    ) -> Answer:
        """What a started action did (`done`, `failed`, `unknown`), reported
        (`POST /api/actions/{action_id}/receipt`), keyed."""
        if outcome not in OUTCOMES:
            raise ValueError(f"an outcome is one of {', '.join(OUTCOMES)}")
        body = {"decision_id": decision_id, "start_id": start_id, "outcome": outcome}
        path = f"/api/actions/{quote(action_id, safe='')}/receipt"
        return self._ok("receipt", self._send("POST", path, json=body, key=key, keyed=True))

    def approve_automation(
        self,
        agent_id: str,
        reference: str,
        *,
        days: int = 180,
        approver: str | None = None,
        key: str | None = None,
    ) -> Answer:
        """Record a time-limited approval using the caller's existing authority."""
        body = {"agent_id": agent_id, "reference": reference, "days": days, "approver": approver}
        return self._ok(
            "approve_automation",
            self._send("POST", "/api/governance", json=body, key=key, keyed=True),
        )

    def set_connection(
        self,
        agent_id: str,
        endpoint: str,
        *,
        token: str | _Omitted | None = _OMITTED,
        allow_origin: bool = False,
        key: str | None = None,
    ) -> Answer:
        """Set a service endpoint. Omit token to keep it on an unchanged endpoint."""
        path = f"/api/connections/{self._agent(agent_id)}"
        body: dict[str, Any] = {"endpoint": endpoint}
        if token is not _OMITTED:
            body["token"] = token
        if allow_origin:
            body["allow_origin"] = True
        return self._ok(
            "set_connection",
            self._send("PUT", path, json=body, key=key, keyed=True),
        )

    def _store_write(
        self,
        operation: str,
        key: str | None,
        body: dict[str, Any] | bytes | None = None,
        *,
        job_pause: str | None = None,
        **params: str,
    ) -> Answer:
        if "cookie" not in self._http.headers or "x-mendari-org" not in self._http.headers:
            raise ValueError("agent store writes require a session and its organization")
        if any(
            not value
            or not value.isprintable()
            or value in (".", "..")
            or "/" in value
            or "\\" in value
            for value in params.values()
        ):
            raise ValueError("supply one identifier for each agent store path component")
        method, template = _STORE_CALLS[operation]
        path = template.format(**{k: quote(v, safe=":") for k, v in params.items()})
        return self._ok(
            operation,
            self._send(
                method,
                path,
                json=None if isinstance(body, bytes) else body,
                content=body if isinstance(body, bytes) else None,
                job_step=operation == "advance_job",
                job_pause=job_pause,
                key=key,
                keyed=True,
                evaluation=operation == "test_version",
            ),
        )

    def begin_upload(self, size: int, sha256: str, *, key: str | None = None) -> Answer:
        """Begin a multipart upload. A replay returns the original upload id and creation time."""
        return self._store_write("begin_upload", key, {"size": size, "sha256": sha256})

    def upload_part(self, upload_id: str, n: int, data: bytes, *, key: str | None = None) -> Answer:
        """Retry a single part by key. Use a new key to replace that part."""
        if not isinstance(data, bytes) or type(n) is not int or n < 0:
            raise ValueError("supply a non-negative part number and the exact bytes")
        return self._store_write("upload_part", key, data, upload_id=upload_id, n=str(n))

    def complete_upload(self, upload_id: str, *, key: str | None = None) -> Answer:
        """Check and admit the signed archive already uploaded in parts."""
        return self._store_write("complete_upload", key, upload_id=upload_id)

    def add_dataset(
        self,
        name: str,
        version: str,
        *,
        content: str | None = None,
        upload: str | None = None,
        key: str | None = None,
    ) -> Answer:
        """Keep one versioned JSON Lines dataset, given inline or as an upload id."""
        if (content is None) == (upload is None):
            raise ValueError("supply exactly one of content or upload")
        data = {"content": content} if content is not None else {"upload": upload}
        return self._store_write("add_dataset", key, {"name": name, "version": version, **data})

    def upload_archive(self, archive: bytes, *, key: str | None = None) -> Answer:
        """Submit one signed archive. Each attempt sends the identical bytes."""
        if not isinstance(archive, bytes):
            raise ValueError("supply the signed archive as bytes")
        return self._store_write("upload_archive", key, archive)

    def copy_agent(self, agent: str, name: str, *, key: str | None = None) -> Answer:
        """Copy a served agent into the organization and recover that original draft."""
        return self._store_write("copy_agent", key, {"agent": agent, "name": name})

    def pull_agent(
        self, ref: str, *, accept_new_key: bool = False, key: str | None = None
    ) -> Answer:
        """Add a registry version. A replay describes the original draft, including its origin.

        Check a changed publisher key independently before accepting it in a new call.
        """
        return self._store_write("pull_agent", key, {"ref": ref, "accept_new_key": accept_new_key})

    def edit_version(
        self, digest: str, files: Sequence[Mapping[str, str]], *, key: str | None = None
    ) -> Answer:
        """Replace text files in order and recover the child of this exact parent."""
        edits = {"files": [dict(file) for file in files]}
        return self._store_write("edit_version", key, edits, digest=digest)

    def build_improvement(
        self, agent_id: str, version: str, *, limit: int = 1000, key: str | None = None
    ) -> Answer:
        """Build from a fixed review selection. A retry recovers only the original metadata."""
        namespace, name = self._agent(agent_id).split("/")
        return self._store_write(
            "build_improvement",
            key,
            {"version": version, "limit": limit},
            namespace=namespace,
            name=name,
        )

    def create_job(
        self,
        dataset: Mapping[str, str],
        *,
        agent: str | None = None,
        version: str | None = None,
        variants: Mapping[str, str] | None = None,
        key: str | None = None,
    ) -> Answer:
        """Queue one evaluation job. Retrying recovers the original queued answer."""
        if (agent is None) == (version is None) or set(dataset) not in ({"id"}, {"name"}):
            raise ValueError("choose one agent or version and one dataset by name or id")
        body: dict[str, Any] = {"dataset": dict(dataset)}
        if agent is not None:
            body["agent"] = self._agent(agent)
        else:
            body["version"] = version
        if variants is not None:
            body["variants"] = dict(variants)
        return self._store_write("create_job", key, body)

    def test_version(self, digest: str, *, key: str | None = None) -> Answer:
        """Run a version's tests once per key. A replay returns counts without case arrays.

        Use a fresh key for a new measurement. An interrupted attempt can restart
        from the first case and incur charges again. Check usage before retrying
        a refusal that reports `paid_again`.
        """
        return self._store_write("test_version", key, digest=digest)

    def advance_job(
        self,
        job_id: str,
        *,
        pay_again: bool = False,
        pause: str | None = None,
        key: str | None = None,
    ) -> Answer:
        """Ask for one job step. Retry it with the original key and consent.

        A new call with a fresh key advances again. A settled refusal raises CallFailed.
        Only a person confirming a particular paid pause should set pay_again.
        A payment confirmation requires the displayed pause identifier. If it
        is missing, ask for current progress without consenting to repayment.
        """
        if type(pay_again) is not bool:
            raise ValueError("pay_again must be a boolean")
        if pay_again and pause is None:
            raise ValueError("payment confirmation requires the original pause identifier")
        if pause is not None and (
            not pay_again or not isinstance(pause, str) or not re.fullmatch("[0-9a-f]{64}", pause)
        ):
            raise ValueError("a pause identifier must accompany explicit consent")
        return self._store_write(
            "advance_job",
            key,
            {"pay_again": True} if pay_again else {},
            job_id=job_id,
            job_pause=pause,
        )

    def decide_proposed_test(
        self, digest: str, dataset_id: str, case_id: str, *, accept: bool, key: str | None = None
    ) -> Answer:
        """Accept or dismiss a proposed test and recover that original choice by key."""
        return self._store_write(
            "decide_proposed_test",
            key,
            {"accept": accept},
            digest=digest,
            dataset_id=dataset_id,
            case_id=case_id,
        )

    def add_store_key(self, public_pem: str, *, key: str | None = None) -> Answer:
        """Register an author's public key. A retry returns the original registration."""
        return self._store_write("add_store_key", key, {"public_pem": public_pem})

    def revoke_store_key(self, key_id: str, *, key: str | None = None) -> Answer:
        """Revoke an author key once and recover the original revocation time."""
        return self._store_write("revoke_store_key", key, key_id=key_id)

    def promote_version(
        self,
        version: str,
        reports: Sequence[str],
        reference: str,
        *,
        note: str | None = None,
        automate: bool = False,
        key: str | None = None,
    ) -> Answer:
        """Promote an exact digest. A replay describes the original sign-off."""
        body = {
            "version": version,
            "reports": list(reports),
            "reference": reference,
            "note": note,
            "automate": automate,
        }
        return self._store_write("promote_version", key, body)

    def retire_promotion(self, promotion_id: str, *, key: str | None = None) -> Answer:
        """Retire this promotion only, even if the same version is served again."""
        return self._store_write("retire_promotion", key, promotion_id=promotion_id)

    def withdraw_version(self, digest: str, *, key: str | None = None) -> Answer:
        """Withdraw a draft and recover its original withdrawal time."""
        return self._store_write("withdraw_version", key, digest=digest)

    def clear_connection(self, agent_id: str, *, key: str | None = None) -> Answer:
        path = f"/api/connections/{self._agent(agent_id)}"
        return self._ok(
            "clear_connection", self._send("DELETE", path, key=key, keyed=True, empty=True)
        )

    def revoke_api_key(self, key_id: str, *, key: str | None = None) -> Answer:
        path = f"/api/auth/keys/{quote(key_id, safe='')}"
        return self._ok(
            "revoke_api_key", self._send("DELETE", path, key=key, keyed=True, empty=True)
        )

    def revoke_invitation(self, invitation_id: str, *, key: str | None = None) -> Answer:
        path = f"/api/auth/invitations/{quote(invitation_id, safe='')}"
        return self._ok(
            "revoke_invitation", self._send("DELETE", path, key=key, keyed=True, empty=True)
        )

    def revoke_client(self, client_id: str, *, key: str | None = None) -> Answer:
        path = f"/api/auth/clients/{quote(client_id, safe='')}"
        return self._ok(
            "revoke_client", self._send("DELETE", path, key=key, keyed=True, empty=True)
        )

    def remove_membership(self, membership_id: str, *, key: str | None = None) -> Answer:
        path = f"/api/auth/members/{quote(membership_id, safe='')}"
        return self._ok(
            "remove_membership", self._send("DELETE", path, key=key, keyed=True, empty=True)
        )

    def request_access(self, org: str, *, key: str | None = None) -> Answer:
        """Ask once. The acknowledgement reveals nothing about the organization."""
        return self._ok(
            "request_access",
            self._send("POST", "/api/auth/access-requests", json={"org": org}, key=key, keyed=True),
        )

    def accept_invitation(self, token: str, *, key: str | None = None) -> Answer:
        """Join once. A retry never changes the session's selected organization."""
        return self._ok(
            "accept_invitation",
            self._send(
                "POST", "/api/auth/invitations/accept", json={"token": token}, key=key, keyed=True
            ),
        )

    def set_membership_roles(
        self, membership_id: str, roles: Sequence[str], *, key: str | None = None
    ) -> Answer:
        """Replace one membership's roles. A retry returns the original roles."""
        path = f"/api/auth/members/{quote(membership_id, safe='')}/roles"
        return self._ok(
            "set_membership_roles",
            self._send("PUT", path, json={"roles": list(roles)}, key=key, keyed=True),
        )

    def handle_access_request(
        self,
        request_id: str,
        outcome: Literal["granted", "refused"],
        *,
        roles: Sequence[str] | None = None,
        key: str | None = None,
    ) -> Answer:
        """Grant or refuse one request once, even after that membership ends."""
        body: dict[str, Any] = {"outcome": outcome}
        if roles is not None:
            body["roles"] = list(roles)
        path = f"/api/auth/access-requests/{quote(request_id, safe='')}"
        return self._ok(
            "handle_access_request", self._send("POST", path, json=body, key=key, keyed=True)
        )

    def create_api_key(
        self,
        name: str,
        role: str,
        *,
        scope: str | None = None,
        preset: str | None = None,
        days: int | None = None,
        key: str | None = None,
    ) -> Answer:
        """Issue a credential. Its value is unavailable after a lost response."""
        body: dict[str, Any] = {"name": name, "role": role}
        if days is not None:
            body["days"] = days
        if scope is not None:
            body["scope"] = scope
        if preset is not None:
            body["preset"] = preset
        return self._ok(
            "create_api_key", self._send("POST", "/api/auth/keys", json=body, key=key, keyed=True)
        )

    def rotate_api_key(
        self,
        key_id: str,
        *,
        days: int | None = None,
        overlap_hours: int | None = None,
        key: str | None = None,
    ) -> Answer:
        """Rotate once. The original overlap time survives a retry, the secret does not."""
        body = {}
        if days is not None:
            body["days"] = days
        if overlap_hours is not None:
            body["overlap_hours"] = overlap_hours
        path = f"/api/auth/keys/{quote(key_id, safe='')}/rotate"
        return self._ok("rotate_api_key", self._send("POST", path, json=body, key=key, keyed=True))

    def create_invitation(
        self, email: str, roles: Sequence[str], *, days: int | None = None, key: str | None = None
    ) -> Answer:
        """Create a single invitation. The link is shown only in the original response."""
        body: dict[str, Any] = {"email": email, "roles": list(roles)}
        if days is not None:
            body["days"] = days
        return self._ok(
            "create_invitation",
            self._send("POST", "/api/auth/invitations", json=body, key=key, keyed=True),
        )

    def register_client(
        self,
        name: str,
        role: str,
        jwks: Mapping[str, Any],
        *,
        scope: str | None = None,
        key: str | None = None,
    ) -> Answer:
        """Register a Backend Services client with its public key set."""
        body: dict[str, Any] = {"name": name, "role": role, "jwks": dict(jwks)}
        if scope is not None:
            body["scope"] = scope
        return self._ok(
            "register_client",
            self._send("POST", "/api/auth/clients", json=body, key=key, keyed=True),
        )

    def replace_client_keys(
        self, client_id: str, jwks: Mapping[str, Any], *, key: str | None = None
    ) -> Answer:
        """Replace one registered public key set, invalidating the previous tokens once."""
        path = f"/api/auth/clients/{quote(client_id, safe='')}/keys"
        return self._ok(
            "replace_client_keys",
            self._send("POST", path, json={"jwks": dict(jwks)}, key=key, keyed=True),
        )

    def revoke_approval(self, approval_id: str, *, key: str | None = None) -> Answer:
        path = f"/api/governance/{quote(approval_id, safe='')}"
        return self._ok(
            "revoke_approval", self._send("DELETE", path, key=key, keyed=True, empty=True)
        )

    def approve_registry_agent(
        self,
        agent_id: str,
        agent_digest: str,
        reference: str,
        *,
        approver: str | None = None,
        key: str | None = None,
    ) -> Answer:
        body = {
            "agent_id": agent_id,
            "agent_digest": agent_digest,
            "reference": reference,
            "approver": approver,
        }
        return self._ok(
            "approve_registry_agent",
            self._send("POST", "/api/registry-approvals", json=body, key=key, keyed=True),
        )

    def revoke_registry_approval(self, approval_id: str, *, key: str | None = None) -> Answer:
        path = f"/api/registry-approvals/{quote(approval_id, safe='')}"
        return self._ok(
            "revoke_registry_approval", self._send("DELETE", path, key=key, keyed=True, empty=True)
        )

    def review(
        self,
        decision_id: str,
        final_label: str,
        *,
        reviewer: str,
        note: str | None = None,
        texts: Mapping[str, str] | None = None,
        deny_actions: tuple[str, ...] = (),
        release_actions: tuple[str, ...] = (),
        key: str | None = None,
    ) -> Answer:
        """Resolve a pending decision once, including its text and action verdicts."""
        path = f"/api/review/{quote(decision_id, safe='')}"
        body = {
            "final_label": final_label,
            "reviewer": reviewer,
            "note": note,
            "texts": dict(texts or {}),
            "deny_actions": list(deny_actions),
            "release_actions": list(release_actions),
        }
        return self._ok("review", self._send("POST", path, json=body, key=key, keyed=True))

    def card_feedback(
        self,
        service_id: str,
        items: Sequence[Mapping[str, Any]],
        *,
        key: str | None = None,
        assertion: Callable[[], str] | None = None,
    ) -> Answer:
        """Send a batch of coded observations. A CDS signer signs the feedback URL on each try."""
        path = self._cds_path(service_id, assertion) + "/feedback"
        return self._ok(
            "card_feedback",
            self._send(
                "POST",
                path,
                json={"feedback": list(items)},
                key=key,
                keyed=True,
                cds_assertion=assertion,
            ),
        )

    def feedback(
        self,
        decision_id: str,
        rating: str,
        *,
        reporter: str | None = None,
        expected: Mapping[str, str] | None = None,
        note: str | None = None,
        key: str | None = None,
    ) -> Answer:
        """Rate a decision. A correction is a separate request with its own key."""
        path = f"/api/audit/{quote(decision_id, safe='')}/feedback"
        body = {
            "rating": rating,
            "reporter": reporter,
            "note": note,
            "expected": None if expected is None else dict(expected),
        }
        return self._ok("feedback", self._send("POST", path, json=body, key=key, keyed=True))

    def erase(self, decision_id: str, *, reason: str, key: str | None = None) -> Answer:
        """Erase the retained input and notes once. Later notes require a new operation."""
        path = f"/api/audit/{quote(decision_id, safe='')}/erase"
        return self._ok(
            "erase", self._send("POST", path, json={"reason": reason}, key=key, keyed=True)
        )

    def acknowledge_notice(self, *, key: str | None = None) -> Answer:
        """Acknowledge the current notice. Use a fresh key for a newly reviewed version."""
        return self._ok(
            "acknowledge_notice",
            self._send("POST", "/api/notice/acknowledge", key=key, keyed=True),
        )

    def grade(
        self, assignment_id: str, labels: Mapping[str, str], *, key: str | None = None
    ) -> Answer:
        """Submit a blind grade and recover the original remaining count on a retry."""
        path = f"/api/written/labelling/{quote(assignment_id, safe='')}"
        return self._ok(
            "grade", self._send("POST", path, json={"labels": dict(labels)}, key=key, keyed=True)
        )

    def outcome(
        self, decision_id: str, final_label: str, *, source: str, key: str | None = None
    ) -> Answer:
        """Report an observation once. A deliberate correction gets a fresh key."""
        path = f"/api/audit/{quote(decision_id, safe='')}/outcome"
        body = {"final_label": final_label, "source": source}
        return self._ok("outcome", self._send("POST", path, json=body, key=key, keyed=True))

    def hold(
        self,
        reason: str,
        *,
        agent_id: str | None = None,
        agent_digest: str | None = None,
        key: str | None = None,
    ) -> Answer:
        """Automation held (`POST /api/holds`), keyed: for every agent of the organization, one
        agent, or one version of it."""
        body = {"reason": reason, "agent_id": agent_id, "agent_digest": agent_digest}
        return self._ok("hold", self._send("POST", "/api/holds", json=body, key=key, keyed=True))

    def lift(self, hold_id: str, *, key: str | None = None) -> Answer:
        """A hold lifted (`DELETE /api/holds/{hold_id}`), keyed: a resend is answered as the
        first lift, not `404`."""
        path = f"/api/holds/{quote(hold_id, safe='')}"
        return self._ok("lift", self._send("DELETE", path, key=key, keyed=True, empty=True))

    # -- running an action -------------------------------------------------------------------

    def run_action(
        self,
        decision: Mapping[str, Any],
        action: str,
        effect: Effect,
        *,
        arguments: Mapping[str, Any] | None = None,
    ) -> Ran:
        """Run action `action` of `decision` (its answer, as `decide` gave it) through the
        runner's own `effect`, at most once, in this process (ADR-0037, section 7):

        1. authorize: a keyed ask, which judges the stops now (`ask_action`);
        2. check its token, where tokens are on;
        3. for an action checked `online`, take its start; never run without one, and stop if
           it is refused (a `409`: `started` by an earlier run, a stop now in force);
        4. call `effect(effect_key=<the action's id>)`, so the runner's system can deduplicate;
           it returns `done` (or None), `failed` or `unknown`; one that raises is `unknown`;
        5. for an online action, send the receipt.

        An offline action takes neither start nor receipt, and its token is checked again right
        before the effect, so it runs within its lifetime. Whether an action is `online` is read
        from its checked token (`chk`) where it carries one, and an answer that says otherwise
        is refused (`other_check`); a released answer that says neither `online` nor `offline`
        is never run (`check`). `arguments`: as the decision proposed them, unless given.
        Mendari's server runs no effect: this calls only `effect`."""
        decision_id = str(decision["id"])
        agent = decision.get("agent")
        agent_id = str(agent.get("id") if isinstance(agent, Mapping) else decision["agent_id"])
        if arguments is None:
            proposed = [a for a in decision.get("actions") or () if a.get("name") == action]
            if not proposed:
                raise ValueError(f"the decision proposed no {action!r}: give its arguments")
            arguments = proposed[0].get("arguments") or {}
        asked = self.ask_action(agent_id, decision_id, action, arguments)
        item: dict[str, Any] = asked.body
        action_id = item.get("id")
        disposition, reason = str(item.get("disposition")), str(item.get("reason"))
        check = item.get("check")
        if disposition != "released":
            return Ran(action_id, disposition, reason, ran=False, check=check)
        if asked._historical:
            raise ReleaseRefused("replayed", "an earlier judgment cannot authorize this effect")
        token = item.get("release")
        if asked.claims is not None:
            if check != asked.claims["chk"]:
                raise ReleaseRefused("other_check", "the answer's check is not its token's")
        elif check not in CHECKS:
            raise ReleaseRefused("check", "the answer does not say how its action is checked")
        start_id = None
        if check == "online":
            begun = self.start(
                str(action_id),
                token=token,
                decision_id=None if token is not None else decision_id,
            )
            if begun.status != 200:
                why = begun.body.get("reason") if isinstance(begun.body, dict) else None
                if begun.status in (403, 404, 409, 410, 422):
                    return Ran(action_id, "not_started", str(why), ran=False, check=check)
                raise CallFailed("start", begun)
            start_id = str(begun.body["start_id"])
        elif token is not None:  # an offline action runs within its token's lifetime
            self.releases.check(
                str(token),
                audience=self.audience(),
                arrived=asked.arrived,
                action_id=str(action_id),
                decision_id=decision_id,
                name=action,
                arguments=arguments,
            )
        outcome = "unknown"
        try:
            returned = effect(effect_key=action_id)
            if inspect.isawaitable(returned):
                raise TypeError("an effect is a plain function: run an async one to completion")
            said = "done" if returned is None else returned
            if said not in OUTCOMES:
                raise ValueError(f"an effect returns one of {', '.join(OUTCOMES)}, or None")
            outcome = str(said)
        finally:
            if start_id is not None:
                self.receipt(
                    str(action_id), decision_id=decision_id, start_id=start_id, outcome=outcome
                )
        return Ran(action_id, disposition, reason, True, check, start_id, outcome)

    # -- the engine's log (docs/spec/log.md section 10.3) ---------------------------------------

    def _trust(self) -> LogTrust:
        if self.log is None:
            raise LogCheckFailed(NO_TRUST_ENTRY, detail="no trust entry is configured for the log")
        return self.log

    def _read(
        self, reader: httpx.Client, url: str, cap: int, what: str, **params: Any
    ) -> tuple[int, bytes]:
        """A `GET`'s status and body, the body read as it comes and no further than `cap`
        (`too_large` past it) nor longer than the client's timeout in all (`too_slow`): a host
        that sends without end, or a byte at a time, holds neither memory nor the caller. A body
        that is not a `200` or `202` is not read."""
        deadline = _monotonic() + self._timeout_s
        with reader.stream("GET", url, params=params or None) as response:
            if response.status_code not in (200, 202):
                return response.status_code, b""
            taken = bytearray()
            for part in response.iter_bytes():
                taken += part
                if len(taken) > cap:
                    raise LogCheckFailed(log_format.TOO_LARGE, detail=f"{what} is past its cap")
                if _monotonic() > deadline:
                    raise LogCheckFailed(
                        TOO_SLOW, detail=f"{what} took more than {self._timeout_s:g} s"
                    )
            return response.status_code, bytes(taken)

    def _got(self, what: str, path: str, cap: int) -> tuple[int, bytes]:
        """One of the engine's log routes, read within its cap and the timeout."""
        status, content = self._read(self._http, path, cap, what)
        if status not in (200, 202):
            raise CallFailed(what, Answer(status, None, None))
        return status, content

    def _proof(self, kept: log_format.Head | None, size: int) -> list[bytes]:
        """The consistency proof between the head kept and one of `size`, as the engine serves
        it: none where they are of one size, or where it serves none, or none read within its cap
        and the timeout (the check then says why)."""
        if kept is None or kept.size == size:
            return []
        first, second = sorted((kept.size, size))
        try:
            asked = {"from": first, "to": second}
            status, content = self._read(
                self._http, LOG_PROOF_PATH, PROOF_CAP, "a consistency proof", **asked
            )
        except LogCheckFailed:
            return []
        if status != 200:
            return []
        try:
            return [base64.b64decode(held, validate=True) for held in json.loads(content)["proof"]]
        except (ValueError, KeyError, TypeError, RecursionError):
            return []

    def _stepped(self, step: Callable[[log_format.Client], Any]) -> Any:
        """`step` given the state kept, asked again (`STEP_TRIES` times at most) where another
        client of the state file kept another head between its proof and the step (`Moved`):
        each try fetches its proof for the head kept then."""
        trust = self._trust()
        for _ in range(STEP_TRIES):
            try:
                return step(self.log_heads.state(trust.entry))
            except Moved:
                continue
        raise LogCheckFailed(
            STATE, detail=f"other clients of the file kept other heads through {STEP_TRIES} tries"
        )

    def log_head(self, *, keys: bool = True) -> log_format.Head:
        """The engine's newest head, checked and kept (steps 1 to 6): with its key document
        (`keys`) and the consistency proof from the head kept. `SplitView` where it shows two
        histories, `LogCheckFailed` for any other failure."""
        trust = self._trust()

        def step(state: log_format.Client) -> log_format.Head:
            # The newest head read anew at each try: one read before another client kept a
            # newer head is no longer the newest the engine offers (`rolled_back`).
            _, content = self._got("the log's head", LOG_HEAD_PATH, HEAD_CAP)
            try:
                note = str(json.loads(content)["note"])
            except (ValueError, KeyError, TypeError, RecursionError):
                raise LogCheckFailed(log_format.MALFORMED, detail="the log's head") from None
            served = _size_of(note, trust.entry)
            log_keys = (
                self._got("the log's keys", LOG_KEYS_PATH, log_format.MAX_KEYS_BYTES)[1]
                if keys
                else None
            )
            outcome = self.log_heads.head(
                trust.entry,
                note,
                self._log_clock(),
                proof=self._proof(state.head, served),
                log_keys=log_keys,
                newest=True,
                exported=trust.export is not None,
                against=state.note,
            )
            raised(outcome)
            return log_format.verify_head(note, trust.entry, outcome.client.introductions)

        head: log_format.Head = self._stepped(step)
        return head

    def _export_files(self, where: str) -> list[bytes | None]:
        """The export's `checkpoint`, then its `log-keys.json` (None: not there), from a folder
        or an `https://` address, each read no further than its cap (`too_large` past it), and
        over HTTPS within the client's timeout each (`too_slow`)."""
        if where[:8].lower() != "https://":
            found: list[bytes | None] = []
            for name in EXPORT_FILES:
                path = Path(where) / name
                if not path.is_file():
                    found.append(None)
                    continue
                with path.open("rb") as held:
                    found.append(_capped(held.read(EXPORT_CAPS[name] + 1), name))
            return found
        base = where if where.endswith("/") else f"{where}/"
        with read_within(
            httpx.Client(
                transport=self._export_transport, timeout=self._timeout_s, follow_redirects=False
            ),
            self._timeout_s,
            _monotonic_now,
        ) as reader:
            read: list[bytes | None] = []
            for name in EXPORT_FILES:
                status, content = self._read(
                    reader, base + name, EXPORT_CAPS[name], f"the export's {name}"
                )
                if status == 404:
                    read.append(None)
                    continue
                if status != 200:
                    raise CallFailed("the log's export", Answer(status, None, None))
                read.append(content)
            return read

    def check_export(self) -> ExportChecked:
        """The export checked against what this client keeps (steps 7 to 10): its newest head
        and key document, and the consistency proof between it and the head kept, from the
        engine. `SplitView` where they are two histories, `LogCheckFailed` where a head kept has
        waited for an export more than `T` (`stale_export`) or the export does not hold."""
        trust = self._trust()
        if trust.export is None:
            raise LogCheckFailed(NO_EXPORT, detail="no export is configured for the log")
        checkpoint, log_keys = self._export_files(trust.export)
        if checkpoint is None or log_keys is None:
            raise LogCheckFailed(NO_EXPORT, detail="the export holds no checkpoint yet")
        note = checkpoint.decode("utf-8", errors="replace")
        exported = _size_of(note, trust.entry)

        def step(state: log_format.Client) -> ExportChecked:
            outcome = self.log_heads.export(
                trust.entry,
                note,
                log_keys,
                self._log_clock(),
                proof=self._proof(state.head, exported),
                against=state.note,
            )
            raised(outcome)
            head = log_format.verify_head(note, trust.entry, outcome.client.introductions)
            return ExportChecked(not outcome.client.uncovered, head)

        checked: ExportChecked = self._stepped(step)
        return checked

    def _kept_pending(self, answer: Answer) -> Answer:
        """The answer, its decision's pending receipt kept with the answer's commitment until its
        full one is checked (a full one, as a replay carries, checked at once); nothing where no
        log is configured. The engine recorded the decision before any of this: what goes wrong
        here is said on the answer (`log_failure`), and the answer is given all the same. A
        receipt refused for what the engine sent is kept as the decision's (`refuse`), so its
        later checks refuse with it, never pass without it."""
        if self.log is None:
            return answer
        trust = self.log
        subject = answer._subject(answer.log_route)
        try:
            if not isinstance(subject, str):
                raise LogCheckFailed(log_format.MALFORMED, detail="the answer names no decision")
            dropped = self._keep_pending(trust, answer, subject)
        except LogCheckFailed as failed:
            if isinstance(subject, str) and not isinstance(failed, SplitView):
                self._refused(trust, subject, failed)
            return replace(answer, log_failure=failed)
        except Exception as error:  # the answer was recorded: given, with why, never lost
            unkept = LogCheckFailed(STATE, detail=f"not kept ({type(error).__name__})")
            return replace(answer, log_failure=unkept)
        return replace(answer, log_dropped=dropped) if dropped else answer

    def _refused(self, trust: LogTrust, subject: str, failed: LogCheckFailed) -> None:
        """A refusal of what the engine sent for the decision kept as its (`LogHeads.refuse`),
        where it is one: one that may pass when asked again is not. Where it cannot be kept (no
        head kept yet, the file unusable), the answer's `log_failure` is all there is."""
        if failed.code in _PASSING:
            return
        with contextlib.suppress(LogCheckFailed):
            self.log_heads.refuse(trust.entry, subject, failed.code)

    def _first_head(self) -> None:
        """The log's head checked and kept, before anything is kept under the entry: an entry no
        head verified by claims nothing (`no_head` where the engine serves none yet)."""
        try:
            self.log_head()
        except CallFailed as failed:
            raise LogCheckFailed(
                NO_HEAD,
                detail=f"{failed}: nothing is kept under the log's entry until a head verifies "
                "by it",
            ) from None

    def _keep_pending(self, trust: LogTrust, answer: Answer, subject: str) -> tuple[str, ...]:
        """The answer's receipt: a pending one kept, once it is of the answer's decision
        (`event_hash` otherwise) and of the log configured (`origin`); a full one checked against
        the pending one kept; none, or neither, `malformed`. The decisions dropped past the cap
        are returned."""
        if not self.log_heads.holds(trust.entry):
            self._first_head()
        assert isinstance(answer.body, dict)
        member = answer.body.get("receipt")
        if not isinstance(member, dict):
            raise LogCheckFailed(log_format.MALFORMED, detail="the answer carries no receipt")
        data = json.dumps(member, separators=(",", ":")).encode()
        if "status" not in member:  # a full receipt: a replay's, once a head covers the decision
            self._receipt_checked(data, subject)
            return ()
        try:
            read = log_format.read_pending(data)
        except log_format.LogRefused as refused:
            raise LogCheckFailed(refused.code, refused.at) from None
        if member.get("origin") != trust.entry.origin:
            raise LogCheckFailed(log_format.ORIGIN, detail="the pending receipt names another log")
        if read.subject != subject:
            raise LogCheckFailed(
                log_format.EVENT_HASH, detail="the pending receipt names another decision"
            )
        commitment = commitment_of(answer.log_route, answer.content, data)
        return self.log_heads.keep(trust.entry, subject, Pending(data, commitment))

    def _receipt_checked(
        self, data: bytes, subject: str, *, answer: log_format.Answer | None = None
    ) -> log_format.Proved:
        """A full receipt of the decision `subject`, checked against the pending one kept for it
        and its answer, then no longer kept. A decision whose answer's receipt was refused, or
        whose pending receipt was dropped, is refused with that (`LogHeads.unchecked`), after a
        fork's evidence and before anything else. A receipt whose leaf is not that decision's
        (`decision.created` of `subject`) is refused (`event_hash`) before anything is kept,
        whether a pending one is kept or not."""
        trust = self._trust()
        unchecked = self.log_heads.unchecked(trust.entry, subject)
        if unchecked is not None:
            raise LogCheckFailed(
                unchecked,
                detail="the decision's answer carried a receipt that was refused, or its pending "
                "receipt was dropped: nothing is left to check its receipt against",
            )
        try:
            read = log_format.read_receipt(data)
            served = _size_of(read.note, trust.entry)
            leaf = log_format.decoded(read.entry, trust.entry.kind)
        except log_format.LogRefused as refused:
            code = log_format.LEAF if refused.code == log_format.MALFORMED else refused.code
            raise LogCheckFailed(code, refused.at) from None
        if (
            not isinstance(leaf, log_format.EventLeaf)
            or leaf.kind != log_format.DECISION_CREATED
            or leaf.subject != subject
        ):
            raise LogCheckFailed(log_format.EVENT_HASH, read.index, "not the decision's receipt")
        log_keys = self._got("the log's keys", LOG_KEYS_PATH, log_format.MAX_KEYS_BYTES)[1]
        kept = self.log_heads.pending(trust.entry, subject)

        def step(state: log_format.Client) -> log_format.Proved:
            outcome, proved = self.log_heads.receipt(
                trust.entry,
                data,
                self._log_clock(),
                proof=self._proof(state.head, served),
                log_keys=log_keys,
                pending=None if kept is None else kept.receipt,
                answer=answer,
                exported=trust.export is not None,
                against=state.note,
            )
            raised(outcome)
            assert proved is not None
            return proved

        proved: log_format.Proved = self._stepped(step)
        if kept is not None and kept.answer_sha256 is not None and answer is None:
            said = None if proved.payload is None else proved.payload.get("answer_sha256")
            if said != kept.answer_sha256:
                raise LogCheckFailed(log_format.ANSWER, proved.index)
        self.log_heads.checked(trust.entry, subject)
        return proved

    def log_receipt(self, decision_id: str) -> dict[str, Any] | None:
        """The decision's full receipt, checked (section 10.2 and 10.3) against the pending one
        kept and its answer's commitment, which are then no longer kept; None while it is pending
        (`202`), which stays kept."""
        self._trust()
        path = LOG_RECEIPT_PATH + quote(decision_id)
        status, content = self._got("the decision's receipt", path, log_format.MAX_RECEIPT_BYTES)
        if status == 202:
            return None
        self._receipt_checked(content, decision_id)
        found: dict[str, Any] = json.loads(content)
        return found

    def check_answer(
        self,
        answer: Answer,
        *,
        receipt: Mapping[str, Any],
        route: str | None = None,
        salt: bytes | None = None,
    ) -> log_format.Proved:
        """An answer checked by its full receipt (`receipt`, as served): the answer's bytes as
        received (`Answer.content`) are what its decision committed to, under the salt kept or
        served (section 9.3). For a complete replay after losing the first response,
        pass the original 32 bytes of the caller's salt. A mismatch is code `answer`."""
        data = json.dumps(dict(receipt), separators=(",", ":")).encode()
        route = answer.log_route if route is None else route
        subject = answer._subject(route)
        if not isinstance(subject, str):
            raise LogCheckFailed(log_format.ANSWER, detail="the answer names no decision")
        checked = log_format.Answer(route, answer.content, salt)
        return self._receipt_checked(data, subject, answer=checked)

    # -- release keys ------------------------------------------------------------------------

    def audience(self) -> str:
        """The principal release tokens are addressed to here: given, or read once from
        `GET /api/auth/me`."""
        if self._audience is None:
            me = self._send("GET", "/api/auth/me", keyed=False)
            principal = me.body.get("principal") if isinstance(me.body, dict) else None
            found = principal.get("id") if isinstance(principal, dict) else None
            if me.status != 200 or not isinstance(found, str):
                raise CallFailed("who am I", me)
            self._audience = found
        return self._audience

    def _key_set(self) -> Mapping[str, Any] | None:
        answer = self._send("GET", KEY_SET_PATH, keyed=False)
        if answer.status == 404:
            return None
        found: Mapping[str, Any] = self._ok("release keys", answer).body
        return found


def _capped(data: bytes | bytearray, name: str) -> bytes:
    """A file of the export, refused (`too_large`) past its cap."""
    if len(data) > EXPORT_CAPS[name]:
        raise LogCheckFailed(log_format.TOO_LARGE, detail=f"the export's {name} is past its cap")
    return bytes(data)


def _size_of(note: str, entry: log_format.TrustEntry) -> int:
    """The size a note's head says, read before it is verified (to ask for a proof)."""
    try:
        return log_format.read_head(log_format.read_note(note).text, entry.kind).size
    except log_format.LogRefused as refused:
        raise LogCheckFailed(refused.code, refused.at) from None


__all__ = [
    "OPERATIONS",
    "Answer",
    "CallFailed",
    "Client",
    "Ran",
    "ReleaseDowngraded",
    "ReleaseRefused",
]
