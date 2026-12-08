# SPDX-License-Identifier: Apache-2.0
"""`Client`: Mendari's HTTP API for a runner, on keys (ADR-0037, section 7)."""

from __future__ import annotations

import inspect
import json
import re
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field, replace
from typing import Any
from urllib.parse import quote

import httpx

from mendari.client._releases import ReleaseDowngraded, Releases
from mendari.release_format import CHECKS, ReleaseRefused, Trusted
from mendari.retrying import DEADLINE_S, HEADER, Retrying, new_key

# Each keyed operation of the API, by its method and the route's template, and the call here
# that makes it (`tests/test_client_contract.py` holds it to the server's table of keyed routes).
OPERATIONS: dict[tuple[str, str], str] = {
    ("POST", "/api/agents/{namespace}/{name}/decide"): "decide",
    ("POST", "/api/agents/{namespace}/{name}/actions"): "ask_action",
    ("POST", "/api/actions/{action_id}/start"): "start",
    ("POST", "/api/actions/{action_id}/receipt"): "receipt",
    ("POST", "/api/holds"): "hold",
    ("DELETE", "/api/holds/{hold_id}"): "lift",
}
KEY_SET_PATH = "/.well-known/mendari-release-keys"
REPLAYED_HEADER = "idempotent-replayed"
OUTCOMES = ("done", "failed", "unknown")
# Fresh asks after a replay (`not_replayed`) before a released answer without a token is refused.
FRESH_ASKS = 5
_AGENT = re.compile(r"\A[a-z0-9][a-z0-9-]*/[a-z0-9][a-z0-9-]*\Z")


def _monotonic() -> float:
    return time.monotonic()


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


class Client:
    """Mendari's API for a runner: `url` the deployment's address, `token` an API key that may
    decide (a bearer token), `transport` the HTTP transport underneath (`Retrying` is put over
    it), `deadline_s` how long a keyed call is asked again. `audience` is the principal release
    tokens are addressed to (by default read once from `GET /api/auth/me`), and `pinned` the
    deployment's release key entry, where it is not pinned on first use: given, it says tokens
    are on there, and a released answer without one is refused from the first."""

    def __init__(
        self,
        url: str | httpx.URL,
        *,
        token: str | None = None,
        transport: httpx.BaseTransport | None = None,
        deadline_s: float = DEADLINE_S,
        timeout_s: float = 60.0,
        audience: str | None = None,
        pinned: Trusted | None = None,
    ) -> None:
        headers = {"accept": "application/json"}
        if token:
            headers["authorization"] = f"Bearer {token}"
        self._http = httpx.Client(
            base_url=str(url).rstrip("/"),
            headers=headers,
            timeout=timeout_s,
            follow_redirects=False,
            transport=Retrying(transport, deadline_s=deadline_s),
        )
        self._audience = audience
        self.releases = Releases(self._key_set, pinned=pinned)

    def __enter__(self) -> Client:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    def close(self) -> None:
        self._http.close()

    # -- the calls ---------------------------------------------------------------------------

    def _send(
        self, method: str, path: str, *, json: Any = None, key: str | None = None, keyed: bool
    ) -> Answer:
        headers = {}
        if keyed:
            key = key or new_key()
            headers[HEADER] = key
        response = self._http.request(method, path, json=json, headers=headers)
        arrived = _monotonic()
        body: Any = None
        if response.content:
            try:
                body = response.json()
            except ValueError:
                body = None
        replayed = response.headers.get(REPLAYED_HEADER) == "true"
        replay = body.get("replay") if isinstance(body, dict) else None
        unavailable = replay.get("unavailable") if isinstance(replay, dict) else None
        return Answer(
            status=response.status_code,
            body=body,
            key=key if keyed else None,
            replayed=replayed,
            unavailable=dict(unavailable) if isinstance(unavailable, dict) else {},
            arrived=arrived,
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
        return self._ok("decide", self._send("POST", path, json=dict(case), key=key, keyed=True))

    def ask_action(
        self,
        agent_id: str,
        decision_id: str,
        name: str,
        arguments: Mapping[str, Any] | None = None,
        *,
        key: str | None = None,
    ) -> Answer:
        """Mendari's word on action `name` with `arguments` for decision `decision_id`
        (`POST /api/agents/{agent}/actions`), keyed, the stops judged now. A released answer's
        token is checked (`claims`) against the arguments asked with here, never against what
        the answer echoes (an echo of others is refused, `other_arguments`); a replay, which
        carries none (`not_replayed`), is followed by a fresh ask under a new key (again, up to
        `FRESH_ASKS` times, when that ask's own resend is a replay): the same
        action asked again is judged again and given a fresh token. Any other released answer
        without a token, once tokens were seen or a key was pinned, is refused
        (`ReleaseDowngraded`), whatever else it carries."""
        path = f"/api/agents/{self._agent(agent_id)}/actions"
        asked: dict[str, Any] = dict(arguments or {})
        body = {"decision_id": decision_id, "name": name, "arguments": asked}
        answer = self._ok("ask_action", self._send("POST", path, json=body, key=key, keyed=True))
        item = answer.body if isinstance(answer.body, dict) else {}
        if item.get("disposition") != "released":
            return answer
        token = item.get("release")
        # A fresh ask's own answer can be lost and its resend replayed (`not_replayed` again):
        # ask afresh under another key, a bounded number of times, then refuse as below.
        for _ in range(FRESH_ASKS):
            if token is not None or answer.unavailable.get("release") != "not_replayed":
                break
            answer = self._ok("ask_action", self._send("POST", path, json=body, keyed=True))
            item = answer.body if isinstance(answer.body, dict) else {}
            if item.get("disposition") != "released":
                return answer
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
        return self._ok("lift", self._send("DELETE", path, key=key, keyed=True))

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


__all__ = [
    "OPERATIONS",
    "Answer",
    "CallFailed",
    "Client",
    "Ran",
    "ReleaseDowngraded",
    "ReleaseRefused",
]
