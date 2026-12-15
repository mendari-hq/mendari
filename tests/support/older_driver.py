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

The steps use the Python API of the release `tests/support/older.py` names (`mendari.AuditStore`,
`mendari.Decision`):

- `open` (`target`: a SQLite path or a Postgres URL): the audit store, and the release's bundled
  demo agent bound to it (`Decision.from_hub`), as a deployment opens them;
- `decide` (`input`): one decision by the demo agent, recorded;
- `resolve` (`decision_id`, `label`, `reviewer`, `texts`): a review, by its label. `texts` is
  null for a label alone, or `"release"` to release each text the decision holds (ADR-0027);
- `action` (`decision_id`, `name`, `arguments`): ask whether an action may be run for a
  decision (`Decision.authorize_action`), which records the asking;
- `verify`: the chain verified by this release, with its count of events and its head;
- `exit`: close the store and end.

These take an organization's agent store and a registry as the release has them (`AgentStore`,
`JobStore`, `hub.client`, `hub.site_signing`), each on the store `open` opened
(`tests/test_older_digest.py`, ADR-0034):

- `admit` (`org`, `files`: path to base64, `by`): a version of `org`'s store from an agent's
  files, checked as an upload is (`AgentStore.admit`);
- `admit_pulled` (`org`, `ref`, `registry`, `by`): a version fetched from the registry at
  `registry` and verified, added as a pull into a store adds it (`AgentStore.admit_pulled`);
- `evaluate` (`org`, `digest`, `by`, `dataset`): a job on a version and a dataset it declares,
  run to its end as the store's job routes run one (`JobStore`): the job as it ended;
- `served` (`org`): what the release serves `org` from its store, each promoted version loaded
  on its own as its server loads it (`promoted_versions`): its digest, or what refused it;
- `ticket` (`registry`, `site`, `fields`): a site's ticket request, signed with the keys in the
  folder `site` and sent to the registry at `registry`: the ticket and its secret.

The registry of the older release opens on `registry_open` and stays open through a migration.
`registry_publish` builds and signs a synthetic agent in that release, publishes it, and optionally
recalls it. `registry_create` creates a namespace.

Standard output carries nothing but these lines: whatever the release prints goes to standard
error."""

from __future__ import annotations

import base64
import json
import os
import signal
import sys
import traceback
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from pathlib import Path
from typing import Any

DEMO_AGENT = "mendari/portal-message-agent"
DEFAULT_TIMEOUT = 60.0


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
        if texts == "release":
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

    # -- an organization's agent store and a registry --------------------------------------------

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

    def served(self, org: str) -> dict[str, Any]:
        agents = self._agents()
        found: dict[str, Any] = {}
        for agent_id, (digest, _, _) in agents.promoted(org).items():
            try:
                found[agent_id] = {"digest": agents.load(org, digest).digest}
            except Exception as error:
                found[agent_id] = {"refused": f"{type(error).__name__}: {error}"}
        return found

    def ticket(self, registry: str, site: str, fields: dict[str, Any]) -> dict[str, Any]:
        from mendari.hub import site_signing
        from mendari.hub.client import RegistryClient

        record = site_signing.Site(Path(site)).sign(site_signing.TICKET_REQUEST, fields)
        with RegistryClient(registry) as client:
            issued: dict[str, Any] = client.request_ticket(record)
        return issued

    def registry_open(self, target: str, *, acceptance: str | None = None) -> dict[str, Any]:
        from mendari.hub.registry import RegistryStore

        if acceptance is not None:
            os.environ["MENDARI_REGISTRY_SIGNING_KEY"] = acceptance
        self.registry = RegistryStore(target)
        checked: dict[str, Any] = self.registry.verify()
        return checked

    def registry_create(self, name: str) -> None:
        self.registry.create_namespace(name, "community", "Synthetic publisher")

    def registry_publish(self, path: str, *, recall: bool = False) -> dict[str, Any]:
        from mendari import load_agent
        from mendari.hub import archive, yank

        agent = load_agent(Path(path))
        namespace, name = agent.id.split("/")
        private, public = archive.generate_key()
        key = archive.load_private_key(private)
        self.registry.add_key(namespace, public.decode(), by="operator")
        made = self.registry.publish(namespace, name, agent.version, archive.build(agent, key))
        if recall:
            signed = yank.sign(
                agent=agent.id,
                version=agent.version,
                digest=agent.digest,
                archive_sha256=made["archive_sha256"],
                reason="a synthetic recall",
                severity="high",
                signer="publisher",
                key=key,
                key_id=archive.key_id(key.public_key()),
            )
            self.registry.recall(namespace, name, agent.version, signed, by="publisher")
        checked: dict[str, Any] = self.registry.verify()
        return checked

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

    def _agents(self) -> Any:
        from mendari.core.agent_store import AgentStore

        if self.agents is None:
            self.agents = AgentStore(self._store(), scratch=Path.cwd() / "store-scratch")
        return self.agents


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
        "served": driver.served,
        "ticket": driver.ticket,
        "registry_open": driver.registry_open,
        "registry_create": driver.registry_create,
        "registry_publish": driver.registry_publish,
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
