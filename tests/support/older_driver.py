# SPDX-License-Identifier: Apache-2.0
"""An older release of Mendari, stepped from outside one JSON line at a time
(`tests/support/older.py`, ADR-0028 point 5).

That release's own Python runs this file as a long-lived child, `python -I older_driver.py`: no
path of the current tree is on `sys.path`, so `mendari` is the release under test, and this
file imports nothing else but the standard library. Each line on standard input is one step, a
JSON object; each step writes exactly one JSON line on standard output:
`{"ok": true, "result": ...}`, or `{"ok": false, "error": {"type": ..., "message": ...}}` with
the type and the message of whatever the step raised. A step that runs longer than its
`timeout` (seconds, 60 unless given) raises TimeoutError, so a step that hangs comes back as an
error too; the caller also gives up on a child that stops answering, and kills it.

The steps use only the public Python API that 0.1.2, 0.2.0, 0.2.1, 0.2.2, 0.3.0, 0.3.1, 0.3.2,
0.3.3, 0.4.0 and 0.4.1 all have (`mendari.AuditStore`, `mendari.Decision`):

- `open` (`target`: a SQLite path or a Postgres URL): the audit store, and the release's bundled
  demo agent bound to it (`Decision.from_hub`), as a deployment opens them;
- `decide` (`input`): one decision by the demo agent, recorded;
- `resolve` (`decision_id`, `label`, `reviewer`, `texts`): a review, by its label. `texts` is
  null for a label alone (0.1.2's way), or `"release"` to release each text the decision holds,
  as a release that knows held texts requires (0.2.0, ADR-0027);
- `action` (`decision_id`, `name`, `arguments`): ask whether an action may be run for a
  decision (`Decision.authorize_action`), which records the asking;
- `verify`: the chain verified by this release, with its count of events and its head;
- `exit`: close the store and end.

These take an organization's agent store and a registry as 0.3.1 has them (`AgentStore`,
`JobStore`, `hub.client`, `hub.site_signing`), each on the store `open` opened
(`tests/test_older_digest.py`, ADR-0034):

- `admit` (`org`, `files`: path to base64, `by`): a version of `org`'s store from an agent's
  files, checked as an upload is (`AgentStore.admit`);
- `admit_pulled` (`org`, `ref`, `registry`, `by`): a version fetched from the registry at
  `registry` and verified, added as a pull into a store adds it (`AgentStore.admit_pulled`);
- `evaluate` (`org`, `digest`, `by`, `dataset`): a job on a version and a dataset it declares,
  run to its end as the store's job routes run one (`JobStore`): the job as it ended;
- `promote` (`org`, `digest`, `approver`, `reports`): the version signed off to be served;
- `served` (`org`): what the release serves `org` from its store, each promoted version loaded
  on its own as its server loads it (`promoted_versions`): its digest, or what refused it;
- `approve` (`org`, `agent_id`, `digest`, `risk_level`, `approver`): a governance approval;
- `ticket` (`registry`, `site`, `fields`): a site's ticket request, signed with the keys in the
  folder `site` and sent to the registry at `registry`: the ticket and its secret.

These take what 0.4.0 has, release N of the plan's section 2.5 (`AgentStore.add_part`,
`JobStore._keep` and `_release`, each locking its row `NOWAIT` under the chain's lock), for the
side-by-side case of release N and N+1 (`tests/test_older_releases.py`): each answers what it
did, or how it was refused (`refused`: the error's type, its `wait` for a busy store, its
`status` for a store's refusal), and how long it took (`took`, seconds):

- `add_part` (`org`, `upload_id`, `n`, `data`: base64): part `n` of an upload under way;
- `begin_upload` (`org`, `size`, `sha256`, and `hold_s`, 0 unless given): an upload begun (its
  id), or refused (429: the organization's uploads under way at their bound). With `hold_s`,
  held as `job_keep`'s, the chain's lock held meanwhile;
- `job_keep` (`org`, `job_id`, `claim`, `done`, `line`, `header`, and `hold_s`, 0 unless
  given): a slice's one case (its ledger line, and the job's header) kept with the job under
  `claim`: whether it was kept. With `hold_s`, its session waits that long where its write and
  its `COMMIT` are about to leave (the fail point `db.commit.before`), its row and the chain's
  lock held meanwhile, for the other side to be seen waiting for it;
- `job_release` (`org`, `job_id`, `claim`): the claim given back, if the job still has it (a
  busy store lets it expire instead, as `_release` does).

This takes what 0.4.1 has, release N+1 of batch 3c (`record_checkpoint`'s day kept under the
chain's lock, alone with the day's name, tried and never waited for), for the side-by-side case
of N+1 and N+2; `begin_upload` above is the other site of batch 3c:

- `record_checkpoint` (`key`: an Ed25519 private key's 32 raw bytes, hex, and `hold_s`, 0
  unless given): the chain verified and its day's statement signed with `key` and kept (`ok`,
  whether `signed`, its `key_id`, and `refused`: `statement_refused`, the day's row holding what
  this key did not sign), or how a busy store refused it. With `hold_s`, held that long, once,
  just before its insert of the day's row leaves (the fail point `db.statement.before`), the
  chain's lock and the day's name held meanwhile.

And, for the side-by-side case of 0.4.1 and this tree forgetting a site's old nonces (E3 batch
6: 0.4.1 deletes every old nonce in a site record's session, under the chain's lock; this tree
after it, outside the lock):

- `withdraw_ticket` (`target`, `ticket_id`, `record`: the signed withdrawal, and `hold_s`, 0
  unless given): the ticket withdrawn by 0.4.1's registry on `target` (its status), or how a
  busy store refused it. With `hold_s`, held as `job_keep`'s: its delete of the old nonces done
  and their rows and the chain's lock held meanwhile.

Standard output carries nothing but these lines: whatever the release prints goes to standard
error."""

from __future__ import annotations

import base64
import inspect
import json
import os
import signal
import sys
import time
import traceback
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

DEMO_AGENT = "mendari/portal-message-agent"
DEFAULT_TIMEOUT = 60.0
REFERENCE = "CAB-2026-12 (synthetic)"


class Driver:
    def __init__(self) -> None:
        self.store: Any = None
        self.decision: Any = None
        self.agents: Any = None
        self.registry: Any = None

    def open(self, target: str) -> dict[str, Any]:
        from mendari import AuditStore, Decision

        if self.store is not None:
            raise RuntimeError("a store is open already")
        store = AuditStore(target)
        try:
            self.decision = Decision.from_hub(DEMO_AGENT, store=store)
        except BaseException:
            store.close()
            raise
        self.store = store
        return {}

    def decide(self, input: dict[str, Any]) -> dict[str, Any]:
        result = self._decision()(input)
        return {
            "id": result.id,
            "outcome": result.outcome.value,
            "recommendation": result.recommendation,
        }

    def resolve(
        self, decision_id: str, label: str, reviewer: str, texts: str | None = None
    ) -> dict[str, Any]:
        store = self._store()
        options: dict[str, Any] = {}
        if texts == "release" and "texts" in inspect.signature(store.resolve_review).parameters:
            shown = store.get(decision_id) or {}
            held = [o["name"] for o in shown.get("outputs", ()) if o.get("state") == "held"]
            if held:
                options["texts"] = dict.fromkeys(held, "release")
        elif texts not in (None, "release"):
            raise ValueError(f"texts is null or 'release', not {texts!r}")
        answer: dict[str, Any] = store.resolve_review(
            decision_id, final_label=label, reviewer=reviewer, **options
        )
        return answer

    def action(self, decision_id: str, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        answer: dict[str, Any] = self._decision().authorize_action(decision_id, name, arguments)
        return answer

    def verify(self) -> dict[str, Any]:
        checked: dict[str, Any] = self._store().verify()
        return checked

    # -- an organization's agent store and a registry (0.3.1) ----------------------------------

    def admit(self, org: str, files: dict[str, str], by: str) -> dict[str, Any]:
        content = {path: base64.b64decode(data) for path, data in files.items()}
        return _stored(self._agents().admit(org, content, by=by, source="upload"))

    def admit_pulled(self, org: str, ref: str, registry: str, by: str) -> dict[str, Any]:
        from mendari.hub.client import RegistryClient, fetch

        with RegistryClient(registry) as client:
            fetched = fetch(ref, client)
        return _stored(self._agents().admit_pulled(org, fetched, by=by))

    def evaluate(self, org: str, digest: str, by: str, dataset: str) -> dict[str, Any]:
        from mendari import Decision
        from mendari.evals.store_jobs import JobStore

        def decision_for(agent: Any, variants: Mapping[str, str]) -> Any:
            # As the server's: the agent's own policy, measured (no cap for its origin).
            return Decision(agent, providers=dict(variants) or None, origin_cap=False)

        jobs = JobStore(self._agents(), served=dict, decision_for=decision_for)
        job: dict[str, Any] = jobs.create(org, by=by, digest=digest, dataset={"name": dataset})
        while job["state"] not in ("done", "failed"):  # bounded by the step's time limit
            job = jobs.advance(org, job["id"])
        return job

    def promote(self, org: str, digest: str, approver: str, reports: list[str]) -> dict[str, Any]:
        promoted: dict[str, Any] = self._agents().promote(
            org, digest, approver=approver, reports=reports, reference=REFERENCE
        )
        return promoted

    def served(self, org: str) -> dict[str, Any]:
        agents = self._agents()
        found: dict[str, Any] = {}
        for agent_id, (digest, _, _) in agents.promoted(org).items():
            try:
                found[agent_id] = {"digest": agents.load(org, digest).digest}
            except Exception as error:
                found[agent_id] = {"refused": f"{type(error).__name__}: {error}"}
        return found

    def approve(
        self, org: str, agent_id: str, digest: str, risk_level: int, approver: str
    ) -> dict[str, Any]:
        from mendari.core import tenancy

        expires = (datetime.now(UTC) + timedelta(days=30)).isoformat(timespec="seconds")
        with tenancy.acting_for(org):
            approval: dict[str, Any] = self._store().approve_automation(
                agent_id=agent_id,
                agent_digest=digest,
                risk_level=risk_level,
                approver=approver,
                reference=REFERENCE,
                expires_at=expires,
            )
        return approval

    def ticket(self, registry: str, site: str, fields: dict[str, Any]) -> dict[str, Any]:
        from mendari.hub import site_signing
        from mendari.hub.client import RegistryClient

        record = site_signing.Site(Path(site)).sign(site_signing.TICKET_REQUEST, fields)
        with RegistryClient(registry) as client:
            issued: dict[str, Any] = client.request_ticket(record)
        return issued

    # -- release N's row locks under the chain's lock (0.4.0) ------------------------------------

    def add_part(self, org: str, upload_id: str, n: int, data: str) -> dict[str, Any]:
        return _timed(lambda: self._agents().add_part(org, upload_id, n, base64.b64decode(data)))

    def begin_upload(self, org: str, size: int, sha256: str, hold_s: float = 0.0) -> dict[str, Any]:
        def begin() -> Any:
            return self._agents().begin_upload(org, by="user:n", size=size, sha256=sha256)

        return _held(begin, hold_s)

    def job_keep(
        self,
        org: str,
        job_id: str,
        claim: str,
        done: int,
        line: Any,
        header: Any,
        hold_s: float = 0.0,
    ) -> dict[str, Any]:
        from mendari.evals import store_jobs

        def keep() -> dict[str, Any]:
            whole = store_jobs._Whole([line], header, [1], ["case"])
            kept, _ = self._jobs()._keep(org, job_id, claim, done, whole, {})
            return {"kept": kept}

        return _held(keep, hold_s)

    def job_release(self, org: str, job_id: str, claim: str) -> dict[str, Any]:
        return _timed(lambda: self._jobs()._release(org, job_id, claim) or {})

    # -- release N+1's names under the chain's lock (0.4.1) --------------------------------------

    def record_checkpoint(self, key: str, hold_s: float = 0.0) -> dict[str, Any]:
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

        from mendari.core import failpoints

        signer = Ed25519PrivateKey.from_private_bytes(bytes.fromhex(key))

        def keep() -> dict[str, Any]:
            checked = self._store().record_checkpoint(signer=signer)
            signed = checked.get("signed")
            return {
                "ok": checked["ok"],
                "signed": signed is not None,
                "key_id": None if signed is None else signed.get("key_id"),
                "refused": checked.get("statement_refused"),
            }

        held: list[float] = []

        def hold(name: str, context: Any) -> None:
            sql = str(context.get("sql", ""))
            if hold_s and not held and sql.startswith("INSERT INTO checkpoint_statements"):
                held.append(hold_s)  # its insert of the day's row: held once
                time.sleep(hold_s)

        with failpoints.install({"db.statement.before": hold}):
            return _timed(keep)

    # -- release N+1's site records under the chain's lock (0.4.1) -------------------------------

    def withdraw_ticket(
        self, target: str, ticket_id: str, record: Any, hold_s: float = 0.0
    ) -> dict[str, Any]:
        from mendari.hub.registry import RegistryStore

        if self.registry is None:
            self.registry = RegistryStore(target)
        registry = self.registry
        return _held(lambda: registry.withdraw_ticket(ticket_id, record)["status"], hold_s)

    def close(self) -> None:
        if self.registry is not None:
            self.registry.close()
            self.registry = None
        if self.store is not None:
            self.store.close()
            self.store = self.decision = self.agents = None

    def _store(self) -> Any:
        if self.store is None:
            raise RuntimeError("no store is open: send `open` first")
        return self.store

    def _decision(self) -> Any:
        self._store()
        return self.decision

    def _jobs(self) -> Any:
        from mendari.evals.store_jobs import JobStore

        return JobStore(self._agents(), served=dict, decision_for=lambda *_: None)  # type: ignore[arg-type]

    def _agents(self) -> Any:
        from mendari.core.agent_store import AgentStore

        if self.agents is None:
            self.agents = AgentStore(self._store(), scratch=Path.cwd() / "store-scratch")
        return self.agents


def _held(work: Callable[[], Any], hold_s: float) -> dict[str, Any]:
    """`work`, `_timed`; with `hold_s`, its session held that long, once, where its write and
    its `COMMIT` are about to leave (the fail point `db.commit.before`)."""
    if not hold_s:
        return _timed(work)
    from mendari.core import failpoints

    held: list[float] = []

    def hold(name: str, context: Any) -> None:
        if not held:  # its one write: held once
            held.append(hold_s)
            time.sleep(hold_s)

    with failpoints.install({"db.commit.before": hold}):
        return _timed(work)


def _timed(work: Callable[[], Any]) -> dict[str, Any]:
    """What `work` answered, or how a store refused it, with the seconds it took."""
    from mendari.core.agent_store import StoreError
    from mendari.errors import StoreBusy

    started = time.monotonic()
    try:
        answer = {"answer": work()}
    except StoreBusy as busy:
        answer = {"refused": type(busy).__name__, "wait": busy.wait}
    except StoreError as refused:
        answer = {"refused": type(refused).__name__, "status": getattr(refused, "status", None)}
    return {**answer, "took": time.monotonic() - started}


def _stored(stored: Any) -> dict[str, Any]:
    """A version a store kept, as the steps answer it."""
    return {
        "digest": stored.digest,
        "agent_id": stored.agent_id,
        "version": stored.version,
        "state": stored.state,
        "valid": stored.valid,
    }


@contextmanager
def time_limit(seconds: float) -> Iterator[None]:
    """TimeoutError in this (the main) thread once `seconds` have passed."""

    def expired(signum: int, frame: object) -> None:
        raise TimeoutError(f"the step took longer than {seconds:g} s")

    previous = signal.signal(signal.SIGALRM, expired)
    signal.setitimer(signal.ITIMER_REAL, seconds)
    try:
        yield
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, previous)


def main() -> int:
    # This process's standard output is the protocol's alone: anything else written to it (by
    # the release, a library, a warning) goes to standard error instead.
    protocol = os.fdopen(os.dup(sys.stdout.fileno()), "w", encoding="utf-8", buffering=1)
    os.dup2(sys.stderr.fileno(), sys.stdout.fileno())
    driver = Driver()
    steps: dict[str, Callable[..., Any]] = {
        "open": driver.open,
        "decide": driver.decide,
        "resolve": driver.resolve,
        "action": driver.action,
        "verify": driver.verify,
        "admit": driver.admit,
        "admit_pulled": driver.admit_pulled,
        "evaluate": driver.evaluate,
        "promote": driver.promote,
        "served": driver.served,
        "approve": driver.approve,
        "ticket": driver.ticket,
        "add_part": driver.add_part,
        "begin_upload": driver.begin_upload,
        "job_keep": driver.job_keep,
        "job_release": driver.job_release,
        "record_checkpoint": driver.record_checkpoint,
        "withdraw_ticket": driver.withdraw_ticket,
    }
    for line in sys.stdin:
        if not line.strip():
            continue
        request: dict[str, Any] = {}
        try:
            request = json.loads(line)
            op = request.pop("op")
            timeout = float(request.pop("timeout", DEFAULT_TIMEOUT))
            if op == "exit":
                with time_limit(timeout):
                    driver.close()
                protocol.write(json.dumps({"ok": True, "result": {}}) + "\n")
                return 0
            if op not in steps:
                raise ValueError(f"no step {op!r}")
            with time_limit(timeout):
                result = steps[op](**request)
            reply: dict[str, Any] = {"ok": True, "result": result}
        except Exception as error:
            traceback.print_exc(file=sys.stderr)
            reply = {"ok": False, "error": {"type": type(error).__name__, "message": str(error)}}
        protocol.write(json.dumps(reply, default=str) + "\n")
    driver.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
